"""Regenerate all figures from CSVs. Owner: R5.

Run AFTER aggregate.py. Reads <folder>/runs.csv, workers.csv and
task_distribution.csv (plus the raw server.csv of one crash run for the
timeline) and saves the figures into docs/report/figures/.
Same data in -> same pictures out.

Run from the repo root:
    python analysis/make_plots.py              (reads ./results)
    python analysis/make_plots.py some/folder
    python analysis/make_plots.py results_proxy docs/report/figures/proxy

Loss scenarios must be named like loss2, loss5, loss10, loss15 so the
script can read the loss % from the name (baseline counts as 0%).
"""

import os
import re
import sys

import matplotlib
matplotlib.use("Agg")                  # works without a screen
import matplotlib.pyplot as plt
import pandas as pd

RESULTS = sys.argv[1] if len(sys.argv) > 1 else "results"
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join("docs", "report", "figures")
os.makedirs(OUT, exist_ok=True)

runs = pd.read_csv(os.path.join(RESULTS, "runs.csv"))
workers = pd.read_csv(os.path.join(RESULTS, "workers.csv"))

ORDER = ["baseline", "crash", "loss2", "loss5", "loss10", "loss15", "delayed_ack", "frag", "frag_loss10"]
BLUE, RED, GREY = "#3b6ea5", "#b0452a", "#c9d3e0"
WCOLORS = ["#3b6ea5", "#e08a2c", "#4f9a5b", "#9c5aa8"]
saved = []


def med_range(df, by, col):
    """median plus the distance down to min and up to max (for error bars)."""
    g = df.groupby(by)[col]
    med = g.median()
    return med, [med - g.min(), g.max() - med]


def save(name):
    plt.tight_layout()
    plt.savefig(os.path.join(OUT, name), dpi=150)
    plt.close()
    saved.append(name)


def present(names):
    have = set(runs["scenario"])
    return [s for s in names if s in have]


# 1) completion time per scenario
scen = present(ORDER)
if scen:
    med, err = med_range(runs, "scenario", "total_completion_time_ms")
    med, err = med.reindex(scen), [e.reindex(scen) for e in err]
    plt.figure(figsize=(7.5, 4))
    plt.bar(med.index, med.values / 1000, yerr=[e / 1000 for e in err],
            capsize=5, color=BLUE)
    plt.ylabel("Total completion time (s)")
    plt.title("1,000 tasks: completion time per scenario\n(bar = median, line = min to max)")
    plt.xticks(rotation=20)
    save("completion_time_per_scenario.png")


# 2) 3) 4) loss % vs reassigned / duplicates / completion time
def loss_of(s):
    m = re.fullmatch(r"loss(\d+)", s)
    return int(m.group(1)) if m else (0 if s == "baseline" else None)


runs["loss_pct"] = runs["scenario"].map(loss_of)
lossruns = runs.dropna(subset=["loss_pct"])
if lossruns["loss_pct"].nunique() > 1:          # need at least 2 loss levels for a line
    for col, name, label, scale in [
            ("reassigned_task_count", "loss_vs_reassigned.png", "Reassigned tasks", 1),
            ("duplicate_results_dropped", "loss_vs_duplicates.png",
             "Duplicate results dropped", 1),
            ("result_retransmissions", "loss_vs_retransmissions.png",
             "TASK_RESULT retransmissions", 1),
            ("total_completion_time_ms", "loss_vs_completion_time.png",
             "Total completion time (s)", 1000)]:
        med, err = med_range(lossruns, "loss_pct", col)
        plt.figure(figsize=(6, 4))
        plt.errorbar(med.index, med.values / scale, yerr=[e / scale for e in err],
                     marker="o", capsize=5, color=RED)
        plt.xlabel("Packet loss (%)")
        plt.ylabel(label)
        plt.title(f"Network loss vs {label.split(' (')[0].lower()}\n"
                  "(median of 5 runs, line = min to max)")
        plt.xticks(sorted(lossruns["loss_pct"].unique()))
        plt.grid(alpha=.3)
        save(name)

# 5) computing vs idle time per worker (baseline, median over runs)
b = workers[workers["scenario"] == "baseline"]
if len(b):
    b = b.groupby("worker")[["busy_ms", "worker_idle_time_ms"]].median()
    plt.figure(figsize=(6, 4))
    plt.bar(b.index, b["busy_ms"] / 1000, label="computing", color=BLUE)
    plt.bar(b.index, b["worker_idle_time_ms"] / 1000, bottom=b["busy_ms"] / 1000,
            label="idle / waiting", color=GREY)
    plt.ylabel("Time (s)")
    plt.title("Baseline: how each worker spent its time (median of runs)")
    plt.legend()
    save("idle_time_per_worker.png")

# 6) idle share per scenario (all workers, median)
if scen:
    share = workers.groupby("scenario")["idle_share"].median().reindex(scen) * 100
    plt.figure(figsize=(7.5, 4))
    plt.bar(share.index, share.values, color=GREY, edgecolor=BLUE)
    plt.ylabel("Idle time (% of worker lifetime)")
    plt.title("Worker idle share per scenario (median over workers and runs)")
    plt.xticks(rotation=20)
    plt.ylim(0, 100)
    save("idle_share_per_scenario.png")

# 7) task distribution: tasks credited per worker, mean over runs (means add up to 1000)
dist_path = os.path.join(RESULTS, "task_distribution.csv")
if os.path.exists(dist_path) and scen:
    dist = pd.read_csv(dist_path)
    wcols = sorted(c for c in dist.columns if c.startswith("worker"))
    med = dist.groupby("scenario")[wcols].mean().reindex(scen)
    plt.figure(figsize=(7.5, 4))
    bottom = pd.Series(0.0, index=med.index)
    for c, col in zip(wcols, WCOLORS):
        plt.bar(med.index, med[c], bottom=bottom, label=c, color=col)
        bottom += med[c]
    plt.ylabel("Tasks completed (credited by server)")
    plt.title("Task distribution across workers (mean of runs)")
    plt.xticks(rotation=20)
    plt.legend(ncol=4, fontsize=8, loc="lower right")
    save("task_distribution.png")

# 8) crash timeline: cumulative tasks DONE per worker, crash run 1
crash = runs[runs["scenario"] == "crash"].sort_values("run")
if len(crash):
    folder = os.path.join(RESULTS, crash.iloc[0]["folder"])
    s = pd.read_csv(os.path.join(folder, "server.csv"))
    res = s[(s["event"] == "recv") & (s["msg_type"] == "TASK_RESULT")]
    done = res.sort_values("ts_us").drop_duplicates("task_id")
    t0 = s.loc[(s["event"] == "send") & (s["msg_type"] == "TASK_DISPATCH"), "ts_us"].min()
    plt.figure(figsize=(7, 4))
    for (wid, g), col in zip(done.groupby("worker_id"), WCOLORS):
        plt.step((g["ts_us"] - t0) / 1000, range(1, len(g) + 1), where="post",
                 label=f"worker{wid}", color=col,
                 lw=2.5 if wid == 1 else 1.2, zorder=3 if wid == 1 else 2)
    w1 = pd.read_csv(os.path.join(folder, "worker1.csv"))
    killed = (w1["ts_us"].max() - t0) / 1000
    plt.axvline(killed, color=RED, ls="--", lw=1)
    plt.text(killed, plt.ylim()[1] * 0.95, " worker1 killed", color=RED, fontsize=8)
    re_at = s[s["event"] == "reassign"]
    for ts in (re_at["ts_us"] - t0) / 1000:
        plt.axvline(ts, color=GREY, ls=":", lw=1)
    plt.xlabel("Time since first dispatch (ms)")
    plt.ylabel("Tasks completed")
    plt.title("Worker crash: tasks completed per worker over time\n"
              "(dotted = task reassigned)")
    plt.legend()
    plt.grid(alpha=.3)
    save("crash_timeline.png")

print(f"Saved {len(saved)} plots in {OUT}/: " + ", ".join(saved))
