"""SQLite persistence for the grant settlement backend.

The storage layer is deliberately small and stdlib-only.  A single SQLite
connection guarded by a re-entrant lock gives deterministic serialization for
the local HTTP server; write transactions use ``BEGIN IMMEDIATE`` so sign-off,
permission changes and batch publication are linearizable.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


SCHEMA = r"""
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS state_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO state_meta(key, value) VALUES ('revision', 0);

CREATE TABLE IF NOT EXISTS orgs (
    org_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS forms (
    form_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL REFERENCES orgs(org_id),
    form_key TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(org_id, form_key)
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    actor_org TEXT NOT NULL,
    org_id TEXT NOT NULL,
    form_id TEXT NOT NULL,
    base_version_id TEXT,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL, -- published, rejected, dry_run
    candidate_version_id TEXT,
    error_code TEXT,
    error_detail_json TEXT,
    state_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_batches_org_form ON batches(org_id, form_id, created_at);

CREATE TABLE IF NOT EXISTS form_versions (
    version_id TEXT PRIMARY KEY,
    form_id TEXT NOT NULL REFERENCES forms(form_id),
    org_id TEXT NOT NULL REFERENCES orgs(org_id),
    form_key TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    status TEXT NOT NULL, -- published
    base_version_id TEXT,
    batch_id TEXT,
    created_at TEXT NOT NULL,
    published_at TEXT NOT NULL,
    fingerprint TEXT,
    UNIQUE(form_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_versions_latest
    ON form_versions(org_id, form_key, version_no DESC);

CREATE TABLE IF NOT EXISTS cells (
    version_id TEXT NOT NULL REFERENCES form_versions(version_id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    row_no INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('integer', 'expression')),
    integer_value INTEGER,
    expression_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (version_id, field, row_no)
);

CREATE TABLE IF NOT EXISTS version_ref_pins (
    version_id TEXT NOT NULL REFERENCES form_versions(version_id) ON DELETE CASCADE,
    ref_id TEXT NOT NULL,
    container_field TEXT,
    container_row INTEGER,
    mode TEXT NOT NULL,
    requested_org_id TEXT,
    requested_form_key TEXT,
    requested_version_id TEXT,
    resolved_version_id TEXT NOT NULL,
    resolved_version_no INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (version_id, ref_id)
);

CREATE TABLE IF NOT EXISTS sharing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,
    source_org TEXT NOT NULL,
    grantee_org TEXT NOT NULL,
    effect TEXT NOT NULL CHECK(effect IN ('allow', 'revoke')),
    form_key TEXT,
    version_id TEXT,
    field TEXT,
    start_row INTEGER,
    end_row INTEGER,
    reason TEXT,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sharing_segment
    ON sharing_events(source_org, grantee_org, form_key, version_id, field);

CREATE TABLE IF NOT EXISTS trial_tokens (
    token TEXT PRIMARY KEY,
    actor_org TEXT NOT NULL,
    root_json TEXT NOT NULL,
    state_revision INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', -- active, used
    signoff_id TEXT,
    created_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS signoffs (
    signoff_id TEXT PRIMARY KEY,
    token TEXT UNIQUE,
    signer_org TEXT NOT NULL,
    root_json TEXT NOT NULL,
    amount INTEGER NOT NULL,
    state_revision INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signoffs_signer ON signoffs(signer_org, created_at DESC);

-- ---------------------------------------------------------------------------
-- Disbursement: fund batches, accepted payout requests, bank instructions and
-- simulated bank receipts.  Amounts are always integer cents.  Pending
-- allocations are replaceable until an instruction is sent; instruction lines
-- and receipts are append-only archives.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fund_batches (
    batch_id TEXT PRIMARY KEY,
    total_cents INTEGER NOT NULL CHECK(total_cents >= 0),
    scope_json TEXT NOT NULL,
    offset_enabled INTEGER NOT NULL DEFAULT 0 CHECK(offset_enabled IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fund_batch_adjustments (
    adjustment_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES fund_batches(batch_id),
    previous_total_cents INTEGER NOT NULL,
    new_total_cents INTEGER NOT NULL,
    previous_scope_json TEXT NOT NULL,
    new_scope_json TEXT NOT NULL,
    operation_key TEXT,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batch_adjustments_batch
    ON fund_batch_adjustments(batch_id, created_at);

CREATE TABLE IF NOT EXISTS disbursement_requests (
    request_id TEXT PRIMARY KEY,
    signoff_id TEXT NOT NULL REFERENCES signoffs(signoff_id),
    payee_org TEXT NOT NULL,
    purpose TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    status TEXT NOT NULL, -- pending, sent, completed, cancelled
    instruction_id TEXT,
    operation_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_disbursement_requests_signoff
    ON disbursement_requests(signoff_id, created_at);
CREATE INDEX IF NOT EXISTS idx_disbursement_requests_payee
    ON disbursement_requests(payee_org, created_at);
CREATE INDEX IF NOT EXISTS idx_disbursement_requests_status
    ON disbursement_requests(status, created_at);

CREATE TABLE IF NOT EXISTS pending_allocations (
    allocation_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES disbursement_requests(request_id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL REFERENCES fund_batches(batch_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_allocations_request
    ON pending_allocations(request_id);
CREATE INDEX IF NOT EXISTS idx_pending_allocations_batch
    ON pending_allocations(batch_id);

CREATE TABLE IF NOT EXISTS bank_instructions (
    instruction_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'sent', -- sent, completed
    operation_key TEXT UNIQUE,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_instructions_created
    ON bank_instructions(created_at);

CREATE TABLE IF NOT EXISTS bank_instruction_lines (
    line_id TEXT PRIMARY KEY,
    instruction_id TEXT NOT NULL REFERENCES bank_instructions(instruction_id),
    line_no INTEGER NOT NULL,
    request_id TEXT NOT NULL REFERENCES disbursement_requests(request_id),
    batch_id TEXT NOT NULL REFERENCES fund_batches(batch_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    status TEXT NOT NULL DEFAULT 'open', -- open, closed
    created_at TEXT NOT NULL,
    UNIQUE(instruction_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_instruction_lines_request
    ON bank_instruction_lines(request_id);
CREATE INDEX IF NOT EXISTS idx_instruction_lines_batch
    ON bank_instruction_lines(batch_id);
CREATE INDEX IF NOT EXISTS idx_instruction_lines_instruction
    ON bank_instruction_lines(instruction_id, line_no);

CREATE TABLE IF NOT EXISTS bank_receipts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no TEXT NOT NULL UNIQUE,
    instruction_id TEXT NOT NULL,
    line_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    receipt_type TEXT NOT NULL, -- arrival, rejection, return
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    referenced_receipt_no TEXT,
    payload_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_receipts_line
    ON bank_receipts(line_id, seq);
CREATE INDEX IF NOT EXISTS idx_bank_receipts_instruction
    ON bank_receipts(instruction_id, seq);

CREATE TABLE IF NOT EXISTS disbursement_operations (
    operation_key TEXT PRIMARY KEY,
    operation_kind TEXT NOT NULL,
    payload_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Expenditure reconciliation: finance-verified invoices ("tickets") and
-- already-arrived bank receipts are reconciled against a frozen sign-off.
-- The confirmation amounts on a reconciliation document stay immutable;
-- ``valid_cents`` on each line tracks what still counts after a ticket
-- correction or a bank return, and every reduction is recorded with its
-- cause and the exact lines reduced on both sides.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS expenditure_tickets (
    ticket_no TEXT PRIMARY KEY,
    org_id TEXT NOT NULL REFERENCES orgs(org_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    registered_amount_cents INTEGER NOT NULL CHECK(registered_amount_cents >= 0),
    status TEXT NOT NULL DEFAULT 'active', -- active, void (amount 0)
    operation_key TEXT,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_expenditure_tickets_org
    ON expenditure_tickets(org_id, created_at);

CREATE TABLE IF NOT EXISTS expenditure_ticket_corrections (
    correction_id TEXT PRIMARY KEY,
    ticket_no TEXT NOT NULL REFERENCES expenditure_tickets(ticket_no),
    previous_amount_cents INTEGER NOT NULL,
    new_amount_cents INTEGER NOT NULL,
    operation_key TEXT,
    actor_org TEXT NOT NULL,
    event_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ticket_corrections_ticket
    ON expenditure_ticket_corrections(ticket_no, event_seq);

CREATE TABLE IF NOT EXISTS expenditure_reconciliations (
    reconciliation_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL REFERENCES orgs(org_id),
    signoff_id TEXT NOT NULL REFERENCES signoffs(signoff_id),
    status TEXT NOT NULL CHECK(status IN ('pending', 'confirmed')),
    total_cents INTEGER NOT NULL CHECK(total_cents > 0),
    ticket_total_cents INTEGER NOT NULL,
    receipt_total_cents INTEGER NOT NULL,
    operation_key TEXT,
    actor_org TEXT NOT NULL,
    confirm_event_seq INTEGER,
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_reconciliations_org
    ON expenditure_reconciliations(org_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reconciliations_signoff
    ON expenditure_reconciliations(signoff_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reconciliations_status
    ON expenditure_reconciliations(status, confirm_event_seq);

CREATE TABLE IF NOT EXISTS expenditure_reconciliation_lines (
    line_id TEXT PRIMARY KEY,
    reconciliation_id TEXT NOT NULL REFERENCES expenditure_reconciliations(reconciliation_id) ON DELETE CASCADE,
    detail_side TEXT NOT NULL CHECK(detail_side IN ('ticket', 'receipt')),
    line_no INTEGER NOT NULL,
    reference_no TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    valid_cents INTEGER NOT NULL CHECK(valid_cents >= 0),
    created_at TEXT NOT NULL,
    UNIQUE(reconciliation_id, detail_side, line_no),
    UNIQUE(reconciliation_id, detail_side, reference_no)
);
CREATE INDEX IF NOT EXISTS idx_reconciliation_lines_ref
    ON expenditure_reconciliation_lines(detail_side, reference_no);
CREATE INDEX IF NOT EXISTS idx_reconciliation_lines_doc
    ON expenditure_reconciliation_lines(reconciliation_id, detail_side, line_no);

CREATE TABLE IF NOT EXISTS expenditure_reductions (
    reduction_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    cause_kind TEXT NOT NULL CHECK(cause_kind IN ('ticket_correction', 'bank_return')),
    cause_ref TEXT NOT NULL,
    cause_event_seq INTEGER NOT NULL,
    cause_json TEXT NOT NULL,
    quota_side TEXT NOT NULL CHECK(quota_side IN ('ticket', 'receipt')),
    quota_ref TEXT NOT NULL,
    reconciliation_id TEXT NOT NULL REFERENCES expenditure_reconciliations(reconciliation_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    event_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reductions_quota
    ON expenditure_reductions(quota_side, quota_ref, event_seq);
CREATE INDEX IF NOT EXISTS idx_reductions_doc
    ON expenditure_reductions(reconciliation_id, event_seq);
CREATE INDEX IF NOT EXISTS idx_reductions_cause
    ON expenditure_reductions(cause_kind, cause_ref);

CREATE TABLE IF NOT EXISTS expenditure_reduction_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reduction_id TEXT NOT NULL REFERENCES expenditure_reductions(reduction_id) ON DELETE CASCADE,
    line_id TEXT NOT NULL,
    detail_side TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('quota', 'release')),
    line_no INTEGER NOT NULL,
    reference_no TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reduction_lines_reduction
    ON expenditure_reduction_lines(reduction_id, id);

CREATE TABLE IF NOT EXISTS reconciliation_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor_org TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Debt recovery and grant offset.  A recovery order is registered by finance
-- against an already-effective recovery decision; its principal is fixed.
-- Actual repayments arrive with a unique receipt number and may be registered
-- in several instalments.  An offset settlement applies part of a *pending*
-- disbursement request to the same institution's recovery order immediately;
-- the cash remainder (if any) becomes an ordinary bank instruction.  Offset
-- consumption is permanent and is counted against the same fund batch balance
-- as cash, but bank rejections/returns only ever release the cash part.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS recovery_orders (
    recovery_no TEXT PRIMARY KEY,
    decision_ref TEXT NOT NULL,
    decision_effective_date TEXT,
    debtor_org TEXT NOT NULL REFERENCES orgs(org_id),
    principal_cents INTEGER NOT NULL CHECK(principal_cents > 0),
    status TEXT NOT NULL DEFAULT 'open', -- open, settled
    event_seq INTEGER,
    operation_key TEXT,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_recovery_orders_debtor
    ON recovery_orders(debtor_org, created_at);
CREATE INDEX IF NOT EXISTS idx_recovery_orders_status
    ON recovery_orders(status, created_at);

CREATE TABLE IF NOT EXISTS recovery_payments (
    receipt_no TEXT PRIMARY KEY,
    recovery_no TEXT NOT NULL REFERENCES recovery_orders(recovery_no),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    event_seq INTEGER NOT NULL,
    payload_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_payments_order
    ON recovery_payments(recovery_no, created_at);

CREATE TABLE IF NOT EXISTS offset_settlements (
    offset_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES disbursement_requests(request_id),
    signoff_id TEXT NOT NULL REFERENCES signoffs(signoff_id),
    recovery_no TEXT NOT NULL REFERENCES recovery_orders(recovery_no),
    debtor_org TEXT NOT NULL,
    offset_cents INTEGER NOT NULL CHECK(offset_cents > 0),
    cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0),
    instruction_id TEXT,
    operation_key TEXT,
    event_seq INTEGER NOT NULL,
    actor_org TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_offset_settlements_request
    ON offset_settlements(request_id, created_at);
CREATE INDEX IF NOT EXISTS idx_offset_settlements_recovery
    ON offset_settlements(recovery_no, created_at);
CREATE INDEX IF NOT EXISTS idx_offset_settlements_signoff
    ON offset_settlements(signoff_id, created_at);

CREATE TABLE IF NOT EXISTS offset_settlement_lines (
    line_id TEXT PRIMARY KEY,
    offset_id TEXT NOT NULL REFERENCES offset_settlements(offset_id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL REFERENCES fund_batches(batch_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    UNIQUE(offset_id, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_offset_lines_offset
    ON offset_settlement_lines(offset_id);
CREATE INDEX IF NOT EXISTS idx_offset_lines_batch
    ON offset_settlement_lines(batch_id);

CREATE TABLE IF NOT EXISTS recovery_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor_org TEXT,
    ref_no TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_events_type
    ON recovery_events(event_type, seq);
"""


class Storage:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first schema release to old DBs."""
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(fund_batches)")}
        if "offset_enabled" not in columns:
            self.conn.execute(
                "ALTER TABLE fund_batches ADD COLUMN offset_enabled "
                "INTEGER NOT NULL DEFAULT 0"
            )

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        """Hold the process lock for a consistent read-only calculation.

        The backend uses one SQLite connection and a re-entrant lock.  Taking
        the same lock for a trial prevents a concurrent write transaction from
        committing between recursive reads of one reference chain.
        """
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def state_revision(self) -> int:
        row = self._one("SELECT value FROM state_meta WHERE key='revision'")
        return int(row["value"]) if row else 0

    def next_revision(self, conn: sqlite3.Connection | None = None) -> int:
        assert conn is not None
        conn.execute("UPDATE state_meta SET value = value + 1 WHERE key='revision'")
        row = conn.execute("SELECT value FROM state_meta WHERE key='revision'").fetchone()
        return int(row["value"])

    # ------------------------------------------------------------------ orgs
    def create_org(self, org_id: str, name: str) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO orgs(org_id,name,created_at) VALUES(?,?,?)",
                (org_id, name, now),
            )
        return {"org_id": org_id, "name": name, "created_at": now}

    def get_org(self, org_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM orgs WHERE org_id=?", (org_id,))
        return dict(row) if row else None

    def list_orgs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM orgs ORDER BY org_id")]

    # ----------------------------------------------------------------- forms
    def create_form(self, org_id: str, form_key: str, name: str) -> dict[str, Any]:
        form_id = new_id("form")
        now = utc_now()
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO forms(form_id,org_id,form_key,name,created_at) VALUES(?,?,?,?,?)",
                (form_id, org_id, form_key, name, now),
            )
        return {"form_id": form_id, "org_id": org_id, "form_key": form_key, "name": name, "created_at": now}

    def get_form(self, org_id: str, form_key: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT * FROM forms WHERE org_id=? AND form_key=?", (org_id, form_key)
        )
        return dict(row) if row else None

    def get_form_by_id(self, form_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM forms WHERE form_id=?", (form_id,))
        return dict(row) if row else None

    def list_forms(self, org_id: str | None = None) -> list[dict[str, Any]]:
        if org_id:
            rows = self._all("SELECT * FROM forms WHERE org_id=? ORDER BY form_key", (org_id,))
        else:
            rows = self._all("SELECT * FROM forms ORDER BY org_id, form_key")
        return [dict(r) for r in rows]

    def latest_version_row(self, org_id: str, form_key: str) -> dict[str, Any] | None:
        row = self._one(
            """
            SELECT * FROM form_versions
            WHERE org_id=? AND form_key=? AND status='published'
            ORDER BY version_no DESC, rowid DESC LIMIT 1
            """,
            (org_id, form_key),
        )
        return dict(row) if row else None

    def get_version_row(self, version_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM form_versions WHERE version_id=?", (version_id,))
        return dict(row) if row else None

    def list_versions(self, org_id: str, form_key: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._all(
                """
                SELECT * FROM form_versions
                WHERE org_id=? AND form_key=? AND status='published'
                ORDER BY version_no DESC
                """,
                (org_id, form_key),
            )
        ]

    def get_version_view(self, version_id: str) -> dict[str, Any] | None:
        row = self.get_version_row(version_id)
        if not row:
            return None
        cells: dict[tuple[str, int], dict[str, Any]] = {}
        for c in self._all("SELECT * FROM cells WHERE version_id=?", (version_id,)):
            cell = dict(c)
            if cell["kind"] == "expression" and cell["expression_json"]:
                cell["expression"] = json.loads(cell["expression_json"])
            cells[(cell["field"], int(cell["row_no"]))] = cell
        pins: dict[str, dict[str, Any]] = {}
        for p in self._all("SELECT * FROM version_ref_pins WHERE version_id=?", (version_id,)):
            pin = dict(p)
            pins[pin["ref_id"]] = pin
        row["cells"] = cells
        row["pins"] = pins
        return row

    # ---------------------------------------------------------------- batches
    def insert_batch(self, data: dict[str, Any], conn: sqlite3.Connection | None = None) -> None:
        sql = """
            INSERT INTO batches(
                batch_id, actor_org, org_id, form_id, base_version_id, payload_json,
                status, candidate_version_id, error_code, error_detail_json,
                state_revision, created_at, finished_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """
        params = (
            data["batch_id"],
            data["actor_org"],
            data["org_id"],
            data["form_id"],
            data.get("base_version_id"),
            json.dumps(data["payload"], ensure_ascii=False, sort_keys=True),
            data["status"],
            data.get("candidate_version_id"),
            data.get("error_code"),
            json.dumps(data.get("error_detail"), ensure_ascii=False, sort_keys=True)
            if data.get("error_detail") is not None
            else None,
            data["state_revision"],
            data["created_at"],
            data.get("finished_at"),
        )
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self.tx() as c:
                c.execute(sql, params)

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM batches WHERE batch_id=?", (batch_id,))
        if not row:
            return None
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        if item.get("error_detail_json"):
            item["error_detail"] = json.loads(item.pop("error_detail_json"))
        else:
            item.pop("error_detail_json", None)
        return item

    # ---------------------------------------------------------------- sharing
    def insert_sharing_event(
        self, event: dict[str, Any], conn: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        sql = """
            INSERT INTO sharing_events(
                seq, source_org, grantee_org, effect, form_key, version_id,
                field, start_row, end_row, reason, actor_org, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """
        params = (
            event["seq"],
            event["source_org"],
            event["grantee_org"],
            event["effect"],
            event.get("form_key"),
            event.get("version_id"),
            event.get("field"),
            event.get("start_row"),
            event.get("end_row"),
            event.get("reason"),
            event["actor_org"],
            event["created_at"],
        )
        if conn is not None:
            cur = conn.execute(sql, params)
            event_id = int(cur.lastrowid)
        else:
            with self.tx() as c:
                cur = c.execute(sql, params)
                event_id = int(cur.lastrowid)
        event["id"] = event_id
        return event

    def list_sharing_events(
        self, source_org: str | None = None, grantee_org: str | None = None
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if source_org:
            where.append("source_org=?")
            params.append(source_org)
        if grantee_org:
            where.append("grantee_org=?")
            params.append(grantee_org)
        sql = "SELECT * FROM sharing_events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT 500"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def find_latest_sharing_event(
        self,
        *,
        source_org: str,
        grantee_org: str,
        form_key: str | None,
        version_id: str,
        field: str,
        row: int,
    ) -> dict[str, Any] | None:
        """Return the newest sharing event whose scope covers one segment.

        The newest covering event wins.  This makes a later version-wide revoke
        override an older row grant, while a later narrow grant can restore one
        row without restoring the whole version.
        """
        sql = """
            SELECT * FROM sharing_events
            WHERE source_org = ?
              AND grantee_org IN (?, '*')
              AND (form_key IS NULL OR form_key = ?)
              AND (version_id IS NULL OR version_id = ?)
              AND (field IS NULL OR field = ?)
              AND (start_row IS NULL OR (start_row <= ? AND (end_row IS NULL OR end_row >= ?)))
            ORDER BY id DESC
            LIMIT 1
        """
        row = self._one(
            sql,
            (source_org, grantee_org, form_key, version_id, field, row, row),
        )
        return dict(row) if row else None

    # ----------------------------------------------------------------- tokens
    def insert_trial_token(self, token: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO trial_tokens(
                    token, actor_org, root_json, state_revision, result_json,
                    fingerprint, status, signoff_id, created_at, used_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    token["token"],
                    token["actor_org"],
                    json.dumps(token["root"], ensure_ascii=False, sort_keys=True),
                    token["state_revision"],
                    json.dumps(token["result"], ensure_ascii=False, sort_keys=True),
                    token["fingerprint"],
                    token.get("status", "active"),
                    token.get("signoff_id"),
                    token["created_at"],
                    token.get("used_at"),
                ),
            )

    def get_trial_token(self, token: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM trial_tokens WHERE token=?", (token,))
        if not row:
            return None
        item = dict(row)
        item["root"] = json.loads(item.pop("root_json"))
        item["result"] = json.loads(item.pop("result_json"))
        return item

    def consume_trial_token(self, conn: sqlite3.Connection, token: str, signoff_id: str, now: str) -> None:
        conn.execute(
            "UPDATE trial_tokens SET status='used', signoff_id=?, used_at=? WHERE token=?",
            (signoff_id, now, token),
        )

    # --------------------------------------------------------------- signoffs
    def insert_signoff(self, data: dict[str, Any], conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO signoffs(
                signoff_id, token, signer_org, root_json, amount, state_revision,
                fingerprint, evidence_json, idempotency_key, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                data["signoff_id"],
                data.get("token"),
                data["signer_org"],
                json.dumps(data["root"], ensure_ascii=False, sort_keys=True),
                data["amount"],
                data["state_revision"],
                data["fingerprint"],
                json.dumps(data["evidence"], ensure_ascii=False, sort_keys=True),
                data.get("idempotency_key"),
                data["created_at"],
            ),
        )

    def get_signoff(self, signoff_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM signoffs WHERE signoff_id=?", (signoff_id,))
        if not row:
            return None
        item = dict(row)
        item["root"] = json.loads(item.pop("root_json"))
        item["evidence"] = json.loads(item.pop("evidence_json"))
        return item

    def get_signoff_by_idempotency(self, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM signoffs WHERE idempotency_key=?", (key,))
        if not row:
            return None
        item = dict(row)
        item["root"] = json.loads(item.pop("root_json"))
        item["evidence"] = json.loads(item.pop("evidence_json"))
        return item

    # --------------------------------------------------------- disbursement
    def get_fund_batch(self, batch_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM fund_batches WHERE batch_id=?", (batch_id,))
        if not row:
            return None
        item = dict(row)
        item["scope"] = json.loads(item.pop("scope_json"))
        return item

    def list_fund_batches(self) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM fund_batches ORDER BY created_at, batch_id")
        result = []
        for row in rows:
            item = dict(row)
            item["scope"] = json.loads(item.pop("scope_json"))
            result.append(item)
        return result

    def list_fund_batch_adjustments(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        if batch_id:
            rows = self._all(
                "SELECT * FROM fund_batch_adjustments WHERE batch_id=? ORDER BY created_at, rowid",
                (batch_id,),
            )
        else:
            rows = self._all("SELECT * FROM fund_batch_adjustments ORDER BY created_at, rowid")
        result = []
        for row in rows:
            item = dict(row)
            item["previous_scope"] = json.loads(item.pop("previous_scope_json"))
            item["new_scope"] = json.loads(item.pop("new_scope_json"))
            result.append(item)
        return result

    def get_disbursement_request(self, request_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM disbursement_requests WHERE request_id=?", (request_id,))
        return dict(row) if row else None

    def list_disbursement_requests(self, *, status: str | None = None, payee_org: str | None = None) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status=?")
            params.append(status)
        if payee_org:
            where.append("payee_org=?")
            params.append(payee_org)
        sql = "SELECT * FROM disbursement_requests"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, rowid"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def list_pending_allocations(self, *, request_id: str | None = None, batch_id: str | None = None) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if request_id:
            where.append("request_id=?")
            params.append(request_id)
        if batch_id:
            where.append("batch_id=?")
            params.append(batch_id)
        sql = "SELECT * FROM pending_allocations"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, rowid"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def get_bank_instruction(self, instruction_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bank_instructions WHERE instruction_id=?", (instruction_id,))
        if not row:
            return None
        item = dict(row)
        item["lines"] = self.list_instruction_lines(instruction_id)
        return item

    def list_bank_instructions(self, *, request_id: str | None = None) -> list[dict[str, Any]]:
        if request_id:
            rows = self._all(
                """
                SELECT DISTINCT i.instruction_id
                FROM bank_instructions i
                JOIN bank_instruction_lines l ON l.instruction_id=i.instruction_id
                WHERE l.request_id=?
                ORDER BY i.created_at, i.instruction_id
                """,
                (request_id,),
            )
        else:
            rows = self._all("SELECT instruction_id FROM bank_instructions ORDER BY created_at, instruction_id")
        return [self.get_bank_instruction(r["instruction_id"]) for r in rows]

    def list_instruction_lines(self, instruction_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._all(
                "SELECT * FROM bank_instruction_lines WHERE instruction_id=? ORDER BY line_no",
                (instruction_id,),
            )
        ]

    def get_instruction_line(self, line_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bank_instruction_lines WHERE line_id=?", (line_id,))
        return dict(row) if row else None

    def list_all_instruction_lines(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        if batch_id:
            rows = self._all(
                "SELECT * FROM bank_instruction_lines WHERE batch_id=? ORDER BY instruction_id, line_no",
                (batch_id,),
            )
        else:
            rows = self._all("SELECT * FROM bank_instruction_lines ORDER BY instruction_id, line_no")
        return [dict(r) for r in rows]

    def list_bank_receipts(
        self, *, instruction_id: str | None = None, request_id: str | None = None, line_id: str | None = None
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if instruction_id:
            where.append("instruction_id=?")
            params.append(instruction_id)
        if request_id:
            where.append("request_id=?")
            params.append(request_id)
        if line_id:
            where.append("line_id=?")
            params.append(line_id)
        sql = "SELECT * FROM bank_receipts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq"
        result = []
        for row in self._all(sql, tuple(params)):
            item = dict(row)
            item["result"] = json.loads(item.pop("result_json"))
            result.append(item)
        return result

    def get_bank_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bank_receipts WHERE receipt_no=?", (receipt_no,))
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        return item

    def get_operation(self, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM disbursement_operations WHERE operation_key=?", (key,))
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        return item

    def list_signoffs(self, signer_org: str | None = None) -> list[dict[str, Any]]:
        if signer_org:
            rows = self._all(
                "SELECT * FROM signoffs WHERE signer_org=? ORDER BY created_at DESC LIMIT 200",
                (signer_org,),
            )
        else:
            rows = self._all("SELECT * FROM signoffs ORDER BY created_at DESC LIMIT 200")
        result = []
        for row in rows:
            item = dict(row)
            item["root"] = json.loads(item.pop("root_json"))
            item.pop("evidence_json", None)
            result.append(item)
        return result

    # --------------------------------------------------------- reconciliation
    def next_reconciliation_event(
        self, conn: sqlite3.Connection, event_type: str, actor_org: str | None, payload: dict[str, Any], now: str
    ) -> int:
        """Append one reconciliation-history event; its id is the global order."""
        cur = conn.execute(
            """
            INSERT INTO reconciliation_events(event_type, actor_org, payload_json, created_at)
            VALUES(?,?,?,?)
            """,
            (
                event_type,
                actor_org,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        return int(cur.lastrowid)

    def list_reconciliation_events(self) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM reconciliation_events ORDER BY seq")
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def peek_reconciliation_event_seq(self) -> int:
        row = self._one("SELECT COALESCE(MAX(seq), 0) AS seq FROM reconciliation_events")
        return int(row["seq"]) if row else 0

    def get_expenditure_ticket(self, ticket_no: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM expenditure_tickets WHERE ticket_no=?", (ticket_no,))
        return dict(row) if row else None

    def list_expenditure_tickets(self, org_id: str | None = None) -> list[dict[str, Any]]:
        if org_id:
            rows = self._all(
                "SELECT * FROM expenditure_tickets WHERE org_id=? ORDER BY created_at, rowid",
                (org_id,),
            )
        else:
            rows = self._all("SELECT * FROM expenditure_tickets ORDER BY created_at, rowid")
        return [dict(r) for r in rows]

    def list_expenditure_ticket_corrections(self, ticket_no: str | None = None) -> list[dict[str, Any]]:
        if ticket_no:
            rows = self._all(
                "SELECT * FROM expenditure_ticket_corrections WHERE ticket_no=? ORDER BY event_seq, rowid",
                (ticket_no,),
            )
        else:
            rows = self._all(
                "SELECT * FROM expenditure_ticket_corrections ORDER BY event_seq, rowid"
            )
        return [dict(r) for r in rows]

    def get_expenditure_reconciliation(self, reconciliation_id: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT * FROM expenditure_reconciliations WHERE reconciliation_id=?",
            (reconciliation_id,),
        )
        return dict(row) if row else None

    def list_expenditure_reconciliations(
        self, *, org_id: str | None = None, status: str | None = None, signoff_id: str | None = None
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if org_id:
            where.append("org_id=?")
            params.append(org_id)
        if status:
            where.append("status=?")
            params.append(status)
        if signoff_id:
            where.append("signoff_id=?")
            params.append(signoff_id)
        sql = "SELECT * FROM expenditure_reconciliations"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, rowid"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def list_expenditure_reconciliation_lines(
        self,
        *,
        reconciliation_id: str | None = None,
        detail_side: str | None = None,
        reference_no: str | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if reconciliation_id:
            where.append("reconciliation_id=?")
            params.append(reconciliation_id)
        if detail_side:
            where.append("detail_side=?")
            params.append(detail_side)
        if reference_no:
            where.append("reference_no=?")
            params.append(reference_no)
        sql = "SELECT * FROM expenditure_reconciliation_lines"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY reconciliation_id, detail_side, line_no"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def list_expenditure_reductions(
        self, *, reconciliation_id: str | None = None
    ) -> list[dict[str, Any]]:
        if reconciliation_id:
            rows = self._all(
                "SELECT * FROM expenditure_reductions WHERE reconciliation_id=? ORDER BY event_seq, rowid",
                (reconciliation_id,),
            )
        else:
            rows = self._all("SELECT * FROM expenditure_reductions ORDER BY event_seq, rowid")
        result = []
        for row in rows:
            item = dict(row)
            item["cause"] = json.loads(item.pop("cause_json"))
            result.append(item)
        return result

    def list_expenditure_reduction_lines(self, reduction_id: str | None = None) -> list[dict[str, Any]]:
        if reduction_id:
            rows = self._all(
                "SELECT * FROM expenditure_reduction_lines WHERE reduction_id=? ORDER BY id",
                (reduction_id,),
            )
        else:
            rows = self._all("SELECT * FROM expenditure_reduction_lines ORDER BY id")
        return [dict(r) for r in rows]

    def get_reconciliation_operation(self, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM disbursement_operations WHERE operation_key=?", (key,))
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        return item

    # ------------------------------------------------------------- recovery
    def get_recovery_order(self, recovery_no: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM recovery_orders WHERE recovery_no=?", (recovery_no,))
        return dict(row) if row else None

    def list_recovery_orders(self, debtor_org: str | None = None) -> list[dict[str, Any]]:
        if debtor_org:
            rows = self._all(
                "SELECT * FROM recovery_orders WHERE debtor_org=? ORDER BY created_at, rowid",
                (debtor_org,),
            )
        else:
            rows = self._all("SELECT * FROM recovery_orders ORDER BY created_at, rowid")
        return [dict(r) for r in rows]

    def get_recovery_payment(self, receipt_no: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM recovery_payments WHERE receipt_no=?", (receipt_no,))
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        return item

    def list_recovery_payments(self, recovery_no: str | None = None) -> list[dict[str, Any]]:
        if recovery_no:
            rows = self._all(
                "SELECT * FROM recovery_payments WHERE recovery_no=? ORDER BY rowid",
                (recovery_no,),
            )
        else:
            rows = self._all("SELECT * FROM recovery_payments ORDER BY rowid")
        result = []
        for row in rows:
            item = dict(row)
            item.pop("result_json", None)
            result.append(item)
        return result

    def get_offset_settlement(self, offset_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM offset_settlements WHERE offset_id=?", (offset_id,))
        return dict(row) if row else None

    def list_offset_settlements(
        self,
        *,
        request_id: str | None = None,
        recovery_no: str | None = None,
        signoff_id: str | None = None,
        debtor_org: str | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if request_id:
            where.append("request_id=?")
            params.append(request_id)
        if recovery_no:
            where.append("recovery_no=?")
            params.append(recovery_no)
        if signoff_id:
            where.append("signoff_id=?")
            params.append(signoff_id)
        if debtor_org:
            where.append("debtor_org=?")
            params.append(debtor_org)
        sql = "SELECT * FROM offset_settlements"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY event_seq, rowid"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def list_offset_settlement_lines(self, offset_id: str | None = None) -> list[dict[str, Any]]:
        if offset_id:
            rows = self._all(
                "SELECT * FROM offset_settlement_lines WHERE offset_id=? ORDER BY batch_id",
                (offset_id,),
            )
        else:
            rows = self._all(
                "SELECT * FROM offset_settlement_lines ORDER BY offset_id, batch_id"
            )
        return [dict(r) for r in rows]

    def sum_offset_settlement_lines(self, batch_id: str) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(amount_cents), 0) AS total "
            "FROM offset_settlement_lines WHERE batch_id=?",
            (batch_id,),
        )
        return int(row["total"]) if row else 0

    def next_recovery_event(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        actor_org: str | None,
        ref_no: str | None,
        payload: dict[str, Any],
        now: str,
    ) -> int:
        """Append one recovery-domain history event; its seq is the global order."""
        cur = conn.execute(
            """
            INSERT INTO recovery_events(event_type, actor_org, ref_no, payload_json, created_at)
            VALUES(?,?,?,?,?)
            """,
            (
                event_type,
                actor_org,
                ref_no,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        return int(cur.lastrowid)

    def list_recovery_events(self) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM recovery_events ORDER BY seq")
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result
