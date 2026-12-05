"""Stdlib HTTP server for the grant settlement backend.

Run with::

    python -m grant_settlement.server --host 127.0.0.1 --port 8000 --seed

The API is JSON over HTTP.  Identity is carried by ``X-Actor-Org`` and
``X-Actor-Role`` (``member``, ``auditor``, ``owner`` or ``admin``).  A JSON
body may alternatively contain ``actor_org`` / ``actor_role``.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

try:  # Support both `python -m grant_settlement.server` and direct file run.
    from .audit import sanitize_trace, signoff_audit_view, signoff_summary_for_actor
    from .service import Service, ServiceError
except ImportError:  # pragma: no cover - direct execution fallback
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from grant_settlement.audit import (  # type: ignore
        sanitize_trace,
        signoff_audit_view,
        signoff_summary_for_actor,
    )
    from grant_settlement.service import Service, ServiceError  # type: ignore

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "grant.db"
MAX_BODY = 10 * 1024 * 1024


class GrantHTTPHandler(BaseHTTPRequestHandler):
    service: Service = None  # type: ignore[assignment]
    server_version = "GrantSettlement/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    # ------------------------------------------------------------ helpers
    def _actor(self, body: dict[str, Any] | None = None) -> dict[str, str | None]:
        actor = Service.actor_from_headers(self.headers)
        if body:
            if not actor.get("org") and body.get("actor_org"):
                actor["org"] = str(body["actor_org"])
            if (actor.get("role") in (None, "member")) and body.get("actor_role"):
                actor["role"] = str(body["actor_role"])
        return actor

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, exc: ServiceError) -> None:
        self._send_json(
            exc.status,
            {
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ServiceError(413, "BODY_TOO_LARGE", "request body exceeds 10 MiB")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError(400, "INVALID_JSON", f"request body must be JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ServiceError(400, "INVALID_BODY", "JSON request body must be an object")
        return value

    def _safe_batch_response(self, response: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        role = actor.get("role") or "member"
        if role != "admin" and isinstance(response.get("trace"), dict):
            response = dict(response)
            response["trace"] = sanitize_trace(response["trace"], actor.get("org"), role)
        return response

    def _signoff_response(self, record: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        role = actor.get("role") or "member"
        if role == "admin":
            return {"signoff": record}
        summary = signoff_summary_for_actor(record, actor.get("org"), role)
        audit = signoff_audit_view(record, actor.get("org"), role)
        return {"signoff": summary, "audit": audit}

    # ---------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        try:
            parts = urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            actor = self._actor()
            svc = self.service

            if path in ("/", "/api"):
                self._send_json(
                    200,
                    {
                        "service": "grant-settlement",
                        "version": "1.0.0",
                        "endpoints": [
                            "GET /healthz",
                            "POST /api/orgs",
                            "POST /api/forms",
                            "GET /api/forms?org_id=",
                            "GET /api/versions?org_id=&form_key=",
                            "GET /api/versions/{version_id}",
                            "POST /api/batches",
                            "POST /api/trials",
                            "GET /api/trials?token=",
                            "POST /api/source-permissions",
                            "GET /api/source-permissions",
                            "POST /api/signoffs",
                            "GET /api/signoffs",
                            "GET /api/signoffs/{id}",
                            "GET /api/signoffs/{id}/audit",
                            "GET /api/signoffs/{id}/disbursement",
                            "POST /api/fund-batches",
                            "GET /api/fund-batches",
                            "GET /api/fund-batches/{id}",
                            "PUT /api/fund-batches/{id}",
                            "POST /api/disbursements",
                            "GET /api/disbursements",
                            "GET /api/disbursements/{id}",
                            "POST /api/disbursements/{id}/cancel",
                            "POST /api/disbursements/{id}/arrange",
                            "GET /api/payouts",
                            "GET /api/payouts/{id}",
                            "GET /api/payouts/signoffs",
                            "GET /api/payouts/signoffs/{signoff_id}",
                            "POST /api/bank-instructions",
                            "GET /api/bank-instructions",
                            "GET /api/bank-instructions/{id}",
                            "POST /api/bank-instructions/{id}/receipts",
                            "GET /api/bank-receipts",
                            "GET /api/disbursement/overview",
                            "POST /api/expenditure-tickets",
                            "GET /api/expenditure-tickets",
                            "GET /api/expenditure-tickets/{ticket_no}",
                            "POST /api/reconciliations",
                            "GET /api/reconciliations",
                            "GET /api/reconciliations/{id}",
                            "POST /api/reconciliations/{id}/confirm",
                            "GET /api/reconciliations/{id}/reductions",
                            "GET /api/reconciliation/overview",
                            "POST /api/recovery-orders",
                            "GET /api/recovery-orders",
                            "GET /api/recovery-orders/{recovery_no}",
                            "POST /api/recovery-orders/{recovery_no}/payments",
                            "POST /api/recovery-payments",
                            "GET /api/recovery-payments",
                            "POST /api/disbursements/{id}/offset-settle",
                            "POST /api/offset-settlements",
                            "GET /api/offset-settlements",
                            "POST /api/fund-batches/{id}/offset-eligibility",
                            "GET /api/recovery/overview",
                        ],
                        "actor_headers": ["X-Actor-Org", "X-Actor-Role"],
                    },
                )
                return

            if path == "/healthz":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "grant-settlement",
                        "state_revision": svc.db.state_revision(),
                    },
                )
                return

            if path == "/api/orgs":
                self._send_json(200, {"orgs": svc.list_orgs()})
                return

            if path == "/api/forms":
                self._send_json(200, {"forms": svc.list_forms(query.get("org_id"))})
                return

            if path == "/api/versions":
                org_id = query.get("org_id")
                form_key = query.get("form_key")
                if not org_id or not form_key:
                    raise ServiceError(400, "INVALID_QUERY", "org_id and form_key are required")
                self._send_json(200, {"versions": svc.list_versions(org_id, form_key)})
                return

            if path.startswith("/api/versions/"):
                version_id = path.split("/")[-1]
                self._send_json(200, {"version": svc.get_version(version_id, actor)})
                return

            if path in ("/api/trials", "/api/trial"):
                token = query.get("token")
                if not token:
                    raise ServiceError(400, "TOKEN_REQUIRED", "token query parameter is required")
                record = svc.get_trial(token, actor)
                self._send_json(200, svc.trial_http_view(record, actor))
                return

            if path in ("/api/sharing", "/api/source-permissions"):
                events = svc.list_sharing(actor, query.get("source_org"))
                self._send_json(200, {"sharing_events": events})
                return

            if path == "/api/signoffs":
                self._send_json(200, svc.list_signoffs(actor))
                return

            if path.startswith("/api/signoffs/"):
                tail = path[len("/api/signoffs/") :]
                if tail.endswith("/audit"):
                    signoff_id = tail[: -len("/audit")]
                    self._send_json(200, svc.get_signoff_audit(signoff_id, actor))
                    return
                if tail.endswith("/disbursement"):
                    signoff_id = tail[: -len("/disbursement")]
                    self._send_json(200, svc.signoff_disbursement_summary(signoff_id, actor))
                    return
                signoff_id = tail
                self._send_json(200, svc.get_signoff(signoff_id, actor))
                return

            # --------------------------------------------------- disbursement
            if path == "/api/fund-batches":
                self._send_json(200, svc.list_fund_batches(actor))
                return

            if path.startswith("/api/fund-batches/"):
                batch_id = path.split("/")[-1]
                self._send_json(200, svc.get_fund_batch(batch_id, actor))
                return

            if path in ("/api/disbursements", "/api/payouts"):
                self._send_json(200, svc.list_payouts(actor, status=query.get("status")))
                return

            if path.startswith("/api/payouts/signoffs/") or path == "/api/payouts/signoffs":
                if path == "/api/payouts/signoffs":
                    self._send_json(200, svc.list_signoff_progress(actor, query.get("signer_org")))
                    return
                signoff_id = path[len("/api/payouts/signoffs/") :]
                self._send_json(200, svc.signoff_disbursement_summary(signoff_id, actor))
                return

            if path.startswith("/api/payouts/"):
                request_id = path[len("/api/payouts/") :]
                self._send_json(200, svc.get_payout(request_id, actor))
                return

            if path.startswith("/api/disbursements/") and not path.endswith(
                ("/cancel", "/arrange", "/receipts")
            ):
                request_id = path[len("/api/disbursements/") :]
                self._send_json(200, svc.get_payout(request_id, actor))
                return

            if path == "/api/bank-instructions":
                self._send_json(200, svc.list_instructions(actor, request_id=query.get("request_id")))
                return

            if path.startswith("/api/bank-instructions/"):
                instruction_id = path[len("/api/bank-instructions/") :]
                self._send_json(200, svc.get_instruction(instruction_id, actor))
                return

            if path == "/api/bank-receipts":
                self._send_json(200, svc.list_receipts(actor, query))
                return

            if path == "/api/disbursement/overview":
                self._send_json(200, svc.disbursement_overview(actor))
                return

            # ------------------------------------------------ reconciliation
            if path == "/api/expenditure-tickets":
                self._send_json(200, svc.list_expenditure_tickets(actor))
                return

            if path.startswith("/api/expenditure-tickets/"):
                ticket_no = path[len("/api/expenditure-tickets/") :]
                self._send_json(200, svc.get_expenditure_ticket(ticket_no, actor))
                return

            if path == "/api/reconciliations":
                self._send_json(
                    200,
                    svc.list_reconciliations(
                        actor, status=query.get("status"), signoff_id=query.get("signoff_id")
                    ),
                )
                return

            if path == "/api/reconciliation/overview":
                self._send_json(200, svc.reconciliation_overview(actor))
                return

            if path.startswith("/api/reconciliations/"):
                tail = path[len("/api/reconciliations/") :]
                if tail.endswith("/reductions"):
                    reconciliation_id = tail[: -len("/reductions")]
                    self._send_json(200, svc.get_reconciliation_reductions(reconciliation_id, actor))
                    return
                self._send_json(200, svc.get_reconciliation(tail, actor))
                return

            # ----------------------------------------------------- recovery/offset
            if path == "/api/recovery/overview":
                self._send_json(200, svc.recovery_overview(actor))
                return

            if path == "/api/recovery-orders":
                self._send_json(200, svc.list_recovery_orders(actor))
                return

            if path.startswith("/api/recovery-orders/"):
                recovery_no = path[len("/api/recovery-orders/") :]
                self._send_json(200, svc.get_recovery_order(recovery_no, actor))
                return

            if path == "/api/recovery-payments":
                self._send_json(200, svc.list_recovery_payments(actor, query))
                return

            if path == "/api/offset-settlements":
                self._send_json(200, svc.list_offset_settlements(actor, query))
                return

            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": f"unknown path {path}"}})
        except ServiceError as exc:
            self._send_error(exc)
        except PermissionError as exc:
            self._send_error(ServiceError(403, "FORBIDDEN", str(exc)))
        except Exception:  # pragma: no cover - defensive HTTP boundary
            traceback.print_exc()
            self._send_json(
                500,
                {"error": {"code": "INTERNAL_ERROR", "message": "internal server error"}},
            )

    # --------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        try:
            parts = urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            body = self._read_body()
            actor = self._actor(body)
            svc = self.service

            if path == "/api/orgs":
                self._send_json(201, {"org": svc.create_org(body, actor)})
                return

            if path == "/api/forms":
                self._send_json(201, {"form": svc.create_form(body, actor)})
                return

            if path in ("/api/batches", "/api/batch"):
                response = svc.submit_batch(body, actor)
                self._send_json(201 if response.get("status") == "published" else 200,
                                self._safe_batch_response(response, actor))
                return

            if path in ("/api/trials", "/api/trial"):
                trial = svc.create_trial(body, actor)
                self._send_json(200, svc.trial_http_view(trial, actor))
                return

            if path in ("/api/sharing", "/api/source-permissions"):
                response = svc.update_sharing(body, actor)
                self._send_json(201, response)
                return

            if path in ("/api/signoffs", "/api/freeze-signoff"):
                response = svc.freeze_signoff(body, actor)
                record = response["signoff"]
                if response.get("replayed"):
                    self._send_json(200, self._signoff_response(record, actor))
                else:
                    self._send_json(201, self._signoff_response(record, actor))
                return

            # --------------------------------------------------- disbursement
            if path == "/api/fund-batches":
                self._send_json(201, svc.create_fund_batch(body, actor))
                return

            if path in ("/api/disbursements", "/api/payouts"):
                self._send_json(201, svc.create_disbursement_request(body, actor))
                return

            if path == "/api/bank-instructions":
                self._send_json(201, svc.create_bank_instruction(body, actor))
                return

            if path.startswith("/api/disbursements/") and path.endswith("/cancel"):
                request_id = path[len("/api/disbursements/") : -len("/cancel")]
                self._send_json(200, svc.cancel_disbursement_request(request_id, body, actor))
                return

            if path.startswith("/api/disbursements/") and path.endswith("/arrange"):
                request_id = path[len("/api/disbursements/") : -len("/arrange")]
                self._send_json(200, svc.arrange_disbursement_request(request_id, body, actor))
                return

            if path.startswith("/api/bank-instructions/") and path.endswith("/receipts"):
                instruction_id = path[len("/api/bank-instructions/") : -len("/receipts")]
                self._send_json(201, svc.record_bank_receipt(instruction_id, body, actor))
                return

            # ------------------------------------------------ reconciliation
            if path == "/api/expenditure-tickets":
                self._send_json(201, svc.register_expenditure_ticket(body, actor))
                return

            if path == "/api/reconciliations":
                self._send_json(201, svc.create_reconciliation(body, actor))
                return

            if path.startswith("/api/reconciliations/") and path.endswith("/confirm"):
                reconciliation_id = path[len("/api/reconciliations/") : -len("/confirm")]
                self._send_json(200, svc.confirm_reconciliation(reconciliation_id, body, actor))
                return

            # ----------------------------------------------------- recovery/offset
            if path == "/api/recovery-orders":
                self._send_json(201, svc.create_recovery_order(body, actor))
                return

            if path == "/api/recovery-payments":
                recovery_no = body.get("recovery_no")
                if not isinstance(recovery_no, str) or not recovery_no.strip():
                    raise ServiceError(
                        400, "INVALID_RECOVERY_PAYMENT", "recovery_no is required in body"
                    )
                self._send_json(
                    201, svc.register_recovery_payment(recovery_no.strip(), body, actor)
                )
                return

            if path.startswith("/api/recovery-orders/") and path.endswith("/payments"):
                recovery_no = path[len("/api/recovery-orders/") : -len("/payments")]
                self._send_json(
                    201, svc.register_recovery_payment(recovery_no, body, actor)
                )
                return

            if path == "/api/offset-settlements":
                request_id = body.get("request_id")
                if not isinstance(request_id, str) or not request_id.strip():
                    raise ServiceError(
                        400, "INVALID_OFFSET_SETTLEMENT", "request_id is required in body"
                    )
                self._send_json(
                    201, svc.settle_disbursement_offset(request_id.strip(), body, actor)
                )
                return

            if path.startswith("/api/disbursements/") and path.endswith("/offset-settle"):
                request_id = path[len("/api/disbursements/") : -len("/offset-settle")]
                self._send_json(
                    201, svc.settle_disbursement_offset(request_id, body, actor)
                )
                return

            if path.startswith("/api/fund-batches/") and path.endswith(
                "/offset-eligibility"
            ):
                batch_id = path[len("/api/fund-batches/") : -len("/offset-eligibility")]
                self._send_json(
                    200, svc.set_batch_offset_eligibility(batch_id, body, actor)
                )
                return

            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": f"unknown path {path}"}})
        except ServiceError as exc:
            self._send_error(exc)
        except PermissionError as exc:
            self._send_error(ServiceError(403, "FORBIDDEN", str(exc)))
        except Exception:  # pragma: no cover - defensive HTTP boundary
            traceback.print_exc()
            self._send_json(
                500,
                {"error": {"code": "INTERNAL_ERROR", "message": "internal server error"}},
            )

    # --------------------------------------------------------------- PUT
    def do_PUT(self) -> None:  # noqa: N802
        try:
            path = urlsplit(self.path).path.rstrip("/")
            body = self._read_body()
            actor = self._actor(body)
            if path in ("/api/sharing", "/api/source-permissions"):
                response = self.service.update_sharing(body, actor)
                self._send_json(200, response)
                return
            if path.startswith("/api/fund-batches/"):
                batch_id = path[len("/api/fund-batches/") :]
                self._send_json(200, self.service.adjust_fund_batch(dict(body, batch_id=batch_id), actor))
                return
            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": f"unknown path {path}"}})
        except ServiceError as exc:
            self._send_error(exc)
        except Exception:  # pragma: no cover
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "INTERNAL_ERROR", "message": "internal server error"}})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Actor-Org, X-Actor-Role")
        self.end_headers()


def build_server(host: str, port: int, db_path: str, seed: bool = False) -> tuple[ThreadingHTTPServer, Service]:
    db_path = str(Path(db_path).resolve())
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    service = Service(db_path)
    if seed or os.environ.get("GRANT_AUTO_SEED") == "1":
        from .demo import seed_demo

        seed_demo(service)
    GrantHTTPHandler.service = service
    httpd = ThreadingHTTPServer((host, port), GrantHTTPHandler)
    httpd.daemon_threads = True
    return httpd, service


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Grant settlement cross-organization reference backend")
    parser.add_argument("--host", default=os.environ.get("GRANT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GRANT_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("GRANT_DB", str(DEFAULT_DB)))
    parser.add_argument("--seed", action="store_true", help="seed the reproducible demo scenario")
    args = parser.parse_args(argv)

    httpd, service = build_server(args.host, args.port, args.db, seed=args.seed)
    print(f"Grant settlement API listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
