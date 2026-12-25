RJDAP - Reliable Job Dispatch & Aggregation Protocol
CSE361 Computer Networks, Fall 2026 - Project 2 (RJDAP) - Phase 3 (Final Report & Presentation)
=============================================================================

DEMO VIDEO, REPORT AND SLIDES (Google Drive, anyone with the link can view)
    https://drive.google.com/drive/folders/1wn35WmcIRAq0cL1g92K7s4kLBnuHsPsp

TEAM
    R1 Protocol Architect & RFC Lead ... Omar Magdy   (omarmagdy000)
    R2 Command Hub Engineer ............ Mariam
    R3 Worker Node Engineer ............ Sama         (Elsamasemo)
    R4 Network Testbed Engineer ........ Jenny Samuel
    R5 Data, Metrics & Presentation .... Toqa Yehia

WHAT THIS IS
    A custom application-layer protocol over UDP. One Command Hub (server)
    dispatches 1,000 stateless SHA-256 nonce-search tasks to 4 workers and
    counts every result exactly once. Wire format v1: 14-byte header +
    0..512 byte payload. Standard library only, no networking libraries.

REQUIREMENTS
    - Python 3.10 or newer (tested with 3.12). Networking uses only the
      standard library (socket, struct, hashlib, binascii).
    - Optional, analysis only: pip install -r requirements.txt  (pandas, matplotlib)
    - Optional, Linux only (netem scenarios): tc (iproute2), tcpdump, sudo.
    - Optional, Windows pcaps: Wireshark (dumpcap) with Npcap loopback support.

QUICK START - BASELINE (LAN) SCENARIO (tested on Linux and Windows 11; macOS untested)
    From the repository root:

        python3 scripts/run_baseline.py              (Windows: py -3 scripts\run_baseline.py)
        python3 scripts/run_baseline.py --runs 5     (5 runs, seeds 42-46, writes results/baseline_summary.csv)
        python3 scripts/run_baseline.py --pcap       (Linux: also saves capture.pcap, needs sudo + tcpdump)

    Expected result: "BASELINE PASS" - 1000/1000 tasks completed, 0 reassigned,
    0 duplicate results. Output goes to results/baseline_<timestamp>_<seed>_run<N>/
    (server.csv, worker1-4.csv, *_stdout.log, optional capture.pcap).

    Linux alternative using the netem-aware script (applies/clears qdisc):
        bash scripts/run_experiment.sh baseline 42 1

RUN THE PIECES BY HAND (5 terminals)
        python3 src/server.py --host 127.0.0.1 --port 9000 --seed 42
        python3 src/worker.py --id 1 --server 127.0.0.1:9000 --seed 42
        python3 src/worker.py --id 2 --server 127.0.0.1:9000 --seed 42
        python3 src/worker.py --id 3 --server 127.0.0.1:9000 --seed 42
        python3 src/worker.py --id 4 --server 127.0.0.1:9000 --seed 42
    On Windows use "py -3" instead of "python3". Start the server first.

UNIT TESTS
        python3 -m unittest discover tests        (expected: Ran 46 tests ... OK)
        python3 src/worker.py --check             (protocol self-test)
        python3 tests/check_duplicate.py          (expected: DUPLICATE CHECK PASS)
        python3 scripts/run_crash_check.py        (kills worker 1; expected: CRASH CHECK PASS)

PHASE 2 SCENARIOS - ALL TESTS
    Linux with netem (the grading testbed):
        bash scripts/run_experiments.sh        (4 core + 3 loss-sweep scenarios, 5 runs each)
        bash scripts/run_experiment.sh loss10 42 1     (one scenario, seed, run number)
        bash scripts/run_experiment.sh frag_loss10 42 1   (fragmentation: frag or frag_loss10, run one by one)

    Any OS, no tc needed (impairment from tests/lossy_proxy.py, output in results_proxy/):
        python3 scripts/run_scenarios.py                    (all 7 scenarios x 5 runs)
        python3 scripts/run_scenarios.py loss10 crash       (only these)
    The proxy sits between workers and server (workers -> :9001 -> server :9000)
    and drops / delays packets with a seeded RNG. Each run folder has a
    run_info.txt with the exact impairment and its netem equivalent.

    Scenario      Impairment                              Acceptance
    baseline      none                                    1000/1000, 0 duplicates, 0 reassigned
    crash         kill -9 worker 1 at ~50% of tasks       its task reassigned, 1000/1000 done
    loss2/5/15    loss 2% / 5% / 15%                      1000/1000, nothing counted twice
    loss10        loss 10%                                duplicates dropped, nothing counted twice
    delayed_ack   delay 150ms on server outbound only     1000/1000, no crash, bounded retransmits
    frag          none, each task sent as 3 fragments     1000/1000, nothing counted twice
    frag_loss10   loss 10%, each task sent as 3 fragments 1000/1000, nothing counted twice

RESULTS, METRICS AND PLOTS (R5)
    After the runs, from the repository root:
        python3 analysis/aggregate.py          -> results/runs.csv, workers.csv, summary.csv,
                                                  task_distribution.csv, acceptance.csv
        python3 analysis/make_plots.py         -> docs/report/figures/*.png
        python3 analysis/pcap_excerpt.py results/<run folder>/capture.pcap --out docs/pcap_excerpts/<name>.txt
    Same for the proxy runs:
        python3 analysis/aggregate.py results_proxy
        python3 analysis/make_plots.py results_proxy docs/report/figures/proxy

    results/ (netem, Linux) is the main data set: 45 runs, every run PASS.
    results_proxy/ (lossy_proxy, Windows) repeats 7 of the 9 scenarios (not frag
    and frag_loss10) as a cross-check: 35 runs, every run PASS. They were made
    before the Phase 3 timer fix described under STATUS. Times
    depend on the machine and on how the impairment is made: the baseline median is
    about 0.8 s in results/ and 1.3 s in results_proxy/, delayed_ack about 38.2 s
    and 41.1 s.

    results_r4/ (netem, Linux) repeats all 45 runs with the same code on a second,
    slower laptop (Jenny, 25 December 2026). Every run completed 1000/1000 tasks and
    no task was counted twice. 43 runs PASS. Baseline runs 1 and 5 are marked FAIL:
    the laptop paused for about 0.2 s, timers fired, and 3 tasks were reassigned in
    each. Medians: baseline 4.5 s, loss15 25.2 s, delayed_ack 43.7 s.
    Tables:  python3 analysis/aggregate.py results_r4

    summary.csv has min / median / max over the runs of each scenario for the 4 metrics in the
    brief (total_completion_time_ms, reassigned_task_count,
    duplicate_results_dropped, worker_idle_time_ms) plus retransmissions,
    heartbeats and packet/byte counts. acceptance.csv marks every run PASS/FAIL
    against the table above. Metric definitions are in the docstring of
    analysis/aggregate.py. pcap_excerpt.py decodes our header from .pcap or
    .pcapng with the standard library only (no tshark needed).

    Raw evidence per run: results/<scenario>_<timestamp>_<seed>_run<N>/
        server.csv, worker1-4.csv    per-packet logs (format below)
        *_stdout.log                 console output of every process
        capture.pcap                 runs 1 and 2 of every scenario
        run_info.txt                 seed, impairment, OS, Python version (results_proxy/ only)

NETEM COMMANDS (Linux; <IF> = lo for loopback)
    Apply:   sudo tc qdisc add dev <IF> root netem loss 10%
             sudo tc qdisc add dev <IF> root handle 1: prio
             sudo tc qdisc add dev <IF> parent 1:3 handle 30: netem delay 150ms
             sudo tc filter add dev <IF> protocol ip parent 1:0 prio 3 u32 match ip sport 9000 0xffff flowid 1:3
    Remove:  sudo tc qdisc del dev <IF> root     (or: bash scripts/netem_clear.sh lo)
    Scripts: scripts/netem_apply.sh <baseline|crash|loss2|loss5|loss10|loss15|delayed_ack|frag|frag_loss10> <IF>

SEEDS
    Task generation is deterministic: random.Random(seed). Runs use seeds
    42, 43, 44, 45, 46 (src/config.py). Results folders are named
    <scenario>_<timestamp>_<seed>_run<N>.

ENVIRONMENT
    Phase 1 baseline: Linux (Ubuntu 24.04.5 LTS container), Python 3.12.3,
    loopback 127.0.0.1, no impairment.
    results/: Linux (WSL2, kernel 6.18), Python 3.14.4, iproute2 6.19 tc netem on
    lo inside a private network namespace (unshare -Urn), pcaps from tcpdump
    (results/environment_info.txt). All 45 runs were made on 23 December 2026 on
    one machine with the same code.
    Phase 2 results_proxy/: Windows 11, Python 3.12.7, tests/lossy_proxy.py,
    pcaps from dumpcap on the Npcap loopback adapter
    (results_proxy/environment_info.txt). Timings differ per machine.
    Tables and plots (analysis/): Windows 11, Python 3.15.0, pandas 3.1.0,
    matplotlib 3.11.2. src/ needs no extra libraries.

LAYOUT
    src/       protocol.py (wire format), server.py, worker.py, tasks.py, logger.py, config.py
    scripts/   run_baseline.py, run_scenarios.py (portable), run_crash_check.py,
               run_experiment.sh, run_experiments.sh, netem_*.sh
    tests/     test_protocol.py, test_tasks.py, test_worker.py, check_duplicate.py,
               stub_server.py, lossy_proxy.py
    analysis/  aggregate.py, make_plots.py, pcap_excerpt.py, fake_data.py
    docs/      proposal/, rfc/ (Mini-RFC), diagrams/, pcap_excerpts/, report/figures/
    results/   run output (logs, CSV, pcap)
    results_r4/  repeat of all runs on a second laptop

LOG FORMAT (CSV, one line per packet event)
    ts_us,node,role,event(send|recv|drop|timeout|reassign|dup),msg_type,task_id,worker_id,attempt,bytes,seed,scenario,run

STATUS
    Done: worker HEARTBEAT + dead-worker detection, adaptive RTO on server and
    worker, fragmented TASK_DISPATCH, result retransmission with cached results,
    rejoin after silence, all 9 scenarios run 5 times each with logs, CSVs and
    pcaps, metrics + acceptance table + plots, Mini-RFC sections 4-9.
    Fixed during the Phase 2 runs: a late result for a task that had already been
    reassigned left the new worker marked busy forever, which could stall a run
    under heavy loss (src/server.py now frees every worker holding a finished task).
    Fixed in Phase 3: a result resent by a worker keeps its attempt number, so the
    hub's RTT sample included the worker's wait and its timeout grew under loss.
    src/server.py now ignores samples from results with the RETX flag.
    All runs in results/ were repeated with the final code. The earlier sets are in
    the git history (tag phase-2, and commit b2290f2 for the runs just before the
    timer fix).
    Limitations: the proxy runs show the protocol's behaviour, not kernel-level
    timing; see Mini-RFC section 8.