# RJDAP: Reliable Job Dispatch & Aggregation Protocol, Version 1

```
CSE361 Computer Networks, Fall 2026                     Team: RJDAP (5 members)
Mini-RFC (Final: sections 1-9 complete)                  Editor: R1 (Omar Magdy)
Status: FINAL                                           Wire version: 1  (tag protocol-v1)
```

> "RJDAP" is the working name. If the team picks a different unique name, change
> `PROTOCOL_NAME` in `src/protocol.py` and the title of this document. Nothing else depends on it.

---

## 1. Introduction

### 1.1 Purpose

RJDAP is an application-layer protocol over UDP. One **Command Hub** (server) hands out a queue of independent compute tasks to a pool of **workers** and collects the results. UDP may lose, delay, duplicate or reorder datagrams, and workers may crash. Even so, RJDAP guarantees that:

1. every task in the queue is eventually completed while at least one worker is alive, and
2. **every result is counted exactly once** by the Command Hub.

### 1.2 How exactly-once is achieved

UDP gives no delivery guarantee, so RJDAP builds exactly-once processing from two parts:

- **At-least-once delivery.** A sender keeps retransmitting a message until it is acknowledged, with bounded retries and backoff.
- **Idempotent receiving.** The Command Hub records every `Task_ID` that is DONE. A later result for a DONE task is not counted again, but it **is acknowledged again** so the sender stops retransmitting.

### 1.3 Scope

- **In scope:** worker registration, liveness (heartbeats), task dispatch, result return, acknowledgement, timeout-based reassignment, duplicate suppression, payload integrity, and fragmentation of payloads larger than 512 bytes (detailed in Phase 2).
- **Out of scope:** encryption, authentication, congestion control across the Internet, and a multi-server Command Hub.

### 1.4 Requirements language

The key words **MUST**, **MUST NOT**, **SHOULD** and **MAY** are to be read as described in RFC 2119.

### 1.5 Terminology

| Term | Meaning |
|---|---|
| Command Hub (S) | The single server that owns the task queue |
| Worker (W) | A client that executes tasks |
| Task | One stateless unit of work, identified by `Task_ID` |
| Attempt | One transmission of a task to a worker; counted by `Attempt_Num` (1, 2, 3...) |
| DONE | A task whose first valid result has been accepted by the Command Hub |
| RTT / RTO | Round-trip time / retransmission timeout |

---

## 2. Protocol Architecture

### 2.1 Entities and transport

```mermaid
flowchart LR
    S["Command Hub (UDP :9000)<br/>task table, worker registry,<br/>dedup set, per-task timers"]
    W1["Worker 1"] --- S
    W2["Worker 2"] --- S
    W3["Worker 3"] --- S
    W4["Worker 4"] --- S
```

- Transport: **UDP only**. The Command Hub listens on UDP port **9000** (configurable in `src/config.py`); each worker uses an ephemeral port.
- One RJDAP message is carried in exactly one UDP datagram: a 14-byte header followed by 0 to 512 bytes of payload. The maximum datagram is therefore 526 bytes, well under any common MTU, so IP fragmentation never happens.
- All multi-byte integers are **big-endian** (network byte order).
- Every node MUST use a non-blocking or timed receive (for example `socket.settimeout`) so it can service its timers.

### 2.2 Message types

| Code | Name | Direction | Purpose |
|---|---|---|---|
| 1 | `WORKER_JOIN` | W to S | Register (or re-register) a worker |
| 2 | `JOIN_ACK` | S to W | Confirm registration; tells the worker its timer settings |
| 3 | `HEARTBEAT` | W to S | "I am alive" plus idle/busy state |
| 4 | `TASK_DISPATCH` | S to W | Assign one task (one attempt) |
| 5 | `TASK_RESULT` | W to S | Return the outcome of a task |
| 6 | `ACK_RESULT` | S to W | Confirm a result (plus up to 32 earlier ones) |

`JOIN_ACK` is not in the brief's list. It was added because a worker must know that its join arrived before it can expect work. The brief allows "an ACK type or a flag"; a separate type keeps every handler simple.

### 2.3 Normal message flow

```mermaid
sequenceDiagram
    participant W as Worker 3
    participant S as Command Hub
    W->>S: WORKER_JOIN (Worker_ID=3)
    S->>W: JOIN_ACK (heartbeat_ms=1000, base_rto_ms=200)
    loop every heartbeat_ms
        W-->>S: HEARTBEAT (ts, IDLE/BUSY)
    end
    S->>W: TASK_DISPATCH (Task_ID=42, Attempt=1, params)
    Note over S: start task timer (RTO)
    Note over W: compute, cache result under Task_ID 42
    W->>S: TASK_RESULT (Task_ID=42, Attempt=1, found, nonce, compute_us)
    Note over W: start retransmit timer
    Note over S: task 42 -> DONE (counted once)
    S->>W: ACK_RESULT (Task_ID=42, bitmap)
    Note over W: stop timer, drop cache entry
```

### 2.4 Command Hub: task state machine

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> DISPATCHED: send TASK_DISPATCH (attempt += 1)
    DISPATCHED --> DONE: first valid TASK_RESULT / count it, send ACK_RESULT
    DISPATCHED --> PENDING: task timer expires or worker dead / reassigned_task_count += 1
    DONE --> DONE: duplicate TASK_RESULT / duplicate_results_dropped += 1, re-send ACK_RESULT
    DONE --> [*]: all tasks DONE, print summary
```

Rules:
- A result is accepted for a task in DISPATCHED **or** PENDING state, from **any** worker and **any** attempt. The first valid result wins. This covers a late result from a worker whose task was already reassigned.
- A result for a DONE task MUST NOT be counted and MUST be acknowledged.

### 2.5 Command Hub: worker liveness state machine

```mermaid
stateDiagram-v2
    [*] --> ALIVE: WORKER_JOIN / send JOIN_ACK
    ALIVE --> ALIVE: HEARTBEAT or any valid packet / last_seen = now
    ALIVE --> DEAD: no packet for 3 x heartbeat_ms / its DISPATCHED tasks -> PENDING
    DEAD --> ALIVE: WORKER_JOIN / send JOIN_ACK
```

A repeated `WORKER_JOIN` from an ALIVE worker is answered with `JOIN_ACK` again (the first `JOIN_ACK` may have been lost).

### 2.6 Worker state machine

```mermaid
stateDiagram-v2
    [*] --> JOINING
    JOINING --> JOINING: no JOIN_ACK within 500 ms / resend WORKER_JOIN
    JOINING --> IDLE: JOIN_ACK
    IDLE --> COMPUTING: TASK_DISPATCH (new Task_ID)
    IDLE --> WAIT_ACK: TASK_DISPATCH for a cached Task_ID / resend cached result, no recompute
    COMPUTING --> WAIT_ACK: done / cache result, send TASK_RESULT
    WAIT_ACK --> WAIT_ACK: retransmit timer expires, tries < 5 / resend, RTO x 2
    WAIT_ACK --> IDLE: ACK_RESULT covering Task_ID / drop cache entry
    WAIT_ACK --> IDLE: 5 tries used / give up, keep cache entry
```

Heartbeats are sent every `heartbeat_ms` in every state except JOINING. In Phase 1 a worker handles one task at a time.

### 2.7 Original mechanisms

RJDAP has two mechanisms that the team designed itself. Both are fully specified in sections 4 and 5 (Phase 2); their wire fields are already part of version 1.

**M1: Compute-compensated, attempt-matched adaptive timeout.**
Each `TASK_RESULT` carries `compute_us`, the time the worker spent computing, and echoes the `Attempt_Num` it answers. For every result the Command Hub takes an RTT sample:

```
sample = t_recv(result, attempt a) - t_send(dispatch, attempt a) - compute_us
```

It keeps per-worker `SRTT`/`RTTVAR` (Jacobson/Karels) and sets the task timeout to `RTO + 1.5 x expected_compute_time`.
*How it differs from TCP:* TCP cannot tell which transmission an ACK answers, so Karn's algorithm throws away samples from retransmitted segments. RJDAP's echoed `Attempt_Num` identifies the exact transmission, so every result gives a valid sample. Subtracting `compute_us` separates network delay from worker processing time; TCP never has to deal with processing time.

**M2: Cumulative ACK bitmap over independent tasks.**
`ACK_RESULT` acknowledges the `Task_ID` in its header. Its 32-bit payload bitmap also confirms which of the 32 preceding Task_IDs are DONE (bit *i* set means `Task_ID - (i + 1)` is DONE). If the ACK for one result was lost, any later ACK that covers it stops the worker's retransmission without an extra round trip.
*How it differs from TCP SACK:* SACK reports byte ranges of one ordered stream to one peer. RJDAP's bitmap reports completion of unordered, independent tasks that may have been computed by different workers.

---

## 3. Message Formats

### 3.1 Common header (14 bytes)

Every message starts with this header. Python `struct` format: **`'!BBHIBBHH'`**.

```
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

| Offset | Bits | Field | Values / meaning |
|---|---|---|---|
| 0 | 4 (high) | Version | `1`. A receiver MUST drop any other value |
| 0 | 4 (low) | MsgType | 1-6 (section 2.2). 0 and 7-15 MUST be dropped |
| 1 | 8 | Flags | bit 0 `FRAG`, bit 1 `RETX`, bit 2 `LAST`; bits 3-7 MUST be sent as 0 and MUST be ignored on receipt |
| 2 | 16 | Worker_ID | 1-65535 identifies the worker (0 = not applicable) |
| 4 | 32 | Task_ID | Task the message refers to (0 when not about a task) |
| 8 | 8 | Attempt_Num | Which dispatch of this task (1-255); 0 when not about a task. A result echoes the attempt it answers |
| 9 | 4 (high) | FragIdx | Index of this fragment, 0-14 |
| 9 | 4 (low) | FragCnt | Total fragments, 1-15 (1 = not fragmented). FragIdx < FragCnt |
| 10 | 16 | Payload_Len | Payload bytes after the header, 0-512. MUST equal datagram length - 14 |
| 12 | 16 | Payload_Checksum | CRC-16/CCITT-FALSE (section 3.3) |

**Why these sizes**

| Field | Size | Reason |
|---|---|---|
| Version + MsgType | 4 + 4 bits | 16 versions and 16 types are plenty; packing both in one byte saves a byte in every packet |
| Flags | 8 bits | 3 used, 5 spare for later features without a version bump |
| Worker_ID | 16 bits | 8 bits (255 workers) would be enough for the tests; 16 bits keeps the header 4-byte aligned and allows large pools |
| Task_ID | 32 bits | 1,000 tasks need only 10 bits, but 32 bits never wraps within a run, allows several jobs, and starts at a 4-byte-aligned offset |
| Attempt_Num | 8 bits | Retries are capped at a handful; 255 attempts is far more than ever needed |
| FragIdx / FragCnt | 4 + 4 bits | Up to 15 x 512 B = 7,680 B per message, more than any RJDAP message needs |
| Payload_Len | 16 bits | Needs at least 10 bits for 512; 16 bits keeps byte alignment and lets the receiver detect truncation or padding |
| Payload_Checksum | 16 bits | CRC-16 detects every 1-, 2- and odd-bit error and every burst up to 16 bits in a 526-byte datagram, at 2 bytes of cost |

### 3.2 Flags

| Bit | Name | Meaning |
|---|---|---|
| 0x01 | `FRAG` | This datagram carries one fragment of a larger payload (Phase 2) |
| 0x02 | `RETX` | This datagram is a retransmission. Informational only (eases pcap analysis); receivers MUST NOT change behaviour based on it |
| 0x04 | `LAST` | Last fragment of a fragmented payload (Phase 2) |

### 3.3 Checksum

`Payload_Checksum` is CRC-16/CCITT-FALSE (polynomial `0x1021`, initial value `0xFFFF`, no reflection, no final XOR; check value of `"123456789"` is `0x29B1`). It is computed over:

```
header bytes 0-11  ||  0x00 0x00 (checksum field set to zero)  ||  payload
```

Despite its name (kept from the brief), the checksum also covers the header. A corrupted `Task_ID` or `MsgType` would be worse than a corrupted payload, because it could mark the wrong task DONE. A receiver that finds a mismatch MUST silently drop the datagram; timers recover the loss.

### 3.4 Payloads

| MsgType | Payload layout (`struct`) | Size | Fields |
|---|---|---|---|
| `WORKER_JOIN` | (empty) | 0 | Identity is in the header (`Worker_ID`, `Version`) |
| `JOIN_ACK` | `!HH` | 4 | `heartbeat_ms` (u16): heartbeat interval the worker MUST use; `base_rto_ms` (u16): initial result-retransmit timeout |
| `HEARTBEAT` | `!QB` | 9 | `sent_ts_us` (u64): worker clock in microseconds; `state` (u8): 0 IDLE, 1 BUSY |
| `TASK_DISPATCH` | `!16sQIB` + data | 29 + n | `job_key` (16 B); `start_nonce` (u64); `count` (u32): nonces to try; `difficulty_bits` (u8): required leading zero bits; `data`: optional extra task data (0 in Phase 1; fragmented in Phase 2) |
| `TASK_RESULT` | `!BQI` | 13 | `found` (u8, 0/1); `nonce` (u64): the nonce found (0 if none); `compute_us` (u32): time spent computing, used by mechanism M1 |
| `ACK_RESULT` | `!I` | 4 | `bitmap` (u32): bit *i* set means `Task_ID - (i + 1)` is also DONE (mechanism M2) |

A receiver MUST drop a datagram whose payload size does not match its MsgType (exact size, or at least 29 bytes for `TASK_DISPATCH`).

**The compute task.** The worker searches nonces `n` in `[start_nonce, start_nonce + count)` for the first one where `SHA-256(job_key || str(n).encode("ascii"))` starts with `difficulty_bits` zero bits (`DEFAULT_JOB_KEY = b"rjdap-job-key-01"`, `TASK_SIZE_N = 20000`, `DIFFICULTY_BITS_D = 12`). Tasks are stateless, so any worker can run any attempt.

### 3.5 Sample packets

All samples below are produced by `src/protocol.py` (Worker 3, Task 42).

**`TASK_DISPATCH`** (43 bytes):

```
14 00 00 03 00 00 00 2a 01 01 00 1d 9b bd
00 11 22 33 44 55 66 77 88 99 aa bb cc dd ee ff
00 00 00 00 00 20 0b 20  00 00 c3 50  10
```

| Bytes | Field | Value |
|---|---|---|
| `14` | Version / MsgType | 1 / 4 (`TASK_DISPATCH`) |
| `00` | Flags | none |
| `00 03` | Worker_ID | 3 |
| `00 00 00 2a` | Task_ID | 42 |
| `01` | Attempt_Num | 1 |
| `01` | FragIdx / FragCnt | 0 / 1 (not fragmented) |
| `00 1d` | Payload_Len | 29 |
| `9b bd` | Payload_Checksum | 0x9BBD |
| `00 11 ... ff` | job_key | 16 bytes |
| `00 00 00 00 00 20 0b 20` | start_nonce | 2,100,000 |
| `00 00 c3 50` | count | 50,000 |
| `10` | difficulty_bits | 16 |

**All message types:**

| Message | Len | Hex |
|---|---|---|
| `WORKER_JOIN` | 14 | `11 00 00 03 00 00 00 00 00 01 00 00 c6 57` |
| `JOIN_ACK` (1000 ms, 200 ms) | 18 | `12 00 00 03 00 00 00 00 00 01 00 04 44 df 03 e8 00 c8` |
| `HEARTBEAT` (ts 1,000,000 us, BUSY) | 23 | `13 00 00 03 00 00 00 00 00 01 00 09 de 9a 00 00 00 00 00 0f 42 40 01` |
| `TASK_RESULT` (found, nonce 2,131,337, 12.5 ms) | 27 | `15 00 00 03 00 00 00 2a 01 01 00 0d 88 b9 01 00 00 00 00 00 20 85 89 00 00 30 d4` |
| `ACK_RESULT` (42, also 41 and 39) | 18 | `16 00 00 03 00 00 00 2a 01 01 00 04 e9 d7 00 00 00 05` |

---

## 4. Protocol Procedures

### 4.1 Worker Registration (`WORKER_JOIN` / `JOIN_ACK`)

1. On startup, a worker sends `WORKER_JOIN` (`Task_ID = 0`, `Attempt_Num = 0`, empty payload) to the Command Hub every **500 ms** until it receives `JOIN_ACK` or a `TASK_DISPATCH`.
2. On receipt of `WORKER_JOIN`, the Command Hub records or refreshes `(worker_id, addr, last_seen)` and replies with `JOIN_ACK` carrying `heartbeat_ms` (`1000 ms`) and `base_rto_ms` (`200 ms`).
3. Repeated `WORKER_JOIN` datagrams from an already-registered worker MUST refresh `addr` and `last_seen` and re-send `JOIN_ACK`, without resetting or duplicating any in-flight task assignment.
4. **Quiet-period rejoin (worker liveness recovery):** If a worker has no unacknowledged results and has received no packets from the Command Hub for `2 x heartbeat_ms` (`2.0 s`), it MAY re-send `WORKER_JOIN` (at most once per `2.0 s`) so a dropped `JOIN_ACK` or `TASK_DISPATCH` recovers without stalling.

### 4.2 Heartbeats and Dead-Worker Detection

| Parameter | Value (`src/config.py`) | Meaning |
|---|---|---|
| `HEARTBEAT_MS` | `1000 ms` | Interval between worker `HEARTBEAT` messages |
| `DEAD_AFTER_HEARTBEATS` | `3` | Missing `3 x HEARTBEAT_MS` (`3.0 s`) marks worker `DEAD` |
| `SOCKET_TIMEOUT` | `0.05 s` (server) | Timed `recvfrom` interval so timers are serviced promptly |

- Workers send `HEARTBEAT` (`sent_ts_us`, `state = STATE_IDLE` or `STATE_BUSY` while waiting for an ACK) every `heartbeat_ms`.
- Any valid packet (`HEARTBEAT`, `WORKER_JOIN`, `TASK_RESULT`) refreshes the worker's `last_seen` timestamp at the Command Hub.
- When `now - last_seen > DEAD_AFTER_HEARTBEATS * heartbeat_ms`, the Command Hub marks the worker `DEAD` and moves any `DISPATCHED` task assigned to it back to `PENDING` (`reassigned_task_count += 1`).

### 4.3 Task Dispatch and Reassignment

1. **Initial dispatch:** While `pending` is non-empty and an `ALIVE` worker has `busy_task is None`, the Command Hub pops the next `Task_ID`, increments `attempt` (`1` on first send), encodes `TASK_DISPATCH`, and starts the per-task deadline timer.
2. **Timeout & reassignment:** If a `DISPATCHED` task's deadline expires (`TASK_TIMEOUT`, default `2.0 s` or adaptive `RTO + 1.5 * expected_compute`), the Command Hub:
   - logs a `reassign` event,
   - clears the worker's `busy_task` if it still matches `Task_ID`,
   - records `avoid = old_worker_id` so the task is not immediately handed back to the worker that timed out (when $> 1$ worker is registered), and
   - pushes `Task_ID` back to the front of `pending` (`PENDING`).
   - When re-dispatched (`attempt > 1`), `FLAG_RETX` (`0x02`) is set and `reassigned_task_count` increments by 1. `Attempt_Num` saturates at `255` so a task is never dropped under extreme sustained loss.

### 4.4 Result Caching, Retransmission, and Duplicate Suppression

**Worker side (`src/worker.py`):**
1. Before computing a `TASK_DISPATCH`, the worker checks its local `cache` keyed by `Task_ID`.
   - **Cache hit:** The worker MUST NOT recompute the SHA-256 search. If the cached result is still unacknowledged, it resends immediately; if already acknowledged (late duplicate dispatch), it ignores it.
   - **Cache miss:** The worker runs `run_task()`, measures `compute_us`, caches `(found, nonce, compute_us)`, sends `TASK_RESULT`, and starts a retransmission timer initialized to `self.rto` (`base_rto = 0.2 s`).
2. **Bounded exponential backoff:** If `ACK_RESULT` has not arrived before `deadline`, the worker increments `retries`, sets `FLAG_RETX`, doubles `rto = min(RTO_MAX, rto * 2)` (`RTO_MAX = 2.0 s`), and resends the cached `TASK_RESULT`. After `MAX_RESULT_RETRIES` (`5`) retries, the worker stops retransmitting (preventing infinite retransmission storms) while keeping the result in `cache`.

**Command Hub side (`src/server.py`):**
1. **First valid result:** If `Task_ID` is not in `done` (whether `DISPATCHED` or `PENDING` due to a race with timeout reassignment), the first valid result wins: `Task_ID` is added to `done`, state becomes `DONE`, and `ACK_RESULT` (carrying the 32-bit bitmap) is sent.
2. **Duplicate result:** If `Task_ID` is already in `done`, the Command Hub increments `duplicate_results_dropped`, logs a `dup` event, **does NOT count the result again**, and **MUST still re-send `ACK_RESULT`** so the worker's retransmit timer stops.

### 4.5 Fragmentation and Reassembly

Payloads exceeding `MAX_PAYLOAD` (`512` bytes) are split into at most `MAX_FRAGMENTS` (`15`) datagrams (maximum `15 x 512 = 7,680` bytes):

- **Sender:** Sets `FLAG_FRAG` (`0x01`) on every fragment, `FLAG_LAST` (`0x04`) on `frag_idx == frag_count - 1`, and encodes `(frag_idx << 4) | frag_count` in header byte 9.
- **Receiver (`Reassembler`):**
  - If `frag_count == 1`, the payload is delivered immediately.
  - If `frag_count > 1`, fragments are buffered by `(worker_id, task_id, attempt)` regardless of arrival order. Duplicate fragments are idempotent (`setdefault`).
  - If a newer `Attempt_Num` arrives for the same `Task_ID`, stale partial fragments from older attempts are discarded.
  - Once `len(parts) == frag_count`, parts `0 .. frag_count - 1` are concatenated in index order and passed to task execution.
  - **Reassembly timeout (`FRAGMENT_TIMEOUT = 2.0 s`):** Incomplete fragment buffers older than `2.0 s` are expired and discarded; sender timers recover via full re-dispatch.

---

## 5. Reliability and Performance

### 5.1 Original Mechanism M1: Compute-Compensated, Attempt-Matched Adaptive RTO

Standard TCP RTO estimators (RFC 6298) discard RTT samples from retransmitted packets (Karn's algorithm) and have no visibility into application processing time. In RJDAP:

1. **Worker-side RTT estimation (from `TASK_RESULT` to `ACK_RESULT`):**
   - Only **un-retransmitted** (`retries == 0`) results that are directly acknowledged (`reply.task_id == entry.task_id`) update the worker's estimator:
     ```
     sample = t_recv(ACK_RESULT) - t_send(TASK_RESULT)
     ```
   - Initial sample: `SRTT = sample`, `RTTVAR = sample / 2`.
   - Subsequent samples (Jacobson / Karels):
     ```
     RTTVAR = 0.75 * RTTVAR + 0.25 * |SRTT - sample|
     SRTT   = 0.875 * SRTT  + 0.125 * sample
     RTO    = clamp(SRTT + 4 * RTTVAR, base_rto, RTO_MAX)   # [0.2 s, 2.0 s]
     ```
2. **Server-side compute compensation:**
   - Because `TASK_RESULT` echoes `Attempt_Num` and reports `compute_us`, the Command Hub can isolate pure network RTT even across retransmissions:
     ```
     network_rtt = max(0, (t_recv(result, attempt a) - t_send(dispatch, attempt a)) - compute_us)
     ```
   - The Command Hub's per-task deadline is then `min(RTO_MAX, RTO + 1.5 * expected_compute)`.
   - This prevents long CPU tasks from inflating network RTO and prevents fast tasks from triggering premature timeouts under `150 ms` delayed ACKs.

### 5.2 Original Mechanism M2: Cumulative 32-Bit ACK Bitmap

Every `ACK_RESULT` confirms `header.task_id` and carries a 4-byte unsigned integer (`!I`) bitmap covering the previous 32 task IDs:

```
Encoder (Command Hub):
  for i in range(min(32, task_id)):
      if (task_id - 1 - i) in done:
          bitmap |= (1 << i)

Decoder (Worker):
  confirmed = [task_id] + [task_id - 1 - i for i in range(min(32, task_id)) if (bitmap >> i) & 1]
```

- When `ACK_RESULT` for `Task_ID = k` is lost under 10% packet loss, any later `ACK_RESULT` for `Task_ID in [k+1, k+32]` confirms `k` via bit `k_later - k - 1`, cancelling the worker's pending retransmission without an extra round-trip.

### 5.3 Failure-Mode Matrix

| Failure Condition | Detection Mechanism | Recovery Action | Exactly-Once Guarantee |
|---|---|---|---|
| `TASK_DISPATCH` dropped | Server `TASK_TIMEOUT` expires | Re-queue to `PENDING`, set `avoid`, re-dispatch (`attempt + 1`) | Task only counted on first valid `TASK_RESULT` |
| `TASK_RESULT` dropped | Worker `RTO` timer expires | Resend cached `TASK_RESULT` with `FLAG_RETX`, double `RTO` (max 5 tries) | Worker never recomputes cached `Task_ID` |
| `ACK_RESULT` dropped | Worker `RTO` expires OR later `ACK_RESULT` bitmap bit set | Worker resends `TASK_RESULT`; Hub sees `task_id in done`, logs `dup`, re-sends `ACK_RESULT` | `duplicate_results_dropped++`; total count unchanged |
| Delayed ACKs (`150 ms`) | Adaptive `RTO >= 200 ms` + exponential backoff + 5-retry cap | Late `ACK_RESULT` accepted normally; no retransmit storm | Bounded retries prevent infinite loops |
| Worker crash (`kill -9`) | Missed heartbeats (`3 s`) + task timeout (`2 s`) | Worker marked `DEAD`; tasks reassigned to live workers (`reassigned_task_count++`) | Late result from old worker (if any) wins only if first; else dropped |
| Corrupted packet / bit flip | `CRC-16/CCITT-FALSE` mismatch in `unpack()` | `ProtocolError` raised; packet logged as `drop` and ignored | Timers recover cleanly |

---

## 6. Experiment Plan

### 6.1 Test Environment & Reproducibility

- **Testbed:** Linux loopback interface (`lo`), Command Hub bound to `127.0.0.1:9000`, `4` concurrent worker processes (`--id 1..4`).
- **Determinism:** Task generation uses `random.Random(seed)` with fixed seeds **`[42, 43, 44, 45, 46]`** (`5` runs per scenario).
- **Automated runner:** `scripts/run_experiments.sh` records environment versions (`uname -a`, `python3 --version`, `tc -V`) and invokes `scripts/run_experiment.sh <scenario> <seed> <run>`.
- **Impairment cleanup:** `scripts/netem_apply.sh` and `scripts/netem_clear.sh` (`trap ... EXIT`) guarantee `sudo tc qdisc del dev lo root` runs after every experiment so no qdisc leaks between runs.
- **Packet capture:** `tcpdump -i lo udp port 9000` saves `.pcap` files ($\ge 2$ per scenario) inside `results/<scenario>_<timestamp>_<seed>_run<N>/`.

### 6.2 Scenarios & `tc netem` Commands

| Scenario | `tc netem` / Fault Injection (`dev lo`) | Acceptance Criteria |
|---|---|---|
| `baseline` | None (clean loopback) | `1,000/1,000` tasks `DONE`, `0` duplicates, `0` reassignments |
| `crash` | Hard-kill Worker 1 (`kill -9 $(pgrep -f "worker.py --id 1")`) mid-run | Timeout/dead worker detected; tasks reassigned to Workers 2–4; `100%` complete |
| `loss10` | `sudo tc qdisc add dev lo root netem loss 10%` | Retransmissions & `duplicate_results_dropped > 0`; `1,000/1,000` `DONE`, no result counted twice |
| `delayed_ack` | `prio` qdisc + `u32` filter matching `sport 9000`: `netem delay 150ms` on server outbound only | No crash, no infinite retransmission, `1,000/1,000` `DONE` |
| `loss2`, `loss5`, `loss15` | `sudo tc qdisc add dev lo root netem loss {2,5,15}%` | Loss-sweep curve for R5 plots (loss rate vs reassignments & duplicates) |

### 6.3 Logging Schema & Metrics

Every node writes one CSV line per packet/timer event:
```
ts_us,node,role,event(send|recv|drop|timeout|reassign|dup),msg_type,task_id,worker_id,attempt,bytes,seed,scenario,run
```

`analysis/aggregate.py` computes the 4 required metrics across all 5 runs (`min / median / max`) and `analysis/make_plots.py` regenerates all figures from CSVs:

| Metric | Definition |
|---|---|
| `total_completion_time` | Elapsed server time from first dispatch to 1,000th task `DONE` |
| `reassigned_task_count` | Number of `TASK_DISPATCH` transmissions with `Attempt_Num > 1` |
| `duplicate_results_dropped` | Number of `TASK_RESULT` packets received for an already-`DONE` `Task_ID` |
| `worker_idle_time_ms` | Cumulative time workers spend waiting between tasks vs computing |

---

## 7. Example Walkthrough (Real `loss10` Capture)

The trace below is taken directly from the Linux `tc netem loss 10%` capture [`results/loss10_20261213_153119_42_run1/capture.pcap`](../../results/loss10_20261213_153119_42_run1/capture.pcap) (decoded in [`docs/pcap_excerpts/loss10_run1_decoded.txt`](../pcap_excerpts/loss10_run1_decoded.txt) and [`docs/pcap_excerpts/loss10_retransmission_excerpt.txt`](../pcap_excerpts/loss10_retransmission_excerpt.txt)):

```text
--- every packet of task 22 (seed 42, loss 10%) ---
 frame     t (ms)  leg            type          fields
    65     95.730  server->       TASK_DISPATCH w=1  task=22    att=1  flags=-         len=29  start=13410180000 count=20000 bits=12
    84    309.423  ->server       TASK_RESULT   w=1  task=22    att=1  flags=RETX      len=13  found=1 nonce=13410186272 compute_us=9671
    88    316.090  server->       ACK_RESULT    w=1  task=22    att=1  flags=-         len=4   bitmap=0x001ff7fb
```

1. **Dispatch (Frame 65, `t = 95.730 ms`):**
   The Command Hub dispatches `Task_ID = 22` (`Attempt_Num = 1`) to Worker 1 (`w=1`). Worker 1 computes the SHA-256 search in `9,671 us` (`~9.67 ms`), caches `(found=1, nonce=13410186272, compute_us=9671)`, and sends the initial `TASK_RESULT`, which is **dropped by `netem loss 10%`**.
2. **Retransmission Without Recomputing (Frame 84, `t = 309.423 ms`):**
   Roughly `204 ms` later (`~213.7 ms` after dispatch = `9.7 ms` compute + `200 ms` `BASE_RTO_MS`), Worker 1's retransmission timer expires and resends the cached `TASK_RESULT` with `FLAG_RETX` (`0x02`) set (`compute_us` stays `9671`—proving no recomputation). Exact wire bytes of Frame 84:
   ```text
   15 02 00 01 00 00 00 16 01 01 00 0d 6a dd   <- 14-byte header (type=5, flags=0x02 RETX, w=1, task=22, att=1, len=13, crc=0x6add)
   01 00 00 00 03 1f 4f 34 20 00 00 25 c7      <- 13-byte payload (found=1, nonce=13410186272, compute_us=9671)
   ```
3. **Cumulative Bitmap Acknowledgement (Frame 88, `t = 316.090 ms`):**
   `6.67 ms` later, the Command Hub marks Task 22 `DONE` and replies with `ACK_RESULT` carrying `bitmap = 0x001ff7fb`, simultaneously confirming Task 22 and the completion status of the preceding 32 tasks.
4. **Acceptance Summary Across All Captures ([`results/acceptance.csv`](../../results/acceptance.csv)):**
   All 35+ runs across `baseline`, `crash`, `delayed_ack`, `loss2`, `loss5`, `loss10`, and `loss15` (seeds `42–46`) passed with **`1,000/1,000` tasks `DONE`** and **`0` tasks counted twice**.

## 8. Limitations and Differences from Known Protocols

### 8.1 Known Limitations

1. **Single-task-per-worker concurrency (stop-and-wait per worker):**
   Each worker executes and awaits `ACK_RESULT` for one task at a time (`busy_task`). Under high propagation delay (e.g., `150 ms`), a worker sits idle during the round-trip after finishing computation. Pipelining $k$ tasks per worker would hide RTT at the cost of a larger in-flight window.
2. **Unbounded `done` set in memory:**
   The Command Hub stores every completed `Task_ID` in `self.done` for the duration of the job (`1,000` integers $\approx 36\text{ KB}$). For multi-million-task jobs, a sliding-window watermark or periodic checkpoint would be required.
3. **32-bit ACK bitmap window:**
   Mechanism M2 covers `[task_id - 32, task_id - 1]`. Because tasks complete out of order across 4 workers, a task whose `Task_ID` falls more than 32 behind the latest completed task must rely on its own `TASK_RESULT` retry or direct `ACK_RESULT`.
4. **In-memory state & single Command Hub:**
   If the Command Hub itself crashes, `self.tasks` and `self.done` are lost (no persistent write-ahead log).
5. **No encryption or peer authentication:**
   CRC-16 detects accidental bit flips, not malicious spoofing or tampering; deployment outside a trusted LAN/loopback requires DTLS or HMAC authentication.
6. **Bounded retry exhaustion:**
   A worker stops retransmitting `TASK_RESULT` after `MAX_RESULT_RETRIES = 5`. Under extreme sustained loss ($> 50\%$), the Command Hub recovers via `TASK_TIMEOUT` reassignment, which increases `reassigned_task_count` and tail latency.

### 8.2 Differences from Known Protocols

| Dimension | TCP (RFC 9293 / RFC 6298) | TFTP (RFC 1350) / Basic Stop-and-Wait | QUIC (RFC 9000) | **RJDAP v1** |
|---|---|---|---|---|
| **Transport & Framing** | Connection-oriented byte stream; kernel-managed | UDP block transfer; 512 B blocks, lockstep | UDP-based encrypted streams; complex connection state | Stateless UDP datagrams ($\le 526\text{ B}$); 14 B application header |
| **Head-of-Line (HoL) Blocking** | Yes across all messages on a connection | Total (1 packet in flight) | Eliminated across streams, but ordered within each stream | **None** across tasks; any `Task_ID` completes & clears immediately |
| **RTT & RTO Estimation** | Karn's algorithm **discards** retransmitted RTT samples; no visibility into app CPU time | Fixed timeout | Uses packet numbers per transmission, but does not subtract app compute time | **M1:** Echoed `Attempt_Num` avoids Karn's ambiguity + subtracts worker `compute_us` |
| **Acknowledgement Model** | Cumulative byte ACK + optional SACK byte ranges | Single block ACK only | ACK frames with multiple ACK ranges | **M2:** `Task_ID` + 32-bit bitmap over unordered, independent tasks |
| **Exactly-Once Semantics** | At-most-once delivery within connection lifetime; app must handle crashes/reconnects | Idempotent block overwrite | Stream offset deduplication per connection | Combined at-least-once retries + worker result cache + server `done` dedup + re-ACK |
| **Fault / Node Failure** | Keepalive / RST after long timeouts | Timeout abort | Connection migration / idle timeout | `HEARTBEAT` (`1 s`, dead at `3 s`) + automatic task reassignment (`avoid` failed worker) |

---

## 9. References

1. Bradner, S., *"Key words for use in RFCs to Indicate Requirement Levels"*, BCP 14, RFC 2119, March 1997.
2. Paxson, V., Allman, M., Chu, J., and M. Sargent, *"Computing TCP's Retransmission Timer"*, RFC 6298, June 2011.
3. Mathis, M., Mahdavi, J., Floyd, S., and A. Romanow, *"TCP Selective Acknowledgment Options"*, RFC 2018, October 1996.
4. Karn, P. and C. Partridge, *"Improving Round-Trip Time Estimates in Reliable Transport Protocols"*, ACM SIGCOMM, 1987.
5. Eddy, W., *"Transmission Control Protocol (TCP)"*, STD 7, RFC 9293, August 2022.
6. Iyengar, J. and M. Thomson, *"QUIC: A UDP-Based Multiplexed and Secure Transport"*, RFC 9000, May 2021.
7. Python Software Foundation, *"Python 3 Standard Library: `socket`, `struct`, `binascii`, `hashlib`"* (v3.10+).

