#!/usr/bin/env bash
set -euo pipefail

# Run all Milestone 2 scenarios (5 seeds each) plus extra loss levels for plots
SEEDS=(42 43 44 45 46)
CORE_SCENARIOS=("baseline" "loss10" "delayed_ack" "crash")
SWEEP_SCENARIOS=("loss2" "loss5" "loss15")

mkdir -p results

# Save machine and tool versions for reproducibility
{
  echo "=== Environment Info ==="
  date
  uname -a
  python3 --version
  tc -V
} > results/environment_info.txt

echo "Running core scenarios (5 runs each, seeds 42-46)..."
for SCENARIO in "${CORE_SCENARIOS[@]}"; do
  for i in "${!SEEDS[@]}"; do
    RUN_NUM=$((i + 1))
    SEED="${SEEDS[$i]}"
    bash scripts/run_experiment.sh "$SCENARIO" "$SEED" "$RUN_NUM"
    sleep 1
  done
done

echo "Running extra loss levels for R5 plots (5 runs each, seeds 42-46)..."
for SCENARIO in "${SWEEP_SCENARIOS[@]}"; do
  for i in "${!SEEDS[@]}"; do
    RUN_NUM=$((i + 1))
    SEED="${SEEDS[$i]}"
    bash scripts/run_experiment.sh "$SCENARIO" "$SEED" "$RUN_NUM"
    sleep 1
  done
done

echo "All Milestone 2 experiments complete!"
