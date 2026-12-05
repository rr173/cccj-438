"""Audit lineage views and row-level redaction.

The engine keeps a complete provenance graph in server-side evidence.  HTTP
responses are shaped by the caller:

* alliance administrators receive the complete chain;
* the signing organization receives its signed amount, its directly authorized
  providers and a structurally complete but redacted view of unauthorized
  underlying rows;
* a source organization's auditor sees the coordinates/values owned by that
  organization and redacted nodes belonging to other organizations.

Redaction happens before JSON serialization, so error messages and audit
responses cannot leak hidden row coordinates or values through edge metadata.
"""

from __future__ import annotations

import copy
from typing import Any


def _node_map(trace: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["id"]: node for node in trace.get("nodes", [])}


def _adjacency(trace: dict[str, Any]) -> dict[str, list[str]]:
    adj: dict[str, list[str]] = {}
    for edge in trace.get("edges", []):
        adj.setdefault(edge["from"], []).append(edge["to"])
    return adj


def root_node_id(result: dict[str, Any]) -> str | None:
    if result.get("root_node_id"):
        return result["root_node_id"]
    root = result.get("root") or {}
    trace = result.get("trace") or {}
    candidates = [
        n
        for n in trace.get("nodes", [])
        if n.get("type") == "cell"
        and n.get("field") == root.get("field")
        and int(n.get("row", -1)) == int(root.get("row", -2))
        and (
            not root.get("version_id")
            or n.get("version_id") == root.get("version_id")
            or n.get("is_candidate")
        )
    ]
    return candidates[0]["id"] if candidates else None


def depth_map(trace: dict[str, Any], root_id: str | None) -> dict[str, int]:
    if not root_id:
        return {}
    adj = _adjacency(trace)
    depths = {root_id: 0}
    queue = [root_id]
    while queue:
        current = queue.pop(0)
        for nxt in adj.get(current, []):
            if nxt not in depths:
                depths[nxt] = depths[current] + 1
                queue.append(nxt)
    return depths


def _node_visible(node: dict[str, Any], viewer_org: str | None, role: str | None) -> bool:
    if role == "admin":
        return True
    if not viewer_org:
        return False
    if node.get("org_id") == viewer_org:
        return True
    # Cell visibility was computed directly from sharing for that coordinate.
    # Range nodes are only shown when they completed successfully and the
    # aggregated member segments are readable; failed/partial reference nodes
    # must not expose resolved coordinates through their metadata.
    if node.get("type") == "cell":
        return bool(node.get("viewer_can_read", False))
    return node.get("status") == "available" and bool(node.get("viewer_can_read", False))


def sanitize_trace(
    trace: dict[str, Any],
    viewer_org: str | None,
    role: str | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe trace with unauthorized coordinates/values removed."""
    if role == "admin":
        return copy.deepcopy(trace)

    nodes = trace.get("nodes", [])
    id_map: dict[str, str] = {}
    public_nodes: list[dict[str, Any]] = []
    hidden_index = 0

    for node in nodes:
        original_id = node["id"]
        if _node_visible(node, viewer_org, role):
            id_map[original_id] = original_id
            public_nodes.append(copy.deepcopy(node))
        else:
            hidden_index += 1
            opaque_id = f"redacted-node-{hidden_index}"
            id_map[original_id] = opaque_id
            public_nodes.append(
                {
                    "id": opaque_id,
                    "type": node.get("type", "node"),
                    "visible": False,
                    "status": node.get("status", "unknown"),
                    "redaction_reason": "UNAUTHORIZED_UNDERLYING_SEGMENT",
                }
            )

    public_edges: list[dict[str, Any]] = []
    for edge in trace.get("edges", []):
        source_public_id = id_map.get(edge["from"], edge["from"])
        target_public_id = id_map.get(edge["to"], edge["to"])
        source_visible = source_public_id == edge["from"]
        target_visible = target_public_id == edge["to"]
        clean = {"from": source_public_id, "to": target_public_id, "kind": edge.get("kind", "unknown")}
        # ref_id may be client-supplied and coordinate-derived.  Retain it only
        # when both endpoints are visible to this viewer; otherwise drop it so
        # edge metadata cannot reveal a hidden source org/version/row.
        if edge.get("ref_id") and source_visible and target_visible:
            clean["ref_id"] = edge["ref_id"]
        public_edges.append(clean)

    # Checks contain coordinates and granting events; expose only a count and
    # aggregate effect in non-admin views.
    checks = trace.get("checks", [])
    public_checks = {
        "segment_checks": len(checks),
        "_all_allowed": all(c.get("effect") == "allow" for c in checks),
    }
    return {"nodes": public_nodes, "edges": public_edges, "checks_summary": public_checks}


def direct_sources(result: dict[str, Any], viewer_org: str | None, role: str | None) -> list[dict[str, Any]]:
    trace = result.get("trace") or {}
    root_id = root_node_id(result)
    nodes = _node_map(trace)
    sources: list[dict[str, Any]] = []
    for edge in trace.get("edges", []):
        if edge.get("from") != root_id or edge.get("kind") != "uses_reference":
            continue
        node = nodes.get(edge["to"])
        if not node:
            continue
        resolved = node.get("resolved") or {}
        visible = _node_visible(node, viewer_org, role)
        item: dict[str, Any] = {
            "ref_id": node.get("ref_id"),
            "mode": node.get("mode"),
            "status": node.get("status"),
            "provider_org": resolved.get("org_id") if visible else None,
            "authorized_amount": node.get("value") if visible else None,
            "visible": visible,
        }
        if visible:
            item["source"] = {
                "org_id": resolved.get("org_id"),
                "form_key": resolved.get("form_key"),
                "version_id": resolved.get("version_id"),
                "version_no": resolved.get("version_no"),
                "field": node.get("field"),
                "start_row": node.get("start_row"),
                "end_row": node.get("end_row"),
                "selection": resolved.get("selection"),
            }
        else:
            item["redaction_reason"] = "UNAUTHORIZED_DIRECT_SEGMENT"
        sources.append(item)
    return sources


def audit_basis(result: dict[str, Any], viewer_org: str | None, role: str | None) -> dict[str, Any]:
    trace = result.get("trace") or {}
    root_id = root_node_id(result)
    depths = depth_map(trace, root_id)
    nodes = _node_map(trace)

    direct = direct_sources(result, viewer_org, role)
    indirect_nodes: list[dict[str, Any]] = []
    hidden_count = 0
    visible_indirect = 0
    for node_id, depth in depths.items():
        node = nodes.get(node_id)
        if not node or depth <= 1:
            continue
        visible = _node_visible(node, viewer_org, role)
        if visible:
            visible_indirect += 1
            indirect_nodes.append(copy.deepcopy(node))
        else:
            hidden_count += 1
            indirect_nodes.append(
                {
                    "id": f"redacted-depth-{depth}-{hidden_count}",
                    "depth": depth,
                    "type": node.get("type"),
                    "visible": False,
                    "redaction_reason": "UNAUTHORIZED_UNDERLYING_ROW",
                }
            )

    return {
        "root_node_id": root_id,
        "direct_sources": direct,
        "indirect_source_count": len(indirect_nodes),
        "visible_indirect_source_nodes": visible_indirect,
        "redacted_indirect_source_nodes": hidden_count,
        "indirect_chain": indirect_nodes,
        "lineage": sanitize_trace(trace, viewer_org, role),
    }


def signoff_audit_view(
    signoff: dict[str, Any],
    actor_org: str | None,
    role: str | None = None,
) -> dict[str, Any]:
    evidence = signoff.get("evidence") or {}
    result = evidence.get("result", evidence)
    signer_org = signoff.get("signer_org")

    if role == "admin":
        return {
            "signoff_id": signoff["signoff_id"],
            "view": "full_admin",
            "signer_org": signer_org,
            "amount": signoff["amount"],
            "created_at": signoff["created_at"],
            "state_revision": signoff["state_revision"],
            "fingerprint": signoff["fingerprint"],
            "root": signoff["root"],
            "audit_basis": audit_basis(result, actor_org, "admin"),
            "full_evidence": evidence,
        }

    if actor_org == signer_org:
        basis = audit_basis(result, actor_org, role)
        return {
            "signoff_id": signoff["signoff_id"],
            "view": "signer_auditor",
            "signer_org": signer_org,
            "amount": signoff["amount"],
            "currency": "integer_units",
            "created_at": signoff["created_at"],
            "state_revision": signoff["state_revision"],
            "fingerprint": signoff["fingerprint"],
            "root": signoff["root"],
            "audit_basis": basis,
            "note": "Unauthorized underlying row coordinates and values are redacted; the frozen signed amount remains authoritative.",
        }

    # Source-organization auditor: show only nodes owned by that organization.
    trace = result.get("trace") or {}
    source_orgs = {n.get("org_id") for n in trace.get("nodes", []) if n.get("org_id")}
    if actor_org in source_orgs and role in ("auditor", "owner", "member"):
        basis = audit_basis(result, actor_org, role)
        return {
            "signoff_id": signoff["signoff_id"],
            "view": "source_auditor",
            "actor_org": actor_org,
            "signer_org": signer_org,
            "signoff_id": signoff["signoff_id"],
            "created_at": signoff["created_at"],
            "audit_basis": basis,
            "note": "Only coordinates and values owned by the requesting source organization are unredacted.",
        }

    raise PermissionError("actor is not authorized to read this sign-off audit")


def signoff_summary_for_actor(signoff: dict[str, Any], actor_org: str | None, role: str | None) -> dict[str, Any]:
    if role == "admin" or actor_org == signoff.get("signer_org"):
        return {
            "signoff_id": signoff["signoff_id"],
            "signer_org": signoff["signer_org"],
            "amount": signoff["amount"],
            "root": signoff["root"],
            "created_at": signoff["created_at"],
            "state_revision": signoff["state_revision"],
            "fingerprint": signoff["fingerprint"],
        }
    raise PermissionError("actor is not authorized to read this sign-off")
