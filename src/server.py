import argparse
import socket
import time
from collections import deque

import protocol as P
import tasks
from logger import Logger

HEARTBEAT_MS = 1000
BASE_RTO_MS = 200
RTO_MIN = BASE_RTO_MS / 1000.0  # 0.2 s (RFC 5.1)
RTO_MAX = 2.0                   # 2.0 s (RFC 5.1)
DEFAULT_COMPUTE_S = 0.05        # initial compute-time estimate before first sample
DEAD_AFTER_HEARTBEATS = 3
DEAD_TIMEOUT = DEAD_AFTER_HEARTBEATS * HEARTBEAT_MS / 1000.0  # 3.0 s
SOCKET_TIMEOUT = 0.05
MAX_ATTEMPTS = 255


class Server:
    def __init__(self, args):
        self.args = args

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((args.host, args.port))
        self.sock.settimeout(SOCKET_TIMEOUT)

        self.log = Logger(
            args.log, "server", "server", args.seed, args.scenario, args.run
        )

        # Worker ID -> worker information.
        self.workers = {}

        # Task IDs waiting to be dispatched.
        self.pending = deque(range(1, args.tasks + 1))
        self.task_list = {t.task_id: t for t in tasks.make_tasks(args.tasks, args.seed)}

        # Task ID -> task information.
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

        self.expected_compute = DEFAULT_COMPUTE_S
        self.compute_samples = 0

        self.done = set()
        self.started_at = None
        self.finished_at = None

        self.reassigned_task_count = 0
        self.duplicate_results_dropped = 0

        self.worker_idle_time = {}

    # ---------------------------------------------------------
    # Packet sending and receiving
    # ---------------------------------------------------------

    def send(self, msg_type, worker_id, addr, task_id=0,
             attempt=0, payload=b"", flags=0):

        if len(payload) <= P.MAX_PAYLOAD:
            packet = P.pack(
                msg_type,
                worker_id,
                task_id,
                attempt,
                payload,
                flags,
            )
            self.sock.sendto(packet, addr)
            self.log.event(
                "send", msg_type, task_id, worker_id,
                attempt, len(packet)
            )
            return

        # Payload exceeds MAX_PAYLOAD (512 B): split into fragments (RFC 4.5).
        chunks = [
            payload[i:i + P.MAX_PAYLOAD]
            for i in range(0, len(payload), P.MAX_PAYLOAD)
        ]
        frag_count = len(chunks)
        if frag_count > P.MAX_FRAGMENTS:
            raise ValueError(
                f"Payload too large to fragment: {len(payload)} bytes "
                f"({frag_count} > {P.MAX_FRAGMENTS} fragments)"
            )

        for frag_idx, chunk in enumerate(chunks):
            frag_flags = flags | P.FLAG_FRAG
            if frag_idx == frag_count - 1:
                frag_flags |= P.FLAG_LAST

            packet = P.pack(
                msg_type,
                worker_id,
                task_id,
                attempt,
                chunk,
                frag_flags,
                frag_idx=frag_idx,
                frag_count=frag_count,
            )
            self.sock.sendto(packet, addr)
            self.log.event(
                "send", msg_type, task_id, worker_id,
                attempt, len(packet)
            )

    def receive(self):
        try:
            data, addr = self.sock.recvfrom(P.MAX_DATAGRAM)
        except socket.timeout:
            return None
        except ConnectionResetError:
            return None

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
            len(data),
        )

        return header, payload, addr

    # ---------------------------------------------------------
    # Worker registration
    # ---------------------------------------------------------

    def register_worker(self, header, addr):
        worker_id = header.worker_id

        # Update the address in case the worker reconnected.
        if worker_id not in self.workers:
            self.workers[worker_id] = {
                "addr": addr,
                "busy_task": None,
                "last_seen": time.monotonic(),
                "idle_since": time.monotonic(),
                "idle_total": 0.0,
                "alive": True,
                "srtt": None,
                "rttvar": None,
                "rto": RTO_MIN,
            }
            self.worker_idle_time[worker_id] = 0.0
            print(f"[server] Worker {worker_id} joined from {addr}")
        else:
            worker = self.workers[worker_id]
            worker["addr"] = addr
            worker["last_seen"] = time.monotonic()

            # DEAD -> ALIVE: a dead worker came back.
            if not worker["alive"]:
                worker["alive"] = True
                worker["busy_task"] = None
                worker["idle_since"] = time.monotonic()
                print(f"[server] Worker {worker_id} rejoined from {addr}")

        worker = self.workers[worker_id]

        # Tell the worker the heartbeat and retransmission settings.
        self.send(
            P.JOIN_ACK,
            worker_id,
            addr,
            payload=P.encode_join_ack(HEARTBEAT_MS, BASE_RTO_MS),
        )

        # A repeated JOIN must not cause a second task assignment.
        if worker["busy_task"] is None:
            self.dispatch_tasks()

    # ---------------------------------------------------------
    # Heartbeats and worker liveness
    # ---------------------------------------------------------

    def handle_heartbeat(self, header, payload, addr):
        worker = self.workers.get(header.worker_id)

        if worker is None:
            return

        try:
            P.decode_heartbeat(payload)
        except P.ProtocolError:
            self.log.event("drop", header.msg_type, 0, header.worker_id, 0, len(payload))
            return

        if not worker["alive"]:
            # Only WORKER_JOIN transitions DEAD -> ALIVE (RFC 2.5).
            return

        worker["addr"] = addr
        worker["last_seen"] = time.monotonic()

    def alive_workers(self):
        return [wid for wid, w in self.workers.items() if w["alive"]]

    def check_dead_workers(self):
        now = time.monotonic()
        requeued = False

        for worker_id, worker in self.workers.items():
            if not worker["alive"]:
                continue

            if now - worker["last_seen"] <= DEAD_TIMEOUT:
                continue

            # ALIVE -> DEAD
            worker["alive"] = False
            if worker["idle_since"] is not None:
                worker["idle_total"] += now - worker["idle_since"]
                self.worker_idle_time[worker_id] = worker["idle_total"]
                worker["idle_since"] = None

            print(f"[server] Worker {worker_id} marked DEAD")
            self.log.event("timeout", P.HEARTBEAT, 0, worker_id, 0, 0)

            task_id = worker["busy_task"]
            worker["busy_task"] = None

            if task_id is None:
                continue

            task = self.tasks[task_id]
            if task["state"] == "DISPATCHED" and task["worker_id"] == worker_id:
                self.requeue_task(task_id, worker_id)
                requeued = True

        if requeued:
            self.dispatch_tasks()

    # ---------------------------------------------------------
    # Adaptive RTO (Original Mechanism M1)
    # ---------------------------------------------------------

    def update_rto(self, worker_id, task_id, attempt, compute_us, recv_time):
        """Update per-worker SRTT/RTTVAR/RTO using compute-compensated,
        attempt-matched RTT samples (RFC 2.7, 5.1)."""
        task = self.tasks[task_id]
        dispatch_info = task["attempt_sent_at"].pop(attempt, None)
        if dispatch_info is None:
            return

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

        sample = max(0.0, (recv_time - sent_at) - compute_s)
        if worker["srtt"] is None:
            worker["srtt"] = sample
            worker["rttvar"] = sample / 2.0
        else:
            worker["rttvar"] = 0.75 * worker["rttvar"] + 0.25 * abs(worker["srtt"] - sample)
            worker["srtt"] = 0.875 * worker["srtt"] + 0.125 * sample

        worker["rto"] = max(RTO_MIN, min(RTO_MAX, worker["srtt"] + 4.0 * worker["rttvar"]))

    def task_timeout_for(self, worker_id):
        """Return the task deadline duration for a dispatch to worker_id."""
        if self.args.task_timeout is not None:
            return self.args.task_timeout
        worker = self.workers[worker_id]
        return min(RTO_MAX, worker["rto"] + 1.5 * self.expected_compute)

    # ---------------------------------------------------------
    # Task dispatch
    # ---------------------------------------------------------

    def dispatch_to_worker(self, worker_id):
        worker = self.workers[worker_id]

        if not worker["alive"]:
            return False

        if worker["busy_task"] is not None or not self.pending:
            return False

        # Drop any tasks at the front that were already completed by a late result.
        while self.pending and self.pending[0] in self.done:
            self.pending.popleft()

        if not self.pending:
            return False

        # Pick the first pending task that is not done and doesn't avoid this worker
        # (if another alive worker is available).
        allow_avoid = len(self.alive_workers()) <= 1
        chosen = None
        for idx, tid in enumerate(self.pending):
            if tid in self.done:
                continue
            if allow_avoid or self.tasks[tid]["avoid"] != worker_id:
                chosen = idx
                break

        if chosen is None:
            return False

        task_id = self.pending[chosen]
        del self.pending[chosen]
        task = self.tasks[task_id]

        if task["attempt"] >= MAX_ATTEMPTS:
            print(f"[server] Task {task_id} reached max attempts ({MAX_ATTEMPTS}), skipping")
            self.log.event("drop", P.TASK_DISPATCH, task_id, worker_id, task["attempt"], 0)
            return False

        task["attempt"] += 1
        attempt = task["attempt"]

        # If this task has already been dispatched before,
        # it is being reassigned.
        if attempt > 1:
            self.reassigned_task_count += 1

        t = self.task_list[task_id]
        extra = bytes(getattr(self.args, "extra_bytes", 0))
        payload = P.encode_dispatch(
            t.job_key, t.start_nonce, t.count, t.difficulty_bits, data=extra
        )

        self.send(
            P.TASK_DISPATCH,
            worker_id,
            worker["addr"],
            task_id,
            attempt,
            payload,
            flags=P.FLAG_RETX if attempt > 1 else 0,
        )

        now = time.monotonic()
        task["state"] = "DISPATCHED"
        task["worker_id"] = worker_id
        task["sent_at"] = now
        task["attempt_sent_at"][attempt] = (worker_id, now)
        task["timeout"] = self.task_timeout_for(worker_id)

        worker["busy_task"] = task_id

        if worker["idle_since"] is not None:
            idle = time.monotonic() - worker["idle_since"]
            worker["idle_total"] += idle
            self.worker_idle_time[worker_id] = worker["idle_total"]
            worker["idle_since"] = None

        print(
            f"[server] Dispatched task {task_id} "
            f"to worker {worker_id}, attempt {attempt}"
        )

        return True

    def dispatch_tasks(self):
        for worker_id in list(self.workers):
            if not self.pending:
                break
            self.dispatch_to_worker(worker_id)

    # ---------------------------------------------------------
    # Result handling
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

        # A result is accepted only once.
        if task_id in self.done:
            self.duplicate_results_dropped += 1
            self.log.event("dup", header.msg_type, task_id, worker_id, header.attempt, 0)
            print(f"[server] Duplicate result dropped: task {task_id}")

        else:
            self.done.add(task_id)
            self.tasks[task_id]["state"] = "DONE"
            self.tasks[task_id]["result"] = result

            print(
                f"[server] Task {task_id} completed "
                f"by worker {worker_id}"
            )

        # Release this worker only if it is alive and still assigned this task.
        worker = self.workers.get(worker_id)

        if worker is not None and worker["alive"]:
            worker["last_seen"] = now

            if worker["busy_task"] == task_id:
                worker["busy_task"] = None
                worker["idle_since"] = now

        # ACK even duplicates. This is important if the original ACK
        # was lost and the worker is still waiting for confirmation.
        self.send(
            P.ACK_RESULT,
            worker_id,
            addr,
            task_id,
            header.attempt,
            P.encode_ack(task_id, self.done),
        )

        self.dispatch_tasks()

        if len(self.done) == self.args.tasks:
            self.finished_at = time.monotonic()

    # ---------------------------------------------------------
    # Timeout and reassignment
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

            print(
                f"[server] Timeout: task {task_id} "
                f"from worker {worker_id}"
            )

            # Release the old worker's assignment if it still matches.
            if worker is not None and worker["busy_task"] == task_id:
                worker["busy_task"] = None
                if worker["alive"]:
                    worker["idle_since"] = now

            self.requeue_task(task_id, worker_id)

        self.dispatch_tasks()

    def requeue_task(self, task_id, worker_id):
        """Move a DISPATCHED task back to PENDING at the front of the queue."""
        task = self.tasks[task_id]

        self.log.event("reassign", P.TASK_DISPATCH, task_id, worker_id, task["attempt"], 0)

        task["avoid"] = worker_id
        task["state"] = "PENDING"
        task["worker_id"] = None
        task["sent_at"] = None

        # Put the task back at the front so it can be reassigned.
        self.pending.appendleft(task_id)

    # ---------------------------------------------------------
    # Main server loop
    # ---------------------------------------------------------

    def run(self):
        print(
            f"[server] Listening on {self.args.host}:{self.args.port}"
        )
        print(f"[server] Waiting to process {self.args.tasks} tasks")

        try:
            while len(self.done) < self.args.tasks:
                if self.started_at is None and self.workers:
                    self.started_at = time.monotonic()

                if (
                    self.started_at is not None
                    and time.monotonic() - self.started_at
                    > self.args.max_runtime
                ):
                    print("[server] Maximum runtime reached")
                    break

                packet = self.receive()

                if packet is not None:
                    header, payload, addr = packet

                    if header.msg_type == P.WORKER_JOIN:
                        if self.started_at is None:
                            self.started_at = time.monotonic()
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
        elapsed = (
            self.finished_at - self.started_at
            if self.finished_at is not None and self.started_at is not None
            else 0.0
        )

        print("\n========== SERVER SUMMARY ==========")
        print(f"Tasks completed: {len(self.done)}/{self.args.tasks}")
        print(f"Tasks remaining: {self.args.tasks - len(self.done)}")
        print(f"Reassigned tasks: {self.reassigned_task_count}")
        print(
            f"Duplicate results dropped: "
            f"{self.duplicate_results_dropped}"
        )
        print(f"Total completion time: {elapsed:.3f} seconds")

        print("\nWorker idle times:")
        for worker_id, worker in sorted(self.workers.items()):
            idle = worker["idle_total"]

            if worker["idle_since"] is not None:
                idle += time.monotonic() - worker["idle_since"]

            print(f"  Worker {worker_id}: {idle * 1000:.2f} ms")

        print("====================================")

    def close(self):
        self.log.close()
        self.sock.close()


def main():
    parser = argparse.ArgumentParser(
        description="RJDAP Command Hub (R2 Server)"
    )

    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--tasks", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--scenario", default="baseline")
    parser.add_argument("--run", type=int, default=1)
    parser.add_argument(
        "--log",
        default="results/phase1_server.csv",
    )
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
        help="Optional extra payload bytes per TASK_DISPATCH to exercise fragmentation",
    )
    parser.add_argument(
        "--max-runtime",
        type=float,
        default=300.0,
    )

    args = parser.parse_args()

    if args.tasks < 1:
        parser.error("--tasks must be at least 1")

    if args.task_timeout is not None and args.task_timeout <= 0:
        parser.error("--task-timeout must be positive")

    max_extra = P.MAX_FRAGMENTS * P.MAX_PAYLOAD - 29
    if not 0 <= args.extra_bytes <= max_extra:
        parser.error(f"--extra-bytes must be between 0 and {max_extra}")

    server = Server(args)
    server.run()


if __name__ == "__main__":
    main()