#!/usr/bin/env bash
# Run the delivery-failure flow end to end against a real server:
#   1. start the service with EMAIL_PROVIDER=simulated, a fresh database and fast retries
#   2. run postman/failure-flows.postman_collection.json with the Postman CLI
#   3. stop the service and exit with the collection's result
#
# Usage: scripts/run_failure_flow.sh            (PORT=8099 by default)
#        PORT=9000 POSTMAN=/path/to/postman scripts/run_failure_flow.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-8099}"
BASE_URL="http://127.0.0.1:${PORT}"
DB_FILE="${ROOT}/data/failure-flow.db"
LOG_FILE="${ROOT}/data/failure-flow-server.log"
POSTMAN="${POSTMAN:-$(command -v postman || echo "${HOME}/.local/bin/postman")}"

if [[ ! -x "${POSTMAN}" ]]; then
  echo "Postman CLI not found. Install it or set POSTMAN=/path/to/postman." >&2
  exit 1
fi

cd "${ROOT}"
mkdir -p data
rm -f "${DB_FILE}" "${DB_FILE}-wal" "${DB_FILE}-shm"

# Fast, deterministic retries so the flow finishes in seconds. The circuit breaker threshold is
# raised because the "+down" and "+crash" addresses fail repeatedly by design; the breaker itself
# is covered by tests/integration/test_degradation.py.
export APP_ENV=dev
export DATABASE_URL="sqlite+aiosqlite:///${DB_FILE}"
export EMAIL_PROVIDER=simulated
export SIMULATED_SLOW_SECONDS=0.5
export RETRY_MAX_ATTEMPTS=5
export RETRY_BASE_DELAY_SECONDS=0.2
export RETRY_MAX_DELAY_SECONDS=1
export RETRY_JITTER_RATIO=0
export CIRCUIT_BREAKER_FAILURE_THRESHOLD=100
export WORKER_POLL_INTERVAL_SECONDS=0.1
export SUPPRESSION_WINDOW_SECONDS=86400

echo "Starting service on ${BASE_URL} (log: ${LOG_FILE})"
uv run uvicorn email_service.main:create_app --factory --port "${PORT}" >"${LOG_FILE}" 2>&1 &
SERVER_PID=$!
cleanup() {
  kill "${SERVER_PID}" 2>/dev/null || true
  wait "${SERVER_PID}" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 80); do
  if curl -sf "${BASE_URL}/health" >/dev/null; then break; fi
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    echo "Service failed to start:" >&2
    cat "${LOG_FILE}" >&2
    exit 1
  fi
  sleep 0.25
done

set +e
"${POSTMAN}" collection run postman/failure-flows.postman_collection.json \
  --env-var "baseUrl=${BASE_URL}" \
  --working-dir "${ROOT}" \
  --timeout-request 15000
RESULT=$?
set -e

echo
echo "Server log: ${LOG_FILE}"
exit "${RESULT}"
