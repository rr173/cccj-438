"""Expenditure reconciliation: prove that disbursed grant money was spent.

After a sign-off's money has actually arrived, the institution applies to
reconcile (核销) that arrived money against finance-verified expenditure
tickets (票据).  The alliance finance team registers each ticket with a unique
number, the owning institution and a reconcilable amount; a correction under
the same number revises that amount, and ``0`` voids the ticket.

A reconciliation document has two details that must agree in total:

* the tickets used -- each line names a ticket of the applicant institution and
  the amount taken from it;
* the arrived receipts used -- each line names one bank ``arrival`` receipt
  whose money arrived at this institution, again with the amount taken.

Amounts are integer cents.  Every line is positive and each ticket number or
receipt number appears at most once per detail.  Both details need at least
one line.  The document keeps its line numbers and order, and stays *pending*
until finance confirms the whole document; a pending document does not consume
any quota.  Confirmation checks the whole document atomically against the
current ceilings:

* a ticket's confirmed validity across the institution's own reconciliations
  may not exceed the ticket's current reconcilable amount;
* an arrival receipt's confirmed validity may not exceed the arrival amount
  minus every verified bank return that references it.

If any ceiling would be exceeded the whole document stays pending.

Later corrections and returns only reduce what already counts: a ticket whose
amount drops below what is valid, or a return on a referenced arrival, reduces
only the excess.  The reduction starts with the most recently confirmed
document that still uses that quota and walks backwards; each reduction takes
the amount from that document's quota side (latest line first) and releases the
same amount from the other side's latest lines.  Money released can back later
applications, but a later increase or a fresh arrival never restores an amount
that was already reduced.

Together with confirmations, ticket corrections and bank returns, every
mutating operation receives one global ``reconciliation_events`` sequence, so
concurrent changes always admit a single complete "what happened before what"
explanation and a return is recorded together with its reductions.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any

from .allocation import parse_amount
from .disbursement import payload_fingerprint
from .errors import ServiceError
from .storage import new_id, utc_now


def parse_non_negative(value: Any, *, field: str = "amount_cents") -> int:
    """Accept a non-negative integer number of cents (0 voids a ticket)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer number of cents")
    return int(value)


class ReconciliationMixin:
    # ------------------------------------------------------------- identity
    def _reconciliation_actor_org(self, actor: dict[str, str | None]) -> str:
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        return org

    def _require_finance(self, actor: dict[str, str | None]) -> None:
        if (actor.get("role") or "member") != "admin":
            raise ServiceError(
                403,
                "FINANCE_ADMIN_REQUIRED",
                "tickets are registered and reconciliations confirmed by alliance finance (role=admin)",
            )

    # -------------------------------------------------------- idempotency
    def _reconciliation_idempotency(
        self,
        conn: sqlite3.Connection,
        key: str | None,
        kind: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """In-transaction replay guard for reconciliation writes."""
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
                "operation number was already used for a different kind of operation",
                {"existing_operation": row["operation_kind"]},
            )
        if row["payload_fingerprint"] != payload_fingerprint(payload):
            raise ServiceError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "operation number was already used with different content",
            )
        result = copy.deepcopy(json.loads(row["result_json"]))
        result["replayed"] = True
        return result

    def _store_reconciliation_operation(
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
    def _ticket_valid(self, ticket_no: str) -> int:
        return sum(
            int(line["valid_cents"])
            for line in self.db.list_expenditure_reconciliation_lines(
                detail_side="ticket", reference_no=ticket_no
            )
        )

    def _receipt_valid(self, receipt_no: str) -> int:
        return sum(
            int(line["valid_cents"])
            for line in self.db.list_expenditure_reconciliation_lines(
                detail_side="receipt", reference_no=receipt_no
            )
        )

    def _receipt_returned(self, receipt_no: str) -> int:
        return sum(
            int(row["amount_cents"])
            for row in self.db.list_bank_receipts()
            if row["receipt_type"] == "return"
            and row.get("referenced_receipt_no") == receipt_no
        )

    def _receipt_ceiling(self, receipt_no: str) -> int:
        receipt = self.db.get_bank_receipt(receipt_no)
        if not receipt or receipt["receipt_type"] != "arrival":
            return 0
        return max(0, int(receipt["amount_cents"]) - self._receipt_returned(receipt_no))

    # --------------------------------------------------------------- tickets
    def register_expenditure_ticket(
        self, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        """Register a ticket, or correct (possibly void) an existing number."""
        self._require_finance(actor)
        ticket_no = payload.get("ticket_no") or payload.get("invoice_no")
        if not isinstance(ticket_no, str) or not ticket_no.strip():
            raise ServiceError(400, "INVALID_TICKET", "ticket_no is required")
        ticket_no = ticket_no.strip()
        org_id = payload.get("org_id")
        if not isinstance(org_id, str) or not org_id.strip():
            raise ServiceError(400, "INVALID_TICKET", "org_id is required")
        org_id = org_id.strip()
        if not self.db.get_org(org_id):
            raise ServiceError(404, "ORG_NOT_FOUND", "ticket owner organization does not exist")
        if "amount_cents" not in payload:
            raise ServiceError(400, "INVALID_TICKET", "amount_cents is required (0 voids the ticket)")
        try:
            amount = parse_non_negative(payload["amount_cents"], field="amount_cents")
        except ValueError as exc:
            raise ServiceError(400, "INVALID_TICKET", str(exc)) from exc

        key = payload.get("idempotency_key")
        normalized = {"ticket_no": ticket_no, "org_id": org_id, "amount_cents": amount}
        now = utc_now()
        with self.db.tx() as conn:
            replay = self._reconciliation_idempotency(conn, key, "register_expenditure_ticket", normalized)
            if replay is not None:
                return replay
            current = self.db.get_expenditure_ticket(ticket_no)
            reductions: list[dict[str, Any]] = []
            if current is not None and current["org_id"] != org_id:
                raise ServiceError(
                    409,
                    "TICKET_ORG_MISMATCH",
                    "the correction names a different owning institution",
                    {"ticket_no": ticket_no, "org_id": current["org_id"]},
                )
            if current is not None and int(current["amount_cents"]) == amount:
                # Re-registering the current value is a replay, not a change.
                return {"ticket": self._ticket_view(current), "reductions": [], "replayed": True}
            if current is None:
                event_seq = self.db.next_reconciliation_event(
                    conn,
                    "ticket_registered",
                    actor["org"],
                    {"ticket_no": ticket_no, "org_id": org_id, "amount_cents": amount, "operation_key": key},
                    now,
                )
                conn.execute(
                    """
                    INSERT INTO expenditure_tickets(
                        ticket_no, org_id, amount_cents, registered_amount_cents, status,
                        operation_key, actor_org, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        ticket_no,
                        org_id,
                        amount,
                        amount,
                        "active" if amount > 0 else "void",
                        key,
                        actor["org"],
                        now,
                        now,
                    ),
                )
            else:
                previous = int(current["amount_cents"])
                event_seq = self.db.next_reconciliation_event(
                    conn,
                    "ticket_corrected",
                    actor["org"],
                    {
                        "ticket_no": ticket_no,
                        "org_id": org_id,
                        "previous_amount_cents": previous,
                        "new_amount_cents": amount,
                        "operation_key": key,
                    },
                    now,
                )
                conn.execute(
                    """
                    INSERT INTO expenditure_ticket_corrections(
                        correction_id, ticket_no, previous_amount_cents, new_amount_cents,
                        operation_key, actor_org, event_seq, created_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (new_id("tcorr"), ticket_no, previous, amount, key, actor["org"], event_seq, now),
                )
                conn.execute(
                    """
                    UPDATE expenditure_tickets
                    SET amount_cents=?, status=?, operation_key=?, updated_at=?
                    WHERE ticket_no=?
                    """,
                    (amount, "active" if amount > 0 else "void", key, now, ticket_no),
                )
                # Only a downward correction can overrun the new ceiling.
                reductions = self._reduce_quota(
                    conn,
                    "ticket",
                    ticket_no,
                    new_ceiling=amount,
                    cause_kind="ticket_correction",
                    cause_ref=ticket_no,
                    cause_event_seq=event_seq,
                    detail={"ticket_no": ticket_no, "previous_amount_cents": previous, "new_amount_cents": amount},
                    now=now,
                )
            ticket = self.db.get_expenditure_ticket(ticket_no)
            result = {
                "ticket": self._ticket_view(ticket),
                "reductions": reductions,
                "replayed": False,
            }
            self._store_reconciliation_operation(
                conn, key, "register_expenditure_ticket", normalized, result, now
            )
        return result

    # ---------------------------------------------------------- applications
    def create_reconciliation(
        self, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        org_id = self._reconciliation_actor_org(actor)
        signoff_id = payload.get("signoff_id")
        if not isinstance(signoff_id, str) or not signoff_id:
            raise ServiceError(400, "INVALID_RECONCILIATION", "signoff_id is required")
        signoff = self.db.get_signoff(signoff_id)
        if not signoff:
            raise ServiceError(404, "SIGNOFF_NOT_FOUND", "sign-off does not exist")
        if signoff["signer_org"] != org_id:
            raise ServiceError(
                403,
                "RECONCILIATION_ORG_MISMATCH",
                "only the signing institution may reconcile this sign-off",
                {"signoff_id": signoff_id},
            )

        ticket_lines = self._parse_detail(payload.get("tickets"), "ticket", org_id)
        receipt_lines = self._parse_detail(payload.get("receipts"), "receipt", org_id)
        ticket_total = sum(line["amount_cents"] for line in ticket_lines)
        receipt_total = sum(line["amount_cents"] for line in receipt_lines)
        if ticket_total != receipt_total:
            raise ServiceError(
                409,
                "RECONCILIATION_TOTAL_MISMATCH",
                "the ticket detail and the arrived-receipt detail must total the same",
                {"ticket_total_cents": ticket_total, "receipt_total_cents": receipt_total},
            )

        key = payload.get("idempotency_key")
        normalized = {
            "org_id": org_id,
            "signoff_id": signoff_id,
            "tickets": [
                {"line_no": line["line_no"], "ticket_no": line["reference_no"], "amount_cents": line["amount_cents"]}
                for line in ticket_lines
            ],
            "receipts": [
                {"line_no": line["line_no"], "receipt_no": line["reference_no"], "amount_cents": line["amount_cents"]}
                for line in receipt_lines
            ],
        }
        now = utc_now()
        with self.db.tx() as conn:
            replay = self._reconciliation_idempotency(conn, key, "create_reconciliation", normalized)
            if replay is not None:
                return replay
            # Validate quota again under the write lock.
            for line in ticket_lines:
                self._ticket_line(line["reference_no"], org_id, line["amount_cents"])
            for line in receipt_lines:
                self._receipt_line(line["reference_no"], org_id, line["amount_cents"])
            reconciliation_id = new_id("reco")
            event_seq = self.db.next_reconciliation_event(
                conn,
                "reconciliation_applied",
                actor["org"],
                {
                    "reconciliation_id": reconciliation_id,
                    "signoff_id": signoff_id,
                    "total_cents": ticket_total,
                },
                now,
            )
            conn.execute(
                """
                INSERT INTO expenditure_reconciliations(
                    reconciliation_id, org_id, signoff_id, status, total_cents,
                    ticket_total_cents, receipt_total_cents, operation_key, actor_org,
                    confirm_event_seq, created_at, confirmed_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    reconciliation_id,
                    org_id,
                    signoff_id,
                    "pending",
                    ticket_total,
                    ticket_total,
                    receipt_total,
                    key,
                    actor["org"],
                    None,
                    now,
                    None,
                ),
            )
            for side, lines in (("ticket", ticket_lines), ("receipt", receipt_lines)):
                for line in lines:
                    conn.execute(
                        """
                        INSERT INTO expenditure_reconciliation_lines(
                            line_id, reconciliation_id, detail_side, line_no,
                            reference_no, amount_cents, valid_cents, created_at
                        ) VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (
                            new_id("recline"),
                            reconciliation_id,
                            side,
                            line["line_no"],
                            line["reference_no"],
                            line["amount_cents"],
                            0,  # pending lines do not consume quota
                            now,
                        ),
                    )
            result = {
                "reconciliation": self._reconciliation_view(reconciliation_id),
                "event_seq": event_seq,
                "replayed": False,
            }
            self._store_reconciliation_operation(conn, key, "create_reconciliation", normalized, result, now)
        return result

    def _parse_detail(self, raw: Any, side: str, org_id: str) -> list[dict[str, Any]]:
        ref_field = "ticket_no" if side == "ticket" else "receipt_no"
        if not isinstance(raw, list) or not raw:
            raise ServiceError(
                400, "INVALID_RECONCILIATION", f"{side} detail must contain at least one line"
            )
        seen_refs: set[str] = set()
        seen_numbers: set[int] = set()
        lines: list[dict[str, Any]] = []
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise ServiceError(400, "INVALID_RECONCILIATION", f"{side} line {index} must be an object")
            line_no = entry.get("line_no", index + 1)
            if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no < 1:
                raise ServiceError(
                    400, "INVALID_RECONCILIATION", f"{side} line {index} needs a positive integer line_no"
                )
            if line_no in seen_numbers:
                raise ServiceError(
                    409,
                    "RECONCILIATION_LINE_DUPLICATE",
                    f"line_no {line_no} appears twice in the {side} detail",
                )
            seen_numbers.add(line_no)
            reference = entry.get(ref_field)
            if not isinstance(reference, str) or not reference.strip():
                raise ServiceError(
                    400, "INVALID_RECONCILIATION", f"{side} line {index} needs {ref_field}"
                )
            reference = reference.strip()
            if reference in seen_refs:
                raise ServiceError(
                    409,
                    "RECONCILIATION_LINE_DUPLICATE",
                    f"{ref_field} {reference} is listed more than once in one detail",
                    {"reference_no": reference},
                )
            seen_refs.add(reference)
            try:
                amount = parse_amount(entry.get("amount_cents"), field="amount_cents")
            except ValueError as exc:
                raise ServiceError(400, "INVALID_RECONCILIATION", f"{side} line {line_no}: {exc}") from exc
            if side == "ticket":
                self._ticket_line(reference, org_id, amount)
            else:
                self._receipt_line(reference, org_id, amount)
            lines.append({"line_no": line_no, "reference_no": reference, "amount_cents": amount})
        lines.sort(key=lambda item: item["line_no"])
        return lines

    def _ticket_line(self, ticket_no: str, org_id: str, amount: int) -> None:
        ticket = self.db.get_expenditure_ticket(ticket_no)
        if not ticket:
            raise ServiceError(404, "TICKET_NOT_FOUND", f"ticket {ticket_no} does not exist")
        if ticket["org_id"] != org_id:
            raise ServiceError(
                403,
                "TICKET_ORG_MISMATCH",
                f"ticket {ticket_no} belongs to another institution",
                {"ticket_no": ticket_no},
            )
        valid = self._ticket_valid(ticket_no)
        if valid >= int(ticket["amount_cents"]):
            raise ServiceError(
                409,
                "TICKET_EXHAUSTED",
                f"ticket {ticket_no} has no remaining reconcilable amount",
                {"ticket_no": ticket_no, "amount_cents": int(ticket["amount_cents"]), "valid_cents": valid},
            )

    def _receipt_line(self, receipt_no: str, org_id: str, amount: int) -> None:
        receipt = self.db.get_bank_receipt(receipt_no)
        if not receipt:
            raise ServiceError(404, "RECEIPT_NOT_FOUND", f"receipt {receipt_no} does not exist")
        if receipt["receipt_type"] != "arrival":
            raise ServiceError(
                409,
                "RECEIPT_NOT_ARRIVAL",
                f"receipt {receipt_no} is not a bank arrival receipt",
                {"receipt_no": receipt_no},
            )
        request = self.db.get_disbursement_request(receipt["request_id"])
        if not request or request["payee_org"] != org_id:
            raise ServiceError(
                403,
                "RECEIPT_ORG_MISMATCH",
                f"receipt {receipt_no} did not arrive at this institution",
                {"receipt_no": receipt_no},
            )
        if self._receipt_valid(receipt_no) >= self._receipt_ceiling(receipt_no):
            raise ServiceError(
                409,
                "RECEIPT_EXHAUSTED",
                f"receipt {receipt_no} has no remaining arrived amount",
                {
                    "receipt_no": receipt_no,
                    "arrival_cents": int(receipt["amount_cents"]),
                    "ceiling_cents": self._receipt_ceiling(receipt_no),
                },
            )

    # ----------------------------------------------------------- confirmation
    def confirm_reconciliation(
        self, reconciliation_id: str, payload: dict[str, Any], actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._require_finance(actor)
        key = payload.get("idempotency_key")
        normalized = {"reconciliation_id": reconciliation_id, "operation_key": key}
        now = utc_now()
        with self.db.tx() as conn:
            replay = self._reconciliation_idempotency(conn, key, "confirm_reconciliation", normalized)
            if replay is not None:
                return replay
            document = self.db.get_expenditure_reconciliation(reconciliation_id)
            if not document:
                raise ServiceError(404, "RECONCILIATION_NOT_FOUND", "reconciliation document does not exist")
            if document["status"] == "confirmed":
                return {
                    "reconciliation": self._reconciliation_view(reconciliation_id),
                    "replayed": True,
                }

            ticket_lines = self.db.list_expenditure_reconciliation_lines(
                reconciliation_id=reconciliation_id, detail_side="ticket"
            )
            receipt_lines = self.db.list_expenditure_reconciliation_lines(
                reconciliation_id=reconciliation_id, detail_side="receipt"
            )

            ticket_requested: dict[str, int] = {}
            for line in ticket_lines:
                ticket_requested[line["reference_no"]] = ticket_requested.get(line["reference_no"], 0) + int(
                    line["amount_cents"]
                )
            receipt_requested: dict[str, int] = {}
            for line in receipt_lines:
                receipt_requested[line["reference_no"]] = receipt_requested.get(line["reference_no"], 0) + int(
                    line["amount_cents"]
                )

            shortfalls: list[dict[str, Any]] = []
            for ticket_no, requested in sorted(ticket_requested.items()):
                ticket = self.db.get_expenditure_ticket(ticket_no)
                if not ticket or ticket["org_id"] != document["org_id"]:
                    raise ServiceError(
                        409,
                        "TICKET_NOT_AVAILABLE",
                        f"ticket {ticket_no} is no longer available for this institution",
                        {"ticket_no": ticket_no},
                    )
                ceiling = int(ticket["amount_cents"])
                used = self._ticket_valid(ticket_no)
                if used + requested > ceiling:
                    shortfalls.append(
                        {
                            "quota_side": "ticket",
                            "reference_no": ticket_no,
                            "ceiling_cents": ceiling,
                            "already_valid_cents": used,
                            "remaining_cents": max(0, ceiling - used),
                            "requested_cents": requested,
                        }
                    )
            for receipt_no, requested in sorted(receipt_requested.items()):
                receipt = self.db.get_bank_receipt(receipt_no)
                if not receipt or receipt["receipt_type"] != "arrival":
                    raise ServiceError(
                        409,
                        "RECEIPT_NOT_AVAILABLE",
                        f"receipt {receipt_no} is no longer an arrival receipt",
                        {"receipt_no": receipt_no},
                    )
                ceiling = self._receipt_ceiling(receipt_no)
                used = self._receipt_valid(receipt_no)
                if used + requested > ceiling:
                    shortfalls.append(
                        {
                            "quota_side": "receipt",
                            "reference_no": receipt_no,
                            "ceiling_cents": ceiling,
                            "already_valid_cents": used,
                            "remaining_cents": max(0, ceiling - used),
                            "requested_cents": requested,
                        }
                    )
            if shortfalls:
                raise ServiceError(
                    409,
                    "RECONCILIATION_QUOTA_SHORT",
                    "current ticket or arrived-receipt ceilings cannot cover the whole document; it stays pending",
                    {"reconciliation_id": reconciliation_id, "shortfalls": shortfalls},
                )

            event_seq = self.db.next_reconciliation_event(
                conn,
                "reconciliation_confirmed",
                actor["org"],
                {"reconciliation_id": reconciliation_id, "total_cents": int(document["total_cents"])},
                now,
            )
            conn.execute(
                """
                UPDATE expenditure_reconciliations
                SET status='confirmed', confirm_event_seq=?, confirmed_at=?
                WHERE reconciliation_id=?
                """,
                (event_seq, now, reconciliation_id),
            )
            for line in ticket_lines + receipt_lines:
                conn.execute(
                    "UPDATE expenditure_reconciliation_lines SET valid_cents=amount_cents WHERE line_id=?",
                    (line["line_id"],),
                )
            result = {
                "reconciliation": self._reconciliation_view(reconciliation_id),
                "event_seq": event_seq,
                "replayed": False,
            }
            self._store_reconciliation_operation(conn, key, "confirm_reconciliation", normalized, result, now)
        return result

    # ---------------------------------------------------- bank return trigger
    def reduce_for_bank_return(
        self, conn: sqlite3.Connection, receipt_no: str, event_seq: int, now: str
    ) -> list[dict[str, Any]]:
        """Reduce confirmed validity of one arrival after a verified return."""
        receipt = self.db.get_bank_receipt(receipt_no)
        if not receipt or receipt["receipt_type"] != "arrival":
            return []
        ceiling = self._receipt_ceiling(receipt_no)
        return self._reduce_quota(
            conn,
            "receipt",
            receipt_no,
            new_ceiling=ceiling,
            cause_kind="bank_return",
            cause_ref=receipt_no,
            cause_event_seq=event_seq,
            detail={
                "receipt_no": receipt_no,
                "arrival_cents": int(receipt["amount_cents"]),
                "returned_cents": self._receipt_returned(receipt_no),
                "ceiling_cents": ceiling,
            },
            now=now,
        )

    # ----------------------------------------------------- reduction engine
    def _reduce_quota(
        self,
        conn: sqlite3.Connection,
        side: str,
        reference_no: str,
        *,
        new_ceiling: int,
        cause_kind: str,
        cause_ref: str,
        cause_event_seq: int,
        detail: dict[str, Any],
        now: str,
    ) -> list[dict[str, Any]]:
        excess = self._quota_valid(side, reference_no) - max(0, int(new_ceiling))
        if excess <= 0:
            return []

        docs: list[tuple[int, dict[str, Any]]] = []
        for line in self.db.list_expenditure_reconciliation_lines(
            detail_side=side, reference_no=reference_no
        ):
            if int(line["valid_cents"]) <= 0:
                continue
            document = self.db.get_expenditure_reconciliation(line["reconciliation_id"])
            if not document or document["status"] != "confirmed":
                continue
            docs.append((int(document["confirm_event_seq"] or 0), line))
        docs.sort(
            key=lambda item: (item[0], item[1]["reconciliation_id"], int(item[1]["line_no"])),
            reverse=True,
        )

        quota_running = self._quota_valid(side, reference_no)
        group_id = new_id("redg")
        reductions: list[dict[str, Any]] = []
        for _confirm_seq, line in docs:
            if excess <= 0:
                break
            line_valid_before = int(line["valid_cents"])
            take = min(excess, line_valid_before)
            if take <= 0:
                continue
            other_side = "receipt" if side == "ticket" else "ticket"
            release_lines = self._release_other_side(
                conn, line["reconciliation_id"], other_side, take
            )
            reduction_id = new_id("red")
            conn.execute(
                """
                INSERT INTO expenditure_reductions(
                    reduction_id, group_id, cause_kind, cause_ref, cause_event_seq, cause_json,
                    quota_side, quota_ref, reconciliation_id, amount_cents, event_seq, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    reduction_id,
                    group_id,
                    cause_kind,
                    cause_ref,
                    cause_event_seq,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    side,
                    reference_no,
                    line["reconciliation_id"],
                    take,
                    cause_event_seq,
                    now,
                ),
            )
            conn.execute(
                "UPDATE expenditure_reconciliation_lines SET valid_cents = valid_cents - ? WHERE line_id=?",
                (take, line["line_id"]),
            )
            conn.execute(
                """
                INSERT INTO expenditure_reduction_lines(
                    reduction_id, line_id, detail_side, role, line_no, reference_no,
                    amount_cents, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    reduction_id,
                    line["line_id"],
                    side,
                    "quota",
                    int(line["line_no"]),
                    reference_no,
                    take,
                    now,
                ),
            )
            for release in release_lines:
                conn.execute(
                    """
                    INSERT INTO expenditure_reduction_lines(
                        reduction_id, line_id, detail_side, role, line_no, reference_no,
                        amount_cents, created_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        reduction_id,
                        release["line_id"],
                        other_side,
                        "release",
                        release["line_no"],
                        release["reference_no"],
                        release["amount_cents"],
                        now,
                    ),
                )

            quota_after = quota_running - take
            reductions.append(
                {
                    "reduction_id": reduction_id,
                    "group_id": group_id,
                    "cause_kind": cause_kind,
                    "cause_ref": cause_ref,
                    "cause_event_seq": cause_event_seq,
                    "cause": detail,
                    "quota_side": side,
                    "quota_ref": reference_no,
                    "reconciliation_id": line["reconciliation_id"],
                    "amount_cents": take,
                    "released_cents": sum(item["amount_cents"] for item in release_lines),
                    "event_seq": cause_event_seq,
                    "created_at": now,
                    "quota_line": {
                        "line_id": line["line_id"],
                        "line_no": int(line["line_no"]),
                        "reference_no": reference_no,
                        "amount_cents": take,
                        "valid_cents_before": line_valid_before,
                        "valid_cents_after": line_valid_before - take,
                        "quota_valid_before": quota_running,
                        "quota_valid_after": quota_after,
                    },
                    "quota_lines": [
                        {
                            "line_id": line["line_id"],
                            "line_no": int(line["line_no"]),
                            "reference_no": reference_no,
                            "amount_cents": take,
                        }
                    ],
                    "release_lines": release_lines,
                }
            )
            quota_running = quota_after
            excess -= take

        if excess > 0:  # pragma: no cover - guarded by the accounting invariants
            raise ServiceError(
                500,
                "REDUCTION_INCOMPLETE",
                "cannot reduce the excess within the recorded valid amounts",
                {"quota_side": side, "reference_no": reference_no, "remaining_excess_cents": excess},
            )
        return reductions

    def _quota_valid(self, side: str, reference_no: str) -> int:
        if side == "ticket":
            return self._ticket_valid(reference_no)
        return self._receipt_valid(reference_no)

    def _release_other_side(
        self, conn: sqlite3.Connection, reconciliation_id: str, other_side: str, amount: int
    ) -> list[dict[str, Any]]:
        lines = self.db.list_expenditure_reconciliation_lines(
            reconciliation_id=reconciliation_id, detail_side=other_side
        )
        released: list[dict[str, Any]] = []
        remaining = amount
        for line in sorted(lines, key=lambda item: int(item["line_no"]), reverse=True):
            if remaining <= 0:
                break
            take = min(remaining, int(line["valid_cents"]))
            if take <= 0:
                continue
            conn.execute(
                "UPDATE expenditure_reconciliation_lines SET valid_cents = valid_cents - ? WHERE line_id=?",
                (take, line["line_id"]),
            )
            released.append(
                {
                    "line_id": line["line_id"],
                    "line_no": int(line["line_no"]),
                    "reference_no": line["reference_no"],
                    "amount_cents": take,
                    "valid_cents_before": int(line["valid_cents"]),
                    "valid_cents_after": int(line["valid_cents"]) - take,
                }
            )
            remaining -= take
        return released

    # ---------------------------------------------------------------- views
    def _ticket_view(self, ticket: dict[str, Any]) -> dict[str, Any]:
        valid = self._ticket_valid(ticket["ticket_no"])
        return {
            "ticket_no": ticket["ticket_no"],
            "org_id": ticket["org_id"],
            "amount_cents": int(ticket["amount_cents"]),
            "registered_amount_cents": int(ticket["registered_amount_cents"]),
            "status": ticket["status"],
            "valid_cents": valid,
            "remaining_cents": max(0, int(ticket["amount_cents"]) - valid),
            "created_at": ticket["created_at"],
            "updated_at": ticket["updated_at"],
            "corrections": self.db.list_expenditure_ticket_corrections(ticket["ticket_no"]),
        }

    @staticmethod
    def _reconciliation_line_view(line: dict[str, Any]) -> dict[str, Any]:
        return {
            "line_id": line["line_id"],
            "line_no": int(line["line_no"]),
            "reference_no": line["reference_no"],
            "amount_cents": int(line["amount_cents"]),
            "valid_cents": int(line["valid_cents"]),
            "reduced_cents": int(line["amount_cents"]) - int(line["valid_cents"]),
        }

    def _reduction_view(self, reduction: dict[str, Any]) -> dict[str, Any]:
        """Full audit view of a persisted reduction, both sides included."""
        if "quota_line" in reduction:  # freshly built in this call
            return reduction
        lines = self.db.list_expenditure_reduction_lines(reduction["reduction_id"])
        return {
            "reduction_id": reduction["reduction_id"],
            "group_id": reduction["group_id"],
            "cause_kind": reduction["cause_kind"],
            "cause_ref": reduction["cause_ref"],
            "cause_event_seq": int(reduction["cause_event_seq"]),
            "cause": reduction["cause"],
            "quota_side": reduction["quota_side"],
            "quota_ref": reduction["quota_ref"],
            "reconciliation_id": reduction["reconciliation_id"],
            "amount_cents": int(reduction["amount_cents"]),
            "event_seq": int(reduction["event_seq"]),
            "created_at": reduction["created_at"],
            "quota_lines": [
                {
                    "line_id": item["line_id"],
                    "line_no": int(item["line_no"]),
                    "reference_no": item["reference_no"],
                    "amount_cents": int(item["amount_cents"]),
                }
                for item in lines
                if item["role"] == "quota"
            ],
            "release_lines": [
                {
                    "line_id": item["line_id"],
                    "line_no": int(item["line_no"]),
                    "reference_no": item["reference_no"],
                    "amount_cents": int(item["amount_cents"]),
                }
                for item in lines
                if item["role"] == "release"
            ],
        }

    def _reconciliation_view(self, reconciliation_id: str) -> dict[str, Any]:
        document = self.db.get_expenditure_reconciliation(reconciliation_id)
        if not document:
            raise ServiceError(404, "RECONCILIATION_NOT_FOUND", "reconciliation document does not exist")
        ticket_lines = self.db.list_expenditure_reconciliation_lines(
            reconciliation_id=reconciliation_id, detail_side="ticket"
        )
        receipt_lines = self.db.list_expenditure_reconciliation_lines(
            reconciliation_id=reconciliation_id, detail_side="receipt"
        )
        valid_total = sum(int(line["valid_cents"]) for line in ticket_lines)
        return {
            "reconciliation_id": document["reconciliation_id"],
            "org_id": document["org_id"],
            "signoff_id": document["signoff_id"],
            "status": document["status"],
            "total_cents": int(document["total_cents"]),
            "ticket_total_cents": int(document["ticket_total_cents"]),
            "receipt_total_cents": int(document["receipt_total_cents"]),
            "valid_total_cents": valid_total,
            "reduced_total_cents": int(document["total_cents"]) - valid_total,
            "created_at": document["created_at"],
            "confirmed_at": document["confirmed_at"],
            "confirm_event_seq": document["confirm_event_seq"],
            "tickets": [self._reconciliation_line_view(line) for line in ticket_lines],
            "receipts": [self._reconciliation_line_view(line) for line in receipt_lines],
            "reductions": [
                self._reduction_view(item)
                for item in self.db.list_expenditure_reductions(
                    reconciliation_id=reconciliation_id
                )
            ],
        }

    # --------------------------------------------------------------- reads
    def list_expenditure_tickets(self, actor: dict[str, str | None]) -> dict[str, Any]:
        org = self._reconciliation_actor_org(actor)
        scoped = None if (actor.get("role") or "member") == "admin" else org
        return {"tickets": [self._ticket_view(ticket) for ticket in self.db.list_expenditure_tickets(scoped)]}

    def get_expenditure_ticket(self, ticket_no: str, actor: dict[str, str | None]) -> dict[str, Any]:
        org = self._reconciliation_actor_org(actor)
        ticket = self.db.get_expenditure_ticket(ticket_no)
        if not ticket:
            raise ServiceError(404, "TICKET_NOT_FOUND", "ticket does not exist")
        if (actor.get("role") or "member") != "admin" and ticket["org_id"] != org:
            raise ServiceError(403, "TICKET_READ_FORBIDDEN", "ticket belongs to another institution")
        return {"ticket": self._ticket_view(ticket)}

    def list_reconciliations(
        self, actor: dict[str, str | None], *, status: str | None = None, signoff_id: str | None = None
    ) -> dict[str, Any]:
        org = self._reconciliation_actor_org(actor)
        if status and status not in ("pending", "confirmed"):
            raise ServiceError(400, "INVALID_QUERY", "status must be pending or confirmed")
        scoped = None if (actor.get("role") or "member") == "admin" else org
        documents = self.db.list_expenditure_reconciliations(
            org_id=scoped, status=status, signoff_id=signoff_id
        )
        return {"reconciliations": [self._reconciliation_view(d["reconciliation_id"]) for d in documents]}

    def get_reconciliation(self, reconciliation_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        self._require_document_access(reconciliation_id, actor)
        return {"reconciliation": self._reconciliation_view(reconciliation_id)}

    def get_reconciliation_reductions(
        self, reconciliation_id: str, actor: dict[str, str | None]
    ) -> dict[str, Any]:
        self._require_document_access(reconciliation_id, actor)
        return {
            "reconciliation_id": reconciliation_id,
            "reductions": [
                self._reduction_view(item)
                for item in self.db.list_expenditure_reductions(
                    reconciliation_id=reconciliation_id
                )
            ],
        }

    def _require_document_access(self, reconciliation_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        org = self._reconciliation_actor_org(actor)
        document = self.db.get_expenditure_reconciliation(reconciliation_id)
        if not document:
            raise ServiceError(404, "RECONCILIATION_NOT_FOUND", "reconciliation document does not exist")
        if (actor.get("role") or "member") != "admin" and document["org_id"] != org:
            raise ServiceError(403, "RECONCILIATION_READ_FORBIDDEN", "document belongs to another institution")
        return document

    def reconciliation_overview(self, actor: dict[str, str | None]) -> dict[str, Any]:
        self._reconciliation_actor_org(actor)
        if (actor.get("role") or "member") != "admin":
            raise ServiceError(403, "FINANCE_ONLY", "reconciliation overview is readable by finance only")
        return {
            "tickets": [self._ticket_view(ticket) for ticket in self.db.list_expenditure_tickets()],
            "pending": [
                self._reconciliation_view(item["reconciliation_id"])
                for item in self.db.list_expenditure_reconciliations(status="pending")
            ],
            "confirmed": [
                self._reconciliation_view(item["reconciliation_id"])
                for item in self.db.list_expenditure_reconciliations(status="confirmed")
            ],
            "reductions": [self._reduction_view(item) for item in self.db.list_expenditure_reductions()],
            "history": self.db.list_reconciliation_events(),
        }
