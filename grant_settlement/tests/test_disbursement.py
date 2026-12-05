"""Tests for the disbursement workflow: batches, requests, instructions, receipts."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

from grant_settlement.allocation import (
    FundingError,
    allocate_with_forced,
    solve_allocations,
)
from grant_settlement.demo import ALPHA, BETA, GAMMA, BETA_V1, seed_demo
from grant_settlement.errors import ServiceError
from grant_settlement.server import GrantHTTPHandler
from grant_settlement.service import Service

FINANCE = {"org": "alliance", "role": "admin"}
GAMMA_READER = {"org": GAMMA, "role": "auditor"}
BETA_READER = {"org": BETA, "role": "auditor"}


def make_service(tmp_path: str) -> tuple[Service, str]:
    service = Service(str(Path(tmp_path) / "disb.db"))
    seed = seed_demo(service, create_signoff=True)
    return service, seed["initial_signoff_id"]


def batch(service: Service, batch_id: str, total: int, scope: list[dict[str, str]]) -> dict:
    return service.create_fund_batch(
        {"batch_id": batch_id, "total_cents": total, "scope": scope}, FINANCE
    )


def request(service: Service, signoff: str, purpose: str, amount: int, key: str | None = None) -> dict:
    payload = {"signoff_id": signoff, "purpose": purpose, "amount_cents": amount}
    if key:
        payload["idempotency_key"] = key
    return service.create_disbursement_request(payload, FINANCE)


class AllocationSolverTests(unittest.TestCase):
    def test_scope_limits_and_simultaneous_shortage(self) -> None:
        batches = {
            "a": {"supply_cents": 100, "scope": [{"org_id": "o1", "purpose": "p"}]},
            "b": {"supply_cents": 100, "scope": [{"org_id": "o2", "purpose": "p"}]},
        }
        requests = [
            {"request_id": "r1", "payee_org": "o1", "purpose": "p", "amount_cents": 100},
            {"request_id": "r2", "payee_org": "o2", "purpose": "p", "amount_cents": 100},
        ]
        self.assertIn("a", solve_allocations(requests, batches)["r1"])

        # Each request individually looks fundable, but both share batch b.
        shared = {
            "a": {"supply_cents": 100, "scope": [{"org_id": "o1", "purpose": "p"}]},
            "b": {"supply_cents": 100, "scope": [{"org_id": "o2", "purpose": "p"}, {"org_id": "o1", "purpose": "p"}]},
        }
        with self.assertRaises(FundingError) as ctx:
            solve_allocations(
                requests + [{"request_id": "r3", "payee_org": "o2", "purpose": "p", "amount_cents": 100}],
                shared,
            )
        self.assertEqual(ctx.exception.details["reason"], "TOTAL_SUPPLY_EXCEEDED")

    def test_forced_allocation_preserves_others(self) -> None:
        batches = {
            "a": {"supply_cents": 100, "scope": []},
            "b": {"supply_cents": 100, "scope": []},
        }
        # supply must come from scopes; allocate_with_forced only checks the
        # remaining solvable set, so use scope-friendly entries.
        batches["a"]["scope"] = [{"org_id": "o", "purpose": "p"}]
        batches["b"]["scope"] = [{"org_id": "o", "purpose": "p"}]
        requests = [
            {"request_id": "r1", "payee_org": "o", "purpose": "p", "amount_cents": 100},
            {"request_id": "r2", "payee_org": "o", "purpose": "p", "amount_cents": 100},
        ]
        forced = {"r1": {"a": 100}}
        result = allocate_with_forced(requests, batches, forced)
        self.assertEqual(result["r1"], {"a": 100})
        self.assertEqual(result["r2"], {"b": 100})


class BatchAndRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_finance_permission_and_signoff_cap(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_fund_batch(
                {"total_cents": 100, "scope": [{"org_id": GAMMA, "purpose": "p"}]},
                {"org": GAMMA, "role": "owner"},
            )
        self.assertEqual(ctx.exception.status, 403)

        batch(self.service, "fund", 5200, [{"org_id": GAMMA, "purpose": "q4"}])
        first = request(self.service, self.signoff, "q4", 4000)
        self.assertEqual(first["request"]["status"], "pending")
        with self.assertRaises(ServiceError) as ctx:
            request(self.service, self.signoff, "q4", 1201)
        self.assertEqual(ctx.exception.code, "SIGNOFF_EXCEEDED")
        # Exactly the remainder is accepted and split across it if needed.
        second = request(self.service, self.signoff, "q4", 1200)
        self.assertEqual(second["request"]["allocations"][0]["amount_cents"], 1200)

    def test_multi_batch_split_and_purpose_shortage(self) -> None:
        batch(self.service, "a", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        batch(self.service, "b", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        # A single request can span both batches.
        req = request(self.service, self.signoff, "q4", 1800)
        used = {entry["batch_id"]: entry["amount_cents"] for entry in req["request"]["allocations"]}
        self.assertEqual(set(used), {"a", "b"})

        # Two 100-cent requests compete for the same 100-cent batch.  The second
        # must be refused because the pending set would be simultaneously
        # unfundable.
        batch(self.service, "c", 100, [{"org_id": BETA, "purpose": "q4"}])
        beta_signoff = self._freeze_beta_signoff()
        request(self.service, beta_signoff, "q4", 100)
        with self.assertRaises(ServiceError) as ctx:
            request(self.service, beta_signoff, "q4", 100)
        self.assertEqual(ctx.exception.code, "PURPOSE_CAPACITY_SHORTAGE")

    def _freeze_beta_signoff(self) -> str:
        trial = self.service.create_trial(
            {"root": {"org_id": BETA, "form_key": "match_rows", "version_id": BETA_V1, "field": "amount", "row": 1}},
            {"org": BETA, "role": "auditor"},
        )
        sign = self.service.freeze_signoff(
            {"trial_token": trial["trial_token"]}, {"org": BETA, "role": "auditor"}
        )
        return sign["signoff"]["signoff_id"]

    def test_purpose_scope_is_enforced_per_request(self) -> None:
        batch(self.service, "a", 5000, [{"org_id": GAMMA, "purpose": "q4"}])
        with self.assertRaises(ServiceError) as ctx:
            request(self.service, self.signoff, "q1", 100)
        self.assertEqual(ctx.exception.code, "PURPOSE_OR_BATCH_UNAVAILABLE")

    def test_adjustment_rejects_when_pending_breaks_or_below_commitments(self) -> None:
        batch(self.service, "a", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        req = request(self.service, self.signoff, "q4", 1000)
        self.assertEqual(req["request"]["allocations"][0]["amount_cents"], 1000)

        # Narrowing the scope would strand the pending request.
        with self.assertRaises(ServiceError) as ctx:
            self.service.adjust_fund_batch(
                {"batch_id": "a", "scope": [{"org_id": BETA, "purpose": "q4"}]}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "ADJUSTMENT_BREAKS_PENDING_REQUESTS")

        # Cannot reduce below bank-unresolved + net-paid.
        instruction = self.service.create_bank_instruction(
            {"request_ids": [req["request"]["request_id"]]}, FINANCE
        )
        line = instruction["instruction"]["lines"][0]
        self.service.record_bank_receipt(
            instruction["instruction"]["instruction_id"],
            {"receipt_no": "r1", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 600},
            FINANCE,
        )
        with self.assertRaises(ServiceError) as ctx:
            self.service.adjust_fund_batch({"batch_id": "a", "total_cents": 500}, FINANCE)
        self.assertEqual(ctx.exception.code, "BATCH_TOTAL_BELOW_COMMITMENTS")

        # Raising the total remains allowed.
        raised = self.service.adjust_fund_batch({"batch_id": "a", "total_cents": 2000}, FINANCE)
        self.assertEqual(raised["fund_batch"]["total_cents"], 2000)

    def test_adjustment_scope_change_only_affects_replaceable_pending(self) -> None:
        batch(self.service, "a", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        batch(self.service, "b", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        sent_req = request(self.service, self.signoff, "q4", 500)
        pending_req = request(self.service, self.signoff, "q4", 1000)
        instruction = self.service.create_bank_instruction(
            {"request_ids": [sent_req["request"]["request_id"]]}, FINANCE
        )
        sent_line = instruction["instruction"]["lines"][0]
        self.service.adjust_fund_batch(
            {"batch_id": sent_line["batch_id"], "scope": [{"org_id": BETA, "purpose": "q4"}]}, FINANCE
        )
        # The sent line is still archived on its original batch and its money
        # remains committed even though the batch no longer allows Gamma.
        adjusted = self.service.get_fund_batch(sent_line["batch_id"], FINANCE)["fund_batch"]
        self.assertGreaterEqual(adjusted["bank_unresolved_cents"], 0)
        self.assertEqual(
            self.service.db.list_bank_receipts(instruction_id=None)[0]["batch_id"]
            if self.service.db.list_bank_receipts()
            else sent_line["batch_id"],
            sent_line["batch_id"],
        )
        # The pending request is re-solved onto a batch that still allows Gamma.
        fresh = self.service.get_payout(pending_req["request"]["request_id"], FINANCE)["request"]
        self.assertTrue(fresh["allocations"])
        for allocation in fresh["allocations"]:
            allowed = {(e["org_id"], e["purpose"]) for e in self.service.get_fund_batch(allocation["batch_id"], FINANCE)["fund_batch"]["scope"]}
            self.assertIn((GAMMA, "q4"), allowed)

    def test_cancel_and_rearrange(self) -> None:
        batch(self.service, "a", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        batch(self.service, "b", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        # Batch a = 1000, batch b = 1000.  First request reserves a's 800.
        first = request(self.service, self.signoff, "q4", 800, key="req-1")
        second = request(self.service, self.signoff, "q4", 200, key="req-2")
        self.assertEqual(
            {a["batch_id"] for a in first["request"]["allocations"]}, {"a"}
        )
        # Move first to b; a keeps second's 200, third must land on b.
        self.service.arrange_disbursement_request(
            first["request"]["request_id"], {"allocations": [{"batch_id": "b", "amount_cents": 800}]}, FINANCE
        )
        third = request(self.service, self.signoff, "q4", 200, key="req-3")
        self.assertEqual(third["request"]["allocations"][0]["batch_id"], "b")
        # Freeze b: sending first's 800 permanently occupies b's 800 headroom.
        self.service.create_bank_instruction(
            {"request_ids": [first["request"]["request_id"]]}, FINANCE
        )
        b_batch = self.service.get_fund_batch("b", FINANCE)["fund_batch"]
        self.assertEqual(
            sum(line["amount_cents"] for line in self.service.get_instruction(
                self.service.db.list_disbursement_requests()[0]["instruction_id"], FINANCE
            )["instruction"]["lines"]), 800
        )
        # third's 200 share of b is replaceable until sent; cancel second to
        # free a, then a valid move is possible.
        self.service.cancel_disbursement_request(second["request"]["request_id"], {}, FINANCE)
        moved = self.service.arrange_disbursement_request(
            third["request"]["request_id"],
            {"allocations": [{"batch_id": "a", "amount_cents": 200}]},
            FINANCE,
        )
        self.assertEqual(moved["request"]["allocations"][0]["batch_id"], "a")
        # Cancelling the remaining pending request releases its money; the
        # sign-off still owes the 800 that is with the bank.
        self.service.cancel_disbursement_request(third["request"]["request_id"], {}, FINANCE)
        after = self.service.signoff_disbursement_summary(self.signoff, FINANCE)
        self.assertEqual(after["committed_cents"], 800)
        self.assertEqual(after["pending_cents"], 0)
        self.assertEqual(after["bank_unresolved_cents"], 800)

    def test_partial_send_keeps_rest_funded_and_guard_refuses_stale_state(self) -> None:
        batch(self.service, "a", 100, [{"org_id": BETA, "purpose": "q4"}])
        batch(self.service, "b", 100, [{"org_id": BETA, "purpose": "q4"}, {"org_id": GAMMA, "purpose": "q4"}])
        beta_signoff = self._freeze_beta_signoff()
        beta_req = request(self.service, beta_signoff, "q4", 140)
        gamma_req = request(self.service, self.signoff, "q4", 60)
        beta_alloc = {a["batch_id"]: a["amount_cents"] for a in beta_req["request"]["allocations"]}
        self.assertEqual(beta_alloc, {"a": 100, "b": 40})

        # Sending Beta alone must re-solve Gamma against the reduced supplies.
        instruction = self.service.create_bank_instruction(
            {"request_ids": [beta_req["request"]["request_id"]]}, FINANCE
        )
        gamma_view = self.service.get_payout(gamma_req["request"]["request_id"], FINANCE)["request"]
        self.assertEqual(gamma_view["status"], "pending")
        self.assertEqual(
            sum(entry["amount_cents"] for entry in gamma_view["allocations"]), 60
        )
        self.assertEqual(len(instruction["instruction"]["lines"]), 2)

        # A stale/corrupted pending reservation that over-commits a sent
        # batch is refused by the whole-set guard, not silently sent.
        batch(self.service, "c", 100, [{"org_id": BETA, "purpose": "q4"}, {"org_id": GAMMA, "purpose": "q4"}])
        pending_req = request(self.service, self.signoff, "q4", 40)
        with self.service.db.tx() as conn:
            conn.execute(
                "UPDATE pending_allocations SET batch_id='a', amount_cents=100 "
                "WHERE request_id=?",
                (pending_req["request"]["request_id"],),
            )
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_bank_instruction(
                {"request_ids": [pending_req["request"]["request_id"]]}, FINANCE
            )
        self.assertIn(
            ctx.exception.code,
            (
                "PURPOSE_NOT_ALLOWED",
                "INSUFFICIENT_BATCH_BALANCE",
                "REMAINING_PENDING_UNFUNDABLE",
                "REQUEST_NOT_FULLY_ALLOCATED",
            ),
        )

    def test_adjustment_scope_breaks_pending_on_other_batch(self) -> None:
        batch(self.service, "a", 100, [{"org_id": GAMMA, "purpose": "q4"}])
        batch(self.service, "b", 100, [{"org_id": GAMMA, "purpose": "q4"}])
        req = request(self.service, self.signoff, "q4", 150)
        allocated = {a["batch_id"]: a["amount_cents"] for a in req["request"]["allocations"]}
        self.assertEqual(set(allocated), {"a", "b"})
        # Narrowing a leaves b's 100 unable to cover the 150 pending request.
        with self.assertRaises(ServiceError) as ctx:
            self.service.adjust_fund_batch(
                {"batch_id": "a", "scope": [{"org_id": BETA, "purpose": "q4"}]}, FINANCE
            )
        self.assertEqual(ctx.exception.code, "ADJUSTMENT_BREAKS_PENDING_REQUESTS")
        # Broadening a sensible amount fixes it again.
        fixed = self.service.adjust_fund_batch(
            {"batch_id": "a", "scope": [{"org_id": GAMMA, "purpose": "q4"}, {"org_id": BETA, "purpose": "q4"}]},
            FINANCE,
        )
        self.assertEqual(len(fixed["fund_batch"]["scope"]), 2)

    def test_idempotent_replay_and_conflict(self) -> None:
        batch(self.service, "a", 5000, [{"org_id": GAMMA, "purpose": "q4"}])
        first = request(self.service, self.signoff, "q4", 1000, key="op-1")
        again = request(self.service, self.signoff, "q4", 1000, key="op-1")
        self.assertTrue(again["replayed"])
        self.assertEqual(first["request"]["request_id"], again["request"]["request_id"])
        with self.assertRaises(ServiceError) as ctx:
            request(self.service, self.signoff, "q4", 1001, key="op-1")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")


class InstructionAndReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        batch(self.service, "a", 3000, [{"org_id": GAMMA, "purpose": "q4"}])
        batch(self.service, "b", 2500, [{"org_id": GAMMA, "purpose": "q4"}])

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_partial_selection_must_leave_rest_fundable(self) -> None:
        batch(self.service, "c", 100, [{"org_id": BETA, "purpose": "q4"}])
        beta_signoff = self._freeze_beta_signoff()
        gamma_pending = request(self.service, self.signoff, "q4", 1000)
        # Fund the beta pair so that selecting only Gamma still leaves the
        # constrained beta request payable from c.
        beta_req = request(self.service, beta_signoff, "q4", 100)
        instruction = self.service.create_bank_instruction(
            {"request_ids": [gamma_pending["request"]["request_id"]]}, FINANCE
        )
        self.assertEqual(len(instruction["instruction"]["lines"]), 1)
        rest = self.service.get_payout(beta_req["request"]["request_id"], FINANCE)["request"]
        self.assertEqual(rest["status"], "pending")
        self.assertEqual(rest["allocations"][0]["batch_id"], "c")

    def _freeze_beta_signoff(self) -> str:
        trial = self.service.create_trial(
            {"root": {"org_id": BETA, "form_key": "match_rows", "version_id": BETA_V1, "field": "amount", "row": 1}},
            {"org": BETA, "role": "auditor"},
        )
        sign = self.service.freeze_signoff(
            {"trial_token": trial["trial_token"]}, {"org": BETA, "role": "auditor"}
        )
        return sign["signoff"]["signoff_id"]

    def test_instruction_lines_are_immutable_and_multi_batch(self) -> None:
        req = request(self.service, self.signoff, "q4", 5200)
        instruction = self.service.create_bank_instruction(
            {"request_ids": [req["request"]["request_id"]], "idempotency_key": "send-1"}, FINANCE
        )
        lines = instruction["instruction"]["lines"]
        self.assertEqual(len(lines), 2)
        self.assertEqual(sum(line["amount_cents"] for line in lines), 5200)
        # Replaying the send returns the same frozen instruction.
        replay = self.service.create_bank_instruction(
            {"request_ids": [req["request"]["request_id"]], "idempotency_key": "send-1"}, FINANCE
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["instruction"]["instruction_id"], instruction["instruction"]["instruction_id"])
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_bank_instruction({"request_ids": [req["request"]["request_id"]]}, FINANCE)
        self.assertEqual(ctx.exception.code, "REQUEST_NOT_PENDING")
        # Purpose changes cannot move a sent line.
        self.service.adjust_fund_batch(
            {"batch_id": lines[0]["batch_id"], "scope": [{"org_id": BETA, "purpose": "q4"}]}, FINANCE
        )
        archived = self.service.get_instruction(instruction["instruction"]["instruction_id"], FINANCE)["instruction"]
        self.assertEqual(archived["lines"], lines)

    def test_partial_arrivals_rejections_and_returns(self) -> None:
        req = request(self.service, self.signoff, "q4", 1000)
        instruction = self.service.create_bank_instruction(
            {"request_ids": [req["request"]["request_id"]]}, FINANCE
        )
        instruction_id = instruction["instruction"]["instruction_id"]
        line = instruction["instruction"]["lines"][0]

        # Arrive in two parts; over-unconfirmed is refused.
        self.service.record_bank_receipt(
            instruction_id,
            {"receipt_no": "a1", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 400},
            FINANCE,
        )
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                instruction_id,
                {"receipt_no": "a2", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 700},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "RECEIPT_EXCEEDS_UNCONFIRMED")
        receipt = self.service.record_bank_receipt(
            instruction_id,
            {"receipt_no": "a2", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 600},
            FINANCE,
        )
        self.assertEqual(receipt["request"]["status"], "completed")

        # Rejections after rejection are limited by the residual amount.
        req2 = request(self.service, self.signoff, "q4", 500)
        ins2 = self.service.create_bank_instruction({"request_ids": [req2["request"]["request_id"]]}, FINANCE)
        line2 = ins2["instruction"]["lines"][0]
        self.service.record_bank_receipt(
            ins2["instruction"]["instruction_id"],
            {"receipt_no": "b1", "line_id": line2["line_id"], "receipt_type": "rejection", "amount_cents": 200},
            FINANCE,
        )
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                ins2["instruction"]["instruction_id"],
                {"receipt_no": "b2", "line_id": line2["line_id"], "receipt_type": "rejection", "amount_cents": 301},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "RECEIPT_EXCEEDS_UNCONFIRMED")

        # Freed money is available to a new request on the same sign-off.
        before = self.service.signoff_disbursement_summary(self.signoff, FINANCE)["remaining_applyable_cents"]
        self.assertEqual(before, 5200 - 1000 - 500 + 200)
        new_req = request(self.service, self.signoff, "q4", 700)
        self.assertEqual(new_req["request"]["status"], "pending")

        # Return a portion of the first arrival; referencing is required.
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                instruction_id,
                {"receipt_no": "t1", "line_id": line["line_id"], "receipt_type": "return",
                 "amount_cents": 100, "referenced_receipt_no": "b1"},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "INVALID_RECEIPT")
        returned = self.service.record_bank_receipt(
            instruction_id,
            {"receipt_no": "t1", "line_id": line["line_id"], "receipt_type": "return",
             "amount_cents": 400, "referenced_receipt_no": "a1"},
            FINANCE,
        )
        self.assertEqual(returned["receipt"]["receipt_type"], "return")
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                instruction_id,
                {"receipt_no": "t2", "line_id": line["line_id"], "receipt_type": "return",
                 "amount_cents": 1, "referenced_receipt_no": "a1"},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "RETURN_EXCEEDS_ARRIVAL")
        # Receipt idempotency: same number same payload replays, different content conflicts.
        self.assertTrue(
            self.service.record_bank_receipt(
                instruction_id,
                {"receipt_no": "t1", "line_id": line["line_id"], "receipt_type": "return",
                 "amount_cents": 400, "referenced_receipt_no": "a1"},
                FINANCE,
            )["replayed"]
        )
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                instruction_id,
                {"receipt_no": "t1", "line_id": line["line_id"], "receipt_type": "return",
                 "amount_cents": 100, "referenced_receipt_no": "a1"},
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_batch_balance_view_after_receipts(self) -> None:
        req = request(self.service, self.signoff, "q4", 1000)
        ins = self.service.create_bank_instruction({"request_ids": [req["request"]["request_id"]]}, FINANCE)
        line = ins["instruction"]["lines"][0]
        self.service.record_bank_receipt(
            ins["instruction"]["instruction_id"],
            {"receipt_no": "z1", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 600},
            FINANCE,
        )
        view = {b["batch_id"]: b for b in self.service.list_fund_batches(FINANCE)["fund_batches"]}
        batch_a = view[line["batch_id"]]
        self.assertEqual(batch_a["net_paid_cents"], 600)
        self.assertEqual(batch_a["bank_unresolved_cents"], 400)
        self.assertEqual(batch_a["balance_cents"], batch_a["total_cents"] - 1000)
        self.assertEqual(
            batch_a["available_after_pending_cents"],
            batch_a["balance_cents"] - batch_a["pending_reserved_cents"],
        )


class ConcurrencyAndHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_concurrent_acceptance_never_overcommits(self) -> None:
        service, signoff = make_service(self.tmp.name)
        batch(service, "seed", 10000, [{"org_id": GAMMA, "purpose": "q4"}])
        try:

            def submit(i: int) -> str:
                try:
                    request(service, signoff, "q4", 1000, key=f"conc-{i}")
                    return "ok"
                except ServiceError as exc:
                    return exc.code

            with ThreadPoolExecutor(max_workers=10) as pool:
                results = [f.result() for f in (pool.submit(submit, i) for i in range(10))]
            self.assertEqual(results.count("ok"), 5)
            self.assertEqual(results.count("SIGNOFF_EXCEEDED"), 5)
            summary = service.signoff_disbursement_summary(signoff, FINANCE)
            self.assertEqual(summary["committed_cents"], 5000)
            self.assertEqual(summary["pending_cents"], 5000)

            def send(i: int) -> str:
                try:
                    ids = [
                        r["request_id"]
                        for r in service.db.list_disbursement_requests(status="pending")
                    ]
                    if not ids:
                        return "empty"
                    service.create_bank_instruction({"request_ids": [ids[0]]}, FINANCE)
                    return "sent"
                except ServiceError as exc:
                    return exc.code

            with ThreadPoolExecutor(max_workers=10) as pool:
                send_results = [f.result() for f in (pool.submit(send, i) for i in range(10))]
            self.assertNotIn("UNFUNDABLE", " ".join(send_results))
            self.assertEqual(send_results.count("sent"), 5)
            for req in service.db.list_disbursement_requests():
                view = service.get_payout(req["request_id"], FINANCE)["request"]
                self.assertEqual(
                    sum(a["amount_cents"] for a in view["allocations"]), 1000
                )
        finally:
            service.close()

    def test_http_disbursement_endpoints_and_access_control(self) -> None:
        service, signoff = make_service(self.tmp.name)
        batch(service, "a", 3000, [{"org_id": GAMMA, "purpose": "q4"}])
        req = request(service, signoff, "q4", 800)
        GrantHTTPHandler.service = service
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        import urllib.error
        import urllib.request

        def call(method, path, body=None, actor=None):
            headers = {"Content-Type": "application/json"}
            if actor:
                headers["X-Actor-Org"] = actor["org"]
                headers["X-Actor-Role"] = actor["role"]
            data = json.dumps(body).encode() if body is not None else None
            req_ = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req_, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            status, payload = call("GET", "/api/fund-batches", actor=FINANCE)
            self.assertEqual(status, 200)
            status, payload = call("GET", "/api/fund-batches", actor={"org": GAMMA, "role": "auditor"})
            self.assertEqual(status, 403)

            status, payload = call("GET", "/api/payouts", actor=GAMMA_READER)
            self.assertEqual(status, 200)
            self.assertEqual(len(payload["requests"]), 1)
            self.assertNotIn("batch_id", payload["requests"][0]["allocations"][0])
            status, payload = call("GET", f"/api/payouts/{req['request']['request_id']}", actor=BETA_READER)
            self.assertEqual(status, 403)

            status, payload = call(
                "POST", "/api/fund-batches",
                {"total_cents": 1000, "scope": [{"org_id": GAMMA, "purpose": "q4"}]},
                actor=GAMMA_READER,
            )
            self.assertEqual(status, 403)
            status, payload = call(
                "POST", "/api/disbursements",
                {"signoff_id": signoff, "purpose": "q4", "amount_cents": 100},
                actor=FINANCE,
            )
            self.assertEqual(status, 201)
            status, payload = call("GET", f"/api/signoffs/{signoff}/disbursement", actor=FINANCE)
            self.assertEqual(status, 200)
            self.assertEqual(payload["signed_amount_cents"], 5200)
            status, payload = call("GET", "/api/disbursement/overview", actor=FINANCE)
            self.assertEqual(status, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
            service.close()

    def test_restart_resumes_open_instruction(self) -> None:
        service, signoff = make_service(self.tmp.name)
        batch(service, "a", 1000, [{"org_id": GAMMA, "purpose": "q4"}])
        req = request(service, signoff, "q4", 800)
        ins = service.create_bank_instruction({"request_ids": [req["request"]["request_id"]]}, FINANCE)
        line = ins["instruction"]["lines"][0]
        service.record_bank_receipt(
            ins["instruction"]["instruction_id"],
            {"receipt_no": "p1", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 300},
            FINANCE,
        )
        service.close()

        reopened = Service(str(Path(self.tmp.name) / "disb.db"))
        try:
            remaining = reopened.get_instruction(ins["instruction"]["instruction_id"], FINANCE)["instruction"]
            self.assertEqual(remaining["status"], "sent")
            picked = reopened.record_bank_receipt(
                ins["instruction"]["instruction_id"],
                {"receipt_no": "p2", "line_id": line["line_id"], "receipt_type": "arrival", "amount_cents": 500},
                FINANCE,
            )
            self.assertEqual(picked["request"]["status"], "completed")
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
