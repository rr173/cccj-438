#!/usr/bin/env bash
# Reproducible HTTP example for debt recovery + grant offset.
# Starts a fresh backend on a random-ish port, runs the HTTP scenario, then
# stops the server.  Override with GRANT_RECOVERY_PORT / GRANT_RECOVERY_DB.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PORT="${GRANT_RECOVERY_PORT:-8010}"
DB="${GRANT_RECOVERY_DB:-/tmp/grant-recovery-http.db}"
LOG="${GRANT_RECOVERY_LOG:-/tmp/grant-recovery-server.log}"

rm -f "$DB" "$DB-wal" "$DB-shm"
python3 -m grant_settlement.server --host 127.0.0.1 --port "$PORT" --db "$DB" >"$LOG" 2>&1 &
SRV_PID=$!
cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 100); do
  if curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null
python3 -m grant_settlement.recovery_demo --check-url "http://127.0.0.1:${PORT}"
