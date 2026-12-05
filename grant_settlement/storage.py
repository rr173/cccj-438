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
"""


class Storage:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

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
