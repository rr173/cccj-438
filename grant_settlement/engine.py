"""Deterministic resolution engine for integer grant expressions.

The engine implements the two source-selection modes from the specification:

* ``fixed`` points at one published version.  That version is evaluated in
  *frozen* mode: every follow reference inside it uses the pin manifest created
  when that version was published, so later source changes cannot move it.
* ``follow`` selects the newest public version of the logical source form on
  every live trial.  The selected version is evaluated in *live* mode, so its
  own fixed references remain frozen while its follow references move again.

A candidate batch may be supplied as a ``VersionView`` marked ``is_candidate``.
Follow selection for the candidate's own logical form then returns the
prospective version, exactly as required for pre-publication calculation.
"""

from __future__ import annotations

from typing import Any

from .expressions import fingerprint
from .storage import Storage


class ResolutionError(Exception):
    code = "RESOLUTION_FAILED"

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class CycleDetected(ResolutionError):
    code = "CYCLE_DETECTED"


class SharingInvalid(ResolutionError):
    code = "SHARING_INVALID"


class SourceNotFound(ResolutionError):
    code = "SOURCE_NOT_FOUND"


class CellMissing(ResolutionError):
    code = "CELL_MISSING"


def cell_key(version_id: str, field: str, row: int) -> tuple[str, str, int]:
    return (version_id, field, int(row))


def cell_node_id(version_id: str, field: str, row: int) -> str:
    return f"cell:{version_id}:{field}:{row}"


def _safe_segment(segment: dict[str, Any]) -> dict[str, Any]:
    """Internal segment descriptor; API layer decides what may be returned."""
    return dict(segment)


class EvalContext:
    def __init__(
        self,
        db: Storage,
        candidate: dict[str, Any] | None,
        viewer_org: str | None,
        record_pins: bool,
    ):
        self.db = db
        self.candidate = candidate
        self.viewer_org = viewer_org
        self.record_pins = record_pins
        self.cache: dict[tuple[str, str, int], int] = {}
        self.stack: list[tuple[str, str, int]] = []
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.pins: dict[str, dict[str, Any]] = {}

    def add_node(self, node: dict[str, Any]) -> None:
        self.nodes[node["id"]] = node

    def update_node(self, node_id: str, **changes: Any) -> None:
        if node_id in self.nodes:
            self.nodes[node_id].update(changes)

    def add_edge(self, source: str, target: str, kind: str, **extra: Any) -> None:
        edge = {"from": source, "to": target, "kind": kind}
        edge.update(extra)
        self.edges.append(edge)

    def viewer_can_read(self, version: dict[str, Any], field: str, row: int) -> bool:
        viewer = self.viewer_org
        if not viewer:
            return True
        if viewer == version["org_id"]:
            return True
        event = self.db.find_latest_sharing_event(
            source_org=version["org_id"],
            grantee_org=viewer,
            form_key=version["form_key"],
            version_id=version["version_id"],
            field=field,
            row=row,
        )
        return bool(event and event["effect"] == "allow")

    def segment_descriptor(
        self,
        *,
        version: dict[str, Any],
        field: str,
        row: int,
        grantee_org: str,
        ref_id: str,
        mode: str,
    ) -> dict[str, Any]:
        # A form owner always has access to its own registered coordinates;
        # sharing events govern cross-organization segments.
        if version["org_id"] == grantee_org:
            return {
                "ref_id": ref_id,
                "source_org": version["org_id"],
                "source_form_key": version["form_key"],
                "version_id": version["version_id"],
                "version_no": version.get("version_no"),
                "field": field,
                "row": row,
                "grantee_org": grantee_org,
                "mode": mode,
                "event_id": None,
                "effect": "allow",
                "access": "owner",
            }
        event = self.db.find_latest_sharing_event(
            source_org=version["org_id"],
            grantee_org=grantee_org,
            form_key=version["form_key"],
            version_id=version["version_id"],
            field=field,
            row=row,
        )
        return {
            "ref_id": ref_id,
            "source_org": version["org_id"],
            "source_form_key": version["form_key"],
            "version_id": version["version_id"],
            "version_no": version.get("version_no"),
            "field": field,
            "row": row,
            "grantee_org": grantee_org,
            "mode": mode,
            "event_id": event["id"] if event else None,
            "effect": event["effect"] if event else None,
        }


class Engine:
    def __init__(self, db: Storage):
        self.db = db

    # ------------------------------------------------------------- root entry
    def resolve_root_version(
        self, root: dict[str, Any], candidate: dict[str, Any] | None
    ) -> dict[str, Any]:
        if candidate is not None and root.get("use_candidate"):
            return candidate
        version_id = root.get("version_id")
        if version_id:
            version = self.db.get_version_view(version_id)
            if not version:
                raise SourceNotFound(
                    "root version does not exist", {"version_id": version_id}
                )
            return version
        org_id = root.get("org_id")
        form_key = root.get("form_key")
        if not org_id or not form_key:
            raise ResolutionError("root requires org_id and form_key (or version_id)")
        row = self.db.latest_version_row(org_id, form_key)
        if not row:
            raise SourceNotFound(
                "no published version for root form",
                {"org_id": org_id, "form_key": form_key},
            )
        version = self.db.get_version_view(row["version_id"])
        assert version is not None
        return version

    def evaluate_root(
        self,
        root: dict[str, Any],
        *,
        candidate: dict[str, Any] | None = None,
        viewer_org: str | None = None,
        record_pins: bool = False,
    ) -> dict[str, Any]:
        ctx = EvalContext(self.db, candidate, viewer_org, record_pins)
        error: ResolutionError | None = None
        value: int | None = None
        root_version: dict[str, Any] | None = None
        try:
            root_version = self.resolve_root_version(root, candidate)
            field = root["field"]
            row = int(root["row"])
            value = self.evaluate_cell(root_version, field, row, ctx, policy="live")
        except ResolutionError as exc:
            error = exc
        trace = self._trace_dict(ctx)
        root_node_id = None
        if root_version is not None:
            root_node_id = cell_node_id(
                root_version["version_id"], root["field"], int(root["row"])
            )
        result: dict[str, Any] = {
            "status": "available" if error is None else "unavailable",
            "value": value,
            "root": root,
            "root_node_id": root_node_id,
            "root_version": {
                "version_id": root_version["version_id"],
                "org_id": root_version["org_id"],
                "form_key": root_version["form_key"],
                "version_no": root_version.get("version_no"),
                "is_candidate": bool(root_version.get("is_candidate")),
            }
            if root_version is not None
            else None,
            "trace": trace,
            "pins": list(ctx.pins.values()),
            "checks": ctx.checks,
        }
        if error is not None:
            result["error"] = error.to_dict()
        result["fingerprint"] = fingerprint(
            {
                "root": root,
                "value": value,
                "nodes": trace["nodes"],
                "edges": trace["edges"],
            }
        )
        return result

    def evaluate_candidate_all(
        self, candidate: dict[str, Any], *, viewer_org: str | None = None
    ) -> dict[str, Any]:
        """Evaluate every cell in a prospective batch; raise on first defect."""
        ctx = EvalContext(self.db, candidate, viewer_org, record_pins=True)
        values: dict[str, int] = {}
        items = sorted(
            candidate["cells"].items(),
            key=lambda kv: (kv[0][0], kv[0][1]),
        )
        for (field, row), _cell in items:
            values[f"{field}:{row}"] = self.evaluate_cell(
                candidate, field, row, ctx, policy="live"
            )
        trace = self._trace_dict(ctx)
        return {
            "status": "available",
            "values": values,
            "trace": trace,
            "pins": list(ctx.pins.values()),
            "checks": ctx.checks,
            "fingerprint": fingerprint({"values": values, "trace": trace}),
        }

    # ------------------------------------------------------------- cell eval
    def evaluate_cell(
        self,
        version: dict[str, Any],
        field: str,
        row: int,
        ctx: EvalContext,
        *,
        policy: str,
    ) -> int:
        key = cell_key(version["version_id"], field, row)
        if key in ctx.stack:
            cycle = [list(k) for k in ctx.stack] + [list(key)]
            raise CycleDetected(
                "circular reference detected",
                {"cycle": cycle, "policy": policy},
            )
        if key in ctx.cache:
            return ctx.cache[key]

        cell = version["cells"].get((field, int(row)))
        if cell is None:
            raise CellMissing(
                "referenced coordinate is not registered",
                {
                    "version_id": version["version_id"],
                    "org_id": version["org_id"],
                    "form_key": version["form_key"],
                    "field": field,
                    "row": int(row),
                },
            )

        node_id = cell_node_id(version["version_id"], field, row)
        readable = ctx.viewer_can_read(version, field, row)
        ctx.add_node(
            {
                "id": node_id,
                "type": "cell",
                "org_id": version["org_id"],
                "form_key": version["form_key"],
                "version_id": version["version_id"],
                "version_no": version.get("version_no"),
                "field": field,
                "row": int(row),
                "kind": cell.get("kind"),
                "value": None,
                "status": "evaluating",
                "resolution_policy": policy,
                "is_candidate": bool(version.get("is_candidate")),
                "viewer_can_read": readable,
            }
        )

        ctx.stack.append(key)
        try:
            if cell["kind"] == "integer":
                if cell.get("integer_value") is None:
                    raise CellMissing(
                        "integer cell has no value", {"node": node_id}
                    )
                value = int(cell["integer_value"])
            else:
                expr = cell.get("expression")
                if expr is None:
                    raise CellMissing("expression cell has no AST", {"node": node_id})
                value = self.eval_expr(
                    expr, version, node_id, field, int(row), ctx, policy
                )
        except ResolutionError:
            ctx.update_node(node_id, status="error")
            raise
        except Exception as exc:  # defensive: never leak raw engine crash as 500
            ctx.update_node(node_id, status="error")
            raise ResolutionError(f"expression evaluation failed: {exc}") from exc
        finally:
            ctx.stack.pop()

        ctx.cache[key] = value
        ctx.update_node(node_id, value=value, status="available")
        return value

    def eval_expr(
        self,
        expr: dict[str, Any],
        parent_version: dict[str, Any],
        parent_node_id: str,
        host_field: str,
        host_row: int,
        ctx: EvalContext,
        policy: str,
    ) -> int:
        kind = expr.get("kind")
        if kind == "integer":
            return int(expr["value"])
        if kind == "add":
            total = 0
            for term in expr["terms"]:
                total += self.eval_expr(
                    term, parent_version, parent_node_id, host_field, host_row, ctx, policy
                )
            return total
        if kind == "sub":
            left = self.eval_expr(
                expr["left"], parent_version, parent_node_id, host_field, host_row, ctx, policy
            )
            right = self.eval_expr(
                expr["right"], parent_version, parent_node_id, host_field, host_row, ctx, policy
            )
            return left - right
        if kind == "sum_range":
            return self.eval_range(
                expr, parent_version, parent_node_id, host_field, host_row, ctx, policy
            )
        raise ResolutionError(f"unsupported expression kind: {kind!r}")

    # -------------------------------------------------------------- ranges
    def resolve_follow_version(
        self,
        target: dict[str, Any],
        parent_version: dict[str, Any],
        ctx: EvalContext,
        ref_id: str,
    ) -> tuple[dict[str, Any], str]:
        org_id = target.get("org_id") or parent_version["org_id"]
        form_key = target.get("form_key") or parent_version["form_key"]

        if (
            ctx.candidate is not None
            and ctx.candidate.get("org_id") == org_id
            and ctx.candidate.get("form_key") == form_key
        ):
            return ctx.candidate, "prospective_candidate"

        row = self.db.latest_version_row(org_id, form_key)
        if row is None:
            raise SourceNotFound(
                "follow source has no public version",
                {"org_id": org_id, "form_key": form_key, "ref_id": ref_id},
            )
        version = self.db.get_version_view(row["version_id"])
        assert version is not None
        return version, "latest_public"

    def resolve_frozen_follow(
        self,
        ref: dict[str, Any],
        parent_version: dict[str, Any],
        ctx: EvalContext,
    ) -> dict[str, Any]:
        ref_id = ref["ref_id"]
        pin = parent_version.get("pins", {}).get(ref_id)
        if not pin:
            raise SourceNotFound(
                "published fixed closure is missing its resolution pin",
                {
                    "version_id": parent_version["version_id"],
                    "ref_id": ref_id,
                    "code": "PIN_MISSING",
                },
            )
        version = self.db.get_version_view(pin["resolved_version_id"])
        if not version:
            raise SourceNotFound(
                "pinned source version no longer exists",
                {"resolved_version_id": pin["resolved_version_id"], "ref_id": ref_id},
            )
        return version

    def eval_range(
        self,
        ref: dict[str, Any],
        parent_version: dict[str, Any],
        parent_node_id: str,
        host_field: str,
        host_row: int,
        ctx: EvalContext,
        policy: str,
    ) -> int:
        target = ref["target"]
        ref_id = ref["ref_id"]
        field = target.get("field") or host_field
        start = int(target["start_row"])
        end = int(target["end_row"])
        mode = target["mode"]

        range_node_id = f"ref:{ref_id}"
        ctx.add_node(
            {
                "id": range_node_id,
                "type": "range_reference",
                "ref_id": ref_id,
                "mode": mode,
                "requested": {
                    "org_id": target.get("org_id"),
                    "form_key": target.get("form_key"),
                    "field": field if target.get("field") else None,
                    "inherited_field": field,
                    "start_row": start,
                    "end_row": end,
                    "version_id": target.get("version_id"),
                },
                "resolved": None,
                "field": field,
                "start_row": start,
                "end_row": end,
                "value": None,
                "status": "evaluating",
                "viewer_can_read": False,
            }
        )
        ctx.add_edge(parent_node_id, range_node_id, "uses_reference", ref_id=ref_id)

        if mode == "fixed":
            version_id = target.get("version_id")
            if not version_id:
                raise SharingInvalid("fixed reference requires version_id")
            target_version = self.db.get_version_view(version_id)
            if target_version is None:
                raise SourceNotFound(
                    "fixed source version does not exist", {"version_id": version_id}
                )
            entered_policy = "frozen"
            selection = "explicit_fixed_version"
        else:
            if policy == "frozen":
                target_version = self.resolve_frozen_follow(ref, parent_version, ctx)
                entered_policy = "frozen"
                selection = "publication_pin"
            else:
                target_version, selection = self.resolve_follow_version(
                    target, parent_version, ctx, ref_id
                )
                entered_policy = "live"

            if ctx.record_pins and parent_version.get("is_candidate"):
                ctx.pins[ref_id] = {
                    "version_id": parent_version["version_id"],
                    "ref_id": ref_id,
                    "container_field": host_field,
                    "container_row": host_row,
                    "mode": "follow",
                    "requested_org_id": target.get("org_id") or parent_version["org_id"],
                    "requested_form_key": target.get("form_key") or parent_version["form_key"],
                    "requested_version_id": None,
                    "resolved_version_id": target_version["version_id"],
                    "resolved_version_no": target_version.get("version_no"),
                }

        # Check every concrete segment before summing.  A revoked/denied row
        # makes the whole expression unavailable rather than using old values.
        segments: list[dict[str, Any]] = []
        denied: list[dict[str, Any]] = []
        for row in range(start, end + 1):
            descriptor = ctx.segment_descriptor(
                version=target_version,
                field=field,
                row=row,
                grantee_org=parent_version["org_id"],
                ref_id=ref_id,
                mode=mode,
            )
            segments.append(descriptor)
            if descriptor["effect"] != "allow":
                denied.append(descriptor)
        ctx.checks.extend(segments)
        if denied:
            viewer_readable = all(
                ctx.viewer_can_read(target_version, field, row)
                for row in range(start, end + 1)
            )
            ctx.update_node(
                range_node_id,
                status="unavailable",
                resolved=self._resolved_meta(target_version, selection),
                viewer_can_read=viewer_readable,
            )
            raise SharingInvalid(
                "one or more referenced source segments are not currently shared",
                {"denied_segments": denied, "ref_id": ref_id},
            )

        total = 0
        member_ids: list[str] = []
        for row in range(start, end + 1):
            member_id = cell_node_id(target_version["version_id"], field, row)
            member_ids.append(member_id)
            ctx.add_edge(range_node_id, member_id, "range_member", ref_id=ref_id, row=row)
            total += self.evaluate_cell(
                target_version, field, row, ctx, policy=entered_policy
            )

        readable = all(
            ctx.nodes.get(mid, {}).get("viewer_can_read", True) for mid in member_ids
        )
        ctx.update_node(
            range_node_id,
            value=total,
            status="available",
            viewer_can_read=readable,
            resolved=self._resolved_meta(target_version, selection),
            member_ids=member_ids,
        )
        return total

    @staticmethod
    def _resolved_meta(version: dict[str, Any], selection: str) -> dict[str, Any]:
        return {
            "selection": selection,
            "version_id": version["version_id"],
            "org_id": version["org_id"],
            "form_key": version["form_key"],
            "version_no": version.get("version_no"),
            "published_at": version.get("published_at"),
            "is_candidate": bool(version.get("is_candidate")),
        }

    @staticmethod
    def _trace_dict(ctx: EvalContext) -> dict[str, Any]:
        return {
            "nodes": list(ctx.nodes.values()),
            "edges": ctx.edges,
            "checks": ctx.checks,
        }
