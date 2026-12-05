"""Reproducible debt-recovery + grant-offset scenario (direct and HTTP).

Run against a fresh database in-process::

    python3 -m grant_settlement.recovery_demo --db /tmp/grant-recovery.db

Run the same narrative against an HTTP server::

    python3 -m grant_settlement.server --port 8000 --db /tmp/recovery-http.db &
    python3 -m grant_settlement.recovery_demo --check-url http://127.0.0.1:8000

or use the one-command script::

    ./scripts/run_recovery_demo.sh

The scenario creates a dedicated institution ``harbor`` with a frozen
20000-cent grant sign-off and a 12000-cent recovery order backed by an
effective recovery decision.  It then shows, in integer cents:

1. a real instalment repayment (2000) against the order with unique receipt
   number, plus replay/conflict and over-payment rejection;
2. fund batches defaulting to bank-cash-only, the refused first offset attempt
   (no offset-enabled batch), and the finance toggle that enables offset;
3. one 10000-cent grant request settled with a 6000-cent offset against the
   debt and a 4000-cent cash remainder that immediately becomes a bank
   instruction -- the same grant simultaneously clears debt and pays cash;
4. the bank honouring only 1000 of the 4000 cash (1000 arrival + 3000
   rejection): the rejected 3000 releases sign-off/batch cash quota, so the
   sign-off's remaining applyable amount grows from 10000 to 13000, while the
   6000 offset and the debt clearance are untouched;
5. a second 4000-cent request fully offset against the remaining 4000 debt:
   no bank instruction, the request cannot be sent afterwards, and the
   recovery order becomes settled;
6. institution-scoped reads with fund-batch wiring hidden, finance-only
   overview, and restart-persistent records (verified by the test suite).
"""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path
from typing import Any

from .demo import HttpClient
from .errors import ServiceError
from .service import Service

FINANCE = {"org": "alliance", "role": "admin"}
PURPOSE = "q4-recovery"
GRANT_AMOUNT = 20000
DEBT_PRINCIPAL = 12000


def run_recovery_scenario(client: HttpClient, suffix: str) -> dict[str, Any]:
    """Execute the narrative over HTTP and return the key numbers."""

    def req(
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        actor: dict[str, str] = FINANCE,
        expected: int | None = None,
    ) -> dict[str, Any]:
        return client.request(
            method, path, body, (actor["org"], actor["role"]), expected
        )

    harbor = f"harbor_{suffix}"
    harbor_actor = {"org": harbor, "role": "auditor"}
    recovery_no = f"rcv_harbor_{suffix}"
    fb_cash = f"fb_cash_{suffix}"
    fb_off = f"fb_off_{suffix}"

    # ------------------------------------------------------- setup: grant
    req("POST", "/api/orgs", {"org_id": "alliance", "name": "Alliance Finance"}, expected=201)
    org_create = req(
        "POST", "/api/orgs", {"org_id": harbor, "name": "Harbor Recovery Institution"},
        expected=201,
    )
    assert org_create["org"]["org_id"] == harbor, org_create
    req(
        "POST", "/api/forms",
        {"org_id": harbor, "form_key": "grant_letter", "name": "Grant letter"},
        actor={"org": harbor, "role": "owner"}, expected=201,
    )
    version_id = f"fv_harbor_grant_{suffix}"
    req(
        "POST", "/api/batches",
        {
            "org_id": harbor,
            "form_key": "grant_letter",
            "version_id": version_id,
            "changes": [{"field": "amount", "row": 1, "expression": GRANT_AMOUNT}],
        },
        actor={"org": harbor, "role": "owner"}, expected=201,
    )
    trial = req(
        "POST", "/api/trials",
        {"root": {"org_id": harbor, "form_key": "grant_letter",
                  "version_id": version_id, "field": "amount", "row": 1}},
        actor=harbor_actor, expected=200,
    )
    assert trial["result"]["value"] == GRANT_AMOUNT, trial
    signoff = req(
        "POST", "/api/signoffs",
        {"trial_token": trial["trial_token"], "signer_name": "Harbor grant auditor",
         "idempotency_key": f"so-harbor-{suffix}"},
        actor=harbor_actor, expected=201,
    )["signoff"]
    signoff_id = signoff["signoff_id"]
    assert signoff["amount"] == GRANT_AMOUNT, signoff

    # ------------------------------------------- 1. recovery order + payment
    order_created = req(
        "POST", "/api/recovery-orders",
        {
            "recovery_no": recovery_no,
            "decision_ref": f"DEC-RECOVERY-2026Q4-{suffix}",
            "decision_effective_date": "2026-12-01",
            "debtor_org": harbor,
            "principal_cents": DEBT_PRINCIPAL,
            "idempotency_key": f"ro-{suffix}",
        },
        expected=201,
    )["recovery_order"]
    assert order_created["remaining_cents"] == DEBT_PRINCIPAL, order_created

    pay_no = f"pay_cash_1_{suffix}"
    payment = req(
        "POST", f"/api/recovery-orders/{recovery_no}/payments",
        {"receipt_no": pay_no, "amount_cents": 2000}, expected=201,
    )
    order_after_pay = payment["recovery_order"]
    assert order_after_pay["paid_cents"] == 2000
    assert order_after_pay["remaining_cents"] == 10000, order_after_pay

    replay_pay = req(
        "POST", f"/api/recovery-orders/{recovery_no}/payments",
        {"receipt_no": pay_no, "amount_cents": 2000}, expected=201,
    )
    assert replay_pay["replayed"] is True, replay_pay
    conflict_pay = req(
        "POST", f"/api/recovery-orders/{recovery_no}/payments",
        {"receipt_no": pay_no, "amount_cents": 2001}, expected=409,
    )
    assert conflict_pay["error"]["code"] == "IDEMPOTENCY_CONFLICT", conflict_pay
    overpay = req(
        "POST", f"/api/recovery-orders/{recovery_no}/payments",
        {"receipt_no": f"pay_over_{suffix}", "amount_cents": 10001}, expected=409,
    )
    assert overpay["error"]["code"] == "RECOVERY_OVERPAYMENT", overpay

    # --------------------------------------------- 2. batches + eligibility
    req("POST", "/api/fund-batches", {
        "batch_id": fb_cash, "total_cents": 9000,
        "scope": [{"org_id": harbor, "purpose": PURPOSE}],
        "idempotency_key": f"fb-cash-{suffix}",
    }, expected=201)
    req("POST", "/api/fund-batches", {
        "batch_id": fb_off, "total_cents": 10000,
        "scope": [{"org_id": harbor, "purpose": PURPOSE}],
        "idempotency_key": f"fb-off-{suffix}",
    }, expected=201)
    batches = {b["batch_id"]: b for b in req("GET", "/api/fund-batches")["fund_batches"]}
    assert batches[fb_cash]["offset_enabled"] is False
    assert batches[fb_off]["offset_enabled"] is False  # unset defaults to bank-only

    r1 = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 10000,
        "idempotency_key": f"req-r1-{suffix}",
    }, expected=201)["request"]
    assert r1["status"] == "pending"

    # Before any batch opts in, an offset settlement is refused and changes nothing.
    denied = req(
        "POST", f"/api/disbursements/{r1['request_id']}/offset-settle",
        {"recovery_no": recovery_no, "offset_cents": 6000,
         "idempotency_key": f"os-r1-{suffix}"}, expected=409,
    )
    assert denied["error"]["code"] == "OFFSET_BATCH_NOT_ELIGIBLE", denied
    r1_again = req("GET", f"/api/disbursements/{r1['request_id']}")["request"]
    assert r1_again["status"] == "pending", r1_again
    order_still = req("GET", f"/api/recovery-orders/{recovery_no}")["recovery_order"]
    assert order_still["offset_cents"] == 0 and order_still["remaining_cents"] == 10000

    toggled = req(
        "POST", f"/api/fund-batches/{fb_off}/offset-eligibility",
        {"enabled": True, "idempotency_key": f"toggle-on-{suffix}"}, expected=200,
    )
    assert toggled["changed"] is True and toggled["fund_batch"]["offset_enabled"] is True

    # --------------------------- 3. One grant: 6000 offset + 4000 cash out
    settled = req(
        "POST", f"/api/disbursements/{r1['request_id']}/offset-settle",
        {"recovery_no": recovery_no, "offset_cents": 6000,
         "idempotency_key": f"os-r1-{suffix}"}, expected=201,
    )
    osv = settled["offset_settlement"]
    assert osv["offset_cents"] == 6000, osv
    assert {a["batch_id"]: a["amount_cents"] for a in osv["offset_allocations"]} == {
        fb_off: 6000
    }, osv["offset_allocations"]
    assert {a["batch_id"]: a["amount_cents"] for a in osv["cash_allocations"]} == {
        fb_cash: 4000
    }, osv["cash_allocations"]
    assert settled["request"]["status"] == "sent"
    instruction = settled["instruction"]
    assert instruction is not None and len(instruction["lines"]) == 1
    cash_line = instruction["lines"][0]
    assert cash_line["batch_id"] == fb_cash and cash_line["amount_cents"] == 4000

    order_after_settle = settled["recovery_order"]
    assert order_after_settle["paid_cents"] == 2000
    assert order_after_settle["offset_cents"] == 6000
    assert order_after_settle["settled_cents"] == 8000
    assert order_after_settle["remaining_cents"] == 4000, order_after_settle

    progress_after_settle = req(
        "GET", f"/api/payouts/signoffs/{signoff_id}", actor=harbor_actor
    )
    assert progress_after_settle["committed_cents"] == 10000
    assert progress_after_settle["remaining_applyable_cents"] == 10000
    assert progress_after_settle["offset_cents"] == 6000

    batches = {b["batch_id"]: b for b in req("GET", "/api/fund-batches")["fund_batches"]}
    assert batches[fb_off]["offset_cents"] == 6000
    assert batches[fb_off]["balance_cents"] == 4000
    assert batches[fb_cash]["bank_unresolved_cents"] == 4000
    assert batches[fb_cash]["balance_cents"] == 5000

    # ------------------- 4. Bank honours only 1000 of the 4000 cash:
    #       1000 arrival + 3000 rejection.  Only the cash part is released.
    arrival_no = f"arr_r1_{suffix}"
    req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": arrival_no, "line_id": cash_line["line_id"],
         "receipt_type": "arrival", "amount_cents": 1000}, expected=201,
    )
    rejected = req(
        "POST", f"/api/bank-instructions/{instruction['instruction_id']}/receipts",
        {"receipt_no": f"rej_r1_{suffix}", "line_id": cash_line["line_id"],
         "receipt_type": "rejection", "amount_cents": 3000}, expected=201,
    )
    assert rejected["request"]["status"] == "completed", rejected["request"]

    progress_after_bank = req(
        "GET", f"/api/payouts/signoffs/{signoff_id}", actor=harbor_actor
    )
    # R1 committed = 10000 - 3000 rejection = 7000 (6000 offset + 1000 arrived).
    assert progress_after_bank["committed_cents"] == 7000, progress_after_bank
    assert progress_after_bank["remaining_applyable_cents"] == 13000, progress_after_bank
    assert progress_after_bank["offset_cents"] == 6000
    order_after_bank = req("GET", f"/api/recovery-orders/{recovery_no}")["recovery_order"]
    assert order_after_bank["settled_cents"] == 8000, order_after_bank
    assert order_after_bank["remaining_cents"] == 4000
    assert order_after_bank["offset_settlements"][0]["offset_cents"] == 6000

    batches = {b["batch_id"]: b for b in req("GET", "/api/fund-batches")["fund_batches"]}
    assert batches[fb_cash]["bank_unresolved_cents"] == 0
    assert batches[fb_cash]["net_paid_cents"] == 1000
    # Balance moved 5000 (4000 unresolved) -> 8000: the 3000 rejection released
    # the corresponding cash quota; the 1000 arrival remains net paid.
    assert batches[fb_cash]["balance_cents"] == 8000

    # --------------------------- 5. Full offset clears the remaining 4000 debt
    r2 = req("POST", "/api/disbursements", {
        "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 4000,
        "idempotency_key": f"req-r2-{suffix}",
    }, expected=201)["request"]
    settled2 = req(
        "POST", f"/api/disbursements/{r2['request_id']}/offset-settle",
        {"recovery_no": recovery_no, "offset_cents": 4000,
         "idempotency_key": f"os-r2-{suffix}"}, expected=201,
    )
    assert settled2["offset_settlement"]["offset_cents"] == 4000
    assert settled2["instruction"] is None
    assert settled2["request"]["status"] == "offset_settled"
    assert settled2["recovery_order"]["status"] == "settled"
    assert settled2["recovery_order"]["remaining_cents"] == 0

    send_after_full = req(
        "POST", "/api/bank-instructions",
        {"request_ids": [r2["request_id"]], "idempotency_key": f"send-r2-{suffix}"},
        expected=409,
    )
    assert send_after_full["error"]["code"] == "REQUEST_NOT_PENDING", send_after_full
    late_payment = req(
        "POST", f"/api/recovery-orders/{recovery_no}/payments",
        {"receipt_no": f"pay_late_{suffix}", "amount_cents": 1}, expected=409,
    )
    assert late_payment["error"]["code"] == "RECOVERY_OVERPAYMENT", late_payment

    replay_settle = req(
        "POST", f"/api/disbursements/{r2['request_id']}/offset-settle",
        {"recovery_no": recovery_no, "offset_cents": 4000,
         "idempotency_key": f"os-r2-{suffix}"}, expected=201,
    )
    assert replay_settle["replayed"] is True
    assert replay_settle["offset_settlement"]["offset_id"] == settled2[
        "offset_settlement"
    ]["offset_id"]
    conflict_settle = req(
        "POST", f"/api/disbursements/{r2['request_id']}/offset-settle",
        {"recovery_no": recovery_no, "offset_cents": 3999,
         "idempotency_key": f"os-r2-{suffix}"}, expected=409,
    )
    assert conflict_settle["error"]["code"] == "IDEMPOTENCY_CONFLICT", conflict_settle

    progress_final = req(
        "GET", f"/api/payouts/signoffs/{signoff_id}", actor=harbor_actor
    )
    # committed = R1 7000 + R2 4000 (fully offset) = 11000.
    assert progress_final["committed_cents"] == 11000, progress_final
    assert progress_final["remaining_applyable_cents"] == 9000
    assert progress_final["offset_cents"] == 10000

    # --------------------------------------------- 6. permissions / views
    harbor_orders = req("GET", "/api/recovery-orders", actor=harbor_actor, expected=200)
    assert [o["recovery_no"] for o in harbor_orders["recovery_orders"]] == [recovery_no]
    harbor_order_raw = json.dumps(
        req("GET", f"/api/recovery-orders/{recovery_no}", actor=harbor_actor, expected=200),
        ensure_ascii=False,
    )
    assert fb_cash not in harbor_order_raw and fb_off not in harbor_order_raw
    assert "offset_allocations" not in harbor_order_raw
    assert req("GET", "/api/recovery/overview", actor=harbor_actor, expected=403)[
        "error"
    ]["code"] == "FINANCE_ONLY"
    assert req("GET", "/api/fund-batches", actor=harbor_actor, expected=403)[
        "error"
    ]["code"] == "FINANCE_ONLY"
    other_org = req(
        "GET", f"/api/recovery-orders/{recovery_no}",
        actor={"org": "gamma", "role": "auditor"}, expected=403,
    )
    assert other_org["error"]["code"] == "RECOVERY_READ_FORBIDDEN", other_org
    harbor_payouts = req("GET", "/api/disbursements", actor=harbor_actor, expected=200)
    assert len(harbor_payouts["requests"]) == 2
    assert all(
        "batch_id" not in json.dumps(r["allocations"]) for r in harbor_payouts["requests"]
    )

    overview = req("GET", "/api/recovery/overview", expected=200)
    assert len(overview["recovery_orders"]) == 1
    assert len(overview["offset_settlements"]) == 2
    event_types = [e["event_type"] for e in overview["events"]]
    assert "recovery_order_registered" in event_types
    assert event_types.count("offset_settled") == 2

    return {
        "suffix": suffix,
        "harbor_org": harbor,
        "signoff_id": signoff_id,
        "signed_amount_cents": GRANT_AMOUNT,
        "recovery_no": recovery_no,
        "principal_cents": DEBT_PRINCIPAL,
        "cash_repayment_cents": 2000,
        "batches": {"cash": fb_cash, "offset": fb_off},
        "request_r1": r1["request_id"],
        "settlement_r1": {
            "offset_cents": 6000,
            "offset_batches": osv["offset_allocations"],
            "cash_cents": 4000,
            "cash_batches": osv["cash_allocations"],
            "instruction_id": instruction["instruction_id"],
            "bank_outcome": {"arrival_cents": 1000, "rejection_cents": 3000},
        },
        "request_r2": r2["request_id"],
        "settlement_r2": {
            "offset_cents": 4000,
            "instruction": None,
            "request_status": "offset_settled",
        },
        "debt_final": {
            "paid_cents": order_after_settle["paid_cents"],
            "offset_cents": 10000,
            "settled_cents": DEBT_PRINCIPAL,
            "remaining_cents": 0,
            "status": "settled",
        },
        "signoff_remaining_applyable_cents": {
            "after_settlement_r1": 10000,
            "after_bank_rejection_3000": progress_after_bank["remaining_applyable_cents"],
            "after_full_offset_r2": progress_final["remaining_applyable_cents"],
        },
        "batch_balances_after_bank": {
            fb_cash: batches[fb_cash]["balance_cents"],
            fb_off: batches[fb_off]["balance_cents"],
        },
        "event_order": event_types,
        "institution_view_hides_batches": True,
    }


def run_direct(db_path: str) -> dict[str, Any]:
    """Run the same narrative directly against a fresh in-process service."""
    path = Path(db_path)
    if path.exists():
        path.unlink()
    service = Service(str(path))
    suffix = uuid.uuid4().hex[:8]
    harbor = f"harbor_{suffix}"
    harbor_actor = {"org": harbor, "role": "auditor"}
    recovery_no = f"rcv_harbor_{suffix}"
    fb_cash = f"fb_cash_{suffix}"
    fb_off = f"fb_off_{suffix}"
    try:
        service.create_org({"org_id": "alliance", "name": "Alliance Finance"}, FINANCE)
        service.create_org({"org_id": harbor, "name": "Harbor Recovery Institution"}, FINANCE)
        service.create_form(
            {"org_id": harbor, "form_key": "grant_letter", "name": "Grant letter"},
            {"org": harbor, "role": "owner"},
        )
        version_id = f"fv_harbor_grant_{suffix}"
        service.submit_batch(
            {
                "org_id": harbor,
                "form_key": "grant_letter",
                "version_id": version_id,
                "changes": [{"field": "amount", "row": 1, "expression": GRANT_AMOUNT}],
            },
            {"org": harbor, "role": "owner"},
        )
        trial = service.create_trial(
            {"root": {"org_id": harbor, "form_key": "grant_letter",
                      "version_id": version_id, "field": "amount", "row": 1}},
            harbor_actor,
        )
        signoff = service.freeze_signoff(
            {"trial_token": trial["trial_token"], "signer_name": "Harbor grant auditor",
             "idempotency_key": f"so-harbor-{suffix}"},
            harbor_actor,
        )["signoff"]
        signoff_id = signoff["signoff_id"]

        service.create_recovery_order({
            "recovery_no": recovery_no,
            "decision_ref": f"DEC-RECOVERY-2026Q4-{suffix}",
            "debtor_org": harbor,
            "principal_cents": DEBT_PRINCIPAL,
            "idempotency_key": f"ro-{suffix}",
        }, FINANCE)
        payment = service.register_recovery_payment(
            recovery_no,
            {"receipt_no": f"pay_cash_1_{suffix}", "amount_cents": 2000}, FINANCE,
        )
        assert payment["recovery_order"]["remaining_cents"] == 10000
        try:
            service.register_recovery_payment(
                recovery_no, {"receipt_no": f"pay_over_{suffix}", "amount_cents": 10001},
                FINANCE,
            )
            raise AssertionError("expected RECOVERY_OVERPAYMENT")
        except ServiceError as exc:
            assert exc.code == "RECOVERY_OVERPAYMENT", exc.code

        service.create_fund_batch(
            {"batch_id": fb_cash, "total_cents": 9000,
             "scope": [{"org_id": harbor, "purpose": PURPOSE}]}, FINANCE,
        )
        service.create_fund_batch(
            {"batch_id": fb_off, "total_cents": 10000,
             "scope": [{"org_id": harbor, "purpose": PURPOSE}]}, FINANCE,
        )
        r1 = service.create_disbursement_request({
            "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 10000,
            "idempotency_key": f"req-r1-{suffix}",
        }, FINANCE)["request"]
        try:
            service.settle_disbursement_offset(
                r1["request_id"],
                {"recovery_no": recovery_no, "offset_cents": 6000,
                 "idempotency_key": f"os-r1-{suffix}"}, FINANCE,
            )
            raise AssertionError("expected OFFSET_BATCH_NOT_ELIGIBLE")
        except ServiceError as exc:
            assert exc.code == "OFFSET_BATCH_NOT_ELIGIBLE", exc.code
        service.set_batch_offset_eligibility(
            fb_off, {"enabled": True, "idempotency_key": f"toggle-on-{suffix}"}, FINANCE
        )
        settled = service.settle_disbursement_offset(
            r1["request_id"],
            {"recovery_no": recovery_no, "offset_cents": 6000,
             "idempotency_key": f"os-r1-{suffix}"}, FINANCE,
        )
        osv = settled["offset_settlement"]
        assert {a["batch_id"]: a["amount_cents"] for a in osv["offset_allocations"]} == {
            fb_off: 6000
        }
        assert {a["batch_id"]: a["amount_cents"] for a in osv["cash_allocations"]} == {
            fb_cash: 4000
        }
        instruction = settled["instruction"]
        cash_line = instruction["lines"][0]
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"arr_r1_{suffix}", "line_id": cash_line["line_id"],
             "receipt_type": "arrival", "amount_cents": 1000}, FINANCE,
        )
        service.record_bank_receipt(
            instruction["instruction_id"],
            {"receipt_no": f"rej_r1_{suffix}", "line_id": cash_line["line_id"],
             "receipt_type": "rejection", "amount_cents": 3000}, FINANCE,
        )
        progress_bank = service.signoff_disbursement_summary(signoff_id, harbor_actor)
        assert progress_bank["remaining_applyable_cents"] == 13000, progress_bank
        order_after_bank = service.get_recovery_order(recovery_no, FINANCE)["recovery_order"]
        assert order_after_bank["remaining_cents"] == 4000

        r2 = service.create_disbursement_request({
            "signoff_id": signoff_id, "purpose": PURPOSE, "amount_cents": 4000,
            "idempotency_key": f"req-r2-{suffix}",
        }, FINANCE)["request"]
        settled2 = service.settle_disbursement_offset(
            r2["request_id"],
            {"recovery_no": recovery_no, "offset_cents": 4000,
             "idempotency_key": f"os-r2-{suffix}"}, FINANCE,
        )
        assert settled2["instruction"] is None
        assert settled2["request"]["status"] == "offset_settled"
        assert settled2["recovery_order"]["status"] == "settled"
        progress_final = service.signoff_disbursement_summary(signoff_id, FINANCE)
        assert progress_final["remaining_applyable_cents"] == 9000
        overview = service.recovery_overview(FINANCE)
        return {
            "suffix": suffix,
            "harbor_org": harbor,
            "signoff_id": signoff_id,
            "recovery_no": recovery_no,
            "settlement_r1": {
                "offset_cents": 6000,
                "cash_cents": 4000,
                "bank_outcome": {"arrival_cents": 1000, "rejection_cents": 3000},
                "remaining_applyable_after_bank": progress_bank["remaining_applyable_cents"],
            },
            "settlement_r2": {"offset_cents": 4000, "status": "offset_settled"},
            "debt_final": {
                "settled_cents": DEBT_PRINCIPAL, "remaining_cents": 0, "status": "settled"
            },
            "remaining_applyable_final": progress_final["remaining_applyable_cents"],
            "event_order": [e["event_type"] for e in overview["events"]],
        }
    finally:
        service.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible recovery + offset scenario")
    parser.add_argument("--db", default="/tmp/grant-recovery.db")
    parser.add_argument("--check-url", help="run against an already running HTTP server")
    args = parser.parse_args(argv)

    if args.check_url:
        summary = run_recovery_scenario(HttpClient(args.check_url), uuid.uuid4().hex[:8])
    else:
        summary = run_direct(args.db)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
