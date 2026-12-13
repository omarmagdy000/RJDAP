"""RJDAP Command Hub (Server) — Role R2."""
import argparse
import socket
import time
from collections import deque

import config
import protocol as P
import tasks
from logger import Logger

# Basic timing settings shared with the workers.
HEARTBEAT_MS = config.HEARTBEAT_MS # 1 second
BASE_RTO_MS = config.BASE_RTO_MS # 0.2 seconds
DEAD_AFTER_HEARTBEATS = config.DEAD_AFTER_HEARTBEATS # 3 heartbeats
DEAD_TIMEOUT = DEAD_AFTER_HEARTBEATS * HEARTBEAT_MS / 1000.0  # 3.0 seconds

# Bounds for the adaptive timeout (RTO).
RTO_MIN = BASE_RTO_MS / 1000.0  # 0.2 seconds
RTO_MAX = config.RTO_MAX_MS / 1000.0  # 2.0 seconds
DEFAULT_COMPUTE_S = 0.05        # starting guess before we see our first result

SOCKET_TIMEOUT = 0.05
MAX_ATTEMPTS = 255
DISPATCH_FIXED_BYTES = 29       # size of the fixed TASK_DISPATCH fields


class Server:
    def __init__(self, args):
        self.args = args

        # Open the UDP socket with a short timeout so we can check timers regularly.
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((args.host, args.port))
        self.sock.settimeout(SOCKET_TIMEOUT)

        self.log = Logger(
            args.log, "server", "server", args.seed, args.scenario, args.run
        )

        # Keep track of every worker that joins (worker_id -> worker info).
        self.workers = {}

        # Queue of task IDs waiting to be handed out.
        self.pending = deque(range(1, args.tasks + 1))

        # Generate the 1,000 tasks from the seed so runs are repeatable.
        self.task_list = {}
        for item in tasks.make_tasks(args.tasks, args.seed):
            self.task_list[item.task_id] = item

        # Track the current state of each task.
        self.tasks = {}
        for task_id in range(1, args.tasks + 1):
            self.tasks[task_id] = {
                "state": "PENDING",
                "attempt": 0,
                "worker_id": None,
                "sent_at": None,
                "attempt_sent_at": {},  
                "timeout": RTO_MIN,
                "result": None,
                "avoid": None,          
            }

        # Running average of how long a task takes to compute.
        self.expected_compute = DEFAULT_COMPUTE_S
        self.compute_samples = 0

        # Finished task IDs and summary counters.
        self.done = set()
        self.started_at = None
        self.finished_at = None
        self.reassigned_task_count = 0
        self.duplicate_results_dropped = 0

    # ---------------------------------------------------------
    # Sending and receiving packets
    # ---------------------------------------------------------

    def _send_one_packet(self, msg_type, worker_id, addr, task_id, attempt,
                         payload, flags, frag_idx=0, frag_count=1):
        packet = P.pack(
            msg_type,
            worker_id,
            task_id,
            attempt,
            payload,
            flags,
            frag_idx=frag_idx,
            frag_count=frag_count, )
        self.sock.sendto(packet, addr)
        self.log.event(
            "send", msg_type, task_id, worker_id, attempt, len(packet) )

    def send(self, msg_type, worker_id, addr, task_id=0,
             attempt=0, payload=b"", flags=0):
        # Normal case: payload fits in a single UDP datagram (<= 512 bytes).
        if len(payload) <= P.MAX_PAYLOAD:
            self._send_one_packet(
                msg_type, worker_id, addr, task_id, attempt, payload, flags)
            return

        # Large payload: split into 512-byte chunks and send each as a fragment.
        chunks = []
        for start in range(0, len(payload), P.MAX_PAYLOAD):
            chunks.append(payload[start:start + P.MAX_PAYLOAD])

        frag_count = len(chunks)
        if frag_count > P.MAX_FRAGMENTS:
            raise ValueError(
                f"Payload too large ({len(payload)} bytes, max {P.MAX_FRAGMENTS} fragments)")

        for frag_idx, chunk in enumerate(chunks):
            frag_flags = flags | P.FLAG_FRAG
            if frag_idx == frag_count - 1:
                frag_flags |= P.FLAG_LAST

            self._send_one_packet(
                msg_type,
                worker_id,
                addr,
                task_id,
                attempt,
                chunk,
                frag_flags,
                frag_idx=frag_idx,
                frag_count=frag_count,)

    def receive(self):
        try:
            data, addr = self.sock.recvfrom(P.MAX_DATAGRAM)
        except socket.timeout:
            return None
        except ConnectionResetError:
            return None

        # Drop corrupted or invalid packets; timers will handle recovery.
        try:
            header, payload = P.unpack(data)
        except P.ProtocolError:
            self.log.event("drop", 0, 0, 0, 0, len(data))
            return None

        self.log.event(
            "recv",
            header.msg_type,
            header.task_id,
            header.worker_id,
            header.attempt,
            len(data),)
        return header, payload, addr

    # ---------------------------------------------------------
    # Worker registration and heartbeats
    # ---------------------------------------------------------

    def _finish_idle_period(self, worker, now):
        # Add the time the worker spent waiting for a task to its total idle time.
        if worker["idle_since"] is not None:
            worker["idle_total"] += now - worker["idle_since"]
            worker["idle_since"] = None

    def register_worker(self, header, addr):
        now = time.monotonic()
        worker_id = header.worker_id

        # Start the overall timer when the first worker joins.
        if self.started_at is None:
            self.started_at = now

        if worker_id not in self.workers:
            self.workers[worker_id] = {
                "addr": addr,
                "busy_task": None,
                "last_seen": now,
                "idle_since": now,
                "idle_total": 0.0,
                "alive": True,
                "srtt": None,
                "rttvar": None,
                "rto": RTO_MIN,
            }
            print(f"[server] Worker {worker_id} joined from {addr}")
        else:
            worker = self.workers[worker_id]
            worker["addr"] = addr
            worker["last_seen"] = now

            # If this worker was previously marked dead, bring it back to life.
            if not worker["alive"]:
                worker["alive"] = True
                worker["busy_task"] = None
                worker["idle_since"] = now
                print(f"[server] Worker {worker_id} rejoined from {addr}")

        worker = self.workers[worker_id]

        # Reply with JOIN_ACK so the worker knows its timer settings.
        self.send(
            P.JOIN_ACK,
            worker_id,
            addr,
            payload=P.encode_join_ack(HEARTBEAT_MS, BASE_RTO_MS),
        )

        # Only give it work if it is not already busy with a task.
        if worker["busy_task"] is None:
            self.dispatch_tasks()

    def handle_heartbeat(self, header, payload, addr):
        worker = self.workers.get(header.worker_id)
        if worker is None:
            return

        try:
            P.decode_heartbeat(payload)
        except P.ProtocolError:
            self.log.event(
                "drop", header.msg_type, 0, header.worker_id, 0, len(payload)
            )
            return

        # A dead worker must send WORKER_JOIN to come back, not just a heartbeat.
        if not worker["alive"]:
            return

        worker["addr"] = addr
        worker["last_seen"] = time.monotonic()

    def alive_workers(self):
        alive = []
        for worker_id, worker in self.workers.items():
            if worker["alive"]:
                alive.append(worker_id)
        return alive

    def check_dead_workers(self):
        now = time.monotonic()
        requeued_any = False

        for worker_id, worker in self.workers.items():
            if not worker["alive"]:
                continue

            # Still alive if we heard from it within the last 3 heartbeat intervals.
            if now - worker["last_seen"] <= DEAD_TIMEOUT:
                continue

            # No packet for too long: mark the worker dead and stop assigning to it.
            worker["alive"] = False
            self._finish_idle_period(worker, now)
            print(f"[server] Worker {worker_id} marked DEAD")
            self.log.event("timeout", P.HEARTBEAT, 0, worker_id, 0, 0)

            # Put its current task back in the queue for another worker.
            task_id = worker["busy_task"]
            worker["busy_task"] = None

            if task_id is not None:
                task = self.tasks[task_id]
                if task["state"] == "DISPATCHED" and task["worker_id"] == worker_id:
                    self.requeue_task(task_id, worker_id)
                    requeued_any = True

        if requeued_any:
            self.dispatch_tasks()

    # ---------------------------------------------------------
    # Adaptive timeout (Mechanism M1)
    # ---------------------------------------------------------

    def update_rto(self, worker_id, task_id, attempt, compute_us, recv_time):
        # Find when this exact attempt was sent (pop so duplicate results don't skew RTT).
        dispatch_info = self.tasks[task_id]["attempt_sent_at"].pop(attempt, None)
        if dispatch_info is None:
            return

        # Update our running average of worker compute time.
        compute_s = compute_us / 1_000_000.0
        if self.compute_samples == 0:
            self.expected_compute = compute_s
        else:
            self.expected_compute = 0.875 * self.expected_compute + 0.125 * compute_s
        self.compute_samples += 1

        sent_worker, sent_at = dispatch_info
        worker = self.workers.get(worker_id)
        if worker is None or sent_worker != worker_id:
            return

        # Subtract compute time so we only measure pure network round-trip time.
        network_rtt = max(0.0, (recv_time - sent_at) - compute_s)

        # Jacobson/Karels smoothed RTT update for this worker.
        if worker["srtt"] is None:
            worker["srtt"] = network_rtt
            worker["rttvar"] = network_rtt / 2.0
        else:
            diff = abs(worker["srtt"] - network_rtt)
            worker["rttvar"] = 0.75 * worker["rttvar"] + 0.25 * diff
            worker["srtt"] = 0.875 * worker["srtt"] + 0.125 * network_rtt

        rto = worker["srtt"] + 4.0 * worker["rttvar"]
        worker["rto"] = max(RTO_MIN, min(RTO_MAX, rto))

    def task_timeout_for(self, worker_id):
        # If a fixed --task-timeout was given on the command line, use it.
        if self.args.task_timeout is not None:
            return self.args.task_timeout

        worker = self.workers[worker_id]
        return min(RTO_MAX, worker["rto"] + 1.5 * self.expected_compute)

    # ---------------------------------------------------------
    # Task dispatch
    # ---------------------------------------------------------

    def _pick_next_task(self, worker_id):
        # Remove any tasks at the front that were already finished by a late result.
        while self.pending and self.pending[0] in self.done:
            self.pending.popleft()

        if not self.pending:
            return None

        # Prefer a task that did not just time out on this worker, unless it's the only worker left.
        only_one_worker = len(self.alive_workers()) <= 1
        for index, task_id in enumerate(self.pending):
            if task_id in self.done:
                continue
            if only_one_worker or self.tasks[task_id]["avoid"] != worker_id:
                del self.pending[index]
                return task_id

        return None

    def dispatch_to_worker(self, worker_id):
        worker = self.workers[worker_id]

        if not worker["alive"] or worker["busy_task"] is not None:
            return False

        task_id = self._pick_next_task(worker_id)
        if task_id is None:
            return False

        task = self.tasks[task_id]
        if task["attempt"] >= MAX_ATTEMPTS:
            print(f"[server] Task {task_id} hit max attempts ({MAX_ATTEMPTS}), skipping")
            self.log.event("drop", P.TASK_DISPATCH, task_id, worker_id, task["attempt"], 0)
            return False

        task["attempt"] += 1
        attempt = task["attempt"]

        # Any attempt after the first counts as a reassignment.
        if attempt > 1:
            self.reassigned_task_count += 1

        job = self.task_list[task_id]
        extra_data = bytes(self.args.extra_bytes)
        payload = P.encode_dispatch(
            job.job_key,
            job.start_nonce,
            job.count,
            job.difficulty_bits,
            data=extra_data, )

        self.send(
            P.TASK_DISPATCH,
            worker_id,
            worker["addr"],
            task_id,
            attempt,
            payload,
            flags=P.FLAG_RETX if attempt > 1 else 0,)

        now = time.monotonic()
        task["state"] = "DISPATCHED"
        task["worker_id"] = worker_id
        task["sent_at"] = now
        task["attempt_sent_at"][attempt] = (worker_id, now)
        task["timeout"] = self.task_timeout_for(worker_id)

        worker["busy_task"] = task_id
        self._finish_idle_period(worker, now)

        print(f"[server] Dispatched task {task_id} to worker {worker_id}, attempt {attempt}")
        return True

    def dispatch_tasks(self):
        for worker_id in list(self.workers):
            if not self.pending:
                break
            self.dispatch_to_worker(worker_id)

    # ---------------------------------------------------------
    # Handling results (exactly-once)
    # ---------------------------------------------------------

    def handle_result(self, header, payload, addr):
        now = time.monotonic()
        task_id = header.task_id
        worker_id = header.worker_id

        if task_id not in self.tasks:
            print(f"[server] Ignored unknown task {task_id}")
            return

        try:
            result = P.decode_result(payload)
        except P.ProtocolError:
            print(f"[server] Invalid result for task {task_id}")
            return

        self.update_rto(worker_id, task_id, header.attempt, result.compute_us, now)

        # Count each task only once. If it's already done, drop it as a duplicate.
        if task_id in self.done:
            self.duplicate_results_dropped += 1
            self.log.event("dup", header.msg_type, task_id, worker_id, header.attempt, 0)
            print(f"[server] Duplicate result dropped: task {task_id}")
        else:
            self.done.add(task_id)
            self.tasks[task_id]["state"] = "DONE"
            self.tasks[task_id]["result"] = result
            print(f"[server] Task {task_id} completed by worker {worker_id}")

        worker = self.workers.get(worker_id)
        if worker is not None and worker["alive"]:
            worker["last_seen"] = now

        # Free every worker still holding this task. A late result from an
        # older attempt can finish a task that was already reassigned; the new
        # holder would otherwise stay "busy" forever (the task is DONE, so its
        # timeout never fires) and never get another dispatch.
        for other in self.workers.values():
            if other["busy_task"] == task_id:
                other["busy_task"] = None
                if other["alive"]:
                    other["idle_since"] = now

        # Always send ACK_RESULT (even for duplicates) so the worker stops resending.
        self.send(
            P.ACK_RESULT,
            worker_id,
            addr,
            task_id,
            header.attempt,
            P.encode_ack(task_id, self.done),)

        self.dispatch_tasks()

        if len(self.done) == self.args.tasks:
            self.finished_at = time.monotonic()

    # ---------------------------------------------------------
    # Task timeouts and reassignment
    # ---------------------------------------------------------

    def check_timeouts(self):
        now = time.monotonic()

        for task_id, task in self.tasks.items():
            if task["state"] != "DISPATCHED":
                continue

            if now - task["sent_at"] < task["timeout"]:
                continue

            worker_id = task["worker_id"]
            worker = self.workers.get(worker_id)
            print(f"[server] Timeout: task {task_id} from worker {worker_id}")

            # Free the worker slot if it is still assigned to this timed-out task.
            if worker is not None and worker["busy_task"] == task_id:
                worker["busy_task"] = None
                if worker["alive"]:
                    worker["idle_since"] = now

            self.requeue_task(task_id, worker_id)

        self.dispatch_tasks()

    def requeue_task(self, task_id, worker_id):
        # Put a timed-out or orphaned task back at the front of the queue.
        task = self.tasks[task_id]
        self.log.event("reassign", P.TASK_DISPATCH, task_id, worker_id, task["attempt"], 0)

        task["avoid"] = worker_id
        task["state"] = "PENDING"
        task["worker_id"] = None
        task["sent_at"] = None
        self.pending.appendleft(task_id)

    # ---------------------------------------------------------
    # Main server loop and summary
    # ---------------------------------------------------------

    def run(self):
        print(f"[server] Listening on {self.args.host}:{self.args.port}")
        print(f"[server] Waiting to process {self.args.tasks} tasks")

        try:
            while len(self.done) < self.args.tasks:
                if (
                    self.started_at is not None
                    and time.monotonic() - self.started_at > self.args.max_runtime
                ):
                    print("[server] Maximum runtime reached")
                    break

                packet = self.receive()
                if packet is not None:
                    header, payload, addr = packet

                    if header.msg_type == P.WORKER_JOIN:
                        self.register_worker(header, addr)
                    elif header.msg_type == P.HEARTBEAT:
                        self.handle_heartbeat(header, payload, addr)
                    elif header.msg_type == P.TASK_RESULT:
                        self.handle_result(header, payload, addr)

                self.check_dead_workers()
                self.check_timeouts()

        except KeyboardInterrupt:
            print("\n[server] Stopped with Ctrl+C")

        finally:
            self.print_summary()
            self.close()

    def print_summary(self):
        elapsed = 0.0
        if self.finished_at is not None and self.started_at is not None:
            elapsed = self.finished_at - self.started_at

        print("\n========== SERVER SUMMARY ==========")
        print(f"Tasks completed: {len(self.done)}/{self.args.tasks}")
        print(f"Tasks remaining: {self.args.tasks - len(self.done)}")
        print(f"Reassigned tasks: {self.reassigned_task_count}")
        print(f"Duplicate results dropped: {self.duplicate_results_dropped}")
        print(f"Total completion time: {elapsed:.3f} seconds")

        print("\nWorker idle times:")
        now = time.monotonic()
        for worker_id, worker in sorted(self.workers.items()):
            idle = worker["idle_total"]
            if worker["idle_since"] is not None:
                idle += now - worker["idle_since"]
            print(f"  Worker {worker_id}: {idle * 1000:.2f} ms")
        print("====================================")

    def close(self):
        self.log.close()
        self.sock.close()

def main():
    parser = argparse.ArgumentParser(description="RJDAP Command Hub (R2 Server)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=config.SERVER_PORT)
    parser.add_argument("--tasks", type=int, default=config.NUM_TASKS)
    parser.add_argument("--seed", type=int, default=config.DEFAULT_SEED)
    parser.add_argument("--scenario", default="baseline")
    parser.add_argument("--run", type=int, default=1)
    parser.add_argument("--log", default="results/server.csv")
    parser.add_argument(
        "--task-timeout",
        type=float,
        default=None,
        help="Fixed task timeout in seconds (default: adaptive M1 RTO)",
    )
    parser.add_argument(
        "--extra-bytes",
        type=int,
        default=0,
        help="Optional extra payload bytes per TASK_DISPATCH to test fragmentation",
    )
    parser.add_argument("--max-runtime", type=float, default=300.0)

    args = parser.parse_args()

    if args.tasks < 1:
        parser.error("--tasks must be at least 1")
    if args.task_timeout is not None and args.task_timeout <= 0:
        parser.error("--task-timeout must be positive")

    max_extra = P.MAX_FRAGMENTS * P.MAX_PAYLOAD - DISPATCH_FIXED_BYTES
    if not 0 <= args.extra_bytes <= max_extra:
        parser.error(f"--extra-bytes must be between 0 and {max_extra}")

    server = Server(args)
    server.run()


if __name__ == "__main__":
    main()