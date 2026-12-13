"""Run every Phase 2 scenario without tc/netem (works on Windows and Linux).

run_experiments.sh needs Linux + sudo tc. This script does the same runs on
any machine: the impairment comes from tests/lossy_proxy.py, which sits
between the workers and the server and drops / delays packets.

    workers  --->  proxy :9001  --->  server :9000
                   (loss, delay)

Scenarios (same names as scripts/netem_apply.sh):
    baseline      no proxy, workers talk to the server directly
    crash         no proxy, worker 1 is hard-killed when ~50% of tasks are done
    loss2/5/10/15 proxy drops that % of packets, both directions
    delayed_ack   proxy delays server -> worker packets by 150 ms

Each run goes to results_proxy/<scenario>_<timestamp>_<seed>_run<N>/ with
server.csv, worker1-4.csv, *_stdout.log, proxy_stdout.log, run_info.txt and,
for runs 1 and 2, capture.pcap (needs dumpcap from Wireshark on Windows,
or tcpdump on Linux).

    py -3 scripts/run_scenarios.py                       all scenarios, 5 runs each
    py -3 scripts/run_scenarios.py baseline loss10       only these
    py -3 scripts/run_scenarios.py --runs 2 --no-pcap

Output goes to results_proxy/ by default so it never mixes with the netem
runs in results/. Analyse it with: python analysis/aggregate.py results_proxy
"""

import argparse
import os
import platform
import shutil
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
import config  # noqa: E402

PORT = config.SERVER_PORT
PROXY_PORT = PORT + 1
PY = sys.executable

# name: (loss fraction, delay on server->worker packets in ms, kill worker 1?)
SCENARIOS = {
    "baseline": (0.0, 0, False),
    "crash": (0.0, 0, True),
    "loss2": (0.02, 0, False),
    "loss5": (0.05, 0, False),
    "loss10": (0.10, 0, False),
    "loss15": (0.15, 0, False),
    "delayed_ack": (0.0, 150, False),
}
NETEM_EQUIV = {
    "baseline": "none",
    "crash": "none (kill worker 1 at ~50%)",
    "loss2": "tc qdisc add dev lo root netem loss 2%",
    "loss5": "tc qdisc add dev lo root netem loss 5%",
    "loss10": "tc qdisc add dev lo root netem loss 10%",
    "loss15": "tc qdisc add dev lo root netem loss 15%",
    "delayed_ack": "prio + netem delay 150ms on sport 9000 (server outbound)",
}


def find_capture_tool():
    """dumpcap on Windows (Wireshark), tcpdump on Linux, else None."""
    if os.name == "nt":
        for p in (shutil.which("dumpcap"),
                  r"C:\Program Files\Wireshark\dumpcap.exe"):
            if p and os.path.exists(p):
                return [p, "-q", "-i", r"\Device\NPF_Loopback"]
        return None
    if shutil.which("tcpdump"):
        return ["sudo", "tcpdump", "-i", "lo", "-U"]
    return None


def start_capture(tool, out):
    path = os.path.join(out, "capture.pcap")
    ports = f"udp port {PORT} or udp port {PROXY_PORT}"
    if tool[0].endswith("tcpdump"):
        cmd = tool + ["-w", path, ports]
    else:
        cmd = tool + ["-f", ports, "-w", path]
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)            # dumpcap needs a moment before packets are seen
    return p


def stop_capture(p):
    if p is None:
        return
    time.sleep(0.5)
    if os.name == "nt":
        p.terminate()
    else:
        subprocess.call(["sudo", "kill", "-2", str(p.pid)])
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()


def count_done(stdout_path):
    try:
        with open(stdout_path, encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if "completed by worker" in line)
    except OSError:
        return 0


def run_once(scenario, seed, run_no, tasks, capture_tool, out_root):
    loss, delay_down, crash = SCENARIOS[scenario]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = os.path.join(out_root, f"{scenario}_{stamp}_{seed}_run{run_no}")
    os.makedirs(out, exist_ok=True)

    files, workers = [], []
    server = proxy = cap = None
    killed_at = None

    def logfile(name):
        f = open(os.path.join(out, name), "w")
        files.append(f)
        return f

    try:
        if capture_tool:
            cap = start_capture(capture_tool, out)

        server = subprocess.Popen(
            [PY, "-u", "src/server.py", "--host", "127.0.0.1", "--port", str(PORT),
             "--tasks", str(tasks), "--seed", str(seed), "--scenario", scenario,
             "--run", str(run_no), "--log", os.path.join(out, "server.csv")],
            stdout=logfile("server_stdout.log"), stderr=subprocess.STDOUT, cwd=ROOT)
        time.sleep(0.5)

        target = f"127.0.0.1:{PORT}"
        if loss or delay_down:
            proxy = subprocess.Popen(
                [PY, "tests/lossy_proxy.py", "--listen-port", str(PROXY_PORT),
                 "--server", target, "--loss", str(loss),
                 "--delay-down", str(delay_down), "--seed", str(seed),
                 "--idle-exit", "15"],
                stdout=logfile("proxy_stdout.log"), stderr=subprocess.STDOUT, cwd=ROOT)
            target = f"127.0.0.1:{PROXY_PORT}"
            time.sleep(0.3)

        for wid in range(1, config.NUM_WORKERS + 1):
            workers.append(subprocess.Popen(
                [PY, "src/worker.py", "--id", str(wid), "--server", target,
                 "--seed", str(seed), "--scenario", scenario, "--run", str(run_no),
                 "--log", os.path.join(out, f"worker{wid}.csv"), "--max-idle", "5"],
                stdout=logfile(f"worker{wid}_stdout.log"), stderr=subprocess.STDOUT,
                cwd=ROOT))

        t0 = time.time()
        while server.poll() is None:
            if crash and killed_at is None:
                done = count_done(os.path.join(out, "server_stdout.log"))
                if done >= tasks // 2:
                    workers[0].kill()          # hard kill, no clean shutdown
                    killed_at = done
            if time.time() - t0 > 300:
                server.kill()
                break
            time.sleep(0.05)

        for w in workers:
            try:
                w.wait(timeout=20)
            except subprocess.TimeoutExpired:
                w.kill()
        if proxy is not None:
            if os.name == "nt":
                proxy.kill()
            else:
                proxy.send_signal(signal.SIGINT)
            proxy.wait(timeout=10)
    finally:
        for p in workers + [server, proxy]:
            if p is not None and p.poll() is None:
                p.kill()
        stop_capture(cap)
        for f in files:
            f.close()

    with open(os.path.join(out, "run_info.txt"), "w") as f:
        f.write(f"scenario: {scenario}\nseed: {seed}\nrun: {run_no}\ntasks: {tasks}\n")
        f.write(f"impairment: lossy_proxy loss={loss} delay_down_ms={delay_down}\n")
        f.write(f"netem equivalent: {NETEM_EQUIV[scenario]}\n")
        if crash:
            f.write(f"worker1 killed after {killed_at} tasks were done\n")
        f.write(f"os: {platform.platform()}\npython: {platform.python_version()}\n")
    done = count_done(os.path.join(out, "server_stdout.log"))
    print(f"{scenario:12s} seed {seed} run {run_no}: {done}/{tasks} done"
          + (f", worker1 killed at {killed_at}" if crash else "")
          + f"  -> {os.path.relpath(out, ROOT)}", flush=True)
    return done == tasks


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenarios", nargs="*", default=list(SCENARIOS))
    ap.add_argument("--runs", type=int, default=len(config.SEEDS))
    ap.add_argument("--tasks", type=int, default=config.NUM_TASKS)
    ap.add_argument("--out", default="results_proxy",
                    help="output folder (default results_proxy, kept apart from the netem results/)")
    ap.add_argument("--no-pcap", action="store_true")
    ap.add_argument("--pcap-runs", type=int, default=2,
                    help="save capture.pcap for the first N runs (default 2)")
    a = ap.parse_args()

    bad = [s for s in a.scenarios if s not in SCENARIOS]
    if bad:
        sys.exit(f"unknown scenario(s) {bad}, pick from {list(SCENARIOS)}")
    tool = None if a.no_pcap else find_capture_tool()
    if not a.no_pcap and tool is None:
        print("no dumpcap/tcpdump found, running without pcap")

    out_root = os.path.join(ROOT, a.out)
    os.makedirs(out_root, exist_ok=True)
    with open(os.path.join(out_root, "environment_info.txt"), "w") as f:
        f.write(f"date: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"os: {platform.platform()}\npython: {platform.python_version()}\n")
        f.write(f"impairment: tests/lossy_proxy.py (no tc/netem on this machine)\n")
        f.write(f"capture: {tool[0] if tool else 'none'}\n")

    failed = []
    for scen in a.scenarios:
        for i in range(a.runs):
            seed = config.SEEDS[i % len(config.SEEDS)]
            ok = run_once(scen, seed, i + 1, a.tasks, tool if i < a.pcap_runs else None,
                          out_root)
            if not ok:
                failed.append(f"{scen} run {i + 1}")
            time.sleep(1)
    print("\nall runs finished" + (f", NOT complete: {failed}" if failed else ", every run completed"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
