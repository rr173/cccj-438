"""Application service layer: batches, trials, sharing and frozen sign-offs."""

from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any

from .audit import sanitize_trace
from .engine import Engine, ResolutionError
from .expressions import (
    assign_unique_ref_ids,
    canonicalize_expression,
    fingerprint,
    refs_in_expression,
)
from .storage import Storage, new_id, utc_now


class ServiceError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class Service:
    def __init__(self, db_path: str = ":memory:"):
        self.db = Storage(db_path)
        self.engine = Engine(self.db)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ identity
    @staticmethod
    def actor_from_headers(headers: Any) -> dict[str, str | None]:
        org = headers.get("X-Actor-Org") or headers.get("x-actor-org")
        role = headers.get("X-Actor-Role") or headers.get("x-actor-role") or "member"
        return {"org": org, "role": role}

    def require_actor(self, actor: dict[str, str | None]) -> str:
        org = actor.get("org")
        if not org:
            raise ServiceError(401, "ACTOR_REQUIRED", "X-Actor-Org or actor_org is required")
        return org

    def _require_owner(self, actor: dict[str, str | None], org_id: str) -> None:
        role = actor.get("role") or "member"
        if role != "admin" and actor.get("org") != org_id:
            raise ServiceError(
                403,
                "FORBIDDEN_ORG_OWNER",
                "only the owning organization or an administrator may perform this action",
            )

    # ------------------------------------------------------------- catalog
    def create_org(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        org_id = payload.get("org_id")
        name = payload.get("name") or org_id
        if not isinstance(org_id, str) or not org_id.strip():
            raise ServiceError(400, "INVALID_ORG", "org_id is required")
        if self.db.get_org(org_id):
            raise ServiceError(409, "ORG_EXISTS", f"organization {org_id} already exists")
        return self.db.create_org(org_id.strip(), str(name))

    def list_orgs(self) -> list[dict[str, Any]]:
        return self.db.list_orgs()

    def create_form(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        org_id = payload.get("org_id")
        form_key = payload.get("form_key")
        name = payload.get("name") or form_key
        if not org_id or not form_key:
            raise ServiceError(400, "INVALID_FORM", "org_id and form_key are required")
        if not self.db.get_org(org_id):
            raise ServiceError(404, "ORG_NOT_FOUND", f"organization {org_id} does not exist")
        self._require_owner(actor, org_id)
        if self.db.get_form(org_id, form_key):
            raise ServiceError(409, "FORM_EXISTS", "form already exists")
        return self.db.create_form(org_id, form_key, str(name))

    def list_forms(self, org_id: str | None = None) -> list[dict[str, Any]]:
        return self.db.list_forms(org_id)

    def list_versions(self, org_id: str, form_key: str) -> list[dict[str, Any]]:
        if not self.db.get_form(org_id, form_key):
            raise ServiceError(404, "FORM_NOT_FOUND", "form does not exist")
        return self.db.list_versions(org_id, form_key)

    def get_version(self, version_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        version = self.db.get_version_view(version_id)
        if not version:
            raise ServiceError(404, "VERSION_NOT_FOUND", "version does not exist")
        role = actor.get("role") or "member"
        if role != "admin" and actor.get("org") != version["org_id"]:
            # Cross-org version reads are only exposed through signed/audit
            # views or explicit sharing APIs in this implementation.
            raise ServiceError(403, "FORBIDDEN_VERSION_READ", "version cells are not owned by actor")
        return self._version_public(version)

    @staticmethod
    def _version_public(version: dict[str, Any]) -> dict[str, Any]:
        return {
            "version_id": version["version_id"],
            "form_id": version["form_id"],
            "org_id": version["org_id"],
            "form_key": version["form_key"],
            "version_no": version["version_no"],
            "status": version["status"],
            "base_version_id": version.get("base_version_id"),
            "batch_id": version.get("batch_id"),
            "created_at": version["created_at"],
            "published_at": version["published_at"],
            "fingerprint": version.get("fingerprint"),
            "cells": [
                {
                    "field": field,
                    "row": row,
                    "kind": cell["kind"],
                    "integer_value": cell.get("integer_value"),
                    "expression": cell.get("expression"),
                }
                for (field, row), cell in sorted(
                    version["cells"].items(), key=lambda kv: (kv[0][0], kv[0][1])
                )
            ],
            "pins": list(version["pins"].values()),
        }

    # ------------------------------------------------------------- batches
    def _build_candidate(
        self,
        payload: dict[str, Any],
        *,
        actor_org: str,
        actor_role: str = "member",
        explicit_version_id: str | None = None,
        check_owner: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        org_id = payload.get("org_id")
        form_key = payload.get("form_key")
        if not isinstance(org_id, str) or not isinstance(form_key, str):
            raise ServiceError(400, "INVALID_BATCH", "org_id and form_key are required")
        form = self.db.get_form(org_id, form_key)
        if not form:
            raise ServiceError(404, "FORM_NOT_FOUND", f"form {org_id}/{form_key} does not exist")
        if check_owner:
            self._require_owner({"org": actor_org, "role": actor_role}, org_id)

        changes = payload.get("changes") or []
        if not isinstance(changes, list) or not changes:
            raise ServiceError(400, "EMPTY_BATCH", "a batch must contain at least one change")

        base_id = payload.get("base_version_id")
        base = None
        if base_id:
            base = self.db.get_version_view(base_id)
            if not base or base["form_id"] != form["form_id"] or base["status"] != "published":
                raise ServiceError(404, "BASE_VERSION_NOT_FOUND", "base published version does not exist")
        else:
            latest_row = self.db.latest_version_row(org_id, form_key)
            if latest_row:
                base = self.db.get_version_view(latest_row["version_id"])

        new_no = int(base["version_no"] + 1) if base else 1
        candidate_id = explicit_version_id or payload.get("version_id") or new_id("fv")
        if self.db.get_version_row(candidate_id):
            raise ServiceError(409, "VERSION_ID_EXISTS", "requested version_id already exists")

        candidate: dict[str, Any] = {
            "version_id": candidate_id,
            "form_id": form["form_id"],
            "org_id": org_id,
            "form_key": form_key,
            "version_no": new_no,
            "status": "candidate",
            "base_version_id": base["version_id"] if base else None,
            "created_at": utc_now(),
            "published_at": None,
            "is_candidate": True,
            "cells": copy.deepcopy(base["cells"]) if base else {},
            "pins": {},
        }

        normalized_changes: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()
        used_ref_ids: set[str] = set()
        for existing_cell in candidate["cells"].values():
            if existing_cell.get("kind") == "expression" and existing_cell.get("expression"):
                used_ref_ids.update(
                    node["ref_id"]
                    for node in refs_in_expression(existing_cell["expression"])
                    if node.get("ref_id")
                )
        for index, change in enumerate(changes):
            if not isinstance(change, dict):
                raise ServiceError(400, "INVALID_CHANGE", f"change {index} is not an object")
            field = change.get("field")
            row = change.get("row", change.get("row_no"))
            if not isinstance(field, str) or not field:
                raise ServiceError(400, "INVALID_CHANGE", f"change {index} requires field")
            if isinstance(row, bool) or not isinstance(row, int) or row < 1:
                raise ServiceError(400, "INVALID_CHANGE", f"change {index} requires positive integer row")
            coord = (field, row)
            if coord in seen:
                raise ServiceError(400, "DUPLICATE_CHANGE", f"duplicate change at {field}:{row}")
            seen.add(coord)

            raw_expr = change.get("expression", change.get("value"))
            if raw_expr is None:
                raise ServiceError(400, "MISSING_EXPRESSION", f"change {field}:{row} needs expression or value")
            try:
                ast = canonicalize_expression(raw_expr)
                assign_unique_ref_ids(ast, used_ref_ids)
            except Exception as exc:
                raise ServiceError(400, "INVALID_EXPRESSION", str(exc), {"field": field, "row": row}) from exc

            if ast["kind"] == "integer":
                cell = {
                    "field": field,
                    "row_no": row,
                    "kind": "integer",
                    "integer_value": int(ast["value"]),
                    "expression_json": None,
                    "expression": ast,
                    "updated_at": utc_now(),
                }
            else:
                cell = {
                    "field": field,
                    "row_no": row,
                    "kind": "expression",
                    "integer_value": None,
                    "expression_json": json.dumps(ast, ensure_ascii=False, sort_keys=True),
                    "expression": ast,
                    "updated_at": utc_now(),
                }
            candidate["cells"][coord] = cell
            normalized_changes.append(
                {"field": field, "row": row, "kind": cell["kind"], "expression": ast}
            )

        payload_for_record = {
            "org_id": org_id,
            "form_key": form_key,
            "base_version_id": candidate["base_version_id"],
            "version_id": candidate_id,
            "changes": normalized_changes,
        }
        return candidate, form, payload_for_record

    def submit_batch(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        payload = dict(payload)
        dry_run = bool(payload.get("dry_run"))

        candidate, form, record_payload = self._build_candidate(
            payload,
            actor_org=actor_org,
            actor_role=actor.get("role") or "member",
        )
        batch_id = new_id("batch")
        now = utc_now()
        revision_before = self.db.state_revision()

        if dry_run:
            try:
                validation = self.engine.evaluate_candidate_all(
                    candidate, viewer_org=actor_org
                )
            except ResolutionError as exc:
                self.db.insert_batch(
                    {
                        "batch_id": batch_id,
                        "actor_org": actor_org,
                        "org_id": candidate["org_id"],
                        "form_id": form["form_id"],
                        "base_version_id": candidate["base_version_id"],
                        "payload": record_payload,
                        "status": "rejected",
                        "candidate_version_id": candidate["version_id"],
                        "error_code": exc.code,
                        "error_detail": exc.details,
                        "state_revision": revision_before,
                        "created_at": now,
                        "finished_at": utc_now(),
                    }
                )
                raise ServiceError(
                    422, exc.code, exc.message, {"safe": self._safe_resolution_details(exc)}
                ) from exc

            self.db.insert_batch(
                {
                    "batch_id": batch_id,
                    "actor_org": actor_org,
                    "org_id": candidate["org_id"],
                    "form_id": form["form_id"],
                    "base_version_id": candidate["base_version_id"],
                    "payload": record_payload,
                    "status": "dry_run",
                    "candidate_version_id": candidate["version_id"],
                    "error_code": None,
                    "error_detail": None,
                    "state_revision": revision_before,
                    "created_at": now,
                    "finished_at": utc_now(),
                }
            )
            return {
                "batch_id": batch_id,
                "status": "valid",
                "dry_run": True,
                "prospective_version": self._candidate_meta(candidate),
                "computed_values": validation["values"],
                "pins": validation["pins"],
                "trace": validation["trace"],
                "state_revision": revision_before,
            }

        # Real publication is one immediate write transaction.  Validation is
        # repeated inside it after acquiring the write lock, preventing a race
        # with another batch or permission update.
        try:
            with self.db.tx() as conn:
                latest_row = self.db.latest_version_row(candidate["org_id"], candidate["form_key"])
                latest_id = latest_row["version_id"] if latest_row else None
                if latest_id != candidate["base_version_id"]:
                    raise ServiceError(
                        409,
                        "BASE_VERSION_CHANGED",
                        "the base version changed before publication; rebuild the batch from the latest version",
                        {"current_base_version_id": latest_id},
                    )

                validation = self.engine.evaluate_candidate_all(
                    candidate, viewer_org=actor_org
                )

                revision = self.db.next_revision(conn)
                conn.execute(
                    """
                    INSERT INTO form_versions(
                        version_id, form_id, org_id, form_key, version_no, status,
                        base_version_id, batch_id, created_at, published_at, fingerprint
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        candidate["version_id"],
                        form["form_id"],
                        candidate["org_id"],
                        candidate["form_key"],
                        candidate["version_no"],
                        "published",
                        candidate["base_version_id"],
                        batch_id,
                        now,
                        now,
                        validation["fingerprint"],
                    ),
                )

                for (field, row), cell in candidate["cells"].items():
                    conn.execute(
                        """
                        INSERT INTO cells(
                            version_id, field, row_no, kind, integer_value,
                            expression_json, updated_at
                        ) VALUES(?,?,?,?,?,?,?)
                        """,
                        (
                            candidate["version_id"],
                            field,
                            row,
                            cell["kind"],
                            cell.get("integer_value"),
                            cell.get("expression_json"),
                            cell["updated_at"],
                        ),
                    )

                for pin in validation["pins"]:
                    conn.execute(
                        """
                        INSERT INTO version_ref_pins(
                            version_id, ref_id, container_field, container_row, mode,
                            requested_org_id, requested_form_key, requested_version_id,
                            resolved_version_id, resolved_version_no, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            pin["version_id"],
                            pin["ref_id"],
                            pin.get("container_field"),
                            pin.get("container_row"),
                            pin["mode"],
                            pin.get("requested_org_id"),
                            pin.get("requested_form_key"),
                            pin.get("requested_version_id"),
                            pin["resolved_version_id"],
                            pin.get("resolved_version_no"),
                            now,
                        ),
                    )

                self.db.insert_batch(
                    {
                        "batch_id": batch_id,
                        "actor_org": actor_org,
                        "org_id": candidate["org_id"],
                        "form_id": form["form_id"],
                        "base_version_id": candidate["base_version_id"],
                        "payload": record_payload,
                        "status": "published",
                        "candidate_version_id": candidate["version_id"],
                        "error_code": None,
                        "error_detail": None,
                        "state_revision": revision,
                        "created_at": now,
                        "finished_at": now,
                    },
                    conn=conn,
                )
        except ResolutionError as exc:
            self.db.insert_batch(
                {
                    "batch_id": batch_id,
                    "actor_org": actor_org,
                    "org_id": candidate["org_id"],
                    "form_id": form["form_id"],
                    "base_version_id": candidate["base_version_id"],
                    "payload": record_payload,
                    "status": "rejected",
                    "candidate_version_id": candidate["version_id"],
                    "error_code": exc.code,
                    "error_detail": exc.details,
                    "state_revision": self.db.state_revision(),
                    "created_at": now,
                    "finished_at": utc_now(),
                }
            )
            raise ServiceError(
                422,
                exc.code,
                exc.message,
                {"safe": self._safe_resolution_details(exc)},
            ) from exc
        except ServiceError:
            raise

        published = self.db.get_version_view(candidate["version_id"])
        return {
            "batch_id": batch_id,
            "status": "published",
            "dry_run": False,
            "version": self._version_public(published),
            "computed_values": validation["values"],
            "pins": validation["pins"],
            "trace": validation["trace"],
            "state_revision": self.db.state_revision(),
        }

    @staticmethod
    def _candidate_meta(candidate: dict[str, Any]) -> dict[str, Any]:
        return {
            "version_id": candidate["version_id"],
            "org_id": candidate["org_id"],
            "form_key": candidate["form_key"],
            "version_no": candidate["version_no"],
            "base_version_id": candidate["base_version_id"],
            "status": "candidate",
            "is_candidate": True,
            "cell_count": len(candidate["cells"]),
        }

    @staticmethod
    def _safe_resolution_details(exc: ResolutionError) -> dict[str, Any]:
        # Never return raw coordinate/value details through API error payloads.
        # The rejected batch row / server-side evidence retains full details.
        details = exc.details or {}
        safe: dict[str, Any] = {}
        if "cycle" in details:
            safe["cycle_length"] = len(details["cycle"])
        if "denied_segments" in details:
            safe["denied_segment_count"] = len(details["denied_segments"])
            safe["reasons"] = sorted(
                {
                    (d.get("effect") or "missing")
                    for d in details["denied_segments"]
                }
            )
        if "missing" in details or exc.code == "CELL_MISSING":
            safe["missing_coordinate_count"] = 1
        return safe

    # --------------------------------------------------------------- trials
    def create_trial(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        root = payload.get("root") or payload.get("coordinate")
        if not isinstance(root, dict):
            raise ServiceError(400, "INVALID_ROOT", "root coordinate object is required")
        if not root.get("field") or "row" not in root:
            raise ServiceError(400, "INVALID_ROOT", "root requires field and row")
        try:
            root["row"] = int(root["row"])
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "INVALID_ROOT", "root.row must be an integer") from exc

        candidate = None
        candidate_spec = payload.get("candidate") or payload.get("batch")
        if isinstance(candidate_spec, dict):
            spec = dict(candidate_spec)
            # A trial candidate is scoped to the root form unless explicitly
            # supplied with org/form.
            spec.setdefault("org_id", root.get("org_id"))
            spec.setdefault("form_key", root.get("form_key"))
            candidate, _form, _record = self._build_candidate(
                spec,
                actor_org=actor_org,
                actor_role=actor.get("role") or "member",
                check_owner=False,
            )
            root = dict(root)
            # A candidate for the root form becomes the evaluated root.  A
            # candidate for another form is only a prospective follow override.
            root["use_candidate"] = (
                candidate["org_id"] == root.get("org_id")
                and candidate["form_key"] == root.get("form_key")
            )

        with self.db.read_tx():
            revision_at_start = self.db.state_revision()
            result = self.engine.evaluate_root(
                root,
                candidate=candidate,
                viewer_org=actor_org,
                record_pins=bool(candidate),
            )

        if candidate is not None:
            return {
                "trial_token": None,
                "signable": False,
                "state_revision": revision_at_start,
                "candidate": self._candidate_meta(candidate),
                "result": result,
            }

        if result["status"] != "available":
            return {
                "trial_token": None,
                "signable": False,
                "state_revision": revision_at_start,
                "result": result,
            }

        token = new_id("ttok")
        now = utc_now()
        revision = revision_at_start
        token_fingerprint = fingerprint(
            {
                "state_revision": revision,
                "root": root,
                "result_fingerprint": result["fingerprint"],
                "value": result["value"],
            }
        )
        token_record = {
            "token": token,
            "actor_org": actor_org,
            "root": root,
            "state_revision": revision,
            "result": result,
            "fingerprint": token_fingerprint,
            "status": "active",
            "signoff_id": None,
            "created_at": now,
            "used_at": None,
        }
        self.db.insert_trial_token(token_record)
        return {
            "trial_token": token,
            "signable": True,
            "state_revision": revision,
            "fingerprint": token_fingerprint,
            "expires": None,
            "result": result,
        }

    def get_trial(self, token: str, actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        record = self.db.get_trial_token(token)
        if not record:
            raise ServiceError(404, "TRIAL_NOT_FOUND", "trial token does not exist")
        if actor.get("role") != "admin" and record["actor_org"] != actor_org:
            raise ServiceError(403, "FORBIDDEN_TRIAL", "trial belongs to another organization")
        return record

    # ------------------------------------------------------------- sharing
    def update_sharing(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        action = (payload.get("action") or payload.get("effect") or "grant").lower()
        if action in ("grant", "allow"):
            effect = "allow"
        elif action in ("revoke", "deny"):
            effect = "revoke"
        else:
            raise ServiceError(400, "INVALID_SHARING_ACTION", "action must be grant or revoke")

        source_org = payload.get("source_org") or actor_org
        if not isinstance(source_org, str) or not source_org:
            raise ServiceError(400, "INVALID_SHARING", "source_org is required")
        self._require_owner(actor, source_org)
        if not self.db.get_org(source_org):
            raise ServiceError(404, "SOURCE_ORG_NOT_FOUND", "source organization does not exist")

        grantee_org = payload.get("grantee_org") or "*"
        if grantee_org != "*" and not self.db.get_org(grantee_org):
            raise ServiceError(404, "GRANTEE_ORG_NOT_FOUND", "grantee organization does not exist")

        form_key = payload.get("form_key")
        version_id = payload.get("version_id")
        field = payload.get("field")
        start_row = payload.get("start_row")
        end_row = payload.get("end_row")
        if (start_row is None) != (end_row is None):
            raise ServiceError(400, "INVALID_RANGE", "start_row and end_row must be supplied together")
        if start_row is not None:
            if isinstance(start_row, bool) or isinstance(end_row, bool):
                raise ServiceError(400, "INVALID_RANGE", "row bounds must be integers")
            start_row = int(start_row)
            end_row = int(end_row)
            if start_row < 1 or end_row < start_row:
                raise ServiceError(400, "INVALID_RANGE", "range must satisfy 1 <= start_row <= end_row")
        if version_id and not self.db.get_version_row(version_id):
            raise ServiceError(404, "VERSION_NOT_FOUND", "sharing target version does not exist")

        now = utc_now()
        with self.db.tx() as conn:
            revision = self.db.next_revision(conn)
            event = self.db.insert_sharing_event(
                {
                    "seq": revision,
                    "source_org": source_org,
                    "grantee_org": grantee_org,
                    "effect": effect,
                    "form_key": form_key,
                    "version_id": version_id,
                    "field": field,
                    "start_row": start_row,
                    "end_row": end_row,
                    "reason": payload.get("reason"),
                    "actor_org": actor_org,
                    "created_at": now,
                },
                conn=conn,
            )
        return {"sharing_event": event, "state_revision": revision}

    def list_sharing(self, actor: dict[str, str | None], source_org: str | None = None) -> list[dict[str, Any]]:
        self.require_actor(actor)
        role = actor.get("role") or "member"
        if role != "admin":
            source_org = source_org or actor["org"]
            if source_org != actor["org"]:
                raise ServiceError(403, "FORBIDDEN_SHARING_LIST", "only source owner may list its sharing events")
        return self.db.list_sharing_events(source_org=source_org)

    # ------------------------------------------------------------- signoffs
    def freeze_signoff(self, payload: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        token = payload.get("trial_token") or payload.get("token")
        if not isinstance(token, str) or not token:
            raise ServiceError(400, "TRIAL_TOKEN_REQUIRED", "trial_token is required")

        idempotency_key = payload.get("idempotency_key")
        if idempotency_key:
            existing = self.db.get_signoff_by_idempotency(idempotency_key)
            if existing:
                if existing["signer_org"] != actor_org and actor.get("role") != "admin":
                    raise ServiceError(403, "FORBIDDEN_SIGNOFF", "idempotency key belongs to another org")
                return {"signoff": existing, "replayed": True}

        token_record = self.db.get_trial_token(token)
        if not token_record:
            raise ServiceError(404, "TRIAL_NOT_FOUND", "trial token does not exist")
        if token_record["actor_org"] != actor_org and actor.get("role") != "admin":
            raise ServiceError(403, "FORBIDDEN_TRIAL", "trial token belongs to another organization")
        if token_record["status"] == "used" and token_record.get("signoff_id"):
            existing = self.db.get_signoff(token_record["signoff_id"])
            if existing:
                return {"signoff": existing, "replayed": True}

        now = utc_now()
        signoff_id = new_id("so")
        try:
            with self.db.tx() as conn:
                # Re-check inside the write lock so two concurrent requests
                # using the same credential cannot both insert sign-offs.
                token_state = conn.execute(
                    "SELECT status, signoff_id FROM trial_tokens WHERE token=?",
                    (token,),
                ).fetchone()
                if token_state is not None and token_state["status"] == "used" and token_state["signoff_id"]:
                    existing = self.db.get_signoff(token_state["signoff_id"])
                    if existing is not None:
                        return {"signoff": existing, "replayed": True}

                current_revision = self.db.state_revision()
                if token_record["state_revision"] != current_revision:
                    raise ServiceError(
                        409,
                        "STATE_CHANGED",
                        "source versions or sharing changed after the trial; create a fresh trial and sign its credential",
                        {
                            "trial_state_revision": token_record["state_revision"],
                            "current_state_revision": current_revision,
                        },
                    )

                # Re-run the complete chain at freeze time.  This is the second
                # current-sharing check and prevents a token from applying to
                # a mixed or stale version graph.
                recomputed = self.engine.evaluate_root(
                    token_record["root"],
                    viewer_org=token_record["actor_org"],
                )
                if recomputed["status"] != "available":
                    err = recomputed.get("error") or {}
                    code = err.get("code", "RESOLUTION_FAILED")
                    status = 422 if code in ("SHARING_INVALID", "CYCLE_DETECTED", "CELL_MISSING") else 409
                    raise ServiceError(
                        status,
                        code,
                        "sign-off blocked because the current reference chain is not available",
                        {"safe": self._safe_resolution_details_dict(err)},
                    )

                stored_result = token_record["result"]
                if (
                    recomputed["value"] != stored_result.get("value")
                    or recomputed["fingerprint"] != stored_result.get("fingerprint")
                ):
                    raise ServiceError(
                        409,
                        "TRIAL_FINGERPRINT_MISMATCH",
                        "recomputed chain differs from the trial credential; request a new trial",
                    )

                evidence = {
                    "result": stored_result,
                    "recomputed_fingerprint": recomputed["fingerprint"],
                    "frozen_at": now,
                    "signer_name": payload.get("signer_name"),
                    "comment": payload.get("comment"),
                }
                signoff = {
                    "signoff_id": signoff_id,
                    "token": token,
                    "signer_org": actor_org,
                    "root": token_record["root"],
                    "amount": int(stored_result["value"]),
                    "state_revision": current_revision,
                    "fingerprint": token_record["fingerprint"],
                    "evidence": evidence,
                    "idempotency_key": idempotency_key,
                    "created_at": now,
                }
                self.db.insert_signoff(signoff, conn)
                self.db.consume_trial_token(conn, token, signoff_id, now)
        except ServiceError:
            raise
        except sqlite3.IntegrityError:
            # Concurrent use of the same token/idempotency key can reach the
            # unique constraints after the pre-transaction read.  Return the
            # winner's immutable sign-off as a replay when it is observable.
            if idempotency_key:
                existing = self.db.get_signoff_by_idempotency(idempotency_key)
                if existing is not None:
                    return {"signoff": existing, "replayed": True}
            refreshed_token = self.db.get_trial_token(token)
            if refreshed_token and refreshed_token.get("signoff_id"):
                existing = self.db.get_signoff(refreshed_token["signoff_id"])
                if existing is not None:
                    return {"signoff": existing, "replayed": True}
            raise ServiceError(
                409,
                "SIGNOFF_CONFLICT",
                "concurrent sign-off conflict; create a fresh trial and retry",
            )
        except ResolutionError as exc:
            raise ServiceError(422, exc.code, exc.message, self._safe_resolution_details(exc)) from exc

        created = self.db.get_signoff(signoff_id)
        return {"signoff": created, "replayed": False}

    @staticmethod
    def _safe_resolution_details_dict(err: dict[str, Any]) -> dict[str, Any]:
        exc_like = ResolutionError(err.get("message", "resolution failed"), err.get("details"))
        return Service._safe_resolution_details(exc_like)

    def get_signoff(self, signoff_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        record = self.db.get_signoff(signoff_id)
        if not record:
            raise ServiceError(404, "SIGNOFF_NOT_FOUND", "sign-off does not exist")
        from .audit import signoff_summary_for_actor

        try:
            summary = signoff_summary_for_actor(record, actor.get("org"), actor.get("role"))
        except PermissionError as exc:
            raise ServiceError(403, "FORBIDDEN_SIGNOFF", str(exc)) from exc
        return {"signoff": summary}

    def get_signoff_audit(self, signoff_id: str, actor: dict[str, str | None]) -> dict[str, Any]:
        record = self.db.get_signoff(signoff_id)
        if not record:
            raise ServiceError(404, "SIGNOFF_NOT_FOUND", "sign-off does not exist")
        from .audit import signoff_audit_view

        try:
            view = signoff_audit_view(record, actor.get("org"), actor.get("role"))
        except PermissionError as exc:
            raise ServiceError(403, "FORBIDDEN_AUDIT", str(exc)) from exc
        return {"audit": view}

    def list_signoffs(self, actor: dict[str, str | None]) -> dict[str, Any]:
        actor_org = self.require_actor(actor)
        role = actor.get("role") or "member"
        signer = None if role == "admin" else actor_org
        items = self.db.list_signoffs(signer)
        return {"signoffs": items}

    # ------------------------------------------------------------- views
    def trial_http_view(self, trial: dict[str, Any], actor: dict[str, str | None]) -> dict[str, Any]:
        """Apply row-level redaction and strip internal segment checks."""
        role = actor.get("role") or "member"
        org = actor.get("org")
        view = copy.deepcopy(trial)
        result = view.get("result")
        if isinstance(result, dict) and role != "admin":
            result["trace"] = sanitize_trace(result.get("trace", {}), org, role)
            result.pop("checks", None)
            if isinstance(result.get("error"), dict):
                err = result["error"]
                result["error"] = {
                    "code": err.get("code", "RESOLUTION_FAILED"),
                    "message": err.get("message", "resolution failed"),
                    "details": self._safe_resolution_details_dict(err),
                }
            result["direct_sources"] = self._direct_sources_public(result, org, role)
        elif isinstance(result, dict):
            result["direct_sources"] = self._direct_sources_public(result, org, role)
        return view

    @staticmethod
    def _direct_sources_public(result: dict[str, Any], org: str | None, role: str | None) -> list[dict[str, Any]]:
        from .audit import direct_sources

        return direct_sources(result, org, role)
