"""Debt recovery orders and grant offset settlement.

The alliance uses future grant money to recover debts owed by institutions.
This module adds two linked workflows on top of the existing disbursement
ledger while keeping them independent of the bank-return and expenditure
reconciliation flows:

* A finance administrator registers a **recovery order** (追缴单) for an
  institution named by an already-effective recovery decision, with a fixed
  principal in integer cents.  The order has a unique business number.
* Actual repayments are registered against an order with a unique **receipt
  number** (收款号), possibly in several instalments.  Every payment is
  positive and the sum of payments plus confirmed offsets may never exceed the
  principal.  The receipt number is the natural idempotency key: same number
  with the same content replays the original result, same number with changed
  content is rejected with ``409 IDEMPOTENCY_CONFLICT``.
* Finance can settle a **pending** disbursement request and designate part of
  it (``offset_cents``) to clear one recovery order of the *same* institution.
  The offset is positive, no larger than the request amount and no larger than
  the order's still-unpaid principal.  On approval the offset takes effect
  immediately; the cash remainder generates an ordinary bank instruction in
  the same atomic transaction.  A full offset creates no instruction and the
  request can never be sent through the normal send endpoint afterwards.

Offset funding follows the same batch rules as cash: the ``(org, purpose)``
scope must match and the money shares the batch's available balance.  A batch
opts into offset funding with ``offset_enabled``; batches without the flag
(and databases migrated without it) are bank-cash-only.  The settlement may
re-arrange the whole replaceable pending set so that the offset split, the
cash remainder and every other pending request are simultaneously fundable;
if that is impossible the whole settlement fails and nothing changes.

Confirmed offset batch amounts are immutable and permanently consume batch
balance (and sign-off quota).  Later bank rejections/returns only release the
cash part of the generated instruction and never reduce the debt cleared by an
offset.  Every recovery/offset write is serialized by the same process lock
and ``BEGIN IMMEDIATE`` transaction and receives a global
``recovery_events`` sequence, so concurrent operations admit one complete
before/after ordering and remain auditable after a restart.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any

from .allocation import (
    FundingError,
    allocate_with_forced,
    parse_amount,
    solve_allocations,
)
from .disbursement import payload_fingerprint
from .errors import ServiceError
from .storage import new_id, utc_now


class RecoveryMixin:
    # ------------------------------------------------------------- identity
    def _recovery_finance(self, actor: dict[str, str | None]) -> str:
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        if actor.get("role") != "admin":
            raise ServiceError(
                403,
                "FINANCE_ADMIN_REQUIRED",
                "recovery orders, repayments and offset settlements are performed by "
                "alliance finance (role=admin)",
            )
        return org

    def _recovery_reader(self, actor: dict[str, str | None]) -> str:
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        return org

    @staticmethod
    def _recovery_is_finance(actor: dict[str, str | None]) -> bool:
        return (actor.get("role") or "member") == "admin"

    # ------------------------------------------------------------ accounting
    def _recovery_paid_cents(self, recovery_no: str) -> int:
        return sum(
            int(row["amount_cents"])
            for row in self.db.list_recovery_payments(recovery_no)
        )

    def _recovery_offset_cents(self, recovery_no: str) -> int:
        return sum(
            int(row["offset_cents"])
            for row in self.db.list_offset_settlements(recovery_no=recovery_no)
        )

    def _recovery_settled_cents(self, recovery_no: str) -> int:
        return self._recovery_paid_cents(recovery_no) + self._recovery_offset_cents(
            recovery_no
        )

    def _recovery_remaining_cents(self, order: dict[str, Any]) -> int:
        return max(
            0,
            int(order["principal_cents"]) - self._recovery_settled_cents(order["recovery_no"]),
        )

    # ------------------------------------------------- batch eligibility flag
    def set_batch_offset_eligibility(
        self, batch_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._recovery_finance(actor)
        enabled = payload.get("enabled", payload.get("offset_enabled"))
        if not isinstance(enabled, bool):
            raise ServiceError(
                400,
                "INVALID_OFFSET_ELIGIBILITY",
                "enabled (or offset_enabled) must be a JSON boolean",
            )
        key = payload.get("idempotency_key")
        normalized = {"batch_id": batch_id, "enabled": enabled}
        replay = self._replay_or_conflict(key, "set_batch_offset_eligibility", normalized)
        if replay is not None:
            return replay
        batch = self.db.get_fund_batch(batch_id)
        if not batch:
            raise ServiceError(404, "FUND_BATCH_NOT_FOUND", "fund batch does not exist")
        current = bool(int(batch.get("offset_enabled", 0) or 0))
        if current == enabled:
            return {
                "fund_batch": self._fund_batch_view(batch),
                "changed": False,
                "replayed": False,
            }

        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(
                conn, key, "set_batch_offset_eligibility", normalized
            )
            if recheck is not None:
                return recheck
            fresh = self.db.get_fund_batch(batch_id)
            if not fresh:
                raise ServiceError(404, "FUND_BATCH_NOT_FOUND", "fund batch does not exist")
            previous = bool(int(fresh.get("offset_enabled", 0) or 0))
            if previous == enabled:
                result = {
                    "fund_batch": self._fund_batch_view(fresh),
                    "changed": False,
                    "replayed": False,
                }
                self._record_operation(
                    conn, key, "set_batch_offset_eligibility", normalized, result, now
                )
                return result
            conn.execute(
                "UPDATE fund_batches SET offset_enabled=?, updated_at=? WHERE batch_id=?",
                (1 if enabled else 0, now, batch_id),
            )
            event_seq = self.db.next_recovery_event(
                conn,
                "offset_eligibility_changed",
                actor["org"],
                batch_id,
                {"batch_id": batch_id, "previous_enabled": previous, "new_enabled": enabled},
                now,
            )
            result = {
                "fund_batch": self._fund_batch_view(self.db.get_fund_batch(batch_id)),
                "changed": True,
                "event_seq": event_seq,
                "replayed": False,
            }
            self._record_operation(
                conn, key, "set_batch_offset_eligibility", normalized, result, now
            )
        return result

    # ------------------------------------------------------- recovery orders
    def create_recovery_order(
        self, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._recovery_finance(actor)
        recovery_no = payload.get("recovery_no") or payload.get("recovery_id") or new_id("rcv")
        if not isinstance(recovery_no, str) or not recovery_no.strip():
            raise ServiceError(400, "INVALID_RECOVERY_ORDER", "recovery_no must be a non-empty string")
        recovery_no = recovery_no.strip()
        decision_ref = payload.get("decision_ref") or payload.get("decision_no")
        if not isinstance(decision_ref, str) or not decision_ref.strip():
            raise ServiceError(
                400,
                "INVALID_RECOVERY_ORDER",
                "decision_ref is required: the already-effective recovery decision number",
            )
        decision_ref = decision_ref.strip()
        decision_date = payload.get("decision_effective_date")
        if decision_date is not None and not isinstance(decision_date, str):
            raise ServiceError(400, "INVALID_RECOVERY_ORDER", "decision_effective_date must be a string")
        debtor_org = payload.get("debtor_org") or payload.get("org_id")
        if not isinstance(debtor_org, str) or not debtor_org.strip():
            raise ServiceError(400, "INVALID_RECOVERY_ORDER", "debtor_org is required")
        debtor_org = debtor_org.strip()
        if not self.db.get_org(debtor_org):
            raise ServiceError(404, "ORG_NOT_FOUND", "debtor organization does not exist")
        try:
            principal = parse_amount(payload.get("principal_cents"), field="principal_cents")
        except ValueError as exc:
            raise ServiceError(400, "INVALID_RECOVERY_ORDER", str(exc)) from exc

        key = payload.get("idempotency_key")
        normalized = {
            "recovery_no": recovery_no,
            "decision_ref": decision_ref,
            "decision_effective_date": decision_date,
            "debtor_org": debtor_org,
            "principal_cents": principal,
        }
        replay = self._replay_or_conflict(key, "create_recovery_order", normalized)
        if replay is not None:
            return replay
        if self.db.get_recovery_order(recovery_no):
            raise ServiceError(
                409,
                "RECOVERY_ORDER_EXISTS",
                "a recovery order with this number already exists",
                {"recovery_no": recovery_no},
            )

        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(conn, key, "create_recovery_order", normalized)
            if recheck is not None:
                return recheck
            if conn.execute(
                "SELECT 1 FROM recovery_orders WHERE recovery_no=?", (recovery_no,)
            ).fetchone():
                raise ServiceError(
                    409,
                    "RECOVERY_ORDER_EXISTS",
                    "a recovery order with this number already exists",
                    {"recovery_no": recovery_no},
                )
            event_seq = self.db.next_recovery_event(
                conn,
                "recovery_order_registered",
                actor["org"],
                recovery_no,
                normalized,
                now,
            )
            conn.execute(
                """
                INSERT INTO recovery_orders(
                    recovery_no, decision_ref, decision_effective_date, debtor_org,
                    principal_cents, status, event_seq, operation_key, actor_org,
                    created_at, updated_at, settled_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    recovery_no,
                    decision_ref,
                    decision_date,
                    debtor_org,
                    principal,
                    "open",
                    event_seq,
                    key,
                    actor["org"],
                    now,
                    now,
                    None,
                ),
            )
            order = self.db.get_recovery_order(recovery_no)
            result = {
                "recovery_order": self._recovery_order_view(order, actor),
                "replayed": False,
            }
            self._record_operation(conn, key, "create_recovery_order", normalized, result, now)
        return result

    # ------------------------------------------------------------- payments
    def register_recovery_payment(
        self, recovery_no: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._recovery_finance(actor)
        receipt_no = payload.get("receipt_no")
        if not isinstance(receipt_no, str) or not receipt_no.strip():
            raise ServiceError(400, "INVALID_RECOVERY_PAYMENT", "receipt_no is required")
        receipt_no = receipt_no.strip()
        if not isinstance(recovery_no, str) or not recovery_no.strip():
            raise ServiceError(400, "INVALID_RECOVERY_PAYMENT", "recovery_no is required")
        recovery_no = recovery_no.strip()
        try:
            amount = parse_amount(payload.get("amount_cents"), field="amount_cents")
        except ValueError as exc:
            raise ServiceError(400, "INVALID_RECOVERY_PAYMENT", str(exc)) from exc

        normalized = {
            "recovery_no": recovery_no,
            "receipt_no": receipt_no,
            "amount_cents": amount,
        }
        fingerprint = payload_fingerprint(normalized)

        # The receipt number is the natural idempotency key, exactly like bank
        # receipt numbers: same content replays the archived result, changed
        # content is an explicit conflict.
        existing = self.db.get_recovery_payment(receipt_no)
        if existing is not None:
            if existing["payload_fingerprint"] != fingerprint:
                raise ServiceError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "recovery receipt_no was already used with different content",
                    {"receipt_no": receipt_no},
                )
            result = copy.deepcopy(existing["result"])
            result["replayed"] = True
            return result

        now = utc_now()
        with self.db.tx() as conn:
            duplicate = conn.execute(
                "SELECT payload_fingerprint FROM recovery_payments WHERE receipt_no=?",
                (receipt_no,),
            ).fetchone()
            if duplicate is not None:
                if duplicate["payload_fingerprint"] == fingerprint:
                    stored = self.db.get_recovery_payment(receipt_no)
                    result = copy.deepcopy(stored["result"])
                    result["replayed"] = True
                    return result
                raise ServiceError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "recovery receipt_no was already used with different content",
                    {"receipt_no": receipt_no},
                )

            order = self.db.get_recovery_order(recovery_no)
            if not order:
                raise ServiceError(
                    404, "RECOVERY_ORDER_NOT_FOUND", "recovery order does not exist"
                )
            settled = self._recovery_settled_cents(recovery_no)
            principal = int(order["principal_cents"])
            remaining = principal - settled
            if amount > remaining:
                raise ServiceError(
                    409,
                    "RECOVERY_OVERPAYMENT",
                    "the payment would make cumulative recoveries exceed the order principal",
                    {
                        "recovery_no": recovery_no,
                        "principal_cents": principal,
                        "settled_cents": settled,
                        "remaining_cents": max(0, remaining),
                        "requested_cents": amount,
                    },
                )

            event_seq = self.db.next_recovery_event(
                conn,
                "recovery_payment_received",
                actor["org"],
                receipt_no,
                normalized,
                now,
            )
            conn.execute(
                """
                INSERT INTO recovery_payments(
                    receipt_no, recovery_no, amount_cents, event_seq,
                    payload_fingerprint, result_json, actor_org, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    receipt_no,
                    recovery_no,
                    amount,
                    event_seq,
                    fingerprint,
                    "{}",
                    actor["org"],
                    now,
                ),
            )
            new_settled = settled + amount
            new_status = "settled" if new_settled >= principal else "open"
            conn.execute(
                """
                UPDATE recovery_orders
                SET status=?, settled_at=CASE WHEN ?='settled' THEN ? ELSE settled_at END,
                    updated_at=?, event_seq=?
                WHERE recovery_no=?
                """,
                (new_status, new_status, now, now, event_seq, recovery_no),
            )

            result = {
                "payment": self._recovery_payment_view(
                    self.db.get_recovery_payment(receipt_no)
                ),
                "recovery_order": self._recovery_order_view(
                    self.db.get_recovery_order(recovery_no), actor
                ),
                "event_seq": event_seq,
                "replayed": False,
            }
            conn.execute(
                "UPDATE recovery_payments SET result_json=? WHERE receipt_no=?",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), receipt_no),
            )
        return result

    # ------------------------------------------------- offset settlement
    def settle_disbursement_offset(
        self, request_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        """Settle a pending request: offset part against a recovery order, cash
        remainder becomes a bank instruction, all atomically."""
        self._recovery_finance(actor)
        recovery_no = payload.get("recovery_no")
        if not isinstance(recovery_no, str) or not recovery_no.strip():
            raise ServiceError(400, "INVALID_OFFSET_SETTLEMENT", "recovery_no is required")
        recovery_no = recovery_no.strip()
        try:
            offset_amount = parse_amount(
                payload.get("offset_cents"), field="offset_cents"
            )
        except ValueError as exc:
            raise ServiceError(400, "INVALID_OFFSET_SETTLEMENT", str(exc)) from exc

        forced: dict[str, int] | None = None
        raw_allocations = payload.get("offset_allocations")
        if raw_allocations is not None:
            if not isinstance(raw_allocations, list) or not raw_allocations:
                raise ServiceError(
                    400,
                    "INVALID_OFFSET_ALLOCATIONS",
                    "offset_allocations must be a non-empty list when provided",
                )
            forced = {}
            for index, entry in enumerate(raw_allocations):
                if not isinstance(entry, dict):
                    raise ServiceError(
                        400, "INVALID_OFFSET_ALLOCATIONS", f"allocation {index} must be an object"
                    )
                batch_id = entry.get("batch_id")
                if not isinstance(batch_id, str) or not batch_id:
                    raise ServiceError(
                        400,
                        "INVALID_OFFSET_ALLOCATIONS",
                        f"allocation {index} requires batch_id",
                    )
                try:
                    amount = parse_amount(
                        entry.get("amount_cents"), field="amount_cents"
                    )
                except ValueError as exc:
                    raise ServiceError(
                        400, "INVALID_OFFSET_ALLOCATIONS", str(exc)
                    ) from exc
                forced[batch_id] = forced.get(batch_id, 0) + amount
            if sum(forced.values()) != offset_amount:
                raise ServiceError(
                    400,
                    "OFFSET_ALLOCATION_TOTAL_MISMATCH",
                    "offset_allocations must sum to offset_cents exactly",
                    {
                        "offset_cents": offset_amount,
                        "allocated_cents": sum(forced.values()),
                    },
                )

        key = payload.get("idempotency_key")
        normalized = {
            "request_id": request_id,
            "recovery_no": recovery_no,
            "offset_cents": offset_amount,
            "offset_allocations": forced,
        }
        replay = self._replay_or_conflict(key, "settle_disbursement_offset", normalized)
        if replay is not None:
            return replay

        now = utc_now()
        with self.db.tx() as conn:
            recheck = self._recheck_replay_in_tx(
                conn, key, "settle_disbursement_offset", normalized
            )
            if recheck is not None:
                return recheck

            request = self.db.get_disbursement_request(request_id)
            if not request:
                raise ServiceError(
                    404, "REQUEST_NOT_FOUND", "disbursement request does not exist"
                )
            if request["status"] != "pending":
                raise ServiceError(
                    409,
                    "REQUEST_NOT_PENDING",
                    "only a pending (unsent) request can be settled with an offset",
                    {"request_id": request_id, "status": request["status"]},
                )
            order = self.db.get_recovery_order(recovery_no)
            if not order:
                raise ServiceError(
                    404, "RECOVERY_ORDER_NOT_FOUND", "recovery order does not exist"
                )
            if order["debtor_org"] != request["payee_org"]:
                raise ServiceError(
                    409,
                    "RECOVERY_ORG_MISMATCH",
                    "the recovery order's debtor must be the disbursement payee organization",
                    {
                        "recovery_no": recovery_no,
                        "debtor_org": order["debtor_org"],
                        "payee_org": request["payee_org"],
                    },
                )

            request_amount = int(request["amount_cents"])
            if offset_amount > request_amount:
                raise ServiceError(
                    409,
                    "OFFSET_EXCEEDS_REQUEST",
                    "the offset amount cannot exceed the request amount",
                    {
                        "request_id": request_id,
                        "request_amount_cents": request_amount,
                        "offset_cents": offset_amount,
                        "cash_remainder_cents": request_amount - offset_amount,
                    },
                )
            debt_remaining = self._recovery_remaining_cents(order)
            if offset_amount > debt_remaining:
                raise ServiceError(
                    409,
                    "OFFSET_EXCEEDS_RECOVERY_REMAINING",
                    "the offset amount exceeds the recovery order's unpaid principal",
                    {
                        "recovery_no": recovery_no,
                        "principal_cents": int(order["principal_cents"]),
                        "settled_cents": self._recovery_settled_cents(recovery_no),
                        "remaining_cents": debt_remaining,
                        "offset_cents": offset_amount,
                    },
                )
            cash_amount = request_amount - offset_amount

            plan, offset_alloc, cash_alloc, other_pending = self._plan_offset_settlement(
                request=request,
                offset_amount=offset_amount,
                cash_amount=cash_amount,
                forced=forced,
            )

            offset_id = new_id("ofs")
            event_seq = self.db.next_recovery_event(
                conn,
                "offset_settled",
                actor["org"],
                recovery_no,
                {
                    "offset_id": offset_id,
                    "request_id": request_id,
                    "offset_cents": offset_amount,
                    "cash_cents": cash_amount,
                    "offset_allocations": offset_alloc,
                    "cash_allocations": cash_alloc,
                },
                now,
            )
            instruction_id: str | None = None
            if cash_amount > 0:
                instruction_id = self._insert_offset_cash_instruction(
                    conn, request_id=request_id, cash_alloc=cash_alloc,
                    actor_org=actor["org"], now=now,
                )

            conn.execute(
                """
                INSERT INTO offset_settlements(
                    offset_id, request_id, signoff_id, recovery_no, debtor_org,
                    offset_cents, cash_cents, instruction_id, operation_key,
                    event_seq, actor_org, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    offset_id,
                    request_id,
                    request["signoff_id"],
                    recovery_no,
                    request["payee_org"],
                    offset_amount,
                    cash_amount,
                    instruction_id,
                    key,
                    event_seq,
                    actor["org"],
                    now,
                ),
            )
            for batch_id, amount in sorted(offset_alloc.items()):
                conn.execute(
                    """
                    INSERT INTO offset_settlement_lines(
                        line_id, offset_id, batch_id, amount_cents, created_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (new_id("osl"), offset_id, batch_id, amount, now),
                )

            # The request leaves the replaceable pending set: its old full-amount
            # pending allocations are replaced by the frozen offset lines and,
            # when present, the new bank instruction lines.
            conn.execute(
                "DELETE FROM pending_allocations WHERE request_id=?", (request_id,)
            )
            if cash_amount > 0:
                conn.execute(
                    """
                    UPDATE disbursement_requests
                    SET status='sent', instruction_id=?, updated_at=?
                    WHERE request_id=?
                    """,
                    (instruction_id, now, request_id),
                )
            else:
                # Full offset: no bank instruction is ever created and the
                # normal send endpoint (pending only) can no longer accept it.
                conn.execute(
                    """
                    UPDATE disbursement_requests
                    SET status='offset_settled', instruction_id=NULL, updated_at=?
                    WHERE request_id=?
                    """,
                    (now, request_id),
                )

            # Rewrite the other pending requests' batch assignments from the same
            # joint feasible plan; the settlement is atomic, so any solver
            # failure above already rolled everything back.
            self._replace_pending_allocations(conn, plan, other_pending, now)

            refreshed_order = self.db.get_recovery_order(recovery_no)
            settled_now = self._recovery_settled_cents(recovery_no)
            principal = int(refreshed_order["principal_cents"])
            order_status = "settled" if settled_now >= principal else "open"
            conn.execute(
                """
                UPDATE recovery_orders
                SET status=?,
                    settled_at=CASE WHEN ?='settled' THEN ? ELSE settled_at END,
                    updated_at=?, event_seq=?
                WHERE recovery_no=?
                """,
                (order_status, order_status, now, now, event_seq, recovery_no),
            )

            settlement = self.db.get_offset_settlement(offset_id)
            result = {
                "offset_settlement": self._offset_settlement_view(settlement, finance=True),
                "request": self._request_view(self.db.get_disbursement_request(request_id)),
                "instruction": (
                    self._instruction_view(self.db.get_bank_instruction(instruction_id))
                    if instruction_id
                    else None
                ),
                "recovery_order": self._recovery_order_view(
                    self.db.get_recovery_order(recovery_no), actor
                ),
                "event_seq": event_seq,
                "replayed": False,
            }
            self._record_operation(
                conn, key, "settle_disbursement_offset", normalized, result, now
            )
        return result

    def _plan_offset_settlement(
        self,
        *,
        request: dict[str, Any],
        offset_amount: int,
        cash_amount: int,
        forced: dict[str, int] | None,
    ) -> tuple[dict[str, dict[str, int]], dict[str, int], dict[str, int], list[dict[str, Any]]]:
        """Jointly plan offset + cash + all other pending allocations.

        Returns the full solver plan, the offset batch split, the cash batch
        split and the other pending requests whose allocations must be rewritten.
        """
        all_batches = self.db.list_fund_batches()
        batches_map: dict[str, dict[str, Any]] = {}
        enabled_scope_batches: set[str] = set()
        scope_pairs_by_batch: dict[str, set[tuple[str, str]]] = {}
        pair = (request["payee_org"], request["purpose"])
        for batch in all_batches:
            batch_id = batch["batch_id"]
            headroom = self._batch_balance(batch_id)
            batches_map[batch_id] = {"supply_cents": headroom, "scope": batch["scope"]}
            pairs = {(entry["org_id"], entry["purpose"]) for entry in batch["scope"]}
            scope_pairs_by_batch[batch_id] = pairs
            if int(batch.get("offset_enabled", 0) or 0) == 1 and pair in pairs:
                enabled_scope_batches.add(batch_id)

        if forced is not None:
            for batch_id, amount in forced.items():
                batch = self.db.get_fund_batch(batch_id)
                if not batch:
                    raise ServiceError(
                        404, "FUND_BATCH_NOT_FOUND", f"fund batch {batch_id} does not exist"
                    )
                if int(batch.get("offset_enabled", 0) or 0) != 1:
                    raise ServiceError(
                        409,
                        "OFFSET_BATCH_NOT_ELIGIBLE",
                        "the chosen fund batch has offset funding disabled",
                        {"batch_id": batch_id},
                    )
                if pair not in scope_pairs_by_batch[batch_id]:
                    raise ServiceError(
                        409,
                        "PURPOSE_NOT_ALLOWED",
                        "the offset batch does not allow this organization/purpose pair",
                        {"batch_id": batch_id, "pair": list(pair)},
                    )
                if amount > self._batch_balance(batch_id):
                    raise ServiceError(
                        409,
                        "INSUFFICIENT_BATCH_BALANCE",
                        "the forced offset allocation exceeds the batch's available balance",
                        {
                            "batch_id": batch_id,
                            "allocation_cents": amount,
                            "balance_cents": self._batch_balance(batch_id),
                        },
                    )
        elif not enabled_scope_batches:
            raise ServiceError(
                409,
                "OFFSET_BATCH_NOT_ELIGIBLE",
                "no offset-enabled fund batch allows this organization/purpose pair; "
                "batches default to bank-cash-only until finance enables offset eligibility",
                {"payee_org": request["payee_org"], "purpose": request["purpose"]},
            )

        other_pending = [
            item
            for item in self.db.list_disbursement_requests(status="pending")
            if item["request_id"] != request["request_id"]
        ]
        network: list[dict[str, Any]] = [
            {
                "request_id": "__offset__",
                "payee_org": request["payee_org"],
                "purpose": request["purpose"],
                "amount_cents": offset_amount,
            }
        ]
        if cash_amount > 0:
            network.append(
                {
                    "request_id": "__cash__",
                    "payee_org": request["payee_org"],
                    "purpose": request["purpose"],
                    "amount_cents": cash_amount,
                }
            )
        for item in other_pending:
            network.append(
                {
                    "request_id": item["request_id"],
                    "payee_org": item["payee_org"],
                    "purpose": item["purpose"],
                    "amount_cents": int(item["amount_cents"]),
                }
            )

        try:
            if forced is not None:
                plan = allocate_with_forced(
                    network, batches_map, {"__offset__": forced}
                )
            else:
                plan = solve_allocations(
                    network,
                    batches_map,
                    allowed_batches={"__offset__": enabled_scope_batches},
                )
        except FundingError as exc:
            raise ServiceError(
                409,
                "OFFSET_SETTLEMENT_UNFUNDABLE",
                "the offset split, cash remainder and other pending requests cannot all "
                "be funded simultaneously; the settlement was not applied",
                dict(exc.details, causing_code=exc.code),
            ) from exc

        offset_alloc = {
            batch_id: int(amount)
            for batch_id, amount in plan.get("__offset__", {}).items()
            if int(amount) > 0
        }
        cash_alloc = {
            batch_id: int(amount)
            for batch_id, amount in plan.get("__cash__", {}).items()
            if int(amount) > 0
        }
        if sum(offset_alloc.values()) != offset_amount:  # pragma: no cover - solver invariant
            raise ServiceError(500, "OFFSET_PLAN_MISMATCH", "offset plan does not cover the amount")
        if sum(cash_alloc.values()) != cash_amount:  # pragma: no cover - solver invariant
            raise ServiceError(500, "CASH_PLAN_MISMATCH", "cash plan does not cover the remainder")
        return plan, offset_alloc, cash_alloc, other_pending

    def _insert_offset_cash_instruction(
        self,
        conn: sqlite3.Connection,
        *,
        request_id: str,
        cash_alloc: dict[str, int],
        actor_org: str,
        now: str,
    ) -> str:
        """Freeze the cash remainder of an offset settlement as one instruction."""
        instruction_id = new_id("bi")
        conn.execute(
            """
            INSERT INTO bank_instructions(
                instruction_id, status, operation_key, actor_org, created_at, sent_at
            ) VALUES(?,?,?,?,?,?)
            """,
            (instruction_id, "sent", None, actor_org, now, now),
        )
        line_no = 0
        for batch_id in sorted(cash_alloc):
            amount = cash_alloc[batch_id]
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
                (
                    new_id("bil"),
                    instruction_id,
                    line_no,
                    request_id,
                    batch_id,
                    amount,
                    "open",
                    now,
                ),
            )
        return instruction_id

    # ---------------------------------------------------------------- views
    @staticmethod
    def _recovery_payment_view(payment: dict[str, Any]) -> dict[str, Any]:
        return {
            "receipt_no": payment["receipt_no"],
            "recovery_no": payment["recovery_no"],
            "amount_cents": int(payment["amount_cents"]),
            "event_seq": int(payment["event_seq"]),
            "actor_org": payment["actor_org"],
            "created_at": payment["created_at"],
        }

    def _offset_settlement_view(
        self, settlement: dict[str, Any], *, finance: bool
    ) -> dict[str, Any]:
        lines = self.db.list_offset_settlement_lines(settlement["offset_id"])
        view: dict[str, Any] = {
            "offset_id": settlement["offset_id"],
            "request_id": settlement["request_id"],
            "signoff_id": settlement["signoff_id"],
            "recovery_no": settlement["recovery_no"],
            "debtor_org": settlement["debtor_org"],
            "offset_cents": int(settlement["offset_cents"]),
            "cash_cents": int(settlement["cash_cents"]),
            "instruction_id": settlement["instruction_id"],
            "event_seq": int(settlement["event_seq"]),
            "actor_org": settlement["actor_org"],
            "created_at": settlement["created_at"],
        }
        if finance:
            view["offset_allocations"] = [
                {"batch_id": line["batch_id"], "amount_cents": int(line["amount_cents"])}
                for line in lines
            ]
            cash_allocations: list[dict[str, Any]] = []
            instruction = None
            if settlement["instruction_id"]:
                instruction = self.db.get_bank_instruction(settlement["instruction_id"])
                if instruction:
                    for line in instruction["lines"]:
                        if line["request_id"] == settlement["request_id"]:
                            cash_allocations.append(
                                {
                                    "line_id": line["line_id"],
                                    "batch_id": line["batch_id"],
                                    "amount_cents": int(line["amount_cents"]),
                                    "status": line["status"],
                                }
                            )
                    view["instruction"] = self._instruction_view(instruction)
            view["cash_allocations"] = cash_allocations
        elif settlement["instruction_id"]:
            # Institution progress view: amounts and instruction reference are
            # visible; internal batch wiring is not.
            instruction = self.db.get_bank_instruction(settlement["instruction_id"])
            if instruction:
                view["instruction"] = self._payee_instruction_view(
                    instruction, settlement["debtor_org"]
                )
        return view

    def _recovery_order_view(
        self, order: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        finance = self._recovery_is_finance(actor)
        payments = self.db.list_recovery_payments(order["recovery_no"])
        settlements = self.db.list_offset_settlements(recovery_no=order["recovery_no"])
        paid = sum(int(row["amount_cents"]) for row in payments)
        offset_total = sum(int(row["offset_cents"]) for row in settlements)
        principal = int(order["principal_cents"])
        return {
            "recovery_no": order["recovery_no"],
            "decision_ref": order["decision_ref"],
            "decision_effective_date": order.get("decision_effective_date"),
            "debtor_org": order["debtor_org"],
            "principal_cents": principal,
            "status": order["status"],
            "event_seq": order.get("event_seq"),
            "created_at": order["created_at"],
            "updated_at": order["updated_at"],
            "settled_at": order.get("settled_at"),
            "paid_cents": paid,
            "offset_cents": offset_total,
            "settled_cents": paid + offset_total,
            "remaining_cents": max(0, principal - paid - offset_total),
            "payments": [self._recovery_payment_view(row) for row in payments],
            "offset_settlements": [
                self._offset_settlement_view(item, finance=finance) for item in settlements
            ],
        }

    # ---------------------------------------------------------------- reads
    def list_recovery_orders(self, actor: dict[str, str | None]) -> dict[str, Any]:
        org = self._recovery_reader(actor)
        finance = self._recovery_is_finance(actor)
        orders = self.db.list_recovery_orders(None if finance else org)
        return {
            "recovery_orders": [
                self._recovery_order_view(order, actor) for order in orders
            ]
        }

    def get_recovery_order(
        self, recovery_no: str, actor: dict[str, str | None]
    ) -> dict[str, Any]:
        org = self._recovery_reader(actor)
        order = self.db.get_recovery_order(recovery_no)
        if not order:
            raise ServiceError(404, "RECOVERY_ORDER_NOT_FOUND", "recovery order does not exist")
        if not self._recovery_is_finance(actor) and order["debtor_org"] != org:
            raise ServiceError(
                403,
                "RECOVERY_READ_FORBIDDEN",
                "only the debtor organization may read this recovery order",
            )
        return {"recovery_order": self._recovery_order_view(order, actor)}

    def list_recovery_payments(
        self, actor: dict[str, str | None], query: dict[str, str | None] | None = None
    ) -> dict[str, Any]:
        org = self._recovery_reader(actor)
        finance = self._recovery_is_finance(actor)
        recovery_no = (query or {}).get("recovery_no")
        if not finance:
            if recovery_no:
                order = self.db.get_recovery_order(recovery_no)
                if not order:
                    raise ServiceError(
                        404, "RECOVERY_ORDER_NOT_FOUND", "recovery order does not exist"
                    )
                if order["debtor_org"] != org:
                    raise ServiceError(
                        403, "RECOVERY_READ_FORBIDDEN", "this recovery order belongs to another org"
                    )
            else:
                own_numbers = {
                    order["recovery_no"] for order in self.db.list_recovery_orders(org)
                }
                rows = [
                    row
                    for row in self.db.list_recovery_payments()
                    if row["recovery_no"] in own_numbers
                ]
                return {"payments": [self._recovery_payment_view(row) for row in rows]}
        rows = self.db.list_recovery_payments(recovery_no)
        return {"payments": [self._recovery_payment_view(row) for row in rows]}

    def list_offset_settlements(
        self, actor: dict[str, str | None], query: dict[str, str | None] | None = None
    ) -> dict[str, Any]:
        org = self._recovery_reader(actor)
        finance = self._recovery_is_finance(actor)
        query = query or {}
        filters = {
            "request_id": query.get("request_id"),
            "recovery_no": query.get("recovery_no"),
            "signoff_id": query.get("signoff_id"),
        }
        rows = self.db.list_offset_settlements(**filters)
        if not finance:
            rows = [row for row in rows if row["debtor_org"] == org]
        return {
            "offset_settlements": [
                self._offset_settlement_view(row, finance=finance) for row in rows
            ]
        }

    def recovery_overview(self, actor: dict[str, str | None]) -> dict[str, Any]:
        self._recovery_reader(actor)
        if not self._recovery_is_finance(actor):
            raise ServiceError(403, "FINANCE_ONLY", "recovery overview is readable by finance only")
        return {
            "recovery_orders": [
                self._recovery_order_view(order, actor)
                for order in self.db.list_recovery_orders()
            ],
            "payments": [
                self._recovery_payment_view(row)
                for row in self.db.list_recovery_payments()
            ],
            "offset_settlements": [
                self._offset_settlement_view(row, finance=True)
                for row in self.db.list_offset_settlements()
            ],
            "fund_batches": [
                self._fund_batch_view(batch) for batch in self.db.list_fund_batches()
            ],
            "events": self.db.list_recovery_events(),
        }
