"""Reproducible expenditure-reconciliation scenario (direct engine and HTTP).

Run against a fresh database::

    python3 -m grant_settlement.reconciliation_demo --db /tmp/reconciliation.db

Run the same scenario against a seeded HTTP server::

    python3 app.py --seed --port 8000 --db /tmp/reco-http.db &
    python3 -m grant_settlement.reconciliation_demo --check-url http://127.0.0.1:8000

Starting from the seeded Gamma sign-off (5200 cents), the script disburses 1200
cents that fully arrive at Gamma, then:

1. registers two finance-verified tickets for Gamma;
2. applies for a 600-cent reconciliation using both tickets and the arrival;
3. shows a pending application has not consumed any ticket quota;
4. confirms it as finance and reads the confirmed document;
5. lowers one ticket, which reduces the newest confirmed document and releases
   the same amount on the receipt side, and shows the released money back a
   later application;
6. records a bank return on the arrival, which reduces the receipt side and
   releases the ticket side, and shows a fresh arrival does not restore it.
"""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path
from typing import Any

from .demo import GAMMA, HttpClient, seed_demo
from .errors import ServiceError
from .service import Service

FINANCE = {"org": "alliance", "role": "admin"}
GAMMA_AUDITOR = {"org": GAMMA, "role": "auditor"}
PURPOSE = "q4-settle"


def run_reconciliation_scenario(client: HttpClient, suffix: str) -> dict[str, Any]:
    """Execute the scenario through an HTTP client and return a summary."""

    def req(method: str, path: str, body: dict[str, Any] | None = None, actor=FINANCE, expected: int | None = None):
        return client.request(method, path, body, (actor["org"], actor["role"]), expected)

    client.request(
        "POST", "/api/orgs", {"org_id": "alliance", "name": "Alliance Finance"},
        ("alliance", "admin"), None,
    )
    signoffs = req("GET", "/api/signoffs", actor={"org": GAMMA, "role": "admin"})
    signoff_id = signoffs["signoffs"][0]["signoff_id"]

    # 1. Disburse 1200 cents and let the whole instruction arrive at Gamma.
    fb = f"fb_reco_{suffix}"
    req("POST", "/api/fund-batches", {
        "batch_id": fb, "total_cents": 1200,
        "scope": [{"org_id": GAMMA, "purpose": PURPOSE}],
        "idempotency_key": f"reco-batch-{suffix}",
    }, expected=201)
    payout = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1200,
        "idempotency_key": f"reco-req-{suffix}",
    }, expected=201)["request"]
    instruction = req("POST", "/api/bank-instructions", {
        "request_ids": [payout["request_id"]],
        "idempotency_key": f"reco-send-{suffix}",
    }, expected=201)["instruction"]
    line = instruction["lines"][0]
    arrival_no = f"arr-reco-{suffix}"
    req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": arrival_no, "line_id": line["line_id"],
         "receipt_type": "arrival", "amount_cents": 1200}, expected=201,
    )

    # 2. Finance registers two tickets owned by Gamma.
    ticket_a, ticket_b = f"T-A-{suffix}", f"T-B-{suffix}"
    req("POST", "/api/expenditure-tickets", {
        "ticket_no": ticket_a, "org_id": GAMMA, "amount_cents": 800,
        "idempotency_key": f"ticket-a-{suffix}",
    }, expected=201)
    req("POST", "/api/expenditure-tickets", {
        "ticket_no": ticket_b, "org_id": GAMMA, "amount_cents": 400,
        "idempotency_key": f"ticket-b-{suffix}",
    }, expected=201)

    # 3. Gamma applies: tickets 400 + 200 = 600, arrival 600.
    application = req("POST", "/api/reconciliations", {
        "signoff_id": signoff_id,
        "tickets": [
            {"line_no": 1, "ticket_no": ticket_a, "amount_cents": 400},
            {"line_no": 2, "ticket_no": ticket_b, "amount_cents": 200},
        ],
        "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 600}],
        "idempotency_key": f"reco-apply-{suffix}",
    }, actor=GAMMA_AUDITOR, expected=201)["reconciliation"]
    assert application["status"] == "pending", application
    assert application["valid_total_cents"] == 0, application

    # A mismatched detail total is refused outright.
    mismatch = req("POST", "/api/reconciliations", {
        "signoff_id": signoff_id,
        "tickets": [{"line_no": 1, "ticket_no": ticket_a, "amount_cents": 400}],
        "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 300}],
    }, actor=GAMMA_AUDITOR, expected=409)
    assert mismatch["error"]["code"] == "RECONCILIATION_TOTAL_MISMATCH", mismatch

    # 4. Finance confirms the whole document.
    confirmed = req(
        "POST", f"/api/reconciliations/{application['reconciliation_id']}/confirm",
        {"idempotency_key": f"reco-confirm-{suffix}"}, expected=200,
    )["reconciliation"]
    assert confirmed["status"] == "confirmed", confirmed
    assert confirmed["valid_total_cents"] == 600, confirmed

    # A second document with the same 600 total leaves T-A at 800, T-B at 400
    # and the arrival fully consumed (1200).
    second = req("POST", "/api/reconciliations", {
        "signoff_id": signoff_id,
        "tickets": [
            {"line_no": 1, "ticket_no": ticket_a, "amount_cents": 400},
            {"line_no": 2, "ticket_no": ticket_b, "amount_cents": 200},
        ],
        "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 600}],
        "idempotency_key": f"reco-apply2-{suffix}",
    }, actor=GAMMA_AUDITOR, expected=201)["reconciliation"]
    req("POST", f"/api/reconciliations/{second['reconciliation_id']}/confirm", {}, expected=200)

    # 5. A verified 300-cent bank return shrinks the arrival's ceiling from
    # 1200 to 900.  Only the 300 excess is reduced, starting with the newest
    # confirmed document; the same reduction releases 300 on its ticket side.
    returned = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"ret-reco-{suffix}", "line_id": line["line_id"],
         "receipt_type": "return", "amount_cents": 300,
         "referenced_receipt_no": arrival_no}, expected=201,
    )
    return_block = returned["reconciliation"]
    assert len(return_block["reductions"]) == 1, return_block
    return_reduction = return_block["reductions"][0]
    after_return = req(
        "GET", f"/api/reconciliations/{return_reduction['reconciliation_id']}",
        actor=GAMMA_AUDITOR, expected=200,
    )["reconciliation"]
    assert after_return["valid_total_cents"] == 300, after_return

    # 6. Finance lowers T-A from 800 to 600.  T-A still has 700 valid, so the
    # 100 excess is reduced from the newest document using T-A and released on
    # that document's receipt side.  A later raise does not restore it.
    trimmed = req("POST", "/api/expenditure-tickets", {
        "ticket_no": ticket_a, "org_id": GAMMA, "amount_cents": 600,
        "idempotency_key": f"ticket-a-correct-{suffix}",
    }, expected=201)
    assert trimmed["ticket"]["amount_cents"] == 600, trimmed
    assert trimmed["ticket"]["registered_amount_cents"] == 800, trimmed
    assert len(trimmed["reductions"]) == 1, trimmed
    correction = trimmed["reductions"][0]
    trimmed_doc = req(
        "GET", f"/api/reconciliations/{correction['reconciliation_id']}",
        actor=GAMMA_AUDITOR, expected=200,
    )["reconciliation"]
    reduction_doc = req(
        "GET", f"/api/reconciliations/{correction['reconciliation_id']}/reductions",
        actor=GAMMA_AUDITOR, expected=200,
    )["reductions"]
    raised = req("POST", "/api/expenditure-tickets", {
        "ticket_no": ticket_a, "org_id": GAMMA, "amount_cents": 900,
        "idempotency_key": f"ticket-a-raise-{suffix}",
    }, expected=201)
    assert raised["reductions"] == [], raised
    restored = req(
        "GET", f"/api/reconciliations/{correction['reconciliation_id']}",
        actor=GAMMA_AUDITOR, expected=200,
    )["reconciliation"]
    assert restored["valid_total_cents"] == trimmed_doc["valid_total_cents"], restored

    overview = req("GET", "/api/reconciliation/overview", expected=200)
    gamma_tickets = req("GET", "/api/expenditure-tickets", actor=GAMMA_AUDITOR, expected=200)["tickets"]
    forbidden_overview = req("GET", "/api/reconciliation/overview", actor=GAMMA_AUDITOR, expected=403)
    assert forbidden_overview["error"]["code"] == "FINANCE_ONLY"
    forbidden_confirm = req(
        "POST", f"/api/reconciliations/{application['reconciliation_id']}/confirm",
        {}, actor=GAMMA_AUDITOR, expected=403,
    )
    assert forbidden_confirm["error"]["code"] == "FINANCE_ADMIN_REQUIRED"

    def line_summary(doc):
        return {
            "tickets": [
                {"line_no": t["line_no"], "ticket_no": t["reference_no"],
                 "amount_cents": t["amount_cents"], "valid_cents": t["valid_cents"]}
                for t in doc["tickets"]
            ],
            "receipts": [
                {"line_no": r["line_no"], "receipt_no": r["reference_no"],
                 "amount_cents": r["amount_cents"], "valid_cents": r["valid_cents"]}
                for r in doc["receipts"]
            ],
            "valid_total_cents": doc["valid_total_cents"],
            "reduced_total_cents": doc["reduced_total_cents"],
        }

    return {
        "signoff_id": signoff_id,
        "fund_batch": fb,
        "arrival_receipt": arrival_no,
        "application": application["reconciliation_id"],
        "pending_valid_total_cents": application["valid_total_cents"],
        "confirmed_valid_total_cents": confirmed["valid_total_cents"],
        "second_application": second["reconciliation_id"],
        "bank_return": {
            "event_seq": return_block["event_seq"],
            "referenced_receipt_no": return_block["referenced_receipt_no"],
            "reduction": {
                "cause_kind": return_reduction["cause_kind"],
                "reconciliation_id": return_reduction["reconciliation_id"],
                "amount_cents": return_reduction["amount_cents"],
                "quota_line": return_reduction["quota_line"],
                "release_lines": return_reduction["release_lines"],
            },
            "document_after_return": line_summary(after_return),
        },
        "ticket_correction": {
            "ticket_no": ticket_a,
            "amount_cents": trimmed["ticket"]["amount_cents"],
            "registered_amount_cents": trimmed["ticket"]["registered_amount_cents"],
            "reduction": {
                "cause_kind": correction["cause_kind"],
                "reconciliation_id": correction["reconciliation_id"],
                "amount_cents": correction["amount_cents"],
                "quota_line": correction["quota_line"],
                "release_lines": correction["release_lines"],
            },
            "document_after_correction": line_summary(trimmed_doc),
            "document_after_raise_unchanged": restored["valid_total_cents"],
        },
        "reduction_detail": reduction_doc,
        "tickets_visible_to_gamma": [t["ticket_no"] for t in gamma_tickets],
        "overview_counts": {
            "tickets": len(overview["tickets"]),
            "pending": len(overview["pending"]),
            "confirmed": len(overview["confirmed"]),
            "reductions": len(overview["reductions"]),
        },
    }


def run_direct(db_path: str) -> dict[str, Any]:
    """Run the same semantics directly against a fresh service + database."""
    path = Path(db_path)
    if path.exists():
        path.unlink()
    service = Service(str(path))
    try:
        seed = seed_demo(service, create_signoff=True)
        signoff_id = seed["initial_signoff_id"]
        service.create_org({"org_id": "alliance", "name": "Alliance Finance"}, FINANCE)
        suffix = uuid.uuid4().hex[:8]
        service.create_fund_batch(
            {"batch_id": f"fb_{suffix}", "total_cents": 1200,
             "scope": [{"org_id": GAMMA, "purpose": PURPOSE}]}, FINANCE
        )
        payout = service.create_disbursement_request(
            {"signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1200}, FINANCE
        )["request"]
        instruction = service.create_bank_instruction(
            {"request_ids": [payout["request_id"]]}, FINANCE
        )["instruction"]
        line = instruction["lines"][0]
        arrival_no = f"arr-{suffix}"
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": arrival_no, "line_id": line["line_id"],
             "receipt_type": "arrival", "amount_cents": 1200}, FINANCE
        )
        for ticket_no, amount in [(f"T-A-{suffix}", 800), (f"T-B-{suffix}", 400)]:
            service.register_expenditure_ticket(
                {"ticket_no": ticket_no, "org_id": GAMMA, "amount_cents": amount}, FINANCE
            )
        document = service.create_reconciliation(
            {
                "signoff_id": signoff_id,
                "tickets": [
                    {"line_no": 1, "ticket_no": f"T-A-{suffix}", "amount_cents": 400},
                    {"line_no": 2, "ticket_no": f"T-B-{suffix}", "amount_cents": 200},
                ],
                "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 600}],
            },
            GAMMA_AUDITOR,
        )["reconciliation"]
        service.confirm_reconciliation(document["reconciliation_id"], {}, FINANCE)
        try:
            service.create_reconciliation(
                {
                    "signoff_id": signoff_id,
                    "tickets": [{"line_no": 1, "ticket_no": f"T-A-{suffix}", "amount_cents": 400}],
                    "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 300}],
                },
                GAMMA_AUDITOR,
            )
            raise AssertionError("expected RECONCILIATION_TOTAL_MISMATCH")
        except ServiceError as exc:
            assert exc.code == "RECONCILIATION_TOTAL_MISMATCH", exc.code

        second = service.create_reconciliation(
            {
                "signoff_id": signoff_id,
                "tickets": [
                    {"line_no": 1, "ticket_no": f"T-A-{suffix}", "amount_cents": 400},
                    {"line_no": 2, "ticket_no": f"T-B-{suffix}", "amount_cents": 200},
                ],
                "receipts": [{"line_no": 1, "receipt_no": arrival_no, "amount_cents": 600}],
            },
            GAMMA_AUDITOR,
        )["reconciliation"]
        service.confirm_reconciliation(second["reconciliation_id"], {}, FINANCE)
        returned = service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"ret-{suffix}", "line_id": line["line_id"],
             "receipt_type": "return", "amount_cents": 300,
             "referenced_receipt_no": arrival_no}, FINANCE
        )
        return_reduction = returned["reconciliation"]["reductions"][0]
        after_return = service.get_reconciliation(
            return_reduction["reconciliation_id"], GAMMA_AUDITOR
        )["reconciliation"]
        trimmed = service.register_expenditure_ticket(
            {"ticket_no": f"T-A-{suffix}", "org_id": GAMMA, "amount_cents": 600}, FINANCE
        )
        correction = trimmed["reductions"][0]
        trimmed_doc = service.get_reconciliation(
            correction["reconciliation_id"], GAMMA_AUDITOR
        )["reconciliation"]
        raised = service.register_expenditure_ticket(
            {"ticket_no": f"T-A-{suffix}", "org_id": GAMMA, "amount_cents": 900}, FINANCE
        )
        restored = service.get_reconciliation(
            correction["reconciliation_id"], GAMMA_AUDITOR
        )["reconciliation"]
        assert raised["reductions"] == []
        assert restored["valid_total_cents"] == trimmed_doc["valid_total_cents"]
        return {
            "signoff_id": signoff_id,
            "application": document["reconciliation_id"],
            "pending_valid_total_cents": document["valid_total_cents"],
            "confirmed_valid_total_cents": service.get_reconciliation(
                document["reconciliation_id"], GAMMA_AUDITOR
            )["reconciliation"]["valid_total_cents"],
            "bank_return": {
                "event_seq": returned["reconciliation"]["event_seq"],
                "reduction": return_reduction,
                "document_after_return": {
                    "tickets": after_return["tickets"],
                    "receipts": after_return["receipts"],
                    "valid_total_cents": after_return["valid_total_cents"],
                },
            },
            "ticket_correction": {
                "ticket_no": trimmed["ticket"]["ticket_no"],
                "amount_cents": trimmed["ticket"]["amount_cents"],
                "reduction": correction,
                "document_after_correction": {
                    "valid_total_cents": trimmed_doc["valid_total_cents"],
                },
                "document_after_raise_unchanged": restored["valid_total_cents"],
            },
            "history": [event["event_type"] for event in service.db.list_reconciliation_events()],
        }
    finally:
        service.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible expenditure reconciliation scenario")
    parser.add_argument("--db", default="/tmp/grant-reconciliation.db")
    parser.add_argument("--check-url", help="run against an already seeded HTTP server")
    args = parser.parse_args(argv)

    if args.check_url:
        summary = run_reconciliation_scenario(HttpClient(args.check_url), uuid.uuid4().hex[:8])
    else:
        summary = run_direct(args.db)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
