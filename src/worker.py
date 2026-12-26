import argparse
import os
import signal
import socket
import sys
import time
from collections import deque

import config
import protocol as P
import tasks
from logger import Logger

SOCKET_TIMEOUT = 0.05
JOIN_INTERVAL = 0.5
REJOIN_AFTER = 2.0
RTO_MAX = getattr(config, "RTO_MAX_MS", 2000) / 1000
FRAGMENT_TIMEOUT = 2.0


class Reassembler:  # Joins the fragments of a big task back together.
    def __init__(self, timeout=FRAGMENT_TIMEOUT):  # Sets the timeout and an empty place for unfinished tasks.
        self.timeout = timeout
        self.partial = {}

    def add(self, header, payload, now):  # Saves one fragment and returns the full task when all fragments are here.
        if header.frag_count == 1:
            return payload
        for key in list(self.partial):
            if key[0] == header.task_id:
                if key[1] > header.attempt:
                    return None
                if key[1] < header.attempt:
                    del self.partial[key]
        key = (header.task_id, header.attempt)
        entry = self.partial.get(key)
        if entry is None or entry["count"] != header.frag_count:
            entry = {"count": header.frag_count, "parts": {}, "started": now}
            self.partial[key] = entry
        entry["parts"].setdefault(header.frag_idx, payload)
        if len(entry["parts"]) < entry["count"]:
            return None
        del self.partial[key]
        return b"".join(entry["parts"][i] for i in range(entry["count"]))

    def expire(self, now):  # Deletes unfinished tasks that are older than the timeout.
        for key in [k for k, e in self.partial.items()
                    if now - e["started"] > self.timeout]:
            del self.partial[key]


class Pending:  # Remembers one sent result that is waiting for its ACK.
    __slots__ = ("task_id", "attempt", "found", "nonce", "compute_us",
                 "retries", "rto", "sent_at", "deadline")

    def __init__(self, task_id, attempt, found, nonce, compute_us, rto, now):  # Saves the answer and sets the time of the first resend.
        self.task_id = task_id
        self.attempt = attempt
        self.found = found
        self.nonce = nonce
        self.compute_us = compute_us
        self.retries = 0
        self.rto = rto
        self.sent_at = now
        self.deadline = now + rto


class Worker:  # The whole worker: joins the hub, solves tasks and sends results.
    def __init__(self, args):  # Opens the socket and the log, and prepares the settings, memories and counters.
        host, port = args.server.rsplit(":", 1)
        self.server = (host, int(port))
        self.id = args.id
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(SOCKET_TIMEOUT)
        self.log = Logger(args.log, f"worker{args.id}", "worker", args.seed,
                          args.scenario, args.run)
        self.heartbeat_s = config.HEARTBEAT_MS / 1000
        self.base_rto = config.BASE_RTO_MS / 1000
        self.max_retries = config.MAX_RESULT_RETRIES
        self.rto = self.base_rto
        self.srtt = None
        self.rttvar = None
        self.cache = {}
        self.unacked = {}
        self.confirmed = set()
        self.reassembler = Reassembler()
        self.backlog = deque()
        self.next_heartbeat = 0.0
        self.last_free = None
        self.tasks_done = 0
        self.compute_s = 0.0
        self.idle_s = 0.0
        self.retransmits = 0
        self.gave_up = 0
        self.cache_hits = 0
        self.heartbeats = 0
        self.rejoins = 0
        self.last_rejoin = 0.0

    def send(self, msg_type, task_id=0, attempt=0, payload=b"", flags=0):  # Builds one packet, sends it to the hub and logs it.
        data = P.pack(msg_type, self.id, task_id, attempt, payload, flags)
        self.sock.sendto(data, self.server)
        self.log.event("send", msg_type, task_id, self.id, attempt, len(data))

    def receive(self):  # Waits up to 50 ms for a packet, checks it and returns it, or None.
        try:
            data, _addr = self.sock.recvfrom(P.MAX_DATAGRAM)
        except socket.timeout:
            return None
        except ConnectionResetError:
            time.sleep(0.2)
            return None
        try:
            header, payload = P.unpack(data)
        except P.ProtocolError:
            self.log.event("drop", 0, 0, self.id, 0, len(data))
            return None
        self.log.event("recv", header.msg_type, header.task_id,
                       header.worker_id, header.attempt, len(data))
        return header, payload

    def join(self, tries):  # Sends WORKER_JOIN every 0.5 s until the hub answers or the tries run out.
        for n in range(1, tries + 1):
            self.send(P.WORKER_JOIN)
            deadline = time.monotonic() + JOIN_INTERVAL
            while time.monotonic() < deadline:
                got = self.receive()
                if got is None:
                    continue
                header, payload = got
                if header.msg_type == P.JOIN_ACK:
                    self.apply_join_ack(payload)
                    return True
                if header.msg_type == P.TASK_DISPATCH:
                    self.backlog.append(got)
                    return True
            print(f"[worker{self.id}] no answer yet (JOIN try {n}/{tries})")
        return False

    def apply_join_ack(self, payload):  # Uses the heartbeat interval and starting timeout sent by the hub.
        try:
            info = P.decode_join_ack(payload)
        except P.ProtocolError:
            return
        if info.heartbeat_ms > 0:
            self.heartbeat_s = info.heartbeat_ms / 1000
        if info.base_rto_ms > 0 and self.srtt is None:
            self.base_rto = info.base_rto_ms / 1000
            self.rto = self.base_rto

    def rejoin_tick(self, now, last_activity):  # Joins again after 2 s of silence if no result is waiting for an ACK.
        if self.unacked or now - last_activity < REJOIN_AFTER:
            return
        if now - self.last_rejoin < REJOIN_AFTER:
            return
        self.send(P.WORKER_JOIN)
        self.last_rejoin = now
        self.rejoins += 1

    def heartbeat_tick(self, now):  # Sends a heartbeat when it is time, with the state idle or busy.
        if now < self.next_heartbeat:
            return
        state = P.STATE_BUSY if self.unacked else P.STATE_IDLE
        self.send(P.HEARTBEAT, 0, 0,
                  P.encode_heartbeat(time.time_ns() // 1000, state))
        self.next_heartbeat = now + self.heartbeat_s
        self.heartbeats += 1

    def update_rto(self, sample):  # Calculates the new resend timeout from a measured round-trip time.
        if self.srtt is None:
            self.srtt = sample
            self.rttvar = sample / 2
        else:
            self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - sample)
            self.srtt = 0.875 * self.srtt + 0.125 * sample
        self.rto = min(RTO_MAX, max(self.base_rto, self.srtt + 4 * self.rttvar))

    def start_result(self, task_id, attempt, found, nonce, compute_us):  # Sends a result for the first time and starts waiting for its ACK.
        now = time.monotonic()
        self.unacked[task_id] = Pending(task_id, attempt, found, nonce,
                                        compute_us, self.rto, now)
        self.send(P.TASK_RESULT, task_id, attempt,
                  P.encode_result(found, nonce, compute_us))
        self.last_free = now

    def handle_dispatch(self, header, payload, now):  # Handles a task: ignores it if confirmed, uses the saved answer, or computes it.
        full = self.reassembler.add(header, payload, now)
        if full is None:
            return
        try:
            task = P.decode_dispatch(full)
        except P.ProtocolError:
            self.log.event("drop", header.msg_type, header.task_id, self.id,
                           header.attempt, len(payload))
            return
        if header.task_id in self.confirmed:
            self.log.event("dup", header.msg_type, header.task_id, self.id,
                           header.attempt, len(payload))
            return
        if self.last_free is not None:
            self.idle_s += max(0.0, now - self.last_free)
            self.last_free = None
        cached = self.cache.get(header.task_id)
        if cached is not None:
            found, nonce, compute_us = cached
            self.cache_hits += 1
            self.log.event("dup", header.msg_type, header.task_id, self.id,
                           header.attempt, len(payload))
        else:
            t0 = time.perf_counter()
            found, nonce = tasks.run_task(task.job_key, task.start_nonce,
                                          task.count, task.difficulty_bits)
            elapsed = time.perf_counter() - t0
            self.compute_s += elapsed
            self.tasks_done += 1
            compute_us = int(elapsed * 1_000_000)
            self.cache[header.task_id] = (found, nonce, compute_us)
        self.start_result(header.task_id, header.attempt, found, nonce,
                          compute_us)

    def handle_ack(self, header, payload, now):  # Marks the tasks confirmed by an ACK as finished and measures the round trip.
        try:
            confirmed = P.decode_ack(header.task_id, payload)
        except P.ProtocolError:
            return
        for task_id in confirmed:
            entry = self.unacked.pop(task_id, None)
            self.cache.pop(task_id, None)
            self.confirmed.add(task_id)
            if (entry is not None and task_id == header.task_id
                    and entry.retries == 0):
                self.update_rto(now - entry.sent_at)

    def retransmit_tick(self, now):  # Resends results whose wait is over, and gives up after 5 resends.
        for task_id, entry in list(self.unacked.items()):
            if now < entry.deadline:
                continue
            self.log.event("timeout", P.TASK_RESULT, task_id, self.id,
                           entry.attempt, 0)
            if entry.retries >= self.max_retries:
                del self.unacked[task_id]
                self.gave_up += 1
                print(f"[worker{self.id}] gave up on task {task_id}")
                continue
            entry.retries += 1
            entry.rto = min(RTO_MAX, entry.rto * 2)
            entry.deadline = now + entry.rto
            self.retransmits += 1
            self.send(P.TASK_RESULT, task_id, entry.attempt,
                      P.encode_result(entry.found, entry.nonce,
                                      entry.compute_us),
                      flags=P.FLAG_RETX)

    def run(self, max_idle):  # Main loop: receives packets, handles them and checks all the timers.
        self.last_free = time.monotonic()
        last_activity = time.monotonic()
        while True:
            self.heartbeat_tick(time.monotonic())
            got = self.backlog.popleft() if self.backlog else self.receive()
            now = time.monotonic()
            if got is not None:
                last_activity = now
                header, payload = got
                if header.msg_type == P.TASK_DISPATCH:
                    self.handle_dispatch(header, payload, now)
                elif header.msg_type == P.ACK_RESULT:
                    self.handle_ack(header, payload, now)
                elif header.msg_type == P.JOIN_ACK:
                    self.apply_join_ack(payload)
            now = time.monotonic()
            self.reassembler.expire(now)
            self.retransmit_tick(now)
            self.rejoin_tick(now, last_activity)
            if (got is None and not self.unacked
                    and now - last_activity > max_idle):
                print(f"[worker{self.id}] idle for {max_idle}s, stopping")
                return

    def close(self):  # Closes the log file and the socket.
        self.log.close()
        self.sock.close()


def handle_stop(signum, frame):  # Stops the program cleanly when it gets a stop signal.
    raise SystemExit(0)


def self_check():  # Tests packing, fragments and one task without a network (--check).
    print(f"protocol.py: {P.PROTOCOL_NAME} v{P.VERSION}, "
          f"header {P.HEADER_SIZE} bytes, max payload {P.MAX_PAYLOAD}")
    for code, name in sorted(P.MSG_NAMES.items()):
        print(f"  {name:14s} = {code}")
    print(f"config: heartbeat {config.HEARTBEAT_MS} ms, base RTO "
          f"{config.BASE_RTO_MS} ms, max retries {config.MAX_RESULT_RETRIES}")
    key = b"0123456789abcdef"
    payload = P.encode_dispatch(key, 100, 50, 8)
    datagram = P.pack(P.TASK_DISPATCH, 3, 77, 2, payload)
    header, body = P.unpack(datagram)
    task = P.decode_dispatch(body)
    ok = (header.task_id == 77 and header.worker_id == 3 and header.attempt == 2
          and task.job_key == key and task.start_nonce == 100
          and task.count == 50 and task.difficulty_bits == 8)
    print("pack/unpack round trip:", "OK" if ok else "FAILED")
    big = P.encode_dispatch(key, 100, 50, 8, data=b"x" * 1200)
    parts = [big[i:i + 512] for i in range(0, len(big), 512)]
    reassembler = Reassembler()
    out = None
    for idx in (2, 0, 1):
        frame = P.pack(P.TASK_DISPATCH, 3, 78, 1, parts[idx],
                       flags=P.FLAG_FRAG, frag_idx=idx, frag_count=len(parts))
        frag_header, frag_body = P.unpack(frame)
        out = reassembler.add(frag_header, frag_body, 0.0) or out
    frag_ok = out == big
    print(f"fragment reassembly ({len(parts)} parts, out of order):",
          "OK" if frag_ok else "FAILED")
    found, nonce = tasks.run_task(key, 0, 100000, 12)
    print(f"run_task test: found={found}, nonce={nonce}")
    return 0 if ok and frag_ok else 1


def main():  # Reads the options, starts the worker and prints a summary at the end.
    p = argparse.ArgumentParser(description="RJDAP worker (R3)")
    p.add_argument("--id", type=int, help="worker id, e.g. 1")
    p.add_argument("--server", default="127.0.0.1:9000")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--scenario", default="baseline")
    p.add_argument("--run", type=int, default=1)
    p.add_argument("--log", default=None, help="CSV log path")
    p.add_argument("--max-idle", type=float, default=10.0,
                   help="stop after this many seconds with no packets")
    p.add_argument("--join-tries", type=int, default=20)
    p.add_argument("--check", action="store_true",
                   help="show protocol constants, run a self-test and exit")
    args = p.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    if args.check:
        sys.exit(self_check())
    if args.id is None:
        p.error("--id is required")
    if args.log is None:
        args.log = os.path.join("results", f"phase1_worker{args.id}.csv")

    worker = Worker(args)
    signal.signal(signal.SIGTERM, handle_stop)
    print(f"[worker{args.id}] talking to {worker.server}, log: {args.log}")
    try:
        if not worker.join(args.join_tries):
            print(f"[worker{args.id}] server never answered; is it running?")
            sys.exit(1)
        print(f"[worker{args.id}] joined (heartbeat {worker.heartbeat_s * 1000:.0f} ms, "
              f"base RTO {worker.base_rto * 1000:.0f} ms)")
        worker.run(args.max_idle)
    except KeyboardInterrupt:
        print(f"\n[worker{args.id}] stopped with Ctrl+C")
    finally:
        print(f"[worker{args.id}] tasks done: {worker.tasks_done}, "
              f"compute time: {worker.compute_s * 1000:.0f} ms, "
              f"idle time: {worker.idle_s * 1000:.0f} ms")
        print(f"[worker{args.id}] retransmits: {worker.retransmits}, "
              f"gave up: {worker.gave_up}, cache hits: {worker.cache_hits}, "
              f"heartbeats: {worker.heartbeats}, rejoins: {worker.rejoins}")
        worker.close()


if __name__ == "__main__":
    main()