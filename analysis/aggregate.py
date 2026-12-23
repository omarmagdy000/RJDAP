"""Compute metrics, min/median/max and acceptance checks. Owner: R5.

Reads every run folder under results/ (one folder per run, as
scripts/run_experiment.sh and scripts/run_scenarios.py make them), works out
the 4 metrics from the brief plus a few extra counters, then
min / median / max per scenario.

Run from the repo root:
    python analysis/aggregate.py               # reads ./results
    python analysis/aggregate.py some/folder   # reads another folder

Writes (into the same folder):
    runs.csv               one row per run
    workers.csv            one row per worker per run
    task_distribution.csv  which worker completed how many tasks, per run
    summary.csv            min / median / max per scenario  <- goes in the report
    acceptance.csv         PASS / FAIL per run against the brief's criteria

How each metric is found in the logs (log schema is in src/logger.py):
    total_completion_time_ms   server: first "send TASK_DISPATCH" to the moment
                               the last task got its first "recv TASK_RESULT"
    reassigned_task_count      server: (task, attempt) pairs dispatched with
                               attempt > 1 (Mini-RFC section 4)
    duplicate_results_dropped  server: number of "dup" lines
    worker_idle_time_ms        worker: time from its first packet until the run
                               ended (last task DONE, or its own last packet if
                               it died earlier) minus time computing; computing
                               = last "recv TASK_DISPATCH" -> first "send
                               TASK_RESULT" for that task (the last fragment,
                               if the task was fragmented). Reported as the mean over workers.

Exactly-once check: every task must be counted DONE once. The server prints
"Task N completed by worker W" exactly when it counts a task, so the
server_stdout.log is used to count that; if it is missing, the CSV is used
(first valid TASK_RESULT per task).
"""

import glob
import os
import re
import sys

import pandas as pd

RESULTS = sys.argv[1] if len(sys.argv) > 1 else "results"
METRICS = ["total_completion_time_ms", "reassigned_task_count",
           "duplicate_results_dropped", "worker_idle_time_ms"]
EXTRA = ["result_retransmissions", "worker_result_timeouts", "heartbeats_sent",
         "server_packets_sent", "server_packets_recv", "server_bytes_sent"]


def load_folder(folder):
    """Read every CSV log in one run folder into one table."""
    parts = []
    for path in glob.glob(os.path.join(folder, "*.csv")):
        try:
            df = pd.read_csv(path)
        except (pd.errors.EmptyDataError, pd.errors.ParserError):
            continue
        if {"role", "ts_us", "event"} <= set(df.columns):   # only real logs
            parts.append(df)
    return pd.concat(parts, ignore_index=True) if parts else None


def counted_from_stdout(folder):
    """{task_id: times counted} and {task_id: worker} from server_stdout.log."""
    path = os.path.join(folder, "server_stdout.log")
    if not os.path.exists(path):
        return None, None
    counts, who = {}, {}
    pat = re.compile(r"Task (\d+) completed by worker (\d+)")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.search(line)
            if m:
                t, w = int(m.group(1)), int(m.group(2))
                counts[t] = counts.get(t, 0) + 1
                who.setdefault(t, w)
    return counts, who


def worker_times(w, end_us):
    """tasks computed, busy ms and idle ms for one worker's log lines."""
    got = w[(w["event"] == "recv") & (w["msg_type"] == "TASK_DISPATCH")]
    sent = w[(w["event"] == "send") & (w["msg_type"] == "TASK_RESULT")]
    end = sent.groupby("task_id")["ts_us"].min()      # first time we sent its result
    got = got[got["ts_us"] <= got["task_id"].map(end)]
    start = got.groupby("task_id")["ts_us"].max()     # last packet of the task before that
    both = pd.concat([start, end], axis=1, keys=["s", "e"]).dropna()
    busy_us = (both["e"] - both["s"]).clip(lower=0).sum()
    last = min(w["ts_us"].max(), end_us) if pd.notna(end_us) else w["ts_us"].max()
    alive_us = max(last - w["ts_us"].min(), busy_us)
    return len(both), busy_us / 1000, (alive_us - busy_us) / 1000


def one_run(folder, df):
    first = df.iloc[0]
    info = {"scenario": first["scenario"], "seed": int(first["seed"]),
            "run": int(first["run"]), "folder": os.path.basename(folder)}

    s = df[df["role"] == "server"]
    results_in = s[(s["event"] == "recv") & (s["msg_type"] == "TASK_RESULT")]
    dispatch = s[(s["event"] == "send") & (s["msg_type"] == "TASK_DISPATCH")]
    first_dispatch = dispatch["ts_us"].min()
    done_at = results_in.groupby("task_id")["ts_us"].min()   # when each task became DONE
    end_us = done_at.max() if len(done_at) else None

    counts, who = counted_from_stdout(folder)
    if counts is None:   # fall back to the CSV
        counts = {int(t): 1 for t in done_at.index}
        who = results_in.groupby("task_id")["worker_id"].first().astype(int).to_dict()

    row = dict(info)
    row["tasks_total"] = int(dispatch["task_id"].nunique())
    row["tasks_done"] = len(counts)
    row["tasks_counted_twice"] = sum(1 for c in counts.values() if c > 1)
    row["total_completion_time_ms"] = ((end_us - first_dispatch) / 1000
                                       if end_us is not None else None)
    retry = dispatch[dispatch["attempt"] > 1][["task_id", "attempt"]].drop_duplicates()
    row["reassigned_task_count"] = len(retry)
    row["duplicate_results_dropped"] = int((s["event"] == "dup").sum())
    row["dead_worker_events"] = int(((s["event"] == "timeout") &
                                     (s["msg_type"] == "HEARTBEAT")).sum())
    row["server_packets_sent"] = int((s["event"] == "send").sum())
    row["server_packets_recv"] = int((s["event"] == "recv").sum())
    row["server_bytes_sent"] = int(s.loc[s["event"] == "send", "bytes"].sum())

    wlog = df[df["role"] == "worker"]
    sent_res = wlog[(wlog["event"] == "send") & (wlog["msg_type"] == "TASK_RESULT")]
    per = sent_res.groupby(["node", "task_id", "attempt"]).size()
    row["result_retransmissions"] = int((per - 1).clip(lower=0).sum())
    row["worker_result_timeouts"] = int(((wlog["event"] == "timeout") &
                                         (wlog["msg_type"] == "TASK_RESULT")).sum())
    row["heartbeats_sent"] = int(((wlog["event"] == "send") &
                                  (wlog["msg_type"] == "HEARTBEAT")).sum())

    workers = []
    done_by = pd.Series(who).value_counts() if who else pd.Series(dtype=int)
    for node, w in wlog.groupby("node"):
        n, busy, idle = worker_times(w, end_us)
        wid = int(re.sub(r"\D", "", node) or 0)
        workers.append({**info, "worker": node, "tasks_computed": n,
                        "tasks_credited": int(done_by.get(wid, 0)),
                        "busy_ms": round(busy, 3),
                        "worker_idle_time_ms": round(idle, 3),
                        "idle_share": round(idle / (busy + idle), 4) if busy + idle else None})
    row["worker_idle_time_ms"] = (sum(x["worker_idle_time_ms"] for x in workers) / len(workers)
                                  if workers else None)
    return row, workers


def check(row):
    """Acceptance criteria from the brief, per scenario. Returns (ok, rule)."""
    scen = row["scenario"]
    full = row["tasks_done"] >= row["tasks_total"] and row["tasks_total"] > 0
    once = row["tasks_counted_twice"] == 0
    if scen == "baseline":
        ok = full and once and row["duplicate_results_dropped"] == 0
        return ok, "all tasks done, zero duplicates"
    if scen == "crash":
        ok = full and once and row["reassigned_task_count"] > 0
        return ok, "worker 1 killed, its task reassigned, 100% done"
    if scen.startswith("loss"):
        return full and once, "all tasks done, no result counted twice"
    if scen == "delayed_ack":
        return full and once, "all tasks done with delayed ACKs, no crash"
    return full and once, "all tasks done exactly once"


def main():
    folders = sorted({os.path.dirname(p) for p in
                      glob.glob(os.path.join(RESULTS, "**", "*.csv"), recursive=True)})
    runs, workers = [], []
    for f in folders:
        if os.path.abspath(f) == os.path.abspath(RESULTS):
            continue                      # our own output files live here
        df = load_folder(f)
        if df is None or not (df["role"] == "server").any():
            continue
        r, w = one_run(f, df)
        runs.append(r)
        workers += w
    if not runs:
        sys.exit(f"No run folders with a server log found under {RESULTS}/")

    runs = pd.DataFrame(runs).sort_values(["scenario", "run", "folder"])
    for col in ("total_completion_time_ms", "worker_idle_time_ms"):
        runs[col] = runs[col].round(3)
    workers = pd.DataFrame(workers)
    runs.to_csv(os.path.join(RESULTS, "runs.csv"), index=False)
    workers.to_csv(os.path.join(RESULTS, "workers.csv"), index=False)

    dist = workers.pivot_table(index=["scenario", "seed", "run", "folder"], columns="worker",
                               values="tasks_credited", aggfunc="sum",
                               fill_value=0).astype(int)
    dist["total"] = dist.sum(axis=1)
    dist.reset_index().to_csv(os.path.join(RESULTS, "task_distribution.csv"), index=False)

    summary = runs.groupby("scenario")[METRICS + EXTRA].agg(["min", "median", "max"])
    summary.columns = [f"{m}_{stat}" for m, stat in summary.columns]
    summary.insert(0, "runs", runs.groupby("scenario").size())
    summary.to_csv(os.path.join(RESULTS, "summary.csv"), float_format="%.3f")

    acc = []
    for _, r in runs.iterrows():
        ok, rule = check(r)
        acc.append({"scenario": r["scenario"], "seed": r["seed"], "run": r["run"],
                    "tasks_done": r["tasks_done"], "tasks_total": r["tasks_total"],
                    "tasks_counted_twice": r["tasks_counted_twice"],
                    "reassigned": r["reassigned_task_count"],
                    "duplicates_dropped": r["duplicate_results_dropped"],
                    "criterion": rule, "result": "PASS" if ok else "FAIL"})
    acc = pd.DataFrame(acc)
    acc.to_csv(os.path.join(RESULTS, "acceptance.csv"), index=False)

    print(f"Read {len(runs)} runs from {RESULTS}/\n")
    for scen, g in runs.groupby("scenario"):
        a = acc[acc["scenario"] == scen]
        print(f"{scen}: {len(g)} runs, {(a['result'] == 'PASS').sum()}/{len(a)} PASS")
        for m in METRICS + ["result_retransmissions"]:
            print(f"   {m:28s} min {g[m].min():>10.1f}   median {g[m].median():>10.1f}"
                  f"   max {g[m].max():>10.1f}")
    bad = acc[acc["result"] == "FAIL"]
    if len(bad):
        print("\nFAILED runs:")
        print(bad.to_string(index=False))
    else:
        print("\nAll runs pass their acceptance criteria.")


if __name__ == "__main__":
    main()
