#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

HOST="${GRANT_HOST:-127.0.0.1}"
PORT="${GRANT_PORT:-8000}"
DB="${GRANT_DB:-$ROOT/data/grant.db}"

mkdir -p "$(dirname "$DB")"
exec python3 -m grant_settlement.server --host "$HOST" --port "$PORT" --db "$DB" --seed
