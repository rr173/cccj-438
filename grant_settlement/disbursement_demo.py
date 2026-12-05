"""Reproducible disbursement scenario (direct engine and HTTP).

Run against a fresh database::

    python3 -m grant_settlement.disbursement_demo --db /tmp/disbursement.db

Run the same scenario against a seeded HTTP server::

    python3 -m grant_settlement.server --seed --port 8000 &
    python3 -m grant_settlement.disbursement_demo --check-url http://127.0.0.1:8000

The scenario deliberately exercises: purpose-scoped multi-batch funding, the
sign-off cap, a partial bank arrival plus a rejection (releasing both the
sign-off and the original batch), a verified return, a cancelled request, and
idempotent replay/conflict behaviour.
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


def run_disbursement_scenario(client: HttpClient, suffix: str) -> dict[str, Any]:
    """Execute the scenario through an HTTP client and return a summary."""

    def req(method: str, path: str, body: dict[str, Any] | None = None, actor=FINANCE, expected: int | None = None):
        result = client.request(method, path, body, (actor["org"], actor["role"]), expected)
        return result

    org_create = client.request(
        "POST", "/api/orgs", {"org_id": "alliance", "name": "Alliance Finance"},
        ("alliance", "admin"), None,
    )
    assert org_create["_http_status"] in (201, 409), org_create

    # Seed sign-off is Gamma's frozen 5200 amount.
    signoffs = req("GET", "/api/signoffs", actor={"org": GAMMA, "role": "admin"})
    signoff_id = signoffs["signoffs"][0]["signoff_id"]
    signed = signoffs["signoffs"][0]["amount"]

    fb_a = f"fb_a_{suffix}"
    fb_b = f"fb_b_{suffix}"
    req("POST", "/api/fund-batches", {
        "batch_id": fb_a, "total_cents": 3000,
        "scope": [{"org_id": GAMMA, "purpose": PURPOSE}],
        "idempotency_key": f"batch-a-{suffix}",
    }, expected=201)
    req("POST", "/api/fund-batches", {
        "batch_id": fb_b, "total_cents": 2500,
        "scope": [{"org_id": GAMMA, "purpose": PURPOSE}],
        "idempotency_key": f"batch-b-{suffix}",
    }, expected=201)

    request_one = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1000,
        "idempotency_key": f"req-1-{suffix}",
    }, expected=201)["request"]
    request_two = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 2500,
        "idempotency_key": f"req-2-{suffix}",
    }, expected=201)["request"]

    # Over-application beyond the signed amount is refused.
    over = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1800,
        "idempotency_key": f"req-over-{suffix}",
    }, expected=409)
    assert over["error"]["code"] == "SIGNOFF_EXCEEDED", over

    # A request can span both batches.
    split = {
        entry["batch_id"]: entry["amount_cents"] for entry in request_two["allocations"]
    }
    assert set(split) == {fb_a, fb_b}, split

    instruction = req("POST", "/api/bank-instructions", {
        "request_ids": [request_two["request_id"]],
        "idempotency_key": f"send-{suffix}",
    }, expected=201)["instruction"]
    lines = instruction["lines"]
    assert len(lines) == 2, lines

    line_a = next(line for line in lines if line["batch_id"] == fb_a)
    line_b = next(line for line in lines if line["batch_id"] == fb_b)
    req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"arr-1200-{suffix}", "line_id": line_a["line_id"],
         "receipt_type": "arrival", "amount_cents": 1200}, expected=201,
    )
    rejected = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"rej-800-{suffix}", "line_id": line_a["line_id"],
         "receipt_type": "rejection", "amount_cents": 800}, expected=201,
    )
    assert rejected["receipt"]["receipt_type"] == "rejection", rejected
    assert any(
        line["line_id"] == line_a["line_id"] and line["status"] == "closed"
        for line in rejected["instruction"]["lines"]
    ), rejected["instruction"]
    # 1200 arrived and 800 rejected: the request is a completed split decision.
    req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"arr-500-{suffix}", "line_id": line_b["line_id"],
         "receipt_type": "arrival", "amount_cents": 500}, expected=201,
    )

    # A partial verified return of the 1200 arrival releases money again.
    returned = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"ret-300-{suffix}", "line_id": line_a["line_id"],
         "receipt_type": "return", "amount_cents": 300,
         "referenced_receipt_no": f"arr-1200-{suffix}"}, expected=201,
    )
    # Over-return beyond the 1200 arrival (already returned 300) is refused.
    over_return = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"ret-over-{suffix}", "line_id": line_a["line_id"],
         "receipt_type": "return", "amount_cents": 1000,
         "referenced_receipt_no": f"arr-1200-{suffix}"}, expected=409,
    )
    assert over_return["error"]["code"] == "RETURN_EXCEEDS_ARRIVAL", over_return

    # Idempotent receipt replay returns the original result.
    replay = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"ret-300-{suffix}", "line_id": line_a["line_id"],
         "receipt_type": "return", "amount_cents": 300,
         "referenced_receipt_no": f"arr-1200-{suffix}"}, expected=201,
    )
    assert replay["replayed"] is True, replay

    # Freed sign-off money can back a brand-new request.
    freed = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 2500,
        "idempotency_key": f"req-freed-{suffix}",
    }, expected=201)["request"]

    # Cancel a pending request; its money returns to the pool.
    cancelled = req(
        "POST", f"/api/disbursements/{request_one['request_id']}/cancel", {}, expected=200
    )
    assert cancelled["request"]["status"] == "cancelled"

    # Fee-free readback.
    batches = req("GET", "/api/fund-batches")["fund_batches"]
    progress = req("GET", f"/api/payouts/signoffs/{signoff_id}")
    payee_view = req("GET", "/api/payouts", actor=GAMMA_AUDITOR)
    forbidden_finance = req("GET", "/api/fund-batches", actor=GAMMA_AUDITOR, expected=403)
    assert forbidden_finance["error"]["code"] == "FINANCE_ONLY"
    receipts = req("GET", f"/api/bank-receipts?instruction_id={instruction['instruction_id']}")["receipts"]

    summary = {
        "signed_amount_cents": signed,
        "request_one": request_one["request_id"],
        "request_two": request_two["request_id"],
        "request_two_split": split,
        "instruction_id": instruction["instruction_id"],
        "instruction_lines": lines,
        "net_paid_cents": progress["net_paid_cents"],
        "remaining_applyable_cents": progress["remaining_applyable_cents"],
        "freed_request": freed["request_id"],
        "cancelled_request": request_one["request_id"],
        "intended_batches": {
            batch["batch_id"]: {
                "bank_unresolved_cents": batch["bank_unresolved_cents"],
                "net_paid_cents": batch["net_paid_cents"],
                "balance_cents": batch["balance_cents"],
            }
            for batch in batches
            if batch["batch_id"] in (fb_a, fb_b)
        },
        "receipts": [receipt["receipt_no"] for receipt in receipts],
        "payee_visible_requests": len(payee_view["requests"]),
    }
    return summary


def run_direct(db_path: str) -> dict[str, Any]:
    """Run the same semantics directly against a fresh service + database."""
    path = Path(db_path)
    if path.exists():
        path.unlink()
    service = Service(str(path))
    try:
        seed = seed_demo(service, create_signoff=True)
        signoff_id = seed["initial_signoff_id"]
        org = service.create_org({"org_id": "alliance", "name": "Alliance Finance"}, FINANCE)
        suffix = uuid.uuid4().hex[:8]
        fb_a, fb_b = f"fb_a_{suffix}", f"fb_b_{suffix}"
        scope = [{"org_id": GAMMA, "purpose": PURPOSE}]
        service.create_fund_batch(
            {"batch_id": fb_a, "total_cents": 3000, "scope": scope,
             "idempotency_key": f"batch-a-{suffix}"}, FINANCE
        )
        service.create_fund_batch(
            {"batch_id": fb_b, "total_cents": 2500, "scope": scope,
             "idempotency_key": f"batch-b-{suffix}"}, FINANCE
        )
        r1 = service.create_disbursement_request(
            {"signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1000,
             "idempotency_key": f"req-1-{suffix}"}, FINANCE
        )["request"]
        r2 = service.create_disbursement_request(
            {"signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 2500,
             "idempotency_key": f"req-2-{suffix}"}, FINANCE
        )["request"]
        try:
            service.create_disbursement_request(
                {"signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 1800}, FINANCE
            )
            raise AssertionError("expected SIGNOFF_EXCEEDED")
        except ServiceError as exc:
            assert exc.code == "SIGNOFF_EXCEEDED", exc.code

        instruction = service.create_bank_instruction(
            {"request_ids": [r2["request_id"]], "idempotency_key": f"send-{suffix}"}, FINANCE
        )["instruction"]
        line_a = next(line for line in instruction["lines"] if line["batch_id"] == fb_a)
        line_b = next(line for line in instruction["lines"] if line["batch_id"] == fb_b)
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"arr-1200-{suffix}", "line_id": line_a["line_id"],
             "receipt_type": "arrival", "amount_cents": 1200}, FINANCE
        )
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"rej-800-{suffix}", "line_id": line_a["line_id"],
             "receipt_type": "rejection", "amount_cents": 800}, FINANCE
        )
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"arr-500-{suffix}", "line_id": line_b["line_id"],
             "receipt_type": "arrival", "amount_cents": 500}, FINANCE
        )
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"ret-300-{suffix}", "line_id": line_a["line_id"],
             "receipt_type": "return", "amount_cents": 300,
             "referenced_receipt_no": f"arr-1200-{suffix}"}, FINANCE
        )
        freed = service.create_disbursement_request(
            {"signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 2500,
             "idempotency_key": f"req-freed-{suffix}"}, FINANCE
        )["request"]
        service.cancel_disbursement_request(r1["request_id"], {}, FINANCE)
        progress = service.signoff_disbursement_summary(signoff_id, FINANCE)
        batches = service.list_fund_batches(FINANCE)["fund_batches"]
        return {
            "signed_amount_cents": int(service.db.get_signoff(signoff_id)["amount"]),
            "request_one": r1["request_id"],
            "request_two": r2["request_id"],
            "request_two_split": {
                entry["batch_id"]: entry["amount_cents"] for entry in r2["allocations"]
            },
            "instruction_id": instruction["instruction_id"],
            "instruction_lines": instruction["lines"],
            "net_paid_cents": progress["net_paid_cents"],
            "remaining_applyable_cents": progress["remaining_applyable_cents"],
            "freed_request": freed["request_id"],
            "cancelled_request": r1["request_id"],
            "intended_batches": {
                batch["batch_id"]: {
                    "bank_unresolved_cents": batch["bank_unresolved_cents"],
                    "net_paid_cents": batch["net_paid_cents"],
                    "balance_cents": batch["balance_cents"],
                }
                for batch in batches
                if batch["batch_id"] in (fb_a, fb_b)
            },
            "receipts": [
                receipt["receipt_no"]
                for receipt in service.list_receipts(
                    FINANCE, {"instruction_id": instruction["instruction_id"]}
                )["receipts"]
            ],
        }
    finally:
        service.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible disbursement scenario")
    parser.add_argument("--db", default="/tmp/grant-disbursement.db")
    parser.add_argument("--check-url", help="run against an already seeded HTTP server")
    args = parser.parse_args(argv)

    if args.check_url:
        client = HttpClient(args.check_url)
        summary = run_disbursement_scenario(client, uuid.uuid4().hex[:8])
    else:
        summary = run_direct(args.db)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
