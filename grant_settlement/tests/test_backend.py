"""Integration and semantics tests for the grant settlement backend."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

from grant_settlement.audit import signoff_audit_view
from grant_settlement.demo import (
    ALPHA,
    ALPHA_V1,
    ALPHA_V2,
    BETA,
    BETA_V1,
    GAMMA,
    GAMMA_V1,
    run_http_scenario,
    seed_demo,
)
from grant_settlement.expressions import canonicalize_expression, parse_dsl
from grant_settlement.server import GrantHTTPHandler
from grant_settlement.service import Service, ServiceError


def actor(org: str, role: str = "auditor") -> dict[str, str]:
    return {"org": org, "role": role}


class ExpressionTests(unittest.TestCase):
    def test_integer_and_arithmetic_canonicalization(self) -> None:
        expr = canonicalize_expression("100 + 20 - 7")
        self.assertEqual(
            expr,
            {
                "kind": "sub",
                "left": {"kind": "add", "terms": [{"kind": "integer", "value": 100}, {"kind": "integer", "value": 20}]},
                "right": {"kind": "integer", "value": 7},
            },
        )

    def test_dsl_fixed_cross_org_range(self) -> None:
        expr = parse_dsl("SUM(alpha.grant_rows.amount[1:3] @fixed:fv_alpha_v1) + 5")
        refs = [n for n in [expr] if n["kind"] == "add"]
        self.assertTrue(refs)
        range_node = expr["terms"][0]
        self.assertEqual(range_node["kind"], "sum_range")
        target = range_node["target"]
        self.assertEqual(target["org_id"], "alpha")
        self.assertEqual(target["form_key"], "grant_rows")
        self.assertEqual(target["field"], "amount")
        self.assertEqual((target["start_row"], target["end_row"]), (1, 3))
        self.assertEqual(target["mode"], "fixed")
        self.assertEqual(target["version_id"], "fv_alpha_v1")

    def test_rejects_float_and_bad_range(self) -> None:
        with self.assertRaises(Exception):
            canonicalize_expression(1.5)
        with self.assertRaises(Exception):
            canonicalize_expression(
                {
                    "kind": "sum_range",
                    "target": {
                        "org_id": "a",
                        "form_key": "f",
                        "field": "x",
                        "start_row": 3,
                        "end_row": 1,
                        "mode": "follow",
                    },
                }
            )


class SeededChainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        self.service = Service(self.db_path)
        seed_demo(self.service, create_signoff=False)

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def gamma_trial(self):
        return self.service.create_trial(
            {"root": {"org_id": GAMMA, "form_key": "quarter_settlement", "field": "total", "row": 1}},
            actor(GAMMA),
        )

    def test_cross_org_chain_values(self) -> None:
        trial = self.gamma_trial()
        self.assertEqual(trial["result"]["status"], "available")
        self.assertEqual(trial["result"]["value"], 5200)
        self.assertTrue(trial["trial_token"].startswith("ttok_"))
        trace = trial["result"]["trace"]
        node_ids = {n["id"] for n in trace["nodes"]}
        self.assertIn(f"cell:{GAMMA_V1}:total:1", node_ids)
        self.assertIn(f"cell:{BETA_V1}:amount:2", node_ids)
        self.assertIn("cell:fv_alpha_grant_v1:amount:3", node_ids)
        self.assertIn("cell:fv_delta_upstream_v1:amount:1", node_ids)

        dual = self.service.create_trial(
            {
                "root": {
                    "org_id": GAMMA,
                    "form_key": "quarter_settlement",
                    "version_id": GAMMA_V1,
                    "field": "dual_two_orgs",
                    "row": 2,
                }
            },
            actor(GAMMA),
        )
        self.assertEqual(dual["result"]["value"], 1500)
        referenced_orgs = {
            n.get("org_id")
            for n in dual["result"]["trace"]["nodes"]
            if n.get("type") == "cell"
        }
        self.assertIn(BETA, referenced_orgs)
        self.assertIn(ALPHA, referenced_orgs)

    def test_fixed_closure_and_live_follow_diverge_after_new_version(self) -> None:
        publish = self.service.submit_batch(
            {
                "org_id": ALPHA,
                "form_key": "grant_rows",
                "base_version_id": ALPHA_V1,
                "version_id": ALPHA_V2,
                "changes": [
                    {"field": "amount", "row": 1, "expression": 1200},
                ],
            },
            actor(ALPHA, "owner"),
        )
        self.assertEqual(publish["status"], "published")

        fixed_beta_row2 = self.service.create_trial(
            {"root": {"org_id": BETA, "form_key": "match_rows", "version_id": BETA_V1, "field": "amount", "row": 2}},
            actor(BETA, "owner"),
        )
        self.assertEqual(fixed_beta_row2["result"]["value"], 3700)

        follow_beta_row3 = self.service.create_trial(
            {"root": {"org_id": BETA, "form_key": "match_rows", "version_id": BETA_V1, "field": "amount", "row": 3}},
            actor(BETA, "owner"),
        )
        self.assertEqual(follow_beta_row3["result"]["value"], 1200)

        gamma = self.gamma_trial()
        self.assertEqual(gamma["result"]["value"], 5400)

    def test_prospective_candidate_uses_new_version_for_self_follow(self) -> None:
        changes = [
            {"field": "amount", "row": 1, "expression": 1200},
            {
                "field": "amount",
                "row": 4,
                "expression": {
                    "kind": "sum_range",
                    "ref_id": "self_follow_row4",
                    "target": {
                        "org_id": ALPHA,
                        "form_key": "grant_rows",
                        "field": "amount",
                        "start_row": 1,
                        "end_row": 2,
                        "mode": "follow",
                    },
                },
            },
        ]
        dry = self.service.submit_batch(
            {
                "org_id": ALPHA,
                "form_key": "grant_rows",
                "base_version_id": ALPHA_V1,
                "version_id": ALPHA_V2,
                "dry_run": True,
                "changes": changes,
            },
            actor(ALPHA, "owner"),
        )
        self.assertEqual(dry["status"], "valid")
        self.assertEqual(dry["computed_values"]["amount:4"], 3200)
        self.assertTrue(any(p["resolved_version_id"] == ALPHA_V2 for p in dry["pins"]))
        self.assertIsNone(self.service.db.get_version_row(ALPHA_V2))

        published = self.service.submit_batch(
            {
                "org_id": ALPHA,
                "form_key": "grant_rows",
                "base_version_id": ALPHA_V1,
                "version_id": ALPHA_V2,
                "changes": changes,
            },
            actor(ALPHA, "owner"),
        )
        self.assertEqual(published["status"], "published")
        row4 = self.service.create_trial(
            {"root": {"org_id": ALPHA, "form_key": "grant_rows", "version_id": ALPHA_V2, "field": "amount", "row": 4}},
            actor(ALPHA, "owner"),
        )
        self.assertEqual(row4["result"]["value"], 3200)

    def test_cyclic_batch_rejected_but_old_version_remains_readable(self) -> None:
        self.service.create_org({"org_id": "cycleorg", "name": "Cycle Org"}, actor("cycleorg", "admin"))
        self.service.create_form(
            {"org_id": "cycleorg", "form_key": "cycleform", "name": "Cycle Form"},
            actor("cycleorg", "owner"),
        )
        self.service.submit_batch(
            {
                "org_id": "cycleorg",
                "form_key": "cycleform",
                "version_id": "cycle_v1",
                "changes": [
                    {"field": "amount", "row": 1, "expression": 10},
                    {"field": "amount", "row": 2, "expression": 20},
                ],
            },
            actor("cycleorg", "owner"),
        )

        cyclic_changes = [
            {
                "field": "amount",
                "row": 1,
                "expression": {
                    "kind": "sum_range",
                    "ref_id": "cycle_a",
                    "target": {
                        "org_id": "cycleorg",
                        "form_key": "cycleform",
                        "field": "amount",
                        "start_row": 2,
                        "end_row": 2,
                        "mode": "follow",
                    },
                },
            },
            {
                "field": "amount",
                "row": 2,
                "expression": {
                    "kind": "sum_range",
                    "ref_id": "cycle_b",
                    "target": {
                        "org_id": "cycleorg",
                        "form_key": "cycleform",
                        "field": "amount",
                        "start_row": 1,
                        "end_row": 1,
                        "mode": "follow",
                    },
                },
            },
        ]
        with self.assertRaises(ServiceError) as ctx:
            self.service.submit_batch(
                {
                    "org_id": "cycleorg",
                    "form_key": "cycleform",
                    "base_version_id": "cycle_v1",
                    "version_id": "cycle_v2_bad",
                    "changes": cyclic_changes,
                },
                actor("cycleorg", "owner"),
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "CYCLE_DETECTED")

        rejected = self.service.db.get_batch(
            self.service.db._all("SELECT batch_id FROM batches WHERE status='rejected' ORDER BY rowid DESC LIMIT 1")[0][
                "batch_id"
            ]
        )
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["error_code"], "CYCLE_DETECTED")
        old = self.service.get_version("cycle_v1", actor("cycleorg", "owner"))
        self.assertEqual(len(old["cells"]), 2)
        self.assertIsNone(self.service.db.get_version_row("cycle_v2_bad"))

    def test_revocation_blocks_future_but_preserves_signoff_and_redacts_audit(self) -> None:
        trial = self.gamma_trial()
        signoff = self.service.freeze_signoff(
            {"trial_token": trial["trial_token"], "signer_name": "Gamma auditor"},
            actor(GAMMA, "auditor"),
        )["signoff"]
        self.assertEqual(signoff["amount"], 5200)
        pending_trial = self.gamma_trial()
        pending_token = pending_trial["trial_token"]

        # Revoke the whole Alpha v1 amount column sharing to Beta.  The broad
        # column grant is older; this later version-scoped revoke wins.
        self.service.update_sharing(
            {
                "source_org": ALPHA,
                "grantee_org": BETA,
                "version_id": ALPHA_V1,
                "field": "amount",
                "start_row": 1,
                "end_row": 3,
                "action": "revoke",
                "reason": "test revocation",
            },
            actor(ALPHA, "owner"),
        )

        blocked = self.gamma_trial()
        self.assertEqual(blocked["result"]["status"], "unavailable")
        self.assertEqual(blocked["result"]["error"]["code"], "SHARING_INVALID")
        # Public trial error must not carry internal denied coordinates.
        public = self.service.trial_http_view(blocked, actor(GAMMA, "auditor"))
        public_text = json.dumps(public, ensure_ascii=False)
        self.assertNotIn("fv_delta_upstream_v1", public_text)
        self.assertNotIn("fv_alpha_grant_v1", public_text)
        self.assertNotIn("denied_segments", public_text)
        self.assertIn("SHARING_INVALID", public_text)

        with self.assertRaises(ServiceError) as ctx:
            self.service.freeze_signoff(
                {"trial_token": pending_token},
                actor(GAMMA, "auditor"),
            )
        self.assertEqual(ctx.exception.code, "STATE_CHANGED")

        old_summary = self.service.get_signoff(signoff["signoff_id"], actor(GAMMA, "auditor"))
        self.assertEqual(old_summary["signoff"]["amount"], 5200)
        audit = self.service.get_signoff_audit(signoff["signoff_id"], actor(GAMMA, "auditor"))["audit"]
        text = json.dumps(audit, ensure_ascii=False)
        self.assertNotIn("fv_delta_upstream_v1", text)
        self.assertNotIn("ref_delta_upstream", text)
        # The deep upstream value 700 must not appear as an integer anywhere.
        def collect_ints(x):
            if isinstance(x, int):
                yield x
            elif isinstance(x, dict):
                for v in x.values():
                    yield from collect_ints(v)
            elif isinstance(x, list):
                for v in x:
                    yield from collect_ints(v)

        self.assertNotIn(700, list(collect_ints(audit)))
        self.assertGreaterEqual(audit["audit_basis"]["redacted_indirect_source_nodes"], 1)
        direct_orgs = {d["provider_org"] for d in audit["audit_basis"]["direct_sources"]}
        self.assertEqual(direct_orgs, {BETA})

    def test_concurrent_signoff_and_sharing_updates_are_linearizable(self) -> None:
        tokens = []
        for _ in range(6):
            tokens.append(self.gamma_trial()["trial_token"])
        revision_at_token = self.service.db.state_revision()

        def sign(token: str) -> str:
            try:
                self.service.freeze_signoff({"trial_token": token}, actor(GAMMA, "auditor"))
                return "signed"
            except ServiceError as exc:
                return exc.code

        def share(i: int) -> str:
            self.service.update_sharing(
                {
                    "source_org": ALPHA,
                    "grantee_org": BETA,
                    "form_key": "grant_rows",
                    "field": "amount",
                    "start_row": 1,
                    "end_row": 3,
                    "action": "grant" if i % 2 == 0 else "revoke",
                    "reason": f"concurrency {i}",
                },
                actor(ALPHA, "owner"),
            )
            return "shared"

        with ThreadPoolExecutor(max_workers=12) as pool:
            sign_futures = [pool.submit(sign, t) for t in tokens]
            share_futures = [pool.submit(share, i) for i in range(6)]
            sign_results = [f.result() for f in sign_futures]
            share_results = [f.result() for f in share_futures]

        self.assertTrue(all(r == "shared" for r in share_results))
        self.assertTrue(all(r in ("signed", "STATE_CHANGED") for r in sign_results))
        for signoff in self.service.db.list_signoffs(GAMMA):
            # Every successful credential must be bound to the pre-race revision
            # and therefore cannot mix a later permission/version state.
            self.assertEqual(signoff["state_revision"], revision_at_token)
            self.assertEqual(signoff["amount"], 5200)

    def test_concurrent_same_trial_token_signs_once(self) -> None:
        token = self.gamma_trial()["trial_token"]
        payload = {"trial_token": token, "idempotency_key": "same-concurrent-key"}
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = [
                f.result()
                for f in (
                    pool.submit(self.service.freeze_signoff, payload, actor(GAMMA, "auditor"))
                    for _ in range(5)
                )
            ]
        signoff_ids = {item["signoff"]["signoff_id"] for item in results}
        self.assertEqual(signoff_ids, {results[0]["signoff"]["signoff_id"]})
        self.assertEqual(sum(1 for item in results if item.get("replayed")), 4)
        self.assertEqual(len(self.service.db.list_signoffs(GAMMA)), 1)


class HttpScenarioTests(unittest.TestCase):
    def test_full_http_scenario(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        service = Service(str(Path(tmp.name) / "http.db"))
        try:
            seed_demo(service, create_signoff=False)
            GrantHTTPHandler.service = service
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), GrantHTTPHandler)
            httpd.daemon_threads = True
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                summary = run_http_scenario(base)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)
            self.assertEqual(summary["initial_value"], 5200)
            self.assertEqual(summary["prospective_value"], 5400)
            self.assertEqual(summary["published_live_value"], 5400)
            self.assertEqual(summary["revoked_trial_status"], "unavailable")
            self.assertEqual(summary["old_signoff_amount"], 5200)
            self.assertEqual(summary["recovered_value"], 5400)
        finally:
            service.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
