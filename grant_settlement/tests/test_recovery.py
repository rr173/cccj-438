"""Tests for debt recovery orders, instalment repayments and grant offsets."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

from grant_settlement.demo import BETA, GAMMA, HttpClient, seed_demo
from grant_settlement.errors import ServiceError
from grant_settlement.server import GrantHTTPHandler
from grant_settlement.service import Service

FINANCE = {"org": "alliance", "role": "admin"}
GAMMA_READER = {"org": GAMMA, "role": "auditor"}
BETA_READER = {"org": BETA, "role": "auditor"}
PURPOSE = "q4-recovery"


def make_service(tmp_path: str, name: str = "recovery.db") -> tuple[Service, str]:
    service = Service(str(Path(tmp_path) / name))
    seed = seed_demo(service, create_signoff=True)
    return service, seed["initial_signoff_id"]


def make_batch(
    service: Service,
    batch_id: str,
    total: int,
    *,
    org: str = GAMMA,
    purpose: str = PURPOSE,
    offset_enabled: bool = False,
) -> dict:
    payload = {
        "batch_id": batch_id,
        "total_cents": total,
        "scope": [{"org_id": org, "purpose": purpose}],
    }
    if offset_enabled:
        payload["offset_enabled"] = True
    return service.create_fund_batch(payload, FINANCE)


def make_request(service: Service, signoff: str, amount: int, key: str | None = None,
                 purpose: str = PURPOSE) -> dict:
    payload = {"signoff_id": signoff, "purpose": purpose, "amount_cents": amount}
    if key:
        payload["idempotency_key"] = key
    return service.create_disbursement_request(payload, FINANCE)


def make_order(service: Service, recovery_no: str, principal: int, *,
               debtor: str = GAMMA, decision: str = "DEC-1", key: str | None = None) -> dict:
    payload = {
        "recovery_no": recovery_no,
        "decision_ref": decision,
        "debtor_org": debtor,
        "principal_cents": principal,
    }
    if key:
        payload["idempotency_key"] = key
    return service.create_recovery_order(payload, FINANCE)


class RecoveryOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_finance_only_and_validation(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_recovery_order(
                {"recovery_no": "r1", "decision_ref": "D1", "debtor_org": GAMMA,
                 "principal_cents": 100},
                GAMMA_READER,
            )
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "FINANCE_ADMIN_REQUIRED")

        with self.assertRaises(ServiceError) as ctx:
            self.service.create_recovery_order(
                {"recovery_no": "r1", "debtor_org": GAMMA, "principal_cents": 100},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "INVALID_RECOVERY_ORDER")

        with self.assertRaises(ServiceError) as ctx:
            make_order(self.service, "r1", 0)
        self.assertEqual(ctx.exception.code, "INVALID_RECOVERY_ORDER")

        with self.assertRaises(ServiceError) as ctx:
            make_order(self.service, "r1", 100, debtor="nobody")
        self.assertEqual(ctx.exception.code, "ORG_NOT_FOUND")

    def test_unique_number_duplicate_and_idempotent_replay(self) -> None:
        first = make_order(self.service, "rcv-1", 1000, key="ro-key-1")
        self.assertEqual(first["recovery_order"]["status"], "open")
        # Same number without the operation key is a hard duplicate.
        with self.assertRaises(ServiceError) as ctx:
            make_order(self.service, "rcv-1", 1000)
        self.assertEqual(ctx.exception.code, "RECOVERY_ORDER_EXISTS")
        # Same idempotency key + same content replays the original result.
        replay = make_order(self.service, "rcv-1", 1000, key="ro-key-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["recovery_order"]["recovery_no"], "rcv-1")
        # Same key with changed content conflicts.
        with self.assertRaises(ServiceError) as ctx:
            make_order(self.service, "rcv-1", 1001, key="ro-key-1")
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_org_scoped_reads(self) -> None:
        make_order(self.service, "rcv-g", 1000, debtor=GAMMA)
        make_order(self.service, "rcv-b", 1000, debtor=BETA)
        gamma_orders = self.service.list_recovery_orders(GAMMA_READER)["recovery_orders"]
        self.assertEqual([o["recovery_no"] for o in gamma_orders], ["rcv-g"])
        with self.assertRaises(ServiceError) as ctx:
            self.service.get_recovery_order("rcv-b", GAMMA_READER)
        self.assertEqual(ctx.exception.code, "RECOVERY_READ_FORBIDDEN")
        finance = self.service.list_recovery_orders(FINANCE)["recovery_orders"]
        self.assertEqual({o["recovery_no"] for o in finance}, {"rcv-g", "rcv-b"})
        with self.assertRaises(ServiceError) as ctx:
            self.service.get_recovery_order("missing", FINANCE)
        self.assertEqual(ctx.exception.code, "RECOVERY_ORDER_NOT_FOUND")
        with self.assertRaises(ServiceError) as ctx:
            self.service.recovery_overview(GAMMA_READER)
        self.assertEqual(ctx.exception.code, "FINANCE_ONLY")


class RecoveryPaymentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        make_order(self.service, "rcv", 1000)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_instalments_cumulative_cap_and_settlement(self) -> None:
        first = self.service.register_recovery_payment(
            "rcv", {"receipt_no": "p1", "amount_cents": 300}, FINANCE
        )
        self.assertEqual(first["recovery_order"]["paid_cents"], 300)
        self.assertEqual(first["recovery_order"]["remaining_cents"], 700)
        second = self.service.register_recovery_payment(
            "rcv", {"receipt_no": "p2", "amount_cents": 700}, FINANCE
        )
        order = second["recovery_order"]
        self.assertEqual(order["paid_cents"], 1000)
        self.assertEqual(order["remaining_cents"], 0)
        self.assertEqual(order["status"], "settled")
        self.assertIsNotNone(order["settled_at"])
        # No further payment is accepted once the principal is fully cleared.
        with self.assertRaises(ServiceError) as ctx:
            self.service.register_recovery_payment(
                "rcv", {"receipt_no": "p3", "amount_cents": 1}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "RECOVERY_OVERPAYMENT")

    def test_overpayment_details_and_unknown_order(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.service.register_recovery_payment(
                "rcv", {"receipt_no": "p-bad", "amount_cents": 1001}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "RECOVERY_OVERPAYMENT")
        details = ctx.exception.details
        self.assertEqual(details["principal_cents"], 1000)
        self.assertEqual(details["remaining_cents"], 1000)
        with self.assertRaises(ServiceError) as ctx:
            self.service.register_recovery_payment(
                "nope", {"receipt_no": "p-x", "amount_cents": 10}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "RECOVERY_ORDER_NOT_FOUND")

    def test_receipt_number_idempotency_and_conflict(self) -> None:
        payload = {"receipt_no": "p-idem", "amount_cents": 250}
        first = self.service.register_recovery_payment("rcv", payload, FINANCE)
        self.assertFalse(first["replayed"])
        replay = self.service.register_recovery_payment("rcv", payload, FINANCE)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["payment"]["amount_cents"], 250)
        with self.assertRaises(ServiceError) as ctx:
            self.service.register_recovery_payment(
                "rcv", {"receipt_no": "p-idem", "amount_cents": 251}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")
        # The conflicting content never changed the balance.
        order = self.service.get_recovery_order("rcv", FINANCE)["recovery_order"]
        self.assertEqual(order["paid_cents"], 250)

    def test_payment_requires_finance(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.service.register_recovery_payment(
                "rcv", {"receipt_no": "p-x", "amount_cents": 10}, GAMMA_READER
            )
        self.assertEqual(ctx.exception.code, "FINANCE_ADMIN_REQUIRED")


class OffsetSettlementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        make_order(self.service, "rcv-g", 5000, debtor=GAMMA, key="ro-g")
        make_order(self.service, "rcv-b", 5000, debtor=BETA, key="ro-b")

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def _settle(self, request_id: str, amount: int, recovery: str = "rcv-g",
                key: str = "os", **extra):
        payload = {"recovery_no": recovery, "offset_cents": amount,
                   "idempotency_key": key}
        payload.update(extra)
        return self.service.settle_disbursement_offset(request_id, payload, FINANCE)

    def test_permission_and_org_mismatch(self) -> None:
        make_batch(self.service, "b", 5000, offset_enabled=True)
        req = make_request(self.service, self.signoff, 1000)
        with self.assertRaises(ServiceError) as ctx:
            self.service.settle_disbursement_offset(
                req["request"]["request_id"],
                {"recovery_no": "rcv-g", "offset_cents": 100}, GAMMA_READER,
            )
        self.assertEqual(ctx.exception.code, "FINANCE_ADMIN_REQUIRED")
        with self.assertRaises(ServiceError) as ctx:
            self._settle(req["request"]["request_id"], 100, recovery="rcv-b", key="os-x")
        self.assertEqual(ctx.exception.code, "RECOVERY_ORG_MISMATCH")

    def test_amount_bounds(self) -> None:
        make_batch(self.service, "b", 5000, offset_enabled=True)
        make_order(self.service, "rcv-small", 500, key="ro-small")
        req = make_request(self.service, self.signoff, 1000)
        # Larger than the request.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(req["request"]["request_id"], 1001, key="os-big-req")
        self.assertEqual(ctx.exception.code, "OFFSET_EXCEEDS_REQUEST")
        # Within the request but larger than the small order's remaining principal.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(
                req["request"]["request_id"], 600, recovery="rcv-small",
                key="os-big-debt",
            )
        self.assertEqual(ctx.exception.code, "OFFSET_EXCEEDS_RECOVERY_REMAINING")
        # Non-positive / wrong type.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(req["request"]["request_id"], 0, key="os-zero")
        self.assertEqual(ctx.exception.code, "INVALID_OFFSET_SETTLEMENT")

    def test_default_batch_is_cash_only_and_failure_is_atomic(self) -> None:
        make_batch(self.service, "fb-cash", 9000)  # offset flag defaults off
        req = make_request(self.service, self.signoff, 1000, key="req-1")
        request_id = req["request"]["request_id"]
        before_allocations = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=request_id)
        }
        with self.assertRaises(ServiceError) as ctx:
            self._settle(request_id, 600, key="os-denied")
        self.assertEqual(ctx.exception.code, "OFFSET_BATCH_NOT_ELIGIBLE")
        # Nothing changed: request still pending with its allocations, no offset
        # records, debt untouched, no operation archived for the failed key.
        refreshed = self.service.get_payout(request_id, FINANCE)["request"]
        self.assertEqual(refreshed["status"], "pending")
        after_allocations = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=request_id)
        }
        self.assertEqual(after_allocations, before_allocations)
        self.assertEqual(self.service.db.list_offset_settlements(request_id=request_id), [])
        order = self.service.get_recovery_order("rcv-g", FINANCE)["recovery_order"]
        self.assertEqual(order["offset_cents"], 0)
        self.assertEqual(order["remaining_cents"], 5000)
        self.assertIsNone(self.service.db.get_operation("os-denied"))
        self.assertEqual(self.service.db.list_bank_instructions(), [])

    def test_toggle_eligibility_and_partial_settlement_creates_cash_instruction(self) -> None:
        make_batch(self.service, "fb-cash", 9000)
        make_batch(self.service, "fb-off", 10000)
        # Toggle via the service method; non-boolean rejected.
        with self.assertRaises(ServiceError) as ctx:
            self.service.set_batch_offset_eligibility(
                "fb-off", {"enabled": "yes"}, FINANCE)
        self.assertEqual(ctx.exception.code, "INVALID_OFFSET_ELIGIBILITY")
        toggled = self.service.set_batch_offset_eligibility(
            "fb-off", {"enabled": True, "idempotency_key": "toggle"}, FINANCE)
        self.assertTrue(toggled["changed"])
        self.assertTrue(toggled["fund_batch"]["offset_enabled"])
        # Setting the same value again is a no-op without a new event.
        again = self.service.set_batch_offset_eligibility("fb-off", {"enabled": True}, FINANCE)
        self.assertFalse(again["changed"])

        req = make_request(self.service, self.signoff, 4000, key="req-1")
        request_id = req["request"]["request_id"]
        result = self._settle(request_id, 1500, key="os-1")
        settlement = result["offset_settlement"]
        self.assertEqual(
            {a["batch_id"]: a["amount_cents"] for a in settlement["offset_allocations"]},
            {"fb-off": 1500},
        )
        self.assertEqual(
            {a["batch_id"]: a["amount_cents"] for a in settlement["cash_allocations"]},
            {"fb-cash": 2500},
        )
        self.assertEqual(result["request"]["status"], "sent")
        instruction = result["instruction"]
        self.assertIsNotNone(instruction)
        self.assertEqual(sum(line["amount_cents"] for line in instruction["lines"]), 2500)
        self.assertEqual(instruction["lines"][0]["batch_id"], "fb-cash")
        # Offset immediately clears debt.
        order = result["recovery_order"]
        self.assertEqual(order["offset_cents"], 1500)
        self.assertEqual(order["remaining_cents"], 3500)
        # Batch accounting shares one balance: offset is permanent consumption,
        # the open cash line is bank-unresolved.
        batches = {b["batch_id"]: b for b in self.service.list_fund_batches(FINANCE)["fund_batches"]}
        self.assertEqual(batches["fb-off"]["offset_cents"], 1500)
        self.assertEqual(batches["fb-off"]["balance_cents"], 8500)
        self.assertEqual(batches["fb-cash"]["bank_unresolved_cents"], 2500)
        self.assertEqual(batches["fb-cash"]["balance_cents"], 6500)
        # Sign-off quota counts the whole request as committed until bank news.
        progress = self.service.signoff_disbursement_summary(self.signoff, FINANCE)
        self.assertEqual(progress["offset_cents"], 1500)
        self.assertEqual(progress["committed_cents"], 4000)
        self.assertEqual(progress["remaining_applyable_cents"], 5200 - 4000)
        # The request view carries the offset block for finance.
        view = self.service.get_payout(request_id, FINANCE)["request"]
        self.assertEqual(view["offset_settlement"]["offset_cents"], 1500)
        # Replay with the same key returns the same settlement; changed content conflicts.
        replay = self._settle(request_id, 1500, key="os-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(
            replay["offset_settlement"]["offset_id"], settlement["offset_id"]
        )
        with self.assertRaises(ServiceError) as ctx:
            self._settle(request_id, 1499, key="os-1")
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")
        # The settled request cannot be sent through the ordinary endpoint again.
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_bank_instruction({"request_ids": [request_id]}, FINANCE)
        self.assertEqual(ctx.exception.code, "REQUEST_NOT_PENDING")
        with self.assertRaises(ServiceError) as ctx:
            self.service.cancel_disbursement_request(request_id, {}, FINANCE)
        self.assertEqual(ctx.exception.code, "REQUEST_NOT_PENDING")

    def test_full_offset_has_no_instruction_and_cannot_be_sent(self) -> None:
        make_batch(self.service, "fb-off", 1000, offset_enabled=True)
        req = make_request(self.service, self.signoff, 1000, key="req-full")
        request_id = req["request"]["request_id"]
        result = self._settle(request_id, 1000, key="os-full")
        self.assertIsNone(result["instruction"])
        self.assertEqual(result["request"]["status"], "offset_settled")
        # The order principal is 5000, so a 1000 offset leaves it open.
        self.assertEqual(result["recovery_order"]["status"], "open")
        self.assertEqual(result["recovery_order"]["remaining_cents"], 4000)
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_bank_instruction(
                {"request_ids": [request_id], "idempotency_key": "send-after"}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "REQUEST_NOT_PENDING")
        # No bank instruction rows were created for this request.
        lines = [
            line for line in self.service.db.list_all_instruction_lines()
            if line["request_id"] == request_id
        ]
        self.assertEqual(lines, [])

    def test_forced_offset_allocations_validation(self) -> None:
        make_batch(self.service, "fb-off", 1000, offset_enabled=True)
        make_batch(self.service, "fb-cash", 1000)
        make_batch(self.service, "fb-tight", 100, offset_enabled=True)
        req = make_request(self.service, self.signoff, 1000, key="req-f")
        request_id = req["request"]["request_id"]
        # Sum mismatch is a 400.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(
                request_id, 600, key="os-sum",
                offset_allocations=[{"batch_id": "fb-off", "amount_cents": 500}],
            )
        self.assertEqual(ctx.exception.code, "OFFSET_ALLOCATION_TOTAL_MISMATCH")
        # Forcing the bank-only batch is rejected.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(
                request_id, 600, key="os-disabled",
                offset_allocations=[{"batch_id": "fb-cash", "amount_cents": 600}],
            )
        self.assertEqual(ctx.exception.code, "OFFSET_BATCH_NOT_ELIGIBLE")
        # Forcing more than the batch balance is rejected.
        with self.assertRaises(ServiceError) as ctx:
            self._settle(
                request_id, 600, key="os-over",
                offset_allocations=[{"batch_id": "fb-tight", "amount_cents": 600}],
            )
        self.assertEqual(ctx.exception.code, "INSUFFICIENT_BATCH_BALANCE")
        # A valid forced split works and is preserved exactly.
        result = self._settle(
            request_id, 600, key="os-forced",
            offset_allocations=[{"batch_id": "fb-off", "amount_cents": 600}],
        )
        self.assertEqual(
            result["offset_settlement"]["offset_allocations"],
            [{"batch_id": "fb-off", "amount_cents": 600}],
        )

    def test_settlement_rearranges_other_pending_and_keeps_them_fundable(self) -> None:
        # b1 is the only offset-enabled batch; both batches serve purpose p.
        make_batch(self.service, "b1", 1000, offset_enabled=True)
        make_batch(self.service, "b2", 1000)
        r = make_request(self.service, self.signoff, 1000, key="r")
        q = make_request(self.service, self.signoff, 1000, key="q")
        rid, qid = r["request"]["request_id"], q["request"]["request_id"]
        # Settle R: 400 offset (forced onto b1 by eligibility) + 600 cash.
        result = self._settle(rid, 400, key="os-joint")
        self.assertEqual(
            {a["batch_id"]: a["amount_cents"] for a in result["offset_settlement"]["offset_allocations"]},
            {"b1": 400},
        )
        # The joint solve parks R's 600 cash on b1 (its remaining headroom) and
        # moves the other pending Q entirely to b2.
        cash = {a["batch_id"]: a["amount_cents"] for a in result["offset_settlement"]["cash_allocations"]}
        self.assertEqual(cash, {"b1": 600})
        q_allocs = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=qid)
        }
        self.assertEqual(q_allocs, {"b2": 1000})
        # Q can now be sent normally against its rewritten allocation.
        sent = self.service.create_bank_instruction(
            {"request_ids": [qid], "idempotency_key": "send-q"}, FINANCE
        )
        self.assertEqual(
            [line["batch_id"] for line in sent["instruction"]["lines"]], ["b2"]
        )

    def test_infeasible_forced_settlement_rolls_back_everything(self) -> None:
        # b_both serves both purposes and is offset-enabled; b_p_only serves R's
        # purpose p only.  Q (1000, purpose q) can only use b_both, and forcing
        # R's full 1000 offset onto b_both consumes it entirely, stranding Q.
        self.service.create_fund_batch({
            "batch_id": "b_both", "total_cents": 1000,
            "scope": [{"org_id": GAMMA, "purpose": "p"}, {"org_id": GAMMA, "purpose": "q"}],
            "offset_enabled": True,
        }, FINANCE)
        self.service.create_fund_batch({
            "batch_id": "b_p_only", "total_cents": 1000,
            "scope": [{"org_id": GAMMA, "purpose": "p"}],
        }, FINANCE)
        r = make_request(self.service, self.signoff, 1000, key="r-p", purpose="p")
        q = make_request(self.service, self.signoff, 1000, key="q-q", purpose="q")
        rid, qid = r["request"]["request_id"], q["request"]["request_id"]
        q_before = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=qid)
        }
        with self.assertRaises(ServiceError) as ctx:
            self._settle(
                rid, 1000, key="os-impossible",
                offset_allocations=[{"batch_id": "b_both", "amount_cents": 1000}],
            )
        self.assertEqual(ctx.exception.code, "OFFSET_SETTLEMENT_UNFUNDABLE")
        self.assertEqual(ctx.exception.details["causing_code"], "PURPOSE_OR_BATCH_UNAVAILABLE")
        # Atomic rollback: R and Q stay pending with prior allocations, no offset
        # settlement/lines/instruction exist, debt balance unchanged.
        self.assertEqual(
            self.service.get_payout(rid, FINANCE)["request"]["status"], "pending"
        )
        self.assertEqual(
            self.service.get_payout(qid, FINANCE)["request"]["status"], "pending"
        )
        q_after = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=qid)
        }
        self.assertEqual(q_after, q_before)
        self.assertEqual(self.service.db.list_offset_settlements(), [])
        self.assertEqual(self.service.db.list_offset_settlement_lines(), [])
        self.assertEqual(self.service.db.list_all_instruction_lines(), [])
        order = self.service.get_recovery_order("rcv-g", FINANCE)["recovery_order"]
        self.assertEqual(order["settled_cents"], 0)
        self.assertIsNone(self.service.db.get_operation("os-impossible"))


class OffsetBankInteractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        make_order(self.service, "rcv", 10000)
        make_batch(self.service, "b_off", 10000, offset_enabled=True)
        make_batch(self.service, "b_cash", 10000)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def _settled(self, amount: int = 10000, offset: int = 6000, key: str = "os"):
        req = make_request(self.service, self.signoff, amount, key=f"req-{key}")
        result = self.service.settle_disbursement_offset(
            req["request"]["request_id"],
            {"recovery_no": "rcv", "offset_cents": offset, "idempotency_key": key},
            FINANCE,
        )
        return req["request"]["request_id"], result

    def test_bank_rejection_releases_only_cash_quota(self) -> None:
        # Seeded Gamma sign-off is 5200 cents; use a 5000 request split into
        # 2000 offset + 3000 cash.
        rid, result = self._settled(amount=5000, offset=2000)
        instruction = result["instruction"]
        self.assertEqual(sum(l["amount_cents"] for l in instruction["lines"]), 3000)
        # The joint plan may split cash across batches; drive every line to a
        # full rejection.
        for line in instruction["lines"]:
            self.service.record_bank_receipt(
                instruction["instruction_id"],
                {"receipt_no": f"rej-{line['line_id']}", "line_id": line["line_id"],
                 "receipt_type": "rejection", "amount_cents": line["amount_cents"]},
                FINANCE,
            )
        progress = self.service.signoff_disbursement_summary(self.signoff, FINANCE)
        # R committed = 5000 - 3000 rejected = 2000 (the offset only).
        self.assertEqual(progress["committed_cents"], 2000)
        self.assertEqual(progress["remaining_applyable_cents"], 5200 - 2000)
        self.assertEqual(progress["offset_cents"], 2000)
        # Debt clearance never moves with bank decisions.
        order = self.service.get_recovery_order("rcv", FINANCE)["recovery_order"]
        self.assertEqual(order["offset_cents"], 2000)
        self.assertEqual(order["remaining_cents"], 8000)
        # Offset consumption stays on its batch; all cash lines are resolved.
        batches = {b["batch_id"]: b for b in self.service.list_fund_batches(FINANCE)["fund_batches"]}
        offset_batch = result["offset_settlement"]["offset_allocations"][0]["batch_id"]
        self.assertEqual(batches[offset_batch]["offset_cents"], 2000)
        for cash in result["offset_settlement"]["cash_allocations"]:
            b = batches[cash["batch_id"]]
            self.assertEqual(b["bank_unresolved_cents"], 0)

    def test_bank_return_does_not_reduce_offset_clearance(self) -> None:
        rid, result = self._settled(amount=5000, offset=2000, key="os-ret")
        instruction = result["instruction"]
        line = instruction["lines"][0]
        cash_amount = line["amount_cents"]
        arrival_no = "arr-offset-cash"
        self.service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": arrival_no, "line_id": line["line_id"],
             "receipt_type": "arrival", "amount_cents": cash_amount}, FINANCE,
        )
        self.service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": "ret-offset-cash", "line_id": line["line_id"],
             "receipt_type": "return", "amount_cents": min(100, cash_amount),
             "referenced_receipt_no": arrival_no}, FINANCE,
        )
        order = self.service.get_recovery_order("rcv", FINANCE)["recovery_order"]
        self.assertEqual(order["offset_cents"], 2000)
        self.assertEqual(order["settled_cents"], 2000)

    def test_batch_adjustment_counts_confirmed_offsets(self) -> None:
        _, result = self._settled(amount=1000, offset=400, key="os-adj")
        offset_batch = result["offset_settlement"]["offset_allocations"][0]["batch_id"]
        # The offset sits on b_off (only enabled batch); cash goes to b_cash.
        view = self.service.get_fund_batch(offset_batch, FINANCE)["fund_batch"]
        # b_off total 10000, offset 400, no sent lines on it.
        self.assertEqual(view["offset_cents"], 400)
        with self.assertRaises(ServiceError) as ctx:
            self.service.adjust_fund_batch(
                {"batch_id": offset_batch, "total_cents": 399}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "BATCH_TOTAL_BELOW_COMMITMENTS")
        self.assertEqual(ctx.exception.details["offset_cents"], 400)
        self.assertEqual(ctx.exception.details["minimum_total_cents"], 400)
        # Raising the total keeps the immutable offset records.
        adjusted = self.service.adjust_fund_batch(
            {"batch_id": offset_batch, "total_cents": 1200}, FINANCE
        )["fund_batch"]
        self.assertEqual(adjusted["total_cents"], 1200)
        self.assertEqual(adjusted["offset_cents"], 400)
        self.assertEqual(adjusted["balance_cents"], 800)
        lines = self.service.db.list_offset_settlement_lines()
        self.assertEqual(sum(int(l["amount_cents"]) for l in lines), 400)


class OffsetAdjustmentFeasibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        make_order(self.service, "rcv-t", 10000)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_adjustment_re_solve_deducts_confirmed_offset(self) -> None:
        # ``tight`` is the only batch allowing purpose ``tight-p`` and opts in
        # to offset funding.  R's forced 400 offset and its 600 cash remainder
        # both land on tight (the cash becomes an open instruction line).
        make_batch(self.service, "tight", 2000, purpose="tight-p", offset_enabled=True)
        r = make_request(self.service, self.signoff, 1000, key="r-t", purpose="tight-p")
        rid = r["request"]["request_id"]
        settled = self.service.settle_disbursement_offset(
            rid,
            {"recovery_no": "rcv-t", "offset_cents": 400, "idempotency_key": "os-t",
             "offset_allocations": [{"batch_id": "tight", "amount_cents": 400}]},
            FINANCE,
        )
        self.assertEqual(
            settled["offset_settlement"]["cash_allocations"][0]["batch_id"], "tight"
        )
        # tight now commits 400 offset + 600 unresolved cash = 1000; headroom 1000.
        q = make_request(self.service, self.signoff, 1000, key="q-t", purpose="tight-p")
        qid = q["request"]["request_id"]
        q_allocs = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=qid)
        }
        self.assertEqual(q_allocs, {"tight": 1000})

        # Lowering the total to 1500 still clears the commitment floor
        # (unresolved 600 + offset 400 = 1000) but leaves only 500 replaceable
        # headroom, so Q (1000) becomes unfundable: the adjustment is rejected
        # and the batch/pending allocations stay exactly as they were.
        with self.assertRaises(ServiceError) as ctx:
            self.service.adjust_fund_batch({"batch_id": "tight", "total_cents": 1500}, FINANCE)
        self.assertEqual(ctx.exception.code, "ADJUSTMENT_BREAKS_PENDING_REQUESTS")
        batch = self.service.get_fund_batch("tight", FINANCE)["fund_batch"]
        self.assertEqual(batch["total_cents"], 2000)
        q_after = {
            row["batch_id"]: int(row["amount_cents"])
            for row in self.service.db.list_pending_allocations(request_id=qid)
        }
        self.assertEqual(q_after, q_allocs)

        # Keeping the total at 2000 re-solves Q against 1000 headroom and works.
        adjusted = self.service.adjust_fund_batch(
            {"batch_id": "tight", "total_cents": 2000, "idempotency_key": "adj-ok"},
            FINANCE,
        )["fund_batch"]
        self.assertEqual(adjusted["offset_cents"], 400)
        self.assertEqual(adjusted["balance_cents"], 1000)


class RecoveryConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        make_order(self.service, "rcv", 10000)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_concurrent_payments_never_exceed_principal(self) -> None:
        def pay(i: int) -> str:
            try:
                self.service.register_recovery_payment(
                    "rcv", {"receipt_no": f"conc-pay-{i}", "amount_cents": 1000}, FINANCE
                )
                return "ok"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = [f.result() for f in (pool.submit(pay, i) for i in range(15))]
        self.assertEqual(results.count("ok"), 10)
        self.assertEqual(results.count("RECOVERY_OVERPAYMENT"), 5)
        order = self.service.get_recovery_order("rcv", FINANCE)["recovery_order"]
        self.assertEqual(order["paid_cents"], 10000)
        self.assertEqual(order["status"], "settled")
        self.assertEqual(len(self.service.db.list_recovery_payments("rcv")), 10)

    def test_restart_preserves_order_and_allows_more_writes(self) -> None:
        db_path = str(Path(self.tmp.name) / "recovery.db")
        # The setUp service already uses recovery.db; add data then reopen.
        self.service.register_recovery_payment(
            "rcv", {"receipt_no": "restart-pay-1", "amount_cents": 2000}, FINANCE
        )
        make_batch(self.service, "b", 10000, offset_enabled=True)
        req = make_request(self.service, self.signoff, 3000, key="restart-req")
        settled = self.service.settle_disbursement_offset(
            req["request"]["request_id"],
            {"recovery_no": "rcv", "offset_cents": 1000, "idempotency_key": "restart-os"},
            FINANCE,
        )
        offset_id = settled["offset_settlement"]["offset_id"]
        instruction_id = settled["instruction"]["instruction_id"]
        cash_line = settled["instruction"]["lines"][0]
        self.assertEqual(cash_line["amount_cents"], 2000)
        self.service.close()

        reopened = Service(db_path)
        try:
            order = reopened.get_recovery_order("rcv", FINANCE)["recovery_order"]
            self.assertEqual(order["paid_cents"], 2000)
            self.assertEqual(order["offset_cents"], 1000)
            self.assertEqual(order["remaining_cents"], 7000)
            self.assertEqual(len(order["offset_settlements"]), 1)
            self.assertEqual(order["offset_settlements"][0]["offset_id"], offset_id)
            # Continue processing the generated cash instruction after restart.
            reopened.record_bank_receipt(
                instruction_id,
                {"receipt_no": "restart-arr", "line_id": cash_line["line_id"],
                 "receipt_type": "arrival", "amount_cents": 2000},
                FINANCE,
            )
            # Register the final instalment that clears the principal.
            pay = reopened.register_recovery_payment(
                "rcv", {"receipt_no": "restart-pay-2", "amount_cents": 7000}, FINANCE
            )
            self.assertEqual(pay["recovery_order"]["status"], "settled")
            events = reopened.db.list_recovery_events()
            seqs = [e["seq"] for e in events]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(seqs), len(set(seqs)))
        finally:
            reopened.close()


class RecoveryHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name, "http.db")
        make_order(self.service, "rcv-g", 5000, key="ro")
        make_batch(self.service, "fb-off", 10000, offset_enabled=True)
        make_batch(self.service, "fb-cash", 10000)
        req = make_request(self.service, self.signoff, 4000, key="req")
        self.request_id = req["request"]["request_id"]
        GrantHTTPHandler.service = self.service
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.service.close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, actor=None):
        import urllib.error
        import urllib.request

        headers = {"Content-Type": "application/json"}
        if actor:
            headers["X-Actor-Org"] = actor["org"]
            headers["X-Actor-Role"] = actor["role"]
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_http_routes_permissions_and_redaction(self) -> None:
        # Institution lists only its own orders.
        status, payload = self.call("GET", "/api/recovery-orders", actor=GAMMA_READER)
        self.assertEqual(status, 200)
        self.assertEqual([o["recovery_no"] for o in payload["recovery_orders"]], ["rcv-g"])
        # Another institution is forbidden.
        status, payload = self.call("GET", "/api/recovery-orders/rcv-g", actor=BETA_READER)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "RECOVERY_READ_FORBIDDEN")
        # Finance-only overview and batch details.
        status, _ = self.call("GET", "/api/recovery/overview", actor=GAMMA_READER)
        self.assertEqual(status, 403)
        status, _ = self.call("GET", "/api/fund-batches", actor=GAMMA_READER)
        self.assertEqual(status, 403)
        # Eligibility toggle is finance-only over HTTP.
        status, payload = self.call(
            "POST", "/api/fund-batches/fb-cash/offset-eligibility",
            {"enabled": True}, actor=GAMMA_READER,
        )
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "FINANCE_ADMIN_REQUIRED")
        status, payload = self.call(
            "POST", "/api/fund-batches/fb-cash/offset-eligibility",
            {"enabled": True, "idempotency_key": "http-toggle"}, actor=FINANCE,
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["fund_batch"]["offset_enabled"])

        # Nested payment route with receipt-number idempotency.
        status, payload = self.call(
            "POST", "/api/recovery-orders/rcv-g/payments",
            {"receipt_no": "http-pay-1", "amount_cents": 1000}, actor=FINANCE,
        )
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["recovery_order"]["remaining_cents"], 4000)
        status, payload = self.call(
            "POST", "/api/recovery-orders/rcv-g/payments",
            {"receipt_no": "http-pay-1", "amount_cents": 1000}, actor=FINANCE,
        )
        self.assertEqual(status, 201)
        self.assertTrue(payload["replayed"])
        status, payload = self.call(
            "POST", "/api/recovery-payments",
            {"recovery_no": "rcv-g", "receipt_no": "http-pay-2", "amount_cents": 500},
            actor=FINANCE,
        )
        self.assertEqual(status, 201, payload)

        # Offset settlement through the alias route with request_id in body.
        status, payload = self.call(
            "POST", "/api/offset-settlements",
            {"request_id": self.request_id, "recovery_no": "rcv-g",
             "offset_cents": 2000, "idempotency_key": "http-os"},
            actor=FINANCE,
        )
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["offset_settlement"]["offset_cents"], 2000)
        self.assertIsNotNone(payload["instruction"])

        # The institution's order view hides batch wiring but keeps amounts.
        status, payload = self.call("GET", "/api/recovery-orders/rcv-g", actor=GAMMA_READER)
        self.assertEqual(status, 200)
        raw = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("fb-off", raw)
        self.assertNotIn("fb-cash", raw)
        self.assertNotIn("offset_allocations", raw)
        order = payload["recovery_order"]
        self.assertEqual(order["paid_cents"], 1500)
        self.assertEqual(order["offset_cents"], 2000)
        self.assertEqual(order["remaining_cents"], 1500)

        # Finance sees the full per-batch breakdown via the settlement list.
        status, payload = self.call(
            "GET", "/api/offset-settlements?recovery_no=rcv-g", actor=FINANCE
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["offset_settlements"]), 1)
        self.assertIn("offset_allocations", payload["offset_settlements"][0])

    def test_http_write_validation_error_shape(self) -> None:
        status, payload = self.call(
            "POST", "/api/recovery-orders",
            {"recovery_no": "x", "decision_ref": "d", "debtor_org": GAMMA,
             "principal_cents": -5},
            actor=FINANCE,
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "INVALID_RECOVERY_ORDER")


class RecoveryDemoTests(unittest.TestCase):
    def test_direct_and_http_scenario_are_reproducible(self) -> None:
        from grant_settlement.recovery_demo import run_direct, run_recovery_scenario

        tmp = tempfile.TemporaryDirectory()
        try:
            direct = run_direct(str(Path(tmp.name) / "direct.db"))
            self.assertEqual(direct["debt_final"],
                             {"settled_cents": 12000, "remaining_cents": 0,
                              "status": "settled"})
            self.assertEqual(direct["settlement_r1"]["remaining_applyable_after_bank"], 13000)
            self.assertEqual(direct["remaining_applyable_final"], 9000)

            service = Service(str(Path(tmp.name) / "http.db"))
            GrantHTTPHandler.service = service
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
            httpd.daemon_threads = True
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                http_summary = run_recovery_scenario(
                    HttpClient(f"http://127.0.0.1:{httpd.server_address[1]}"), "t"
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)
                service.close()
            self.assertEqual(
                http_summary["signoff_remaining_applyable_cents"],
                {"after_settlement_r1": 10000,
                 "after_bank_rejection_3000": 13000,
                 "after_full_offset_r2": 9000},
            )
            self.assertEqual(http_summary["debt_final"]["status"], "settled")
            self.assertTrue(http_summary["institution_view_hides_batches"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
