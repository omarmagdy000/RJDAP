#!/usr/bin/env bash
set -euo pipefail

# Run one reproducible RJDAP experiment (server + 4 workers + optional netem + pcap)
SCENARIO="${1:-baseline}"
SEED="${2:-42}"
RUN_NUM="${3:-1}"
IFACE="${4:-lo}"
PORT=9000

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
OUT_DIR="results/${SCENARIO}_${TIMESTAMP}_${SEED}_run${RUN_NUM}"
mkdir -p "$OUT_DIR"

TCPDUMP_PID=""
SERVER_PID=""
WORKER_PIDS=()

# Make sure background processes stop and netem rules are removed even if an error happens
cleanup() {
  echo "[cleanup] Stopping processes and clearing netem..."
  for pid in "${WORKER_PIDS[@]}"; do
    kill -9 "$pid" 2>/dev/null || true
  done
  if [[ -n "$SERVER_PID" ]]; then
    kill -9 "$SERVER_PID" 2>/dev/null || true
  fi
  if [[ -n "$TCPDUMP_PID" ]]; then
    sudo kill -2 "$TCPDUMP_PID" 2>/dev/null || true
  fi
  bash scripts/netem_clear.sh "$IFACE"
}
trap cleanup EXIT

echo "=== Starting Run: scenario=$SCENARIO seed=$SEED run=$RUN_NUM ==="

# 1. Apply network impairment for this scenario
bash scripts/netem_apply.sh "$SCENARIO" "$IFACE"

# 2. Record packet capture for at least 2 runs per scenario (runs 1 and 2)
if [[ "$RUN_NUM" -le 2 ]] && command -v tcpdump >/dev/null 2>&1; then
  sudo tcpdump -i "$IFACE" -w "${OUT_DIR}/capture.pcap" udp port "$PORT" >/dev/null 2>&1 &
  TCPDUMP_PID=$!
  sleep 0.5
fi

SERVER_EXTRA=()
[[ "$SCENARIO" == frag* ]] && SERVER_EXTRA=(--extra-bytes 1200)

# 3. Start Command Hub (server) and save its CSV log directly inside OUT_DIR
python3 src/server.py \
  --host 127.0.0.1 \
  --port "$PORT" \
  --seed "$SEED" \
  --scenario "$SCENARIO" \
  --run "$RUN_NUM" \
  --log "${OUT_DIR}/server.csv" "${SERVER_EXTRA[@]}" > "${OUT_DIR}/server_stdout.log" 2>&1 &
SERVER_PID=$!
sleep 0.5

# 4. Start 4 workers and save each worker's CSV log inside OUT_DIR
for WID in 1 2 3 4; do
  python3 src/worker.py \
    --id "$WID" \
    --server "127.0.0.1:${PORT}" \
    --seed "$SEED" \
    --scenario "$SCENARIO" \
    --run "$RUN_NUM" \
    --max-idle 3 \
    --log "${OUT_DIR}/worker${WID}.csv" > "${OUT_DIR}/worker_${WID}_stdout.log" 2>&1 &
  WORKER_PIDS+=($!)
done

# 5. For the crash scenario, kill worker 1 mid-run so the server has to reassign its tasks
if [[ "$SCENARIO" == "crash" ]]; then
  until [[ $(grep -c ",recv,TASK_RESULT," "${OUT_DIR}/server.csv" 2>/dev/null || true) -ge 500 ]]; do
    kill -0 "$SERVER_PID" 2>/dev/null || break
    sleep 0.02
  done
  echo "[crash] Hard-killing Worker 1 (PID ${WORKER_PIDS[0]})..."
  kill -9 "${WORKER_PIDS[0]}" 2>/dev/null || true
fi

# 6. Wait for the server to complete all 1,000 tasks (180s max safety limit)
WAIT_HALF_SEC=0
while kill -0 "$SERVER_PID" 2>/dev/null; do
  sleep 0.5
  WAIT_HALF_SEC=$((WAIT_HALF_SEC + 1))
  if [[ "$WAIT_HALF_SEC" -ge 360 ]]; then
    echo "[error] Experiment timed out after 180s!"
    exit 1
  fi
done

# Give remaining workers a moment to flush logs and exit cleanly
for pid in "${WORKER_PIDS[@]}"; do
  wait "$pid" 2>/dev/null || true
done

echo "=== Completed Run: results saved in $OUT_DIR ==="
