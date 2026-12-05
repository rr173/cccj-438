#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

python3 -m unittest grant_settlement.tests.test_backend grant_settlement.tests.test_disbursement grant_settlement.tests.test_reconciliation grant_settlement.tests.test_recovery -v
