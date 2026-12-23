# CRUX: Checksummed Reliable UDP eXecution, Version 1

```text
CSE361 Computer Networks, Fall 2026                     Team 26 (RJDAP)
Mini-RFC (Final: sections 1-9)                          Editor: R1 (Omar Magdy)
Status: FINAL                                           Protocol: CRUX v1 (tag protocol-v1)
Authors: Omar Magdy Abd El Monem Mohamed (R1), Mariam Tarek Mohamed (R2),
         Sama Shaaban Shehata El Sayed (R3), Jenny Samuel Magdy (R4), Toqa Osama Hamdi Yehia (R5)
```

> **CRUX** (*Checksummed Reliable UDP eXecution*, `PROTOCOL_NAME = "CRUX"` in `src/protocol.py`) is the team's unique protocol name for CSE361 Project 2 (RJDAP).

---

## 1. Introduction

**Purpose.** CRUX is an application-layer reliability protocol over UDP. One **Command Hub** (server) dispatches 1,000 independent, stateless compute tasks to a pool of **workers** (≥ 4) and collects results. Although UDP may lose, delay, duplicate, or reorder datagrams—and workers may crash—CRUX guarantees that: (1) every task completes while at least one worker is alive, and (2) **every result is counted exactly once**.

**Exactly-Once Model.** CRUX combines **at-least-once delivery** (bounded retransmissions with backoff) with **idempotent receiving** (the Command Hub records completed `Task_ID`s in `done`, ignores repeats, and **re-ACKs** them so the sender stops).

**Why a New Protocol.** UDP alone loses tasks and gives no way to tell a repeated result from a new one. TCP is reliable, but it delivers one ordered byte stream, so a lost segment delays later data on that connection, and it cannot move a task from a crashed worker to another one. CRUX tasks are small and independent, so each task is acknowledged, timed and reassigned on its own.

**Assumptions & Constraints.** At most 512 B of payload per datagram and 15 fragments per task; at least one worker stays alive; the Hub does not crash; nodes trust each other. Loss was tested up to 15% and delay up to 150 ms.

**Scope & Language.** Covers registration, heartbeats, dispatch, result return, ACK, timeout reassignment, deduplication, CRC-16 integrity, and fragmentation (> 512 B). Out of scope: encryption, authentication, Internet congestion control. Key words **MUST**, **MUST NOT**, **SHOULD**, and **MAY** follow RFC 2119.

---

## 2. Protocol Architecture

### 2.1 Transport & Message Types
- **Transport:** UDP only. Hub listens on port **9000** (`src/config.py`); workers use ephemeral ports. Every datagram is 14 B header + 0–512 B payload (≤ 526 B, avoiding IP fragmentation). All multi-byte integers are big-endian. Nodes MUST use timed receives (`socket.settimeout`).
- **Messages:** `1 WORKER_JOIN` (W→S), `2 JOIN_ACK` (S→W, returns `heartbeat_ms`, `base_rto_ms`), `3 HEARTBEAT` (W→S), `4 TASK_DISPATCH` (S→W), `5 TASK_RESULT` (W→S), `6 ACK_RESULT` (S→W).

### 2.2 Normal Flow & State Machines

```mermaid
sequenceDiagram
    participant W as Worker 3
    participant S as Command Hub
    W->>S: WORKER_JOIN (Worker_ID=3)
    S->>W: JOIN_ACK (heartbeat_ms=1000, base_rto_ms=200)
    loop every heartbeat_ms
        W-->>S: HEARTBEAT (ts_us, IDLE/BUSY)
    end
    S->>W: TASK_DISPATCH (Task_ID=42, Attempt=1, params)
    Note over W: compute, cache result under Task_ID 42
    W->>S: TASK_RESULT (Task_ID=42, Attempt=1, found, nonce, compute_us)
    Note over S: task 42 -> DONE (counted once)
    S->>W: ACK_RESULT (Task_ID=42, bitmap)
```

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> DISPATCHED: send TASK_DISPATCH (attempt += 1) / if attempt > 1, reassigned_task_count += 1
    DISPATCHED --> DONE: first valid TASK_RESULT / count once, send ACK_RESULT
    DISPATCHED --> PENDING: deadline expires or worker DEAD / log reassign
    PENDING --> DONE: late valid TASK_RESULT / first result wins, send ACK_RESULT
    DONE --> DONE: duplicate TASK_RESULT / duplicate_results_dropped += 1, re-send ACK_RESULT
```

```mermaid
stateDiagram-v2
    [*] --> ALIVE: WORKER_JOIN / send JOIN_ACK
    ALIVE --> ALIVE: HEARTBEAT or valid packet / last_seen = now
    ALIVE --> DEAD: no packet for 3 x heartbeat_ms / DISPATCHED tasks -> PENDING
    DEAD --> ALIVE: WORKER_JOIN / send JOIN_ACK
```

```mermaid
stateDiagram-v2
    [*] --> JOINING
    JOINING --> JOINING: 500 ms timeout / resend WORKER_JOIN
    JOINING --> IDLE: JOIN_ACK or first TASK_DISPATCH
    IDLE --> COMPUTING: TASK_DISPATCH (new Task_ID)
    IDLE --> WAIT_ACK: TASK_DISPATCH (cached unacked Task_ID) / resend cached result
    COMPUTING --> WAIT_ACK: done / cache result, send TASK_RESULT
    WAIT_ACK --> WAIT_ACK: RTO expires, tries < 5 / resend (FLAG_RETX), RTO x 2
    WAIT_ACK --> COMPUTING: TASK_DISPATCH (new Task_ID) / old result keeps its own timer
    WAIT_ACK --> IDLE: ACK_RESULT covers Task_ID OR RTO expires with tries == 5
```

### 2.3 Original Mechanisms
- **M1 (Compute-Compensated, Attempt-Matched Adaptive Timeout):** `TASK_RESULT` echoes `Attempt_Num` and reports `compute_us`. The Hub computes network RTT (`t_recv - t_send - compute_us`) and sets per-task timeout to `min(RTO_MAX, RTO + 1.5 * expected_compute)`. `Attempt_Num` shows which dispatch a result answers, so the Hub can also sample re-dispatched tasks. A result resent by the worker (`FLAG_RETX`) keeps its `Attempt_Num`, and its sample would include the worker's wait, so the Hub ignores it for timing (Karn's rule).
- **M2 (Cumulative 32-Bit ACK Bitmap):** `ACK_RESULT` confirms `header.task_id` plus a 32-bit bitmap of `Task_ID - 1 .. Task_ID - 32`. Unlike TCP SACK (ordered byte ranges), M2 confirms unordered, independent tasks so a surviving ACK cancels prior lost-ACK retransmissions.

---

## 3. Message Formats

### 3.1 Common 14-Byte Header (`struct '!BBHIBBHH'`)

```text
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-------+-------+---------------+-------------------------------+
|Version|MsgType|     Flags     |           Worker_ID           |
+-------+-------+---------------+-------------------------------+
|                            Task_ID                            |
+---------------+-------+-------+-------------------------------+
|  Attempt_Num  |FragIdx|FragCnt|          Payload_Len          |
+---------------+-------+-------+-------------------------------+
|       Payload_Checksum        |   Payload (0-512 bytes) ...   |
+-------------------------------+-------------------------------+
```

| Off | Bits | Field | Purpose & Sizing Rationale |
|---|---|---|---|
| 0 | 4+4 | Version \| MsgType | `1` \| `1..6` (drop others). Packing both saves 1 B/packet. |
| 1 | 8 | Flags | `0x01 FRAG`, `0x02 RETX`, `0x04 LAST`; bits 3–7 reserved (0 on send, ignored on recv). |
| 2 | 16 | Worker_ID | `1..65535` (`0` = N/A). Keeps `Task_ID` 4-byte aligned. |
| 4 | 32 | Task_ID | `0` if non-task; 32 bits prevents wraparound and allows multi-job IDs. |
| 8 | 8 | Attempt_Num | `1..255` (`0` if non-task); echoed in `TASK_RESULT` for M1. |
| 9 | 4+4 | FragIdx \| FragCnt | `0..14` \| `1..15` (`FragIdx < FragCnt`); supports up to 15 × 512 = 7,680 B. |
| 10 | 16 | Payload_Len | `0..512`; MUST equal `len(datagram) - 14` (detects truncation/padding). |
| 12 | 16 | Payload_Checksum | CRC-16/CCITT-FALSE (`0x1021`, init `0xFFFF`, `"123456789"` → `0x29B1`) over `header[0:12] \|\| 0x0000 \|\| payload`. Covers header to protect `Task_ID`/`MsgType`; mismatches MUST be dropped. |

### 3.2 Payloads & Compute Task

| MsgType | Layout (`struct`) | Size | Fields |
|---|---|---|---|
| `WORKER_JOIN` (1) | (empty) | 0 B | Identity in header |
| `JOIN_ACK` (2) | `!HH` | 4 B | `heartbeat_ms` (u16), `base_rto_ms` (u16) |
| `HEARTBEAT` (3) | `!QB` | 9 B | `sent_ts_us` (u64), `state` (`0` IDLE, `1` BUSY) |
| `TASK_DISPATCH` (4) | `!16sQIB` + data | 29+n B | `job_key` (16B), `start_nonce` (u64), `count` (u32), `difficulty_bits` (u8), optional `data` |
| `TASK_RESULT` (5) | `!BQI` | 13 B | `found` (u8), `nonce` (u64), `compute_us` (u32, M1) |
| `ACK_RESULT` (6) | `!I` | 4 B | `bitmap` (u32, M2) |

**Compute Task:** Worker searches `n` in `[start_nonce, start_nonce + count)` for the first `SHA-256(job_key || str(n).encode("ascii"))` with `difficulty_bits` leading zero bits (`JOB_KEY = b"rjdap-job-key-01"`, `TASK_SIZE_N = 20000`, `DIFFICULTY_BITS_D = 12`).

### 3.3 Sample Packets (`src/protocol.py`, Worker 3, Task 42)

| Message | Len | Hex Dump |
|---|---|---|
| `WORKER_JOIN` | 14 B | `11 00 00 03 00 00 00 00 00 01 00 00 c6 57` |
| `JOIN_ACK` (1000, 200) | 18 B | `12 00 00 03 00 00 00 00 00 01 00 04 44 df 03 e8 00 c8` |
| `HEARTBEAT` (1e6 us, BUSY) | 23 B | `13 00 00 03 00 00 00 00 00 01 00 09 de 9a 00 00 00 00 00 0f 42 40 01` |
| `TASK_DISPATCH` | 43 B | `14 00 00 03 00 00 00 2a 01 01 00 1d 9b bd 00 11 22 33 44 55 66 77 88 99 aa bb cc dd ee ff 00 00 00 00 00 20 0b 20 00 00 c3 50 10` |
| `TASK_RESULT` | 27 B | `15 00 00 03 00 00 00 2a 01 01 00 0d 88 b9 01 00 00 00 00 00 20 85 89 00 00 30 d4` |
| `ACK_RESULT` (42, +41,39) | 18 B | `16 00 00 03 00 00 00 2a 01 01 00 04 e9 d7 00 00 00 05` |

---

## 4. Communication Procedures

1. **Registration & Quiet-Period Rejoin:** Workers send `WORKER_JOIN` every `500 ms` until `JOIN_ACK` or `TASK_DISPATCH`. Hub refreshes `(addr, last_seen)` and replies with `JOIN_ACK` without resetting in-flight tasks. If a worker has no unacked results and hears nothing for `2 x heartbeat_ms` (`2.0 s`), it re-sends `WORKER_JOIN` to recover from lost packets.
2. **Heartbeats & Liveness:** Workers send `HEARTBEAT` every `HEARTBEAT_MS = 1000 ms`. Any valid packet refreshes `last_seen` at the Hub. After `DEAD_AFTER_HEARTBEATS = 3` (`3.0 s`) of silence, the Hub marks the worker `DEAD` and moves its `DISPATCHED` task to `PENDING`. Only `WORKER_JOIN` transitions `DEAD` → `ALIVE`.
3. **Dispatch & Reassignment:** Hub pops `pending` for `ALIVE` idle workers (`attempt += 1`, saturated at `255` so tasks are never dropped; `reassigned_task_count++` when `attempt > 1`). On task deadline expiry, Hub logs `reassign`, sets `avoid = old_worker_id` (that worker is passed over for this task while > 1 worker is alive), and re-queues `Task_ID` to `pending` (`FLAG_RETX` set when `attempt > 1`).
4. **Result Caching, Backoff & Deduplication:** Workers cache results by `Task_ID` and never recompute on duplicate dispatches. Unacked `TASK_RESULT`s retransmit with `FLAG_RETX` and `rto = min(RTO_MAX, rto * 2)` up to `MAX_RESULT_RETRIES = 5` (`config.RTO_MAX_MS = 2000 ms` / `2.0 s`). At the Hub, the first valid result transitions `Task_ID` to `DONE`; any later result increments `duplicate_results_dropped`, logs `dup`, is not recounted, and is re-ACKed.
5. **Fragmentation & Reassembly:** Payloads > 512 B are split into ≤ 15 fragments (`FLAG_FRAG`, `FLAG_LAST` on last). `Reassembler` buffers out-of-order fragments by `(task_id, attempt)`, discards stale attempts, and expires incomplete buffers after `FRAGMENT_TIMEOUT = 2.0 s`.
6. **Shutdown:** CRUX has no shutdown message. When the last task is `DONE`, the Hub sends its `ACK_RESULT`, prints the summary, closes its log and socket, and exits (it also stops after `--max-runtime`, default `300 s`). A worker stops when it has no unacked results and has received nothing for `--max-idle` seconds (default `10 s`; the test scripts use `3` to `5 s`). If the final `ACK_RESULT` is lost, the worker gets no reply to its 5 resends, gives up on that result, and then stops the same way; the Hub has already counted the task.

**Example sequence:** `WORKER_JOIN` → `JOIN_ACK` → `TASK_DISPATCH` → `TASK_RESULT` (lost) → RTO expires → `TASK_RESULT` (`FLAG_RETX`) → `ACK_RESULT` → next `TASK_DISPATCH` → ... → last `ACK_RESULT` → Hub exits → worker idle timeout.

---

## 5. Reliability & Performance Features

### 5.1 Adaptive RTO (M1) & Cumulative ACK Bitmap (M2)
Both server (`src/server.py`) and workers (`src/worker.py`) share bounds from `src/config.py`: `BASE_RTO_MS = 200 ms` (`0.2 s`) and `RTO_MAX_MS = 2000 ms` (`2.0 s`).
- **M1:** On first valid sample (`sample = t_recv - t_send - compute_us` at Hub; `t_ack - t_send` at worker; both only for results sent without `FLAG_RETX`), `SRTT = sample`, `RTTVAR = sample / 2`. Thereafter:
  `RTTVAR = 0.75*RTTVAR + 0.25*|SRTT - sample|`; `SRTT = 0.875*SRTT + 0.125*sample`; `RTO = clamp(SRTT + 4*RTTVAR, BASE_RTO, RTO_MAX)`. Hub task deadline is `min(RTO_MAX, RTO + 1.5 * expected_compute)`.
- **M2:** Hub sets bit `i` in `ACK_RESULT` if `(task_id - 1 - i) in done` (`0 <= i < 32`); worker clears all confirmed `Task_ID`s on receipt.

### 5.2 Failure Recovery Summary
- **Lost `TASK_DISPATCH`:** Hub deadline expires → re-queues with `avoid`, `attempt + 1`.
- **Lost `TASK_RESULT`:** Worker `RTO` expires → resends cached result (`FLAG_RETX`, no recompute).
- **Lost `ACK_RESULT`:** Worker retries OR later `ACK_RESULT` bitmap clears it; Hub logs `dup`, re-ACKs, never double-counts.
- **Delayed ACKs (`150 ms`):** `RTO >= 200 ms` + backoff + 5-retry cap prevents retransmit storms.
- **Worker Crash (`kill -9`):** Missed heartbeats (`3.0 s`) + task timeout reassign tasks to live workers.
- **Bit Corruption:** CRC-16 mismatch in `unpack()` raises `ProtocolError` → dropped and recovered by timers.

---

## 6. Experimental Evaluation Plan

- **Testbed:** Linux loopback (`lo`), Hub on `127.0.0.1:9000`, `4` workers, `1,000` tasks, deterministic seeds `[42, 43, 44, 45, 46]` (`5` runs/scenario). `scripts/run_experiments.sh` invokes `run_experiment.sh`; `scripts/netem_apply.sh` + `netem_clear.sh` (`trap ... EXIT`) ensure qdisc cleanup. `tcpdump` captures ≥ 2 `.pcap`s/scenario.
- **Scenarios:** `baseline` (no impairment), `crash` (`kill -9` Worker 1 mid-run), `loss10` (`tc qdisc add dev lo root netem loss 10%`), `delayed_ack` (`150 ms` on Hub packets only, commands below), `frag` and `frag_loss10` (each task padded to `1,229` bytes and sent as `3` fragments, without and with `10%` loss), plus loss sweep `loss2`, `loss5`, `loss15`.
- **Exact netem commands** (the other loss scenarios change only the percentage):

```text
sudo tc qdisc add dev lo root netem loss 10%
sudo tc qdisc add dev lo root handle 1: prio
sudo tc qdisc add dev lo parent 1:3 handle 30: netem delay 150ms
sudo tc filter add dev lo protocol ip parent 1:0 prio 3 u32 match ip sport 9000 0xffff flowid 1:3
sudo tc qdisc del dev lo root
```

  Line 1 is `loss10`, lines 2-4 are `delayed_ack`, and line 5 removes the rules after every run.
- **Other systems (no `tc`):** `python scripts/run_scenarios.py` runs all scenarios except `frag` and `frag_loss10`. For loss and delay it uses `tests/lossy_proxy.py`, a UDP proxy between the workers and the Hub that drops or delays packets with a fixed seed. It was used on Windows 11 (`results_proxy/`).
- **CSV Schema & Metrics:** `ts_us,node,role,event,msg_type,task_id,worker_id,attempt,bytes,seed,scenario,run`. `analysis/aggregate.py` & `make_plots.py` compute min/median/max of `total_completion_time`, `reassigned_task_count`, `duplicate_results_dropped`, and `worker_idle_time_ms`.

---

## 7. Example Use Case Walkthrough

Excerpt from [`results/loss10_20261223_221150_42_run1/capture.pcap`](../../results/loss10_20261223_221150_42_run1/capture.pcap) (decoded in [`docs/pcap_excerpts/loss10_run1_decoded.txt`](../pcap_excerpts/loss10_run1_decoded.txt)):

```text
 frame     t (ms)  leg            type          fields
   116     74.053  server->       TASK_DISPATCH w=3  task=41    att=1  flags=-     len=29  start=13410560000 count=20000 bits=12
   149    276.230  ->server       TASK_RESULT   w=3  task=41    att=1  flags=RETX  len=13  found=1 nonce=13410561218 compute_us=920
   150    276.389  server->       ACK_RESULT    w=3  task=41    att=1  flags=-     len=4   bitmap=0xffffffff
```

1. **Frame 116 (`74.05 ms`):** Hub dispatches Task 41 to Worker 3. Worker 3 computes in `920 us`, caches `(1, 13410561218, 920)`, and sends `TASK_RESULT`, which is dropped by `netem loss 10%`.
2. **Frame 149 (`276.23 ms`):** After `BASE_RTO_MS = 200 ms`, Worker 3 resends the cached result with `FLAG_RETX (0x02)` and identical `compute_us=920`:
   `15 02 00 03 00 00 00 29 01 01 00 0d 21 f9` (header) | `01 00 00 00 03 1f 54 ec c2 00 00 03 98` (payload).
3. **Frame 150 (`276.39 ms`):** Hub marks Task 41 `DONE` and replies with `ACK_RESULT` (`bitmap = 0xffffffff`), confirming Task 41 and all 32 tasks before it. Across all 45 runs in [`results/acceptance.csv`](../../results/acceptance.csv), every scenario passed with `1,000/1,000` tasks `DONE` and `0` counted twice.

---

## 8. Limitations & Future Work

**Limitations:** (1) Stop-and-wait per worker (1 task in flight) leaves workers idle during high RTT; (2) Hub `done` set is unbounded in memory (fine for 1,000 tasks); (3) 32-bit ACK bitmap covers only `[task_id-32, task_id-1]`; (4) no Hub crash persistence; (5) CRC-16 detects accidental errors, not malicious spoofing; (6) workers stop retrying after 5 tries, relying on Hub reassignment (across all 45 runs, workers gave up on a result 11 times—always on a result from the last second of a run that the Hub had already counted before it exited, so nothing was lost); (7) the Hub keeps sending tasks to a crashed worker for up to `3 s`; (8) one lost fragment costs the whole task; (9) all runs used one machine and random loss, not real links or burst loss.

**Future Work:** (1) let a worker hold several tasks, so it computes while an ACK is on its way; (2) pause a worker after its first timeout until it is heard from again; (3) resend only the missing fragment; (4) save finished tasks to disk so a restarted Hub can continue; (5) add a message that tells workers the run is finished; (6) test on separate machines with burst loss.

### 8.1 Differences from Known Protocols

| Dimension | TCP (RFC 9293 / 6298) | TFTP (RFC 1350) | QUIC (RFC 9000) | **CRUX v1** |
|---|---|---|---|---|
| **Transport** | Kernel byte stream | 512 B UDP blocks | Encrypted UDP streams | **CRUX v1** — Stateless UDP (≤ 526 B), 14 B header |
| **HoL Blocking** | Yes (whole stream) | Total | Per-stream | **None** across independent tasks |
| **RTT / RTO** | Karn discards retx samples | Fixed | Packet-numbered | **M1:** Attempt-matched + subtracts `compute_us` |
| **ACK Model** | Byte ACK + SACK ranges | Single block ACK | ACK ranges | **M2:** `Task_ID` + 32-bit task bitmap |
| **Faults** | Long keepalives / RST | Timeout abort | Connection migration | `HEARTBEAT` (`1 s` / `3 s` dead) + task reassignment |

---

## 9. References

1. Bradner, S., *RFC 2119: Key words for use in RFCs*, 1997.
2. Paxson, V. et al., *RFC 6298: Computing TCP's Retransmission Timer*, 2011.
3. Mathis, M. et al., *RFC 2018: TCP Selective Acknowledgment Options*, 1996.
4. Karn, P. & C. Partridge, *Improving Round-Trip Time Estimates in Reliable Transport Protocols*, ACM SIGCOMM, 1987.
5. Eddy, W., *RFC 9293: Transmission Control Protocol (TCP)*, 2022.
6. Iyengar, J. & M. Thomson, *RFC 9000: QUIC*, 2021.
