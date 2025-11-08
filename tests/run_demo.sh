#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLI="${ROOT}/bin/queuectl"

echo "=== EXTRA DEMO: timeout, stdout/stderr capture, auto-id, config persist ==="

# ensure no stale db/pid
rm -f "${ROOT}/queuectl.db" "${ROOT}/queuectl_workers.pid" || true

echo "1) Start a background worker (via CLI manager) for demo"
$CLI worker start --count 1 &
WORKER_PID=$!
echo " workers started; pid(s) in queuectl_workers.pid"

sleep 1

echo "2) Demonstrate a per-job timeout (sleep 3, timeout=1)"
JOB_TIMEOUT_ID="timeout-demo-$(date +%s)"
$CLI enqueue "{\"id\":\"$JOB_TIMEOUT_ID\",\"command\":\"sleep 3; echo timed\",\"max_retries\":1,\"timeout\":1}"
echo " enqueued $JOB_TIMEOUT_ID"

echo "3) Demonstrate large stdout/stderr capture"
LARGE_ID="large-demo-$(date +%s)"
# use a small python here to print many lines and one stderr line
$CLI enqueue "{\"id\":\"$LARGE_ID\",\"command\":\"python3 - <<'PY'\\nimport sys\\n[print('L', i) for i in range(1000)]\\nprint('ERR_HELLO', file=sys.stderr)\\nPY\",\"max_retries\":1}"
echo " enqueued $LARGE_ID"

echo "4) Demonstrate enqueue without id (auto-generated)"
# enqueue without id - the CLI expects JSON; use Python to output JSON with no id field
AUTO_JSON=$(python3 - <<'PY'
import json
print(json.dumps({"command":"echo auto-generated-ok","max_retries":1}))
PY
)
$CLI enqueue "$AUTO_JSON"
echo " enqueued an auto-id job"

echo "5) Show status & list (allow workers time to process)"
sleep 4
$CLI status
$CLI list

echo "6) Show DLQ contents (if timeout failed -> DLQ)"
echo "DLQ:"
$CLI dlq list || true

echo "7) Demonstrate config persistence: set backoff_base, then read it"
$CLI config set backoff_base 1.2
$CLI config get backoff_base

echo "8) Stop workers"
$CLI worker stop || true

echo "Extra demo finished."
