"""Tests for expenditure reconciliation (核销), ticket correction and bank returns."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

from grant_settlement.demo import BETA, GAMMA, BETA_V1, seed_demo
from grant_settlement.errors import ServiceError
from grant_settlement.server import GrantHTTPHandler
from grant_settlement.service import Service

FINANCE = {"org": "alliance", "role": "admin"}
GAMMA_ACTOR = {"org": GAMMA, "role": "auditor"}
BETA_ACTOR = {"org": BETA, "role": "auditor"}
PURPOSE = "q4-settle"


def make_service(tmp_path: str) -> tuple[Service, str]:
    service = Service(str(Path(tmp_path) / "reco.db"))
    seed = seed_demo(service, create_signoff=True)
    return service, seed["initial_signoff_id"]


def fund_and_arrive(service: Service, signoff: str, amount: int, suffix: str = "x") -> dict:
    """Create a fund batch, a payout request, an instruction and a full arrival."""
    service.create_org({"org_id": "alliance", "name": "Alliance Finance"}, FINANCE)
    service.create_fund_batch(
        {
            "batch_id": f"fb_{suffix}",
            "total_cents": amount,
            "scope": [{"org_id": GAMMA, "purpose": PURPOSE}],
            "idempotency_key": f"fb-{suffix}",
        },
        FINANCE,
    )
    request = service.create_disbursement_request(
        {
            "signoff_id": signoff,
            "purpose": PURPOSE,
            "amount_cents": amount,
            "idempotency_key": f"req-{suffix}",
        },
        FINANCE,
    )["request"]
    instruction = service.create_bank_instruction(
        {"request_ids": [request["request_id"]], "idempotency_key": f"send-{suffix}"}, FINANCE
    )["instruction"]
    line = instruction["lines"][0]
    service.record_bank_receipt(
        instruction["instruction_id"],
        {
            "receipt_no": f"arr-{suffix}",
            "line_id": line["line_id"],
            "receipt_type": "arrival",
            "amount_cents": amount,
        },
        FINANCE,
    )
    return {
        "request_id": request["request_id"],
        "instruction_id": instruction["instruction_id"],
        "line_id": line["line_id"],
        "receipt_no": f"arr-{suffix}",
    }


def register_ticket(service: Service, ticket_no: str, amount: int, org: str = GAMMA) -> dict:
    return service.register_expenditure_ticket(
        {"ticket_no": ticket_no, "org_id": org, "amount_cents": amount}, FINANCE
    )


def apply(service: Service, signoff: str, tickets: list, receipts: list, key: str | None = None) -> dict:
    payload = {"signoff_id": signoff, "tickets": tickets, "receipts": receipts}
    if key:
        payload["idempotency_key"] = key
    return service.create_reconciliation(payload, GAMMA_ACTOR)


def confirm(service: Service, reconciliation_id: str, key: str | None = None) -> dict:
    payload = {"idempotency_key": key} if key else {}
    return service.confirm_reconciliation(reconciliation_id, payload, FINANCE)


class TicketAndApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        self.money = fund_and_arrive(self.service, self.signoff, 1200)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_ticket_registration_and_correction_log(self) -> None:
        ticket = register_ticket(self.service, "T-1", 800)["ticket"]
        self.assertEqual(ticket["amount_cents"], 800)
        self.assertEqual(ticket["status"], "active")
        corrected = register_ticket(self.service, "T-1", 500)
        self.assertEqual(corrected["ticket"]["amount_cents"], 500)
        self.assertEqual(corrected["ticket"]["registered_amount_cents"], 800)
        self.assertEqual(len(corrected["ticket"]["corrections"]), 1)
        self.assertEqual(corrected["ticket"]["corrections"][0]["previous_amount_cents"], 800)
        voided = register_ticket(self.service, "T-1", 0)
        self.assertEqual(voided["ticket"]["status"], "void")
        self.assertFalse(self.service.list_expenditure_tickets(GAMMA_ACTOR)["tickets"][0]["amount_cents"])

    def test_pending_application_does_not_consume_quota_and_confirmation_does(self) -> None:
        register_ticket(self.service, "T-1", 500)
        first = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 500}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 500}],
        )["reconciliation"]
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["valid_total_cents"], 0)
        # A second pending application may still name the same ticket.
        second = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 400}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 400}],
        )["reconciliation"]
        confirmed = confirm(self.service, first["reconciliation_id"])["reconciliation"]
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["valid_total_cents"], 500)
        self.assertEqual(confirmed["tickets"][0]["line_no"], 1)
        # Confirming the second now overruns the ticket's 500 ceiling.
        with self.assertRaises(ServiceError) as ctx:
            confirm(self.service, second["reconciliation_id"])
        self.assertEqual(ctx.exception.code, "RECONCILIATION_QUOTA_SHORT")
        self.assertEqual(
            self.service.db.get_expenditure_reconciliation(second["reconciliation_id"])["status"],
            "pending",
        )

    def test_application_validation(self) -> None:
        ticket = register_ticket(self.service, "T-1", 800)
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 500}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 300}],
            )
        self.assertEqual(ctx.exception.code, "RECONCILIATION_TOTAL_MISMATCH")
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 100},
                 {"line_no": 2, "ticket_no": "T-1", "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 200}],
            )
        self.assertEqual(ctx.exception.code, "RECONCILIATION_LINE_DUPLICATE")
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 100},
                 {"line_no": 2, "receipt_no": self.money["receipt_no"], "amount_cents": 100}],
            )
        self.assertEqual(ctx.exception.code, "RECONCILIATION_LINE_DUPLICATE")
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-1", "amount_cents": -1}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": -1}],
            )
        self.assertEqual(ctx.exception.code, "INVALID_RECONCILIATION")
        with self.assertRaises(ServiceError) as ctx:
            apply(self.service, self.signoff, [], [{"receipt_no": self.money["receipt_no"], "amount_cents": 1}])
        self.assertEqual(ctx.exception.code, "INVALID_RECONCILIATION")
        # A ticket of another institution is refused.
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-belongs-beta", "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 100}],
            )
        self.assertEqual(ctx.exception.code, "TICKET_NOT_FOUND")
        register_ticket(self.service, "T-beta", 100, org=BETA)
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-beta", "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 100}],
            )
        self.assertEqual(ctx.exception.code, "TICKET_ORG_MISMATCH")
        # A non-arrival receipt cannot back a reconciliation.
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": ticket["ticket"]["ticket_no"], "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": "nope", "amount_cents": 100}],
            )
        self.assertEqual(ctx.exception.code, "RECEIPT_NOT_FOUND")

    def test_line_numbers_and_order_are_kept(self) -> None:
        register_ticket(self.service, "T-1", 300)
        register_ticket(self.service, "T-2", 300)
        document = apply(
            self.service, self.signoff,
            [
                {"line_no": 2, "ticket_no": "T-2", "amount_cents": 300},
                {"line_no": 1, "ticket_no": "T-1", "amount_cents": 300},
            ],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 600}],
        )["reconciliation"]
        confirmed = confirm(self.service, document["reconciliation_id"])["reconciliation"]
        self.assertEqual([line["line_no"] for line in confirmed["tickets"]], [1, 2])
        self.assertEqual(confirmed["tickets"][0]["reference_no"], "T-1")
        self.assertEqual(confirmed["tickets"][1]["reference_no"], "T-2")

    def test_receipt_cap_cannot_be_reused_twice(self) -> None:
        register_ticket(self.service, "T-1", 700)
        register_ticket(self.service, "T-2", 700)
        first = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 700}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 700}],
        )["reconciliation"]
        confirm(self.service, first["reconciliation_id"])
        # A second document using the same 1200-cent receipt for 700 more is
        # within the receipt ceiling (1200), so it must be refused at 700+700.
        second = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-2", "amount_cents": 700}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 700}],
        )["reconciliation"]
        with self.assertRaises(ServiceError) as ctx:
            confirm(self.service, second["reconciliation_id"])
        self.assertEqual(ctx.exception.code, "RECONCILIATION_QUOTA_SHORT")
        self.assertEqual(ctx.exception.details["shortfalls"][0]["quota_side"], "receipt")
        # 500 is within the remaining receipt ceiling and confirms.
        third = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-2", "amount_cents": 500}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 500}],
        )["reconciliation"]
        confirm(self.service, third["reconciliation_id"])
        # Confirmed receipt validity is now 1200 = the arrival ceiling.  A
        # fourth document referencing the same receipt is refused at apply time.
        register_ticket(self.service, "T-5", 10)
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-5", "amount_cents": 10}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 10}],
            )
        self.assertEqual(ctx.exception.code, "RECEIPT_EXHAUSTED")

    def test_idempotent_replay_and_conflict(self) -> None:
        register_ticket(self.service, "T-1", 300)
        first = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 300}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 300}],
            key="apply-1",
        )
        again = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 300}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 300}],
            key="apply-1",
        )
        self.assertTrue(again["replayed"])
        self.assertEqual(first["reconciliation"]["reconciliation_id"], again["reconciliation"]["reconciliation_id"])
        with self.assertRaises(ServiceError) as ctx:
            apply(
                self.service, self.signoff,
                [{"line_no": 1, "ticket_no": "T-1", "amount_cents": 100}],
                [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 100}],
                key="apply-1",
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")
        confirmed = confirm(self.service, first["reconciliation"]["reconciliation_id"], key="confirm-1")
        replayed = confirm(self.service, first["reconciliation"]["reconciliation_id"], key="confirm-1")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["reconciliation"]["valid_total_cents"], 300)


class ReductionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        self.money = fund_and_arrive(self.service, self.signoff, 1200)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def _confirm_documents(self) -> list[dict]:
        register_ticket(self.service, "T-A", 800)
        register_ticket(self.service, "T-B", 600)
        first = apply(
            self.service, self.signoff,
            [
                {"line_no": 1, "ticket_no": "T-A", "amount_cents": 400},
                {"line_no": 2, "ticket_no": "T-B", "amount_cents": 200},
            ],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 600}],
        )["reconciliation"]
        second = apply(
            self.service, self.signoff,
            [
                {"line_no": 1, "ticket_no": "T-A", "amount_cents": 400},
                {"line_no": 2, "ticket_no": "T-B", "amount_cents": 200},
            ],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 600}],
        )["reconciliation"]
        confirm(self.service, first["reconciliation_id"])
        confirm(self.service, second["reconciliation_id"])
        return [first, second]

    def test_ticket_correction_reduces_newest_documents_and_releases_other_side(self) -> None:
        first, second = self._confirm_documents()
        # Lower T-A from 800 to 600: valid 400+400 = 800, excess 200.  The
        # newest document (second) is reduced first on its T-A line.
        corrected = register_ticket(self.service, "T-A", 600)
        self.assertEqual(len(corrected["reductions"]), 1)
        reduction = corrected["reductions"][0]
        self.assertEqual(reduction["cause_kind"], "ticket_correction")
        self.assertEqual(reduction["reconciliation_id"], second["reconciliation_id"])
        self.assertEqual(reduction["quota_line"]["line_no"], 1)
        self.assertEqual(reduction["quota_line"]["amount_cents"], 200)
        self.assertEqual(reduction["quota_line"]["valid_cents_after"], 200)
        # The receipt side released 200 from its latest (only) line.
        self.assertEqual(reduction["release_lines"][0]["line_no"], 1)
        self.assertEqual(reduction["release_lines"][0]["amount_cents"], 200)
        after = self.service.get_reconciliation(second["reconciliation_id"], GAMMA_ACTOR)["reconciliation"]
        self.assertEqual(after["valid_total_cents"], 400)
        self.assertEqual(after["reduced_total_cents"], 200)
        self.assertEqual(after["tickets"][0]["valid_cents"], 200)
        self.assertEqual(after["tickets"][1]["valid_cents"], 200)
        self.assertEqual(after["receipts"][0]["valid_cents"], 400)
        self.assertEqual(self.service.get_expenditure_ticket("T-A", GAMMA_ACTOR)["ticket"]["valid_cents"], 600)

        # A later raise does not restore the already-reduced money.
        raised = register_ticket(self.service, "T-A", 900)
        self.assertEqual(raised["reductions"], [])
        after_raise = self.service.get_reconciliation(second["reconciliation_id"], GAMMA_ACTOR)["reconciliation"]
        self.assertEqual(after_raise["valid_total_cents"], 400)
        self.assertEqual(self.service.get_expenditure_ticket("T-A", GAMMA_ACTOR)["ticket"]["valid_cents"], 600)

    def test_voiding_a_ticket_reduces_all_remaining_usage(self) -> None:
        first, second = self._confirm_documents()
        voided = register_ticket(self.service, "T-B", 0)
        # T-B valid was 200+200=400; both lines must be reduced.
        self.assertEqual(len(voided["reductions"]), 2)
        totals = {
            item["reconciliation_id"]: item["amount_cents"] for item in voided["reductions"]
        }
        self.assertEqual(totals[first["reconciliation_id"]], 200)
        self.assertEqual(totals[second["reconciliation_id"]], 200)
        self.assertEqual(self.service.get_expenditure_ticket("T-B", GAMMA_ACTOR)["ticket"]["valid_cents"], 0)
        for document in (first, second):
            view = self.service.get_reconciliation(document["reconciliation_id"], GAMMA_ACTOR)["reconciliation"]
            self.assertEqual(view["valid_total_cents"], 400)

    def test_released_quota_backs_a_later_application(self) -> None:
        first, second = self._confirm_documents()
        register_ticket(self.service, "T-A", 600)  # releases 200 on the receipt side
        # Receipt ceiling is 1200: confirmed receipt validity was 1200, now
        # 1000 after release.  A new 200-cent document can use that release.
        register_ticket(self.service, "T-C", 300)
        extra = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-C", "amount_cents": 200}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 200}],
        )["reconciliation"]
        confirm(self.service, extra["reconciliation_id"])
        receipt_view = self.service.db.get_bank_receipt(self.money["receipt_no"])
        self.assertEqual(
            sum(
                int(line["valid_cents"])
                for line in self.service.db.list_expenditure_reconciliation_lines(
                    detail_side="receipt", reference_no=self.money["receipt_no"]
                )
            ),
            1200,
        )
        self.assertTrue(receipt_view["receipt_type"] == "arrival")

    def test_bank_return_reduces_latest_documents_and_releases_ticket_side(self) -> None:
        first, second = self._confirm_documents()
        returned = self.service.record_bank_receipt(
            self.money["instruction_id"],
            {
                "receipt_no": "ret-1",
                "line_id": self.money["line_id"],
                "receipt_type": "return",
                "amount_cents": 300,
                "referenced_receipt_no": self.money["receipt_no"],
            },
            FINANCE,
        )
        block = returned["reconciliation"]
        self.assertEqual(block["referenced_receipt_no"], self.money["receipt_no"])
        self.assertEqual(len(block["reductions"]), 1)
        reduction = block["reductions"][0]
        self.assertEqual(reduction["cause_kind"], "bank_return")
        self.assertEqual(reduction["reconciliation_id"], second["reconciliation_id"])
        self.assertEqual(reduction["amount_cents"], 300)
        # Same reduction released 300 from the ticket side, latest line first
        # (T-B on line 2 = 200, then T-A line 1 = 100).
        released = reduction["release_lines"]
        self.assertEqual([item["line_no"] for item in released], [2, 1])
        self.assertEqual([item["amount_cents"] for item in released], [200, 100])
        after = self.service.get_reconciliation(second["reconciliation_id"], GAMMA_ACTOR)["reconciliation"]
        self.assertEqual(after["valid_total_cents"], 300)
        self.assertEqual(after["receipts"][0]["valid_cents"], 300)
        self.assertEqual(after["tickets"][1]["valid_cents"], 0)
        self.assertEqual(after["tickets"][0]["valid_cents"], 300)
        # Ticket-side T-B total is now 200 (first document only).
        self.assertEqual(self.service.get_expenditure_ticket("T-B", GAMMA_ACTOR)["ticket"]["valid_cents"], 200)

        # A fresh arrival does not restore the reduced amounts.
        self.service.create_fund_batch(
            {
                "batch_id": "fb_restore",
                "total_cents": 200,
                "scope": [{"org_id": GAMMA, "purpose": PURPOSE}],
            },
            FINANCE,
        )
        new_req = self.service.create_disbursement_request(
            {"signoff_id": self.signoff, "purpose": PURPOSE, "amount_cents": 200}, FINANCE
        )["request"]
        ins = self.service.create_bank_instruction({"request_ids": [new_req["request_id"]]}, FINANCE)["instruction"]
        self.service.record_bank_receipt(
            ins["instruction_id"],
            {
                "receipt_no": "arr-2",
                "line_id": ins["lines"][0]["line_id"],
                "receipt_type": "arrival",
                "amount_cents": 200,
            },
            FINANCE,
        )
        after_arrival = self.service.get_reconciliation(second["reconciliation_id"], GAMMA_ACTOR)["reconciliation"]
        self.assertEqual(after_arrival["valid_total_cents"], 300)

    def test_reduction_records_are_queryable_after_restart(self) -> None:
        self._confirm_documents()
        register_ticket(self.service, "T-A", 600)
        path = str(Path(self.tmp.name) / "reco.db")
        self.service.close()
        reopened = Service(path)
        try:
            first, second = [
                doc["reconciliation_id"]
                for doc in reopened.list_reconciliations(FINANCE)["reconciliations"]
                if doc["status"] == "confirmed"
            ]
            for document_id in (first, second):
                view = reopened.get_reconciliation(document_id, GAMMA_ACTOR)["reconciliation"]
                self.assertTrue(view["tickets"])
                self.assertTrue(view["receipts"])
            details = reopened.get_reconciliation_reductions(
                reopened.list_reconciliations(FINANCE)["reconciliations"][1]["reconciliation_id"],
                GAMMA_ACTOR,
            )
            self.assertEqual(len(details["reductions"]), 1)
            self.assertEqual(details["reductions"][0]["cause_kind"], "ticket_correction")
            self.assertEqual(details["reductions"][0]["quota_lines"][0]["line_no"], 1)
            self.assertTrue(details["reductions"][0]["release_lines"])
        finally:
            reopened.close()

    def test_partial_return_exceeding_original_only_reduces_excess(self) -> None:
        first, second = self._confirm_documents()
        # A 200 return on the 1200 arrival leaves 1000 as ceiling, while 1200
        # is confirmed: 200 excess is reduced from the latest document.
        self.service.record_bank_receipt(
            self.money["instruction_id"],
            {
                "receipt_no": "ret-small",
                "line_id": self.money["line_id"],
                "receipt_type": "return",
                "amount_cents": 200,
                "referenced_receipt_no": self.money["receipt_no"],
            },
            FINANCE,
        )
        self.assertEqual(
            self.service.get_reconciliation(second["reconciliation_id"], GAMMA_ACTOR)["reconciliation"][
                "valid_total_cents"
            ],
            400,
        )
        # Returning the remaining 800 is refused by the arrival cap.
        with self.assertRaises(ServiceError) as ctx:
            self.service.record_bank_receipt(
                self.money["instruction_id"],
                {
                    "receipt_no": "ret-too-much",
                    "line_id": self.money["line_id"],
                    "receipt_type": "return",
                    "amount_cents": 1001,
                    "referenced_receipt_no": self.money["receipt_no"],
                },
                FINANCE,
            )
        self.assertEqual(ctx.exception.code, "RETURN_EXCEEDS_ARRIVAL")


class PermissionAndHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        self.money = fund_and_arrive(self.service, self.signoff, 1200)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_institution_reads_only_its_own_records(self) -> None:
        register_ticket(self.service, "T-gamma", 500, org=GAMMA)
        register_ticket(self.service, "T-beta", 100, org=BETA)
        document = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-gamma", "amount_cents": 500}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 500}],
        )["reconciliation"]
        gamma_tickets = self.service.list_expenditure_tickets(GAMMA_ACTOR)["tickets"]
        self.assertEqual([t["ticket_no"] for t in gamma_tickets], ["T-gamma"])
        with self.assertRaises(ServiceError) as ctx:
            self.service.get_expenditure_ticket("T-beta", GAMMA_ACTOR)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ServiceError) as ctx:
            self.service.get_reconciliation(document["reconciliation_id"], BETA_ACTOR)
        self.assertEqual(ctx.exception.status, 403)
        # Beta may not apply against Gamma's sign-off.
        with self.assertRaises(ServiceError) as ctx:
            self.service.create_reconciliation(
                {
                    "signoff_id": self.signoff,
                    "tickets": [{"ticket_no": "T-beta", "amount_cents": 100}],
                    "receipts": [{"receipt_no": self.money["receipt_no"], "amount_cents": 100}],
                },
                BETA_ACTOR,
            )
        self.assertEqual(ctx.exception.status, 403)
        # Finance writes require role=admin.
        with self.assertRaises(ServiceError) as ctx:
            register_ticket_scoped(self.service, GAMMA_ACTOR)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ServiceError) as ctx:
            self.service.confirm_reconciliation(document["reconciliation_id"], {}, GAMMA_ACTOR)
        self.assertEqual(ctx.exception.status, 403)

    def test_http_flow_and_after_restart_reads(self) -> None:
        GrantHTTPHandler.service = self.service
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            import urllib.error
            import urllib.request

            def call(method, path, body=None, actor=None):
                headers = {"Content-Type": "application/json"}
                if actor:
                    headers["X-Actor-Org"] = actor["org"]
                    headers["X-Actor-Role"] = actor["role"]
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read())

            status, payload = call(
                "POST", "/api/expenditure-tickets",
                {"ticket_no": "T-http", "org_id": GAMMA, "amount_cents": 400},
                actor=FINANCE,
            )
            self.assertEqual(status, 201)
            status, payload = call(
                "POST", "/api/reconciliations",
                {
                    "signoff_id": self.signoff,
                    "tickets": [{"line_no": 1, "ticket_no": "T-http", "amount_cents": 400}],
                    "receipts": [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 400}],
                },
                actor=GAMMA_ACTOR,
            )
            self.assertEqual(status, 201)
            reconciliation_id = payload["reconciliation"]["reconciliation_id"]
            status, payload = call(
                "POST", f"/api/reconciliations/{reconciliation_id}/confirm", {}, actor=FINANCE
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["reconciliation"]["valid_total_cents"], 400)
            status, payload = call("GET", "/api/reconciliations", actor=GAMMA_ACTOR)
            self.assertEqual(status, 200)
            self.assertEqual(len(payload["reconciliations"]), 1)
            status, payload = call("GET", "/api/reconciliations", actor=BETA_ACTOR)
            self.assertEqual(status, 200)
            self.assertEqual(len(payload["reconciliations"]), 0)
            status, payload = call("GET", "/api/reconciliation/overview", actor=FINANCE)
            self.assertEqual(status, 200)
            status, payload = call("GET", "/api/reconciliation/overview", actor=GAMMA_ACTOR)
            self.assertEqual(status, 403)
            status, payload = call(
                "POST", "/api/reconciliations",
                {
                    "signoff_id": self.signoff,
                    "tickets": [{"line_no": 1, "ticket_no": "T-http", "amount_cents": 400}],
                    "receipts": [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 400}],
                },
                actor=BETA_ACTOR,
            )
            self.assertEqual(status, 403)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


def register_ticket_scoped(service: Service, actor: dict[str, str]) -> dict:
    return service.register_expenditure_ticket(
        {"ticket_no": "T-x", "org_id": GAMMA, "amount_cents": 100}, actor
    )


class ConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service, self.signoff = make_service(self.tmp.name)
        self.money = fund_and_arrive(self.service, self.signoff, 1200)
        register_ticket(self.service, "T-conc", 1200)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def test_concurrent_confirmation_never_overcommits_a_ticket(self) -> None:
        documents = []
        for index in range(4):
            documents.append(
                apply(
                    self.service, self.signoff,
                    [{"line_no": 1, "ticket_no": "T-conc", "amount_cents": 400}],
                    [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 400}],
                )["reconciliation"]["reconciliation_id"]
            )

        def do_confirm(document_id: str) -> str:
            try:
                confirm(self.service, document_id)
                return "confirmed"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [f.result() for f in (pool.submit(do_confirm, d) for d in documents)]
        self.assertEqual(results.count("confirmed"), 3)
        self.assertEqual(results.count("RECONCILIATION_QUOTA_SHORT"), 1)
        self.assertEqual(self.service.get_expenditure_ticket("T-conc", GAMMA_ACTOR)["ticket"]["valid_cents"], 1200)
        self.assertEqual(
            sum(
                int(line["valid_cents"])
                for line in self.service.db.list_expenditure_reconciliation_lines(
                    detail_side="receipt", reference_no=self.money["receipt_no"]
                )
            ),
            1200,
        )

    def test_history_is_one_total_order(self) -> None:
        history = self.service.db.list_reconciliation_events()
        # setUp registered T-conc before this test body begins.
        self.assertEqual([event["event_type"] for event in history], ["ticket_registered"])
        register_ticket(self.service, "T-order", 100)
        document_id = apply(
            self.service, self.signoff,
            [{"line_no": 1, "ticket_no": "T-order", "amount_cents": 100}],
            [{"line_no": 1, "receipt_no": self.money["receipt_no"], "amount_cents": 100}],
        )["reconciliation"]["reconciliation_id"]
        confirm(self.service, document_id)
        register_ticket(self.service, "T-order", 50)
        events = self.service.db.list_reconciliation_events()
        seqs = [event["seq"] for event in events]
        self.assertEqual(len(seqs), len(set(seqs)))
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(
            [event["event_type"] for event in events],
            [
                "ticket_registered",
                "ticket_registered",
                "reconciliation_applied",
                "reconciliation_confirmed",
                "ticket_corrected",
            ],
        )


class DemoTests(unittest.TestCase):
    def test_direct_and_http_scripts_are_reproducible(self) -> None:
        from grant_settlement.demo import HttpClient, seed_demo
        from grant_settlement.reconciliation_demo import (
            run_direct,
            run_reconciliation_scenario,
        )

        tmp = tempfile.TemporaryDirectory()
        try:
            def run_server():
                service = Service(str(Path(tmp.name) / "http.db"))
                seed_demo(service, create_signoff=True)
                GrantHTTPHandler.service = service
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
                httpd.daemon_threads = True
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                return service, httpd, thread

            direct = run_direct(str(Path(tmp.name) / "direct.db"))
            self.assertEqual(direct["pending_valid_total_cents"], 0)
            self.assertEqual(direct["confirmed_valid_total_cents"], 600)
            self.assertEqual(direct["bank_return"]["reduction"]["cause_kind"], "bank_return")
            self.assertEqual(direct["ticket_correction"]["reduction"]["cause_kind"], "ticket_correction")

            service, httpd, thread = run_server()
            try:
                http = run_reconciliation_scenario(
                    HttpClient(f"http://127.0.0.1:{httpd.server_address[1]}"), "t"
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)
                service.close()

            self.assertEqual(http["pending_valid_total_cents"], 0)
            self.assertEqual(http["confirmed_valid_total_cents"], 600)
            self.assertEqual(http["bank_return"]["reduction"]["cause_kind"], "bank_return")
            self.assertEqual(http["ticket_correction"]["reduction"]["cause_kind"], "ticket_correction")
            self.assertEqual(http["ticket_correction"]["document_after_raise_unchanged"],
                             http["ticket_correction"]["document_after_correction"]["valid_total_cents"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
