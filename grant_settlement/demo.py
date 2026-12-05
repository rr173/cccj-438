"""Reproducible cross-organization demo data and an end-to-end scenario.

Run::

    python -m grant_settlement.demo --db /tmp/grant-demo.db --serve

or seed a server database with::

    python -m grant_settlement.server --seed --port 8000

The seeded chain is::

    gamma settlement total
      -> beta match_rows[1:3] (follow)
           beta row1 = 500
           beta row2 = alpha grant_rows[1:3] (fixed alpha-v1)
                         alpha row1 = 1000
                         alpha row2 = 2000
                         alpha row3 = delta upstream[1:1] (fixed delta-v1) = 700
                       => 3700
           beta row3 = alpha grant_rows[1:1] (follow, current latest)
                         initially alpha-v1 row1 = 1000
      => gamma total = 5200

Gamma is directly authorized for beta and alpha row 1; alpha/delta underlying
rows are indirect and redacted in gamma's auditor view.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .service import Service
from .storage import utc_now

ALPHA = "alpha"
BETA = "beta"
GAMMA = "gamma"
DELTA = "delta"

ALPHA_FORM = "grant_rows"
BETA_FORM = "match_rows"
GAMMA_FORM = "quarter_settlement"
DELTA_FORM = "upstream"

DELTA_V1 = "fv_delta_upstream_v1"
ALPHA_V1 = "fv_alpha_grant_v1"
ALPHA_V2 = "fv_alpha_grant_v2"
BETA_V1 = "fv_beta_match_v1"
GAMMA_V1 = "fv_gamma_settle_v1"


def ref(
    org: str,
    form: str,
    field: str,
    start: int,
    end: int,
    mode: str = "follow",
    version_id: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": "sum_range",
        "ref_id": f"ref_{org}_{form}_{field}_{start}_{end}_{mode}_{version_id or 'latest'}",
        "target": {
            "org_id": org,
            "form_key": form,
            "field": field,
            "start_row": start,
            "end_row": end,
            "mode": mode,
            "version_id": version_id,
        },
    }


def add(a: Any, b: Any) -> dict[str, Any]:
    return {"kind": "add", "terms": [a, b]}


def batch_changes(*changes: tuple[str, int, Any]) -> list[dict[str, Any]]:
    return [{"field": field, "row": row, "expression": expr} for field, row, expr in changes]


def _actor(org: str, role: str = "owner") -> dict[str, str]:
    return {"org": org, "role": role}


def seed_demo(service: Service, *, create_signoff: bool = True) -> dict[str, Any]:
    db = service.db
    if db.get_org(ALPHA):
        return {"seeded": False, "reason": "demo data already exists"}

    for org_id, name in [
        (ALPHA, "Alpha Community Foundation"),
        (BETA, "Beta Mutual Aid League"),
        (GAMMA, "Gamma Public Welfare Alliance"),
        (DELTA, "Delta Upstream Grants"),
    ]:
        service.create_org({"org_id": org_id, "name": name}, _actor(org_id, "admin"))

    service.create_form(
        {"org_id": DELTA, "form_key": DELTA_FORM, "name": "Upstream grant rows"},
        _actor(DELTA),
    )
    service.create_form(
        {"org_id": ALPHA, "form_key": ALPHA_FORM, "name": "Community grant rows"},
        _actor(ALPHA),
    )
    service.create_form(
        {"org_id": BETA, "form_key": BETA_FORM, "name": "Matching rows"},
        _actor(BETA),
    )
    service.create_form(
        {"org_id": GAMMA, "form_key": GAMMA_FORM, "name": "Quarterly settlement"},
        _actor(GAMMA),
    )

    # Delta publishes the deepest upstream input first.
    service.submit_batch(
        {
            "org_id": DELTA,
            "form_key": DELTA_FORM,
            "version_id": DELTA_V1,
            "changes": batch_changes(("amount", 1, 700)),
        },
        _actor(DELTA),
    )

    # Delta shares its version with Alpha so Alpha's fixed expression resolves.
    service.update_sharing(
        {
            "source_org": DELTA,
            "grantee_org": ALPHA,
            "version_id": DELTA_V1,
            "reason": "upstream contribution to Alpha grant row 3",
        },
        _actor(DELTA),
    )

    # Alpha v1: two integer rows and one expression depending on Delta.
    service.submit_batch(
        {
            "org_id": ALPHA,
            "form_key": ALPHA_FORM,
            "version_id": ALPHA_V1,
            "changes": batch_changes(
                ("amount", 1, 1000),
                ("amount", 2, 2000),
                (
                    "amount",
                    3,
                    ref(DELTA, DELTA_FORM, "amount", 1, 1, "fixed", DELTA_V1),
                ),
            ),
        },
        _actor(ALPHA),
    )

    # Alpha shares its amount column with Beta across published versions.  The
    # fixed Beta cell still pins Alpha v1's whole closure; a later narrow
    # v2 row revocation can override this broad scope for one segment.
    service.update_sharing(
        {
            "source_org": ALPHA,
            "grantee_org": BETA,
            "form_key": ALPHA_FORM,
            "field": "amount",
            "start_row": 1,
            "end_row": 3,
            "reason": "Beta matching calculation may read Alpha amount column",
        },
        _actor(ALPHA),
    )
    service.update_sharing(
        {
            "source_org": ALPHA,
            "grantee_org": GAMMA,
            "version_id": ALPHA_V1,
            "field": "amount",
            "start_row": 1,
            "end_row": 1,
            "reason": "Gamma dual-reference direct row",
        },
        _actor(ALPHA),
    )

    # Beta v1: own input, fixed Alpha range, and a live follow Alpha row.
    service.submit_batch(
        {
            "org_id": BETA,
            "form_key": BETA_FORM,
            "version_id": BETA_V1,
            "changes": batch_changes(
                ("amount", 1, 500),
                (
                    "amount",
                    2,
                    ref(ALPHA, ALPHA_FORM, "amount", 1, 3, "fixed", ALPHA_V1),
                ),
                (
                    "amount",
                    3,
                    ref(ALPHA, ALPHA_FORM, "amount", 1, 1, "follow"),
                ),
            ),
        },
        _actor(BETA),
    )

    service.update_sharing(
        {
            "source_org": BETA,
            "grantee_org": GAMMA,
            "version_id": BETA_V1,
            "reason": "Gamma quarterly settlement reads Beta matching range",
        },
        _actor(BETA),
    )

    # Gamma v1: main follow over Beta and a dual-org expression.
    service.submit_batch(
        {
            "org_id": GAMMA,
            "form_key": GAMMA_FORM,
            "version_id": GAMMA_V1,
            "changes": batch_changes(
                (
                    "total",
                    1,
                    ref(BETA, BETA_FORM, "amount", 1, 3, "follow"),
                ),
                (
                    "dual_two_orgs",
                    2,
                    add(
                        ref(BETA, BETA_FORM, "amount", 1, 1, "follow"),
                        ref(ALPHA, ALPHA_FORM, "amount", 1, 1, "fixed", ALPHA_V1),
                    ),
                ),
            ),
        },
        _actor(GAMMA),
    )

    result: dict[str, Any] = {"seeded": True, "created_at": utc_now()}
    if create_signoff:
        trial = service.create_trial(
            {
                "root": {
                    "org_id": GAMMA,
                    "form_key": GAMMA_FORM,
                    "version_id": GAMMA_V1,
                    "field": "total",
                    "row": 1,
                }
            },
            _actor(GAMMA, "auditor"),
        )
        token = trial["trial_token"]
        signoff = service.freeze_signoff(
            {
                "trial_token": token,
                "signer_name": "Gamma alliance auditor",
                "comment": "Initial reproducible quarterly sign-off",
            },
            _actor(GAMMA, "auditor"),
        )
        result["initial_trial_value"] = trial["result"]["value"]
        result["initial_signoff_id"] = signoff["signoff"]["signoff_id"]
    return result


# ---------------------------------------------------------------------------
# HTTP scenario helper used by scripts and optionally manual verification.
# ---------------------------------------------------------------------------


class HttpClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        actor: tuple[str, str] | None = None,
        expected: int | None = None,
    ) -> dict[str, Any]:
        data = None
        headers = {"Content-Type": "application/json"}
        if actor:
            headers["X-Actor-Org"] = actor[0]
            headers["X-Actor-Role"] = actor[1]
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            status = exc.code
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        if expected is not None and status != expected:
            raise AssertionError(f"{method} {path} expected {expected}, got {status}: {payload}")
        payload["_http_status"] = status
        return payload


def run_http_scenario(base_url: str) -> dict[str, Any]:
    """Exercise the headline semantics against a running server."""
    client = HttpClient(base_url)
    gamma = (GAMMA, "auditor")
    alpha_owner = (ALPHA, "owner")
    beta_owner = (BETA, "owner")

    trial = client.request(
        "POST",
        "/api/trials",
        {"root": {"org_id": GAMMA, "form_key": GAMMA_FORM, "field": "total", "row": 1}},
        gamma,
        200,
    )
    initial_value = trial["result"]["value"]
    assert initial_value == 5200, initial_value

    sign = client.request(
        "POST",
        "/api/signoffs",
        {"trial_token": trial["trial_token"], "signer_name": "Gamma auditor"},
        gamma,
        201,
    )
    signoff_id = sign["signoff"]["signoff_id"]
    audit = client.request("GET", f"/api/signoffs/{signoff_id}/audit", actor=gamma, expected=200)
    assert audit["audit"]["view"] == "signer_auditor"
    assert audit["audit"]["amount"] == 5200
    # Gamma sees direct Beta provider but not Delta/Alpha row coordinates.
    audit_text = json.dumps(audit, ensure_ascii=False)
    assert "delta" not in audit_text.lower() or "redacted" in audit_text
    assert "beta" in audit_text.lower()

    # Before publishing Alpha v2, dry-run the exact batch.  Its new row 4 is a
    # follow sum over Alpha's own column; follow selection must use the
    # prospective v2 (row 1 changed to 1200), not the currently public v1.
    alpha_v2_changes = batch_changes(
        ("amount", 1, 1200),
        (
            "amount",
            4,
            ref(ALPHA, ALPHA_FORM, "amount", 1, 2, "follow"),
        ),
    )
    prospective = client.request(
        "POST",
        "/api/batches",
        {
            "org_id": ALPHA,
            "form_key": ALPHA_FORM,
            "base_version_id": ALPHA_V1,
            "version_id": ALPHA_V2,
            "dry_run": True,
            "changes": alpha_v2_changes,
        },
        alpha_owner,
        200,
    )
    assert prospective["status"] == "valid", prospective
    assert prospective["computed_values"]["amount:4"] == 3200, prospective["computed_values"]
    assert any(p["resolved_version_id"] == ALPHA_V2 for p in prospective["pins"]), prospective["pins"]

    # Publish Alpha v2.  Live Gamma's Beta row3 follow moves to Alpha v2 row1
    # =1200; Beta row2 is fixed to Alpha v1 and remains 3700.
    client.request(
        "POST",
        "/api/batches",
        {
            "org_id": ALPHA,
            "form_key": ALPHA_FORM,
            "base_version_id": ALPHA_V1,
            "version_id": ALPHA_V2,
            "changes": alpha_v2_changes,
        },
        alpha_owner,
        201,
    )
    live = client.request(
        "POST",
        "/api/trials",
        {"root": {"org_id": GAMMA, "form_key": GAMMA_FORM, "field": "total", "row": 1}},
        gamma,
        200,
    )
    assert live["result"]["value"] == 5400, live["result"]
    pending_token = live["trial_token"]

    # Alpha revokes its row-1 sharing to Beta.  The old sign-off stays frozen;
    # new trials become unavailable and the pending trial credential is stale.
    client.request(
        "POST",
        "/api/source-permissions",
        {
            "source_org": ALPHA,
            "grantee_org": BETA,
            "version_id": ALPHA_V2,
            "field": "amount",
            "start_row": 1,
            "end_row": 1,
            "action": "revoke",
            "reason": "demo revocation",
        },
        alpha_owner,
        201,
    )
    blocked = client.request(
        "POST",
        "/api/trials",
        {"root": {"org_id": GAMMA, "form_key": GAMMA_FORM, "field": "total", "row": 1}},
        gamma,
        200,
    )
    assert blocked["result"]["status"] == "unavailable", blocked
    stale_sign = client.request(
        "POST",
        "/api/signoffs",
        {"trial_token": pending_token},
        gamma,
        expected=409,
    )
    assert stale_sign["error"]["code"] == "STATE_CHANGED", stale_sign

    old_read = client.request("GET", f"/api/signoffs/{signoff_id}", actor=gamma, expected=200)
    assert old_read["signoff"]["amount"] == 5200

    # Restore sharing; a fresh trial and sign-off work again with current data.
    client.request(
        "POST",
        "/api/source-permissions",
        {
            "source_org": ALPHA,
            "grantee_org": BETA,
            "version_id": ALPHA_V2,
            "field": "amount",
            "start_row": 1,
            "end_row": 1,
            "action": "grant",
        },
        alpha_owner,
        201,
    )
    recovered = client.request(
        "POST",
        "/api/trials",
        {"root": {"org_id": GAMMA, "form_key": GAMMA_FORM, "field": "total", "row": 1}},
        gamma,
        200,
    )
    assert recovered["result"]["status"] == "available"
    assert recovered["result"]["value"] == 5400, recovered["result"]
    new_sign = client.request(
        "POST",
        "/api/signoffs",
        {"trial_token": recovered["trial_token"]},
        gamma,
        201,
    )
    return {
        "initial_value": initial_value,
        "initial_signoff": signoff_id,
        "prospective_value": 5400,
        "published_live_value": 5400,
        "revoked_trial_status": blocked["result"]["status"],
        "old_signoff_amount": old_read["signoff"]["amount"],
        "recovered_value": recovered["result"]["value"],
        "new_signoff": new_sign["signoff"]["signoff_id"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed and exercise the demo scenario")
    parser.add_argument("--db", default="/tmp/grant-demo.db")
    parser.add_argument("--serve", action="store_true", help="start HTTP server after seeding")
    parser.add_argument("--check-url", help="run the HTTP scenario against an already running seeded server")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    if args.check_url:
        summary = run_http_scenario(args.check_url)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    db_path = Path(args.db)
    if db_path.exists():
        db_path.unlink()
    service = Service(str(db_path))
    summary = seed_demo(service, create_signoff=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.serve:
        from .server import build_server

        httpd, _service = build_server("127.0.0.1", args.port, str(db_path), seed=False)
        print(f"Demo server on http://127.0.0.1:{args.port}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            service.close()
    else:
        # Direct engine reproduction without HTTP.
        trial = service.create_trial(
            {
                "root": {
                    "org_id": GAMMA,
                    "form_key": GAMMA_FORM,
                    "version_id": GAMMA_V1,
                    "field": "total",
                    "row": 1,
                }
            },
            _actor(GAMMA, "auditor"),
        )
        print("Direct trial value:", trial["result"]["value"])
        print("Chain nodes:", len(trial["result"]["trace"]["nodes"]))
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
