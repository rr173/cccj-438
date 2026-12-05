"""Disbursement workflow: fund batches, payout requests, bank instructions, receipts.

The workflow reuses existing immutable sign-offs and the existing caller
identity headers.  The alliance's finance team operates as
``X-Actor-Role: admin``; an institution may read its own payout progress, while
fund-batch details and other institutions' requests are finance-only.

Accounting model (integer cents)
--------------------------------
A sign-off has an immutable signed amount.  Every non-cancelled request created
from it reserves that amount until it is rejected by the bank or explicitly
returned.  Thus for a sign-off::

    pending + bank-pending + net-paid <= signed amount

Rejections and returns reduce that commitment and free both the original fund
batch and the original sign-off for new requests.

A fund batch commits money in three ways:

* pending allocations (replaceable; the whole pending set is re-solved);
* sent instruction lines still awaiting a bank decision (immutable);
* net money paid (arrivals minus verified returns, immutable).

For a batch::

    balance = total - (unresolved sent lines) - (arrivals - returns)

Pending arrangements must fit inside ``balance``.  A batch's purpose scope is
only re-evaluated for the replaceable pending set; sent lines stay on their
original batch forever and are never re-assigned.

Concurrency
-----------
All writes run in one ``BEGIN IMMEDIATE`` transaction under the process write
lock, so concurrent acceptance, adjustments, sending and receipts linearize.
Operations with an ``idempotency_key`` persist their full result; replaying the
same key with the same payload returns it verbatim, while a different payload
for the same key returns ``409``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from typing import Any

from .allocation import (
    FundingError,
    allocate_with_forced,
    normalize_scope,
    parse_amount,
    solve_allocations,
)
from .audit import signoff_summary_for_actor
from .errors import ServiceError
from .storage import new_id, utc_now


def payload_fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _public_line(line: dict[str, Any]) -> dict[str, Any]:
    return {
        "line_id": line["line_id"],
        "line_no": int(line["line_no"]),
        "request_id": line["request_id"],
        "batch_id": line["batch_id"],
        "amount_cents": int(line["amount_cents"]),
        "status": line["status"],
    }


class DisbursementMixin:
    # ------------------------------------------------------------- identity
    def _finance_admin(self, actor: dict[str, str | None]) -> str:
        """Finance writes require an authenticated alliance administrator."""
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        if actor.get("role") != "admin":
            raise ServiceError(
                403,
                "FINANCE_ADMIN_REQUIRED",
                "disbursement writes are performed by alliance finance (role=admin)",
            )
        return org

    def _reader(self, actor: dict[str, str | None]) -> str:
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        return org

    @staticmethod
    def _is_finance(actor: dict[str, str | None]) -> bool:
        return (actor.get("role") or "member") == "admin"

    def _finance_only(self, actor: dict[str, str | None], message: str = "finance only") -> None:
        if not self._is_finance(actor):
            raise ServiceError(403, "FINANCE_ONLY", message)

    # -------------------------------------------------------- idempotency
    def _replay_or_conflict(
        self, key: str | None, kind: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        if not key:
            return None
        record = self.db.get_operation(key)
        if not record:
            return None
        if record["operation_kind"] != kind:
            raise ServiceError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "idempotency key was already used for a different kind of operation",
                {"existing_operation": record["operation_kind"]},
            )
        if record["payload_fingerprint"] != payload_fingerprint(payload):
            raise ServiceError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "idempotency key was already used with different content",
            )
        result = copy.deepcopy(record["result"])
        result["replayed"] = True
        return result

    def _record_operation(
        self,
        conn: sqlite3.Connection,
        key: str | None,
        kind: str,
        payload: dict[str, Any],
        result: dict[str, Any],
        now: str,
    ) -> None:
        if not key:
            return
        conn.execute(
            """
            INSERT INTO disbursement_operations(
                operation_key, operation_kind, payload_fingerprint, result_json, created_at
            ) VALUES(?,?,?,?,?)
            """,
            (
                key,
                kind,
                payload_fingerprint(payload),
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )

    # ------------------------------------------------------------ accounting
    def _receipt_totals(self, *, line_id: str | None = None, request_id: str | None = None, batch_id: str | None = None) -> dict[str, int]:
        totals = {"arrivals": 0, "rejections": 0, "returns": 0}
        for receipt in self.db.list_bank_receipts(
            instruction_id=None, request_id=request_id, line_id=line_id
        ):
            if batch_id is not None and receipt["batch_id"] != batch_id:
                continue
            amount = int(receipt["amount_cents"])
            if receipt["receipt_type"] == "arrival":
                totals["arrivals"] += amount
            elif receipt["receipt_type"] == "rejection":
                totals["rejections"] += amount
            else:
                totals["returns"] += amount
        return totals

    def _line_resolved(self, line_id: str) -> int:
        """Amount of a sent line settled by an arrival or a rejection.

        Returns deliberately do not re-open arrival capacity: the returned
        money is released to the batch for *new* requests, and the returned
        receipt row remains the audit trail.
        """
        totals = self._receipt_totals(line_id=line_id)
        return totals["arrivals"] + totals["rejections"]

    def _line_unconfirmed(self, line: dict[str, Any]) -> int:
        return max(0, int(line["amount_cents"]) - self._line_resolved(line["line_id"]))

    def _batch_unresolved(self, batch_id: str) -> int:
        """Bank-unresolved sent money for one batch."""
        unresolved = 0
        for line in self.db.list_all_instruction_lines(batch_id=batch_id):
            totals = self._receipt_totals(line_id=line["line_id"])
            unresolved += max(
                0,
                int(line["amount_cents"]) - totals["arrivals"] - totals["rejections"],
            )
        return unresolved

    def _batch_net_paid(self, batch_id: str) -> int:
        net = 0
        for receipt in self.db.list_bank_receipts():
            if receipt["batch_id"] != batch_id:
                continue
            amount = int(receipt["amount_cents"])
            if receipt["receipt_type"] == "arrival":
                net += amount
            elif receipt["receipt_type"] == "return":
                net -= amount
        return net

    def _batch_offset_total(self, batch_id: str) -> int:
        """Grant money permanently consumed by confirmed recovery offsets."""
        return self.db.sum_offset_settlement_lines(batch_id)

    def _batch_balance(self, batch_id: str, total_cents: int | None = None) -> int:
        total = (
            total_cents
            if total_cents is not None
            else int(self.db.get_fund_batch(batch_id)["total_cents"])
        )
        # Confirmed offsets are immediate, irreversible consumption exactly
        # like net paid money; bank rejections/returns never touch them.
        return (
            total
            - self._batch_unresolved(batch_id)
            - self._batch_net_paid(batch_id)
            - self._batch_offset_total(batch_id)
        )

    def _request_buckets(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        for request in self.db.list_disbursement_requests():
            result[request["request_id"]] = {
                "pending": 0,
                "sent": 0,
                "arrived": 0,
                "rejected": 0,
                "returned": 0,
            }
        for allocation in self.db.list_pending_allocations():
            result.setdefault(
                allocation["request_id"], {"pending": 0, "sent": 0, "arrived": 0, "rejected": 0, "returned": 0}
            )["pending"] += int(allocation["amount_cents"])
        for line in self.db.list_all_instruction_lines():
            result.setdefault(
                line["request_id"], {"pending": 0, "sent": 0, "arrived": 0, "rejected": 0, "returned": 0}
            )["sent"] += int(line["amount_cents"])
        for receipt in self.db.list_bank_receipts():
            bucket = result.setdefault(
                receipt["request_id"],
                {"pending": 0, "sent": 0, "arrived": 0, "rejected": 0, "returned": 0},
            )
            amount = int(receipt["amount_cents"])
            if receipt["receipt_type"] == "arrival":
                bucket["arrived"] += amount
            elif receipt["receipt_type"] == "rejection":
                bucket["rejected"] += amount
            elif receipt["receipt_type"] == "return":
                bucket["returned"] += amount
        return result

    def _signoff_committed(self, signoff_id: str) -> int:
        committed = 0
        for request in self.db.list_disbursement_requests():
            if request["signoff_id"] != signoff_id or request["status"] == "cancelled":
                continue
            totals = self._receipt_totals(request_id=request["request_id"])
            committed += (
                int(request["amount_cents"])
                - totals["rejections"]
                - totals["returns"]
            )
        return max(0, committed)

    # ----------------------------------------------------------- fund batch
    def create_fund_batch(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        self._finance_admin(actor)
        try:
            total = parse_amount(payload.get("total_cents"), field="total_cents")
            scope = normalize_scope(payload.get("scope"))
        except ValueError as exc:
            raise ServiceError(400, "INVALID_FUND_BATCH", str(exc)) from exc
        offset_enabled = payload.get("offset_enabled", False)
        if not isinstance(offset_enabled, bool):
            raise ServiceError(
                400, "INVALID_FUND_BATCH", "offset_enabled must be a JSON boolean"
            )

        batch_id = payload.get("batch_id") or new_id("fb")
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise ServiceError(400, "INVALID_FUND_BATCH", "batch_id must be a non-empty string")
        batch_id = batch_id.strip()

        key = payload.get("idempotency_key")
        normalized = {
            "batch_id": batch_id,
            "total_cents": total,
            "scope": scope,
            "offset_enabled": offset_enabled,
        }
        replay = self._replay_or_conflict(key, "create_fund_batch", normalized)
        if replay is not None:
            return replay
        if self.db.get_fund_batch(batch_id):
            raise ServiceError(409, "FUND_BATCH_EXISTS", "fund batch id already exists")

        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "create_fund_batch", normalized)
            if recheck is not None:
                return recheck
            if conn.execute(
                "SELECT 1 FROM fund_batches WHERE batch_id=?", (batch_id,)
            ).fetchone():
                raise ServiceError(409, "FUND_BATCH_EXISTS", "fund batch id already exists")
            conn.execute(
                """
                INSERT INTO fund_batches(
                    batch_id, total_cents, scope_json, offset_enabled, status,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    batch_id,
                    total,
                    json.dumps(scope, ensure_ascii=False, sort_keys=True),
                    1 if offset_enabled else 0,
                    "active",
                    now,
                    now,
                ),
            )
            self._rearrange_pending(conn, now)
            result = {
                "fund_batch": self._fund_batch_view(self.db.get_fund_batch(batch_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "create_fund_batch", normalized, result, now)
        return result

    def adjust_fund_batch(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        self._finance_admin(actor)
        batch_id = payload.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            raise ServiceError(400, "INVALID_FUND_BATCH", "batch_id is required")
        has_total = "total_cents" in payload
        has_scope = payload.get("scope") is not None
        if not has_total and not has_scope:
            raise ServiceError(400, "INVALID_ADJUSTMENT", "provide total_cents and/or scope")
        try:
            new_total = (
                parse_amount(payload["total_cents"], field="total_cents")
                if has_total
                else None
            )
            new_scope = normalize_scope(payload["scope"]) if has_scope else None
        except ValueError as exc:
            raise ServiceError(400, "INVALID_ADJUSTMENT", str(exc)) from exc

        key = payload.get("idempotency_key")
        normalized = {
            "batch_id": batch_id,
            "total_cents": new_total,
            "scope": new_scope,
        }
        replay = self._replay_or_conflict(key, "adjust_fund_batch", normalized)
        if replay is not None:
            return replay
        if not self.db.get_fund_batch(batch_id):
            raise ServiceError(404, "FUND_BATCH_NOT_FOUND", "fund batch does not exist")

        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "adjust_fund_batch", normalized)
            if recheck is not None:
                return recheck
            current = self.db.get_fund_batch(batch_id)
            if not current:
                raise ServiceError(404, "FUND_BATCH_NOT_FOUND", "fund batch does not exist")
            target_total = new_total if new_total is not None else int(current["total_cents"])
            target_scope = new_scope if new_scope is not None else current["scope"]

            # Outstanding bank money, net paid and confirmed offsets must all
            # stay backed.  Offset consumption is permanent even if the batch
            # scope or total is later adjusted.
            outstanding = self._batch_unresolved(batch_id)
            net_paid = self._batch_net_paid(batch_id)
            offset_total = self._batch_offset_total(batch_id)
            minimum = outstanding + net_paid + offset_total
            if target_total < minimum:
                raise ServiceError(
                    409,
                    "BATCH_TOTAL_BELOW_COMMITMENTS",
                    "the new total is below this batch's bank-unresolved plus net-paid "
                    "plus offset amount",
                    {
                        "batch_id": batch_id,
                        "bank_unresolved_cents": outstanding,
                        "net_paid_cents": net_paid,
                        "offset_cents": offset_total,
                        "minimum_total_cents": minimum,
                    },
                )

            # Re-solve every pending request against the prospective batch,
            # not only those currently funded by it: narrowing a scope can
            # strand a request that had been relying on this batch.
            pending = self.db.list_disbursement_requests(status="pending")
            try:
                allocations = self._solve_pending(
                    pending,
                    batch_override={batch_id: {"total_cents": target_total, "scope": target_scope}},
                )
            except ServiceError as exc:
                raise ServiceError(
                    409,
                    "ADJUSTMENT_BREAKS_PENDING_REQUESTS",
                    "the adjustment would leave pending requests unfunded",
                    dict(exc.details, causing_code=exc.code),
                ) from exc

            now = utc_now()
            self._replace_pending_allocations(conn, allocations, pending, now)
            conn.execute(
                "UPDATE fund_batches SET total_cents=?, scope_json=?, updated_at=? WHERE batch_id=?",
                (
                    target_total,
                    json.dumps(target_scope, ensure_ascii=False, sort_keys=True),
                    now,
                    batch_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO fund_batch_adjustments(
                    adjustment_id, batch_id, previous_total_cents, new_total_cents,
                    previous_scope_json, new_scope_json, operation_key, actor_org, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    new_id("fba"),
                    batch_id,
                    int(current["total_cents"]),
                    target_total,
                    json.dumps(current["scope"], ensure_ascii=False, sort_keys=True),
                    json.dumps(target_scope, ensure_ascii=False, sort_keys=True),
                    key,
                    actor["org"],
                    now,
                ),
            )
            result = {
                "fund_batch": self._fund_batch_view(self.db.get_fund_batch(batch_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "adjust_fund_batch", normalized, result, now)
        return result

    def _solve_pending(
        self,
        pending: list[dict[str, Any]],
        *,
        batch_override: dict[str, dict[str, Any]] | None = None,
        supply_deduction: dict[str, int] | None = None,
        forced: dict[str, dict[str, int]] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Solve allocations for the pending set without touching storage."""
        override = batch_override or {}
        deduction = supply_deduction or {}
        batches: dict[str, dict[str, Any]] = {}
        for batch in self.db.list_fund_batches():
            chosen = override.get(batch["batch_id"], {})
            total = int(chosen.get("total_cents", batch["total_cents"]))
            scope = chosen.get("scope", batch["scope"])
            # Single-batch supply must stay under the batch's net balance after
            # its bank-unresolved, net-paid and confirmed offset amounts; a
            # deduction reduces the replaceable headroom only.
            supply = (
                int(total)
                - self._batch_unresolved(batch["batch_id"])
                - self._batch_net_paid(batch["batch_id"])
                - self._batch_offset_total(batch["batch_id"])
            )
            supply -= int(deduction.get(batch["batch_id"], 0))
            batches[batch["batch_id"]] = {"supply_cents": supply, "scope": scope}
        # The batch balance already contains the headroom occupied by the
        # replaceable pending allocations we are about to rewrite, so it is
        # exactly the capacity the fresh solve may use.  Sent lines and net
        # paid money are excluded from the balance and stay untouched.
        requests = [
            {
                "request_id": item["request_id"],
                "payee_org": item["payee_org"],
                "purpose": item["purpose"],
                "amount_cents": int(item["amount_cents"]),
            }
            for item in pending
        ]
        try:
            if forced is not None:
                return allocate_with_forced(requests, batches, forced)
            return solve_allocations(requests, batches)
        except FundingError as exc:
            raise ServiceError(409, exc.code, exc.message, exc.details) from exc

    def _replace_pending_allocations(
        self,
        conn: sqlite3.Connection,
        allocations: dict[str, dict[str, int]],
        pending: list[dict[str, Any]],
        now: str,
    ) -> None:
        pending_ids = [item["request_id"] for item in pending]
        if pending_ids:
            placeholders = ",".join("?" for _ in pending_ids)
            conn.execute(
                f"DELETE FROM pending_allocations WHERE request_id IN ({placeholders})",
                tuple(pending_ids),
            )
        for request_id in sorted(pending_ids):
            for batch_id, amount in sorted(allocations.get(request_id, {}).items()):
                if amount <= 0:
                    continue
                conn.execute(
                    """
                    INSERT INTO pending_allocations(
                        allocation_id, request_id, batch_id, amount_cents, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (new_id("alloc"), request_id, batch_id, int(amount), now, now),
                )

    def _recheck_replay_in_tx(
        self, conn: sqlite3.Connection, key: str | None, kind: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Serializable replay check: another thread may have committed first."""
        if not key:
            return None
        row = conn.execute(
            "SELECT operation_kind, payload_fingerprint, result_json "
            "FROM disbursement_operations WHERE operation_key=?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if row["operation_kind"] != kind:
            raise ServiceError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "idempotency key was already used for a different kind of operation",
                {"existing_operation": row["operation_kind"]},
            )
        if row["payload_fingerprint"] != payload_fingerprint(payload):
            raise ServiceError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "idempotency key was already used with different content",
            )
        result = copy.deepcopy(json.loads(row["result_json"]))
        result["replayed"] = True
        return result

    def _rearrange_pending(self, conn: sqlite3.Connection, now: str) -> None:
        pending = self.db.list_disbursement_requests(status="pending")
        if not pending:
            return
        allocations = self._solve_pending(pending)
        self._replace_pending_allocations(conn, allocations, pending, now)

    # ------------------------------------------------------ payout requests
    def create_disbursement_request(
        self, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._finance_admin(actor)
        signoff_id = payload.get("signoff_id")
        if not isinstance(signoff_id, str) or not signoff_id:
            raise ServiceError(400, "INVALID_REQUEST", "signoff_id is required")
        purpose = payload.get("purpose")
        if not isinstance(purpose, str) or not purpose.strip():
            raise ServiceError(400, "INVALID_REQUEST", "purpose is required")
        purpose = purpose.strip()
        try:
            amount = parse_amount(payload.get("amount_cents"), field="amount_cents")
        except ValueError as exc:
            raise ServiceError(400, "INVALID_REQUEST", str(exc)) from exc
        signoff = self.db.get_signoff(signoff_id)
        if not signoff:
            raise ServiceError(404, "SIGNOFF_NOT_FOUND", "sign-off does not exist")
        if int(signoff["amount"]) <= 0:
            raise ServiceError(
                409,
                "SIGNOFF_NOT_POSITIVE",
                "a payout request requires a sign-off with a positive signed amount",
                {"signoff_id": signoff_id, "signed_amount_cents": int(signoff["amount"])},
            )
        payee_org = signoff["signer_org"]

        key = payload.get("idempotency_key")
        normalized = {"signoff_id": signoff_id, "purpose": purpose, "amount_cents": amount}
        replay = self._replay_or_conflict(key, "create_disbursement_request", normalized)
        if replay is not None:
            return replay

        now = utc_now()
        request_id = new_id("dreq")
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "create_disbursement_request", normalized)
            if recheck is not None:
                return recheck
            committed = self._signoff_committed(signoff_id)
            signed_amount = int(signoff["amount"])
            if committed + amount > signed_amount:
                raise ServiceError(
                    409,
                    "SIGNOFF_EXCEEDED",
                    "pending, bank-unresolved and net-paid amounts would exceed the signed amount",
                    {
                        "signoff_id": signoff_id,
                        "signed_amount_cents": signed_amount,
                        "committed_cents": committed,
                        "requested_cents": amount,
                        "remaining_applyable_cents": max(0, signed_amount - committed),
                    },
                )
            conn.execute(
                """
                INSERT INTO disbursement_requests(
                    request_id, signoff_id, payee_org, purpose, amount_cents, status,
                    instruction_id, operation_key, created_at, updated_at, cancelled_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    request_id,
                    signoff_id,
                    payee_org,
                    purpose,
                    amount,
                    "pending",
                    None,
                    key,
                    now,
                    now,
                    None,
                ),
            )
            # Re-solving the whole pending set may move earlier requests onto
            # other allowed batches; storage is rewritten atomically.
            self._rearrange_pending(conn, now)
            result = {
                "request": self._request_view(self.db.get_disbursement_request(request_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "create_disbursement_request", normalized, result, now)
        return result

    def cancel_disbursement_request(
        self, request_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._finance_admin(actor)
        key = payload.get("idempotency_key")
        normalized = {"request_id": request_id}
        replay = self._replay_or_conflict(key, "cancel_disbursement_request", normalized)
        if replay is not None:
            return replay
        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "cancel_disbursement_request", normalized)
            if recheck is not None:
                return recheck
            request = self.db.get_disbursement_request(request_id)
            if not request:
                raise ServiceError(404, "REQUEST_NOT_FOUND", "disbursement request does not exist")
            if request["status"] != "pending":
                raise ServiceError(
                    409,
                    "REQUEST_NOT_PENDING",
                    "only pending requests can be cancelled",
                    {"status": request["status"]},
                )
            conn.execute(
                """
                UPDATE disbursement_requests
                SET status='cancelled', cancelled_at=?, updated_at=?
                WHERE request_id=?
                """,
                (now, now, request_id),
            )
            conn.execute("DELETE FROM pending_allocations WHERE request_id=?", (request_id,))
            self._rearrange_pending(conn, now)
            result = {
                "request": self._request_view(self.db.get_disbursement_request(request_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "cancel_disbursement_request", normalized, result, now)
        return result

    def arrange_disbursement_request(
        self, request_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        """Replace a pending request's fund batches before sending."""
        self._finance_admin(actor)
        raw = payload.get("allocations")
        if not isinstance(raw, list) or not raw:
            raise ServiceError(400, "INVALID_ALLOCATIONS", "allocations must be a non-empty list")
        forced: dict[str, int] = {}
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise ServiceError(400, "INVALID_ALLOCATIONS", f"allocation {index} must be an object")
            batch_id = entry.get("batch_id")
            if not isinstance(batch_id, str) or not batch_id:
                raise ServiceError(400, "INVALID_ALLOCATIONS", f"allocation {index} requires batch_id")
            try:
                amount = parse_amount(entry.get("amount_cents"), field="amount_cents")
            except ValueError as exc:
                raise ServiceError(400, "INVALID_ALLOCATIONS", str(exc)) from exc
            forced[batch_id] = forced.get(batch_id, 0) + amount
        key = payload.get("idempotency_key")
        normalized = {"request_id": request_id, "allocations": forced}
        replay = self._replay_or_conflict(key, "arrange_disbursement_request", normalized)
        if replay is not None:
            return replay

        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "arrange_disbursement_request", normalized)
            if recheck is not None:
                return recheck
            request = self.db.get_disbursement_request(request_id)
            if not request:
                raise ServiceError(404, "REQUEST_NOT_FOUND", "disbursement request does not exist")
            if request["status"] != "pending":
                raise ServiceError(
                    409,
                    "REQUEST_NOT_PENDING",
                    "only pending requests can be re-arranged before sending",
                    {"status": request["status"]},
                )
            if sum(forced.values()) != int(request["amount_cents"]):
                raise ServiceError(
                    400,
                    "ALLOCATION_TOTAL_MISMATCH",
                    "the chosen allocations must sum to the request amount exactly",
                    {"request_amount_cents": int(request["amount_cents"])},
                )
            for batch_id in forced:
                if not self.db.get_fund_batch(batch_id):
                    raise ServiceError(404, "FUND_BATCH_NOT_FOUND", f"fund batch {batch_id} does not exist")
            pending = self.db.list_disbursement_requests(status="pending")
            try:
                allocations = self._solve_pending(pending, forced={request_id: forced})
            except ServiceError as exc:
                raise ServiceError(
                    409,
                    "ALLOCATION_REJECTED",
                    "the requested batch swap would make the pending set unpayable",
                    dict(exc.details, causing_code=exc.code),
                ) from exc
            self._replace_pending_allocations(conn, allocations, pending, now)
            result = {
                "request": self._request_view(self.db.get_disbursement_request(request_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "arrange_disbursement_request", normalized, result, now)
        return result

    # ---------------------------------------------------------- instructions
    def create_bank_instruction(
        self, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        """Freeze selected pending requests into a bank instruction."""
        self._finance_admin(actor)
        ids = payload.get("request_ids")
        if not isinstance(ids, list) or not ids:
            raise ServiceError(400, "INVALID_INSTRUCTION", "request_ids must be a non-empty list")
        cleaned: list[str] = []
        for value in ids:
            if not isinstance(value, str) or not value:
                raise ServiceError(400, "INVALID_INSTRUCTION", "request_ids entries must be strings")
            if value not in cleaned:
                cleaned.append(value)
        key = payload.get("idempotency_key")
        normalized = {"request_ids": cleaned}
        replay = self._replay_or_conflict(key, "create_bank_instruction", normalized)
        if replay is not None:
            return replay

        now = utc_now()
        instruction_id = new_id("bi")
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(
                conn, key, "create_bank_instruction", normalized
            )
            if recheck is not None:
                return recheck
            allocations_by_request: dict[str, dict[str, int]] = {}
            for row in self.db.list_pending_allocations():
                allocations_by_request.setdefault(row["request_id"], {})[row["batch_id"]] = int(
                    row["amount_cents"]
                )
            requests = []
            for request_id in cleaned:
                request = self.db.get_disbursement_request(request_id)
                if not request:
                    raise ServiceError(
                        404, "REQUEST_NOT_FOUND", f"disbursement request {request_id} does not exist"
                    )
                if request["status"] != "pending":
                    raise ServiceError(
                        409,
                        "REQUEST_NOT_PENDING",
                        "only pending requests can be sent",
                        {"request_id": request_id, "status": request["status"]},
                    )
                requests.append(request)

            # Validate per-batch totals, not just per-line amounts: two lines
            # of one instruction may share a batch.
            per_batch: dict[str, int] = {}
            for request in requests:
                request_id = request["request_id"]
                chosen = allocations_by_request.get(request_id, {})
                if sum(chosen.values()) != int(request["amount_cents"]):
                    raise ServiceError(
                        409,
                        "REQUEST_NOT_FULLY_ALLOCATED",
                        "a pending request has no complete fund allocation",
                        {"request_id": request_id},
                    )
                for batch_id, amount in chosen.items():
                    batch = self.db.get_fund_batch(batch_id)
                    if not batch:
                        raise ServiceError(
                            404, "FUND_BATCH_NOT_FOUND", f"fund batch {batch_id} does not exist"
                        )
                    if (request["payee_org"], request["purpose"]) not in {
                        (entry["org_id"], entry["purpose"]) for entry in batch["scope"]
                    }:
                        raise ServiceError(
                            409,
                            "PURPOSE_NOT_ALLOWED",
                            "the request's organization/purpose is not allowed by its fund batch",
                            {"request_id": request_id, "batch_id": batch_id},
                        )
                    per_batch[batch_id] = per_batch.get(batch_id, 0) + amount
            for batch_id, amount in per_batch.items():
                if amount > self._batch_balance(batch_id):
                    raise ServiceError(
                        409,
                        "INSUFFICIENT_BATCH_BALANCE",
                        "the fund batch cannot cover its share of the instruction",
                        {"batch_id": batch_id, "instruction_share_cents": amount},
                    )

            # Sending a subset still leaves the rest of the pending set
            # fundable against the reduced supplies.
            remaining = [
                item
                for item in self.db.list_disbursement_requests(status="pending")
                if item["request_id"] not in set(cleaned)
            ]
            if remaining:
                try:
                    self._solve_pending(remaining, supply_deduction=per_batch)
                except ServiceError as exc:
                    raise ServiceError(
                        409,
                        "REMAINING_PENDING_UNFUNDABLE",
                        "sending this selection would leave other pending requests unfundable",
                        dict(exc.details, causing_code=exc.code),
                    ) from exc

            conn.execute(
                """
                INSERT INTO bank_instructions(
                    instruction_id, status, operation_key, actor_org, created_at, sent_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (instruction_id, "sent", key, actor["org"], now, now),
            )
            line_no = 0
            for request in requests:
                request_id = request["request_id"]
                for batch_id, amount in sorted(allocations_by_request.get(request_id, {}).items()):
                    if amount <= 0:
                        continue
                    line_no += 1
                    conn.execute(
                        """
                        INSERT INTO bank_instruction_lines(
                            line_id, instruction_id, line_no, request_id, batch_id,
                            amount_cents, status, created_at
                        ) VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (new_id("bil"), instruction_id, line_no, request_id, batch_id, amount, "open", now),
                    )
                conn.execute(
                    """
                    UPDATE disbursement_requests
                    SET status='sent', instruction_id=?, updated_at=?
                    WHERE request_id=?
                    """,
                    (instruction_id, now, request_id),
                )
                conn.execute("DELETE FROM pending_allocations WHERE request_id=?", (request_id,))
            self._rearrange_pending(conn, now)
            result = {
                "instruction": self._instruction_view(self.db.get_bank_instruction(instruction_id)),
                "replayed": False,
            }
            self._record_operation(conn, key, "create_bank_instruction", normalized, result, now)
        return result

    # -------------------------------------------------------------- receipts
    def record_bank_receipt(
        self, instruction_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._finance_admin(actor)
        receipt_no = payload.get("receipt_no")
        if not isinstance(receipt_no, str) or not receipt_no.strip():
            raise ServiceError(400, "INVALID_RECEIPT", "receipt_no is required")
        receipt_no = receipt_no.strip()
        receipt_type = payload.get("receipt_type", "arrival")
        if receipt_type not in ("arrival", "rejection", "return"):
            raise ServiceError(400, "INVALID_RECEIPT", "receipt_type must be arrival, rejection or return")
        line_id = payload.get("line_id")
        if not isinstance(line_id, str) or not line_id:
            raise ServiceError(400, "INVALID_RECEIPT", "line_id is required")
        try:
            amount = parse_amount(payload.get("amount_cents"), field="amount_cents")
        except ValueError as exc:
            raise ServiceError(400, "INVALID_RECEIPT", str(exc)) from exc
        referenced_receipt_no = None
        if receipt_type == "return":
            referenced_receipt_no = payload.get("referenced_receipt_no")
            if not isinstance(referenced_receipt_no, str) or not referenced_receipt_no.strip():
                raise ServiceError(
                    400,
                    "INVALID_RECEIPT",
                    "a return receipt requires referenced_receipt_no",
                )
            referenced_receipt_no = referenced_receipt_no.strip()

        normalized = {
            "instruction_id": instruction_id,
            "line_id": line_id,
            "receipt_no": receipt_no,
            "receipt_type": receipt_type,
            "amount_cents": amount,
            "referenced_receipt_no": referenced_receipt_no,
        }
        # Receipt numbers are the natural idempotency key.
        existing = self.db.get_bank_receipt(receipt_no)
        if existing:
            if existing["payload_fingerprint"] != payload_fingerprint(normalized):
                raise ServiceError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "receipt_no was already used with different content",
                    {"receipt_no": receipt_no},
                )
            result = copy.deepcopy(existing["result"])
            result["replayed"] = True
            return result

        now = utc_now()
        with self.db.tx() as conn:
            duplicate = conn.execute(
                "SELECT payload_fingerprint FROM bank_receipts WHERE receipt_no=?",
                (receipt_no,),
            ).fetchone()
            if duplicate is not None:
                if duplicate["payload_fingerprint"] == payload_fingerprint(normalized):
                    stored = self.db.get_bank_receipt(receipt_no)
                    result = copy.deepcopy(stored["result"])
                    result["replayed"] = True
                    return result
                raise ServiceError(409, "IDEMPOTENCY_CONFLICT", "receipt_no is already used")

            line = self.db.get_instruction_line(line_id)
            if not line:
                raise ServiceError(404, "INSTRUCTION_LINE_NOT_FOUND", "instruction line does not exist")
            if line["instruction_id"] != instruction_id:
                raise ServiceError(400, "INVALID_RECEIPT", "line does not belong to this instruction")
            if not self.db.get_bank_instruction(instruction_id):
                raise ServiceError(404, "INSTRUCTION_NOT_FOUND", "instruction does not exist")

            if receipt_type in ("arrival", "rejection"):
                unconfirmed = self._line_unconfirmed(line)
                if amount > unconfirmed:
                    raise ServiceError(
                        409,
                        "RECEIPT_EXCEEDS_UNCONFIRMED",
                        "the receipt amount exceeds the line's unconfirmed amount",
                        {
                            "line_amount_cents": int(line["amount_cents"]),
                            "unconfirmed_cents": unconfirmed,
                        },
                    )
            else:
                referenced = self.db.get_bank_receipt(referenced_receipt_no)
                if not referenced:
                    raise ServiceError(
                        404, "REFERENCED_RECEIPT_NOT_FOUND", "referenced receipt does not exist"
                    )
                if referenced["receipt_type"] != "arrival":
                    raise ServiceError(400, "INVALID_RECEIPT", "only an arrival receipt can be returned")
                if referenced["line_id"] != line_id:
                    raise ServiceError(400, "INVALID_RECEIPT", "referenced arrival belongs to another line")
                already_returned = sum(
                    int(row["amount_cents"])
                    for row in self.db.list_bank_receipts(line_id=line_id)
                    if row["receipt_type"] == "return"
                    and row["referenced_receipt_no"] == referenced_receipt_no
                )
                refundable = int(referenced["amount_cents"]) - already_returned
                if amount > refundable:
                    raise ServiceError(
                        409,
                        "RETURN_EXCEEDS_ARRIVAL",
                        "the return amount exceeds the referenced arrival's unreturned amount",
                        {"refundable_cents": refundable},
                    )

            conn.execute(
                """
                INSERT INTO bank_receipts(
                    receipt_no, instruction_id, line_id, request_id, batch_id,
                    receipt_type, amount_cents, referenced_receipt_no,
                    payload_fingerprint, result_json, actor_org, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    receipt_no,
                    instruction_id,
                    line_id,
                    line["request_id"],
                    line["batch_id"],
                    receipt_type,
                    amount,
                    referenced_receipt_no,
                    payload_fingerprint(normalized),
                    "{}",
                    actor["org"],
                    now,
                ),
            )
            self._refresh_line_state(conn, line_id)
            self._refresh_request_state(conn, line["request_id"], now)
            self._refresh_instruction_state(conn, instruction_id)
            # Freed money (rejection/return) is re-solved into pending requests.
            self._rearrange_pending(conn, now)
            # A verified return shrinks the arrived receipt's reconcilable ceiling.
            # The return row and its reconciliation reductions share one
            # transaction and one history sequence, so they take effect together.
            reductions: list[dict[str, Any]] = []
            reduction_seq: int | None = None
            if receipt_type == "return":
                reduction_seq = self.db.next_reconciliation_event(
                    conn,
                    "bank_return",
                    actor["org"],
                    {
                        "receipt_no": receipt_no,
                        "referenced_receipt_no": referenced_receipt_no,
                        "amount_cents": amount,
                    },
                    now,
                )
                reductions = self.reduce_for_bank_return(
                    conn, referenced_receipt_no, reduction_seq, now
                )
            result = {
                "receipt": self._receipt_view(self.db.get_bank_receipt(receipt_no)),
                "request": self._request_view(self.db.get_disbursement_request(line["request_id"])),
                "instruction": self._instruction_view(self.db.get_bank_instruction(instruction_id)),
                "replayed": False,
            }
            if receipt_type == "return":
                result["reconciliation"] = {
                    "event_seq": reduction_seq,
                    "referenced_receipt_no": referenced_receipt_no,
                    "reductions": reductions,
                    "released_cents": sum(item["released_cents"] for item in reductions),
                }
            conn.execute(
                "UPDATE bank_receipts SET result_json=? WHERE receipt_no=?",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), receipt_no),
            )
        return result

    # -------------------------------------------------------- state refresh
    def _refresh_line_state(self, conn: sqlite3.Connection, line_id: str) -> None:
        line = self.db.get_instruction_line(line_id)
        if not line:
            return
        if self._line_unconfirmed(line) <= 0:
            conn.execute(
                "UPDATE bank_instruction_lines SET status='closed' WHERE line_id=?", (line_id,)
            )

    def _refresh_request_state(self, conn: sqlite3.Connection, request_id: str, now: str) -> None:
        request = self.db.get_disbursement_request(request_id)
        if not request or request["status"] == "cancelled":
            return
        lines = [
            line
            for line in self.db.list_all_instruction_lines()
            if line["request_id"] == request_id
        ]
        all_closed = all(self._line_unconfirmed(line) <= 0 for line in lines)
        if all_closed:
            totals = self._receipt_totals(request_id=request_id)
            # A request whose bank decisions were entirely rejections records
            # that outcome; anything with an arrival (even partially returned)
            # is a completed payment.
            status = "rejected" if totals["arrivals"] == 0 and totals["rejections"] > 0 else "completed"
        else:
            status = "sent"
        conn.execute(
            "UPDATE disbursement_requests SET status=?, updated_at=? WHERE request_id=?",
            (status, now, request_id),
        )

    def _refresh_instruction_state(self, conn: sqlite3.Connection, instruction_id: str) -> None:
        lines = self.db.list_instruction_lines(instruction_id)
        if lines and all(line["status"] == "closed" for line in lines):
            conn.execute(
                "UPDATE bank_instructions SET status='completed' WHERE instruction_id=?",
                (instruction_id,),
            )

    # ---------------------------------------------------------------- views
    def _fund_batch_view(self, batch: dict[str, Any]) -> dict[str, Any]:
        net_paid = self._batch_net_paid(batch["batch_id"])
        unresolved = self._batch_unresolved(batch["batch_id"])
        offset_cents = self._batch_offset_total(batch["batch_id"])
        pending = sum(
            int(row["amount_cents"])
            for row in self.db.list_pending_allocations(batch_id=batch["batch_id"])
        )
        total = int(batch["total_cents"])
        balance = total - unresolved - net_paid - offset_cents
        return {
            "batch_id": batch["batch_id"],
            "total_cents": total,
            "scope": batch["scope"],
            "offset_enabled": bool(int(batch.get("offset_enabled", 0) or 0)),
            "status": batch["status"],
            "created_at": batch["created_at"],
            "updated_at": batch["updated_at"],
            "bank_unresolved_cents": unresolved,
            "net_paid_cents": net_paid,
            "offset_cents": offset_cents,
            "balance_cents": balance,
            "pending_reserved_cents": pending,
            "available_after_pending_cents": balance - pending,
        }

    def _request_view(self, request: dict[str, Any]) -> dict[str, Any]:
        allocations: list[dict[str, Any]] = []
        for row in self.db.list_pending_allocations(request_id=request["request_id"]):
            allocations.append(
                {
                    "allocation_id": row["allocation_id"],
                    "batch_id": row["batch_id"],
                    "amount_cents": int(row["amount_cents"]),
                    "fixed": False,
                }
            )
        for line in self.db.list_all_instruction_lines():
            if line["request_id"] != request["request_id"]:
                continue
            allocations.append(
                {
                    "line_id": line["line_id"],
                    "instruction_id": line["instruction_id"],
                    "batch_id": line["batch_id"],
                    "amount_cents": int(line["amount_cents"]),
                    "status": line["status"],
                    "fixed": True,
                }
            )
        buckets = self._request_buckets().get(request["request_id"], {})
        return {
            "request_id": request["request_id"],
            "signoff_id": request["signoff_id"],
            "payee_org": request["payee_org"],
            "purpose": request["purpose"],
            "amount_cents": int(request["amount_cents"]),
            "status": request["status"],
            "instruction_id": request["instruction_id"],
            "created_at": request["created_at"],
            "updated_at": request["updated_at"],
            "cancelled_at": request["cancelled_at"],
            "allocations": allocations,
            "offset_settlement": self._request_offset_block(request["request_id"]),
            "confirmed": {
                "pending_cents": buckets.get("pending", 0),
                "bank_unresolved_cents": buckets.get("sent", 0),
                "arrived_cents": buckets.get("arrived", 0),
                "rejected_cents": buckets.get("rejected", 0),
                "returned_cents": buckets.get("returned", 0),
                "net_paid_cents": buckets.get("arrived", 0) - buckets.get("returned", 0),
            },
        }

    def _request_offset_block(self, request_id: str) -> dict[str, Any] | None:
        """Finance-side offset summary embedded in a payout request view."""
        settlements = self.db.list_offset_settlements(request_id=request_id)
        if not settlements:
            return None
        settlement = settlements[0]  # a request can be offset-settled at most once
        lines = self.db.list_offset_settlement_lines(settlement["offset_id"])
        return {
            "offset_id": settlement["offset_id"],
            "recovery_no": settlement["recovery_no"],
            "offset_cents": int(settlement["offset_cents"]),
            "cash_cents": int(settlement["cash_cents"]),
            "instruction_id": settlement["instruction_id"],
            "event_seq": int(settlement["event_seq"]),
            "created_at": settlement["created_at"],
            "offset_allocations": [
                {"batch_id": line["batch_id"], "amount_cents": int(line["amount_cents"])}
                for line in lines
            ],
        }

    def _instruction_view(self, instruction: dict[str, Any]) -> dict[str, Any]:
        receipts = self.db.list_bank_receipts(instruction_id=instruction["instruction_id"])
        return {
            "instruction_id": instruction["instruction_id"],
            "status": instruction["status"],
            "actor_org": instruction["actor_org"],
            "created_at": instruction["created_at"],
            "sent_at": instruction["sent_at"],
            "lines": [_public_line(line) for line in instruction["lines"]],
            "receipts": [self._receipt_view(receipt) for receipt in receipts],
        }

    @staticmethod
    def _receipt_view(receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "receipt_no": receipt["receipt_no"],
            "receipt_type": receipt["receipt_type"],
            "instruction_id": receipt["instruction_id"],
            "line_id": receipt["line_id"],
            "request_id": receipt["request_id"],
            "batch_id": receipt["batch_id"],
            "amount_cents": int(receipt["amount_cents"]),
            "referenced_receipt_no": receipt.get("referenced_receipt_no"),
            "created_at": receipt["created_at"],
            "actor_org": receipt["actor_org"],
        }

    @staticmethod
    def _payee_redacted(view: dict[str, Any]) -> dict[str, Any]:
        """Institution progress view: hide internal fund-batch and line wiring."""
        redacted = copy.deepcopy(view)
        redacted["allocations"] = [
            {
                "amount_cents": entry["amount_cents"],
                "instruction_id": entry.get("instruction_id"),
                "request_status": entry.get("status"),
                "fixed": entry.get("fixed", False),
            }
            for entry in view.get("allocations", [])
        ]
        offset = redacted.get("offset_settlement")
        if isinstance(offset, dict):
            # The institution sees that part of its grant offset its own debt
            # and the totals/progress, but never the finance batch breakdown.
            offset.pop("offset_allocations", None)
        return redacted

    # --------------------------------------------------------------- reads
    def list_fund_batches(self, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        self._finance_only(actor, "fund-batch details are readable by finance only")
        return {
            "fund_batches": [
                self._fund_batch_view(batch) for batch in self.db.list_fund_batches()
            ],
            "adjustments": self.db.list_fund_batch_adjustments(),
        }

    def get_fund_batch(self, batch_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        self._finance_only(actor, "fund-batch details are readable by finance only")
        batch = self.db.get_fund_batch(batch_id)
        if not batch:
            raise ServiceError(404, "FUND_BATCH_NOT_FOUND", "fund batch does not exist")
        return {
            "fund_batch": self._fund_batch_view(batch),
            "adjustments": self.db.list_fund_batch_adjustments(batch_id),
        }

    def list_payouts(
        self, actor: dict[str, str | None], *, status: str | None = None
    ) -> dict[str, Any]:
        reader = self._reader(actor)
        finance = self._is_finance(actor)
        payee = None if finance else reader
        requests = self.db.list_disbursement_requests(status=status, payee_org=payee)
        items = []
        for request in requests:
            view = self._request_view(request)
            items.append(view if finance else self._payee_redacted(view))
        return {"requests": items}

    def get_payout(self, request_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        request = self.db.get_disbursement_request(request_id)
        if not request:
            raise ServiceError(404, "REQUEST_NOT_FOUND", "disbursement request does not exist")
        finance = self._is_finance(actor)
        if not finance and actor.get("org") != request["payee_org"]:
            raise ServiceError(
                403, "PAYOUT_READ_FORBIDDEN", "only the payee organization may read this payout"
            )
        view = self._request_view(request)
        return {"request": view if finance else self._payee_redacted(view)}

    def _payee_instruction_view(self, instruction: dict[str, Any], payee_org: str) -> dict[str, Any]:
        """Instruction view for an institution: only its own lines, no fund wiring."""
        request_ids = {
            request["request_id"]
            for request in self.db.list_disbursement_requests()
            if request["instruction_id"] == instruction["instruction_id"]
            and request["payee_org"] == payee_org
        }
        lines = [
            line
            for line in instruction["lines"]
            if line["request_id"] in request_ids
        ]
        receipts = [
            receipt
            for receipt in self.db.list_bank_receipts(
                instruction_id=instruction["instruction_id"]
            )
            if receipt["request_id"] in request_ids
        ]
        return {
            "instruction_id": instruction["instruction_id"],
            "status": instruction["status"],
            "created_at": instruction["created_at"],
            "sent_at": instruction["sent_at"],
            "lines": [
                {
                    "line_id": line["line_id"],
                    "line_no": line["line_no"],
                    "request_id": line["request_id"],
                    "amount_cents": int(line["amount_cents"]),
                    "status": line["status"],
                }
                for line in lines
            ],
            "receipts": [
                {
                    key: value
                    for key, value in self._receipt_view(receipt).items()
                    if key != "batch_id"
                }
                for receipt in receipts
            ],
        }

    def _instruction_belongs_to(self, instruction_id: str, org: str) -> bool:
        return any(
            request["payee_org"] == org
            for request in self.db.list_disbursement_requests()
            if request["instruction_id"] == instruction_id
        )

    def list_instructions(
        self, actor: dict[str, str | None], *, request_id: str | None = None
    ) -> dict[str, Any]:
        self._reader(actor)
        finance = self._is_finance(actor)
        if request_id and not finance:
            request = self.db.get_disbursement_request(request_id)
            if not request or request["payee_org"] != actor.get("org"):
                raise ServiceError(
                    403,
                    "PAYOUT_READ_FORBIDDEN",
                    "only the payee organization may read this instruction",
                )
        instructions = self.db.list_bank_instructions(request_id=request_id)
        if finance:
            return {"instructions": [self._instruction_view(item) for item in instructions]}
        org = actor["org"]
        return {
            "instructions": [
                self._payee_instruction_view(item, org)
                for item in instructions
                if self._instruction_belongs_to(item["instruction_id"], org)
            ]
        }

    def get_instruction(self, instruction_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        instruction = self.db.get_bank_instruction(instruction_id)
        if not instruction:
            raise ServiceError(404, "INSTRUCTION_NOT_FOUND", "instruction does not exist")
        if not self._is_finance(actor):
            if not self._instruction_belongs_to(instruction_id, actor["org"]):
                raise ServiceError(
                    403,
                    "PAYOUT_READ_FORBIDDEN",
                    "only payee organizations may read this instruction",
                )
            return {"instruction": self._payee_instruction_view(instruction, actor["org"])}
        return {"instruction": self._instruction_view(instruction)}

    def list_receipts(self, actor: dict[str, str | None], query: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        instruction_id = query.get("instruction_id")
        request_id = query.get("request_id")
        if not self._is_finance(actor):
            if request_id:
                request = self.db.get_disbursement_request(request_id)
                if not request or request["payee_org"] != actor.get("org"):
                    raise ServiceError(
                        403, "PAYOUT_READ_FORBIDDEN", "only the payee organization may read these receipts"
                    )
            elif instruction_id:
                payees = {
                    request["payee_org"]
                    for request in self.db.list_disbursement_requests()
                    if request["instruction_id"] == instruction_id
                }
                if actor.get("org") not in payees:
                    raise ServiceError(
                        403, "PAYOUT_READ_FORBIDDEN", "only payee organizations may read these receipts"
                    )
            else:
                raise ServiceError(403, "FINANCE_ONLY", "a receipt query needs finance access")
        receipts = self.db.list_bank_receipts(
            instruction_id=instruction_id, request_id=request_id
        )
        views = [self._receipt_view(receipt) for receipt in receipts]
        if not self._is_finance(actor):
            # Institutions see their own receipt results only; batch wiring is
            # a finance-side detail.
            views = [
                {key: value for key, value in view.items() if key != "batch_id"}
                for view in views
            ]
        return {"receipts": views}

    def signoff_disbursement_summary(
        self, signoff_id: str, actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._reader(actor)
        signoff = self.db.get_signoff(signoff_id)
        if not signoff:
            raise ServiceError(404, "SIGNOFF_NOT_FOUND", "sign-off does not exist")
        finance = self._is_finance(actor)
        if not finance and actor.get("org") != signoff["signer_org"]:
            raise ServiceError(
                403,
                "PAYOUT_READ_FORBIDDEN",
                "only the signing organization may read this disbursement progress",
            )
        buckets = self._request_buckets()
        requests = [
            request
            for request in self.db.list_disbursement_requests()
            if request["signoff_id"] == signoff_id
        ]
        pending = 0
        unresolved = 0
        paid = 0
        returned = 0
        released = 0
        for request in requests:
            if request["status"] == "cancelled":
                continue
            bucket = buckets.get(request["request_id"], {})
            pending += int(request["amount_cents"]) if request["status"] == "pending" else 0
            unresolved += int(bucket.get("sent", 0)) - int(bucket.get("arrived", 0)) - int(
                bucket.get("rejected", 0)
            )
            paid += max(0, int(bucket.get("arrived", 0)) - int(bucket.get("returned", 0)))
            returned += int(bucket.get("returned", 0))
            released += int(bucket.get("rejected", 0)) + int(bucket.get("returned", 0))
        signed_amount = int(signoff["amount"])
        committed = self._signoff_committed(signoff_id)
        offset_total = sum(
            int(item["offset_cents"])
            for item in self.db.list_offset_settlements(signoff_id=signoff_id)
        )
        return {
            "signoff_id": signoff_id,
            "signer_org": signoff["signer_org"],
            "signed_amount_cents": signed_amount,
            "committed_cents": committed,
            "remaining_applyable_cents": max(0, signed_amount - committed),
            "pending_cents": pending,
            "bank_unresolved_cents": unresolved,
            "net_paid_cents": paid,
            "returned_cents": returned,
            "released_cents": released,
            "offset_cents": offset_total,
            "requests": [
                self._request_view(request) if finance else self._payee_redacted(self._request_view(request))
                for request in requests
            ],
            "signoff": signoff_summary_for_actor(signoff, actor.get("org"), actor.get("role")),
        }

    def list_signoff_progress(
        self, actor: dict[str, str | None], signer_org: str | None = None
    ) -> dict[str, Any]:
        self._reader(actor)
        finance = self._is_finance(actor)
        if not finance:
            if signer_org and signer_org != actor["org"]:
                raise ServiceError(
                    403, "PAYOUT_READ_FORBIDDEN", "only your own institution's progress is readable"
                )
            org = actor["org"]
        else:
            org = signer_org
        summaries = []
        for signoff in self.db.list_signoffs(org):
            if org and signoff["signer_org"] != org:
                continue
            summary = self.signoff_disbursement_summary(signoff["signoff_id"], actor)
            summary.pop("requests", None)
            summaries.append(summary)
        return {"signoffs": summaries}

    def disbursement_overview(self, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reader(actor)
        self._finance_only(actor, "finance overview is readable by finance only")
        return {
            "fund_batches": [
                self._fund_batch_view(batch) for batch in self.db.list_fund_batches()
            ],
            "pending_requests": [
                self._request_view(item)
                for item in self.db.list_disbursement_requests(status="pending")
            ],
            "instructions": [
                self._instruction_view(instruction)
                for instruction in self.db.list_bank_instructions()
            ],
            "offset_settlements": [
                self._offset_settlement_view(item, finance=True)
                for item in self.db.list_offset_settlements()
            ],
            "signoff_progress": self.list_signoff_progress(
                {"org": actor.get("org"), "role": "admin"}, None
            )["signoffs"],
        }
