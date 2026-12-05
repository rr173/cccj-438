"""Purpose-aware simultaneous feasibility solver for fund allocations.

Every accepted payout request needs its full remaining amount allocated to one
or more fund batches before it can be paid.  A batch may only fund the exact
``(organization, purpose)`` pairs in its scope, and the sum of allocations
using a batch may never exceed that batch's uncommitted money.

Checking one request's own residual capacity is not enough: two otherwise
fundable requests can compete for the same purpose-eligible batches.  This
module therefore solves the *whole* set of pending requests as a small
maximum-flow / minimum-cost-flow problem.  Because capacities and demands are
integer cents and all costs are non-negative, the resulting allocations are
integral and deterministic.

The solver is pure (no database access), which keeps the accounting rules
testable in isolation.  Callers pass the current commitments for each batch;
pending allocations are re-solved as a group and are replaceable until a bank
instruction is sent.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Iterable


class FundingError(Exception):
    code = "FUNDING_INFEASIBLE"

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        code: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        if code:
            self.code = code


def normalize_scope(scope: Any) -> list[dict[str, str]]:
    """Validate and canonically order ``[{org_id, purpose}, ...]``."""
    if not isinstance(scope, list) or not scope:
        raise ValueError("scope must be a non-empty list of {org_id, purpose} pairs")
    pairs: set[tuple[str, str]] = set()
    for index, entry in enumerate(scope):
        if not isinstance(entry, dict):
            raise ValueError(f"scope entry {index} must be an object")
        org = entry.get("org_id", entry.get("org"))
        purpose = entry.get("purpose")
        if not isinstance(org, str) or not org.strip():
            raise ValueError(f"scope entry {index} requires org_id")
        if not isinstance(purpose, str) or not purpose.strip():
            raise ValueError(f"scope entry {index} requires purpose")
        pairs.add((org.strip(), purpose.strip()))
    return [{"org_id": org, "purpose": purpose} for org, purpose in sorted(pairs)]


def scope_pairs(scope: Iterable[dict[str, str]]) -> set[tuple[str, str]]:
    return {(entry["org_id"], entry["purpose"]) for entry in scope}


def parse_amount(value: Any, *, field: str = "amount_cents") -> int:
    """Accept a positive integer number of cents; reject booleans/floats/strings."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer number of cents")
    return int(value)


def nonzero_cents(value: Any, *, field: str = "amount_cents") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer number of cents")
    return int(value)


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


def _add_edge(graph: list[list[_Edge]], src: int, dst: int, cap: int, cost: int) -> None:
    graph[src].append(_Edge(dst, len(graph[dst]), cap, cost))
    graph[dst].append(_Edge(src, len(graph[src]) - 1, 0, -cost))


def _min_cost_flow(
    graph: list[list[_Edge]],
    source: int,
    sink: int,
    required: int,
) -> tuple[int, int]:
    """Successive shortest augmenting paths with SPFA (graph sizes are tiny)."""

    node_count = len(graph)
    flow = 0
    cost = 0
    infinity = 1 << 62

    while flow < required:
        dist = [infinity] * node_count
        prev_node = [-1] * node_count
        prev_edge = [-1] * node_count
        in_queue = [False] * node_count
        dist[source] = 0
        queue: deque[int] = deque([source])
        in_queue[source] = True

        while queue:
            node = queue.popleft()
            in_queue[node] = False
            for edge_index, edge in enumerate(graph[node]):
                if edge.cap <= 0:
                    continue
                candidate = dist[node] + edge.cost
                if candidate < dist[edge.to]:
                    dist[edge.to] = candidate
                    prev_node[edge.to] = node
                    prev_edge[edge.to] = edge_index
                    if not in_queue[edge.to]:
                        queue.append(edge.to)
                        in_queue[edge.to] = True

        if dist[sink] == infinity:
            break

        pushed = required - flow
        cursor = sink
        while cursor != source:
            parent = prev_node[cursor]
            edge = graph[parent][prev_edge[cursor]]
            pushed = min(pushed, edge.cap)
            cursor = parent

        cursor = sink
        while cursor != source:
            parent = prev_node[cursor]
            edge = graph[parent][prev_edge[cursor]]
            edge.cap -= pushed
            graph[cursor][edge.rev].cap += pushed
            cursor = parent

        flow += pushed
        cost += pushed * dist[sink]

    return flow, cost


def solve_allocations(
    requests: list[dict[str, Any]],
    batches: dict[str, dict[str, Any]],
    *,
    allowed_batches: dict[str, set[str]] | None = None,
) -> dict[str, dict[str, int]]:
    """Return ``{request_id: {batch_id: cents}}`` covering every demand.

    ``batches`` maps batch id to ``{"supply_cents": int, "scope": [...]}``.
    ``supply_cents`` must already exclude money committed by sent instructions.
    ``allowed_batches`` optionally restricts one request to a chosen subset of
    batches (used when finance deliberately swaps a pending request's batches);
    the purpose scope is always still enforced.
    """

    if not requests:
        return {}

    batch_ids = list(batches.keys())
    batch_index = {batch_id: index for index, batch_id in enumerate(batch_ids)}
    scope_by_batch = {
        batch_id: scope_pairs(batches[batch_id]["scope"]) for batch_id in batch_ids
    }

    request_index: dict[str, int] = {}
    demands: dict[str, int] = {}
    for item in requests:
        request_id = item["request_id"]
        if request_id in request_index:
            raise FundingError("duplicate request in allocation set")
        demand = int(item["amount_cents"])
        if demand <= 0:
            raise FundingError("allocation demand must be positive")
        request_index[request_id] = len(request_index)
        demands[request_id] = demand

    # Build the flow network:
    #   source -> batch -> request -> sink
    batch_count = len(batch_ids)
    request_count = len(requests)
    sink = 1 + batch_count + request_count
    graph: list[list[_Edge]] = [[] for _ in range(sink + 1)]
    source = 0

    eligible: dict[str, list[str]] = {}
    for item in requests:
        request_id = item["request_id"]
        payee_org = item["payee_org"]
        purpose = item["purpose"]
        allowed = allowed_batches.get(request_id) if allowed_batches else None
        choices = []
        for batch_id in batch_ids:
            if allowed is not None and batch_id not in allowed:
                continue
            if (payee_org, purpose) not in scope_by_batch[batch_id]:
                continue
            if int(batches[batch_id]["supply_cents"]) <= 0:
                continue
            choices.append(batch_id)
        eligible[request_id] = choices

    missing = [
        request_id for request_id, choices in eligible.items() if not choices
    ]
    if missing:
        raise FundingError(
            "no fund batch allows the required organization/purpose pair",
            {
                "reason": "PURPOSE_OR_BATCH_UNAVAILABLE",
                "unfundable_request_count": len(missing),
            },
            code="PURPOSE_OR_BATCH_UNAVAILABLE",
        )

    for batch_id in batch_ids:
        supply = int(batches[batch_id]["supply_cents"])
        if supply < 0:
            raise FundingError("batch supply cannot be negative")
        _add_edge(graph, source, 1 + batch_index[batch_id], supply, batch_index[batch_id])

    for item in requests:
        request_id = item["request_id"]
        node = 1 + batch_count + request_index[request_id]
        _add_edge(graph, node, sink, demands[request_id], 0)
        for batch_id in eligible[request_id]:
            _add_edge(
                graph,
                1 + batch_index[batch_id],
                node,
                min(demands[request_id], int(batches[batch_id]["supply_cents"])),
                batch_index[batch_id],
            )

    total_demand = sum(demands.values())
    available_total = sum(int(batch["supply_cents"]) for batch in batches.values())
    if total_demand > available_total:
        raise FundingError(
            "the requested total exceeds uncommitted fund money",
            {
                "reason": "TOTAL_SUPPLY_EXCEEDED",
                "total_demand_cents": total_demand,
                "available_cents": available_total,
            },
            code="PURPOSE_CAPACITY_SHORTAGE",
        )

    flow, _cost = _min_cost_flow(graph, source, sink, total_demand)
    if flow != total_demand:
        raise FundingError(
            "pending requests cannot all be funded simultaneously under the current purpose scopes",
            {
                "reason": "PURPOSE_CAPACITY_SHORTAGE",
                "unfunded_cents": total_demand - flow,
                "request_count": request_count,
                "batch_count": batch_count,
            },
            code="PURPOSE_CAPACITY_SHORTAGE",
        )

    result: dict[str, dict[str, int]] = {request_id: {} for request_id in request_index}
    for batch_id in batch_ids:
        batch_node = 1 + batch_index[batch_id]
        for edge in graph[batch_node]:
            # Forward batch -> request flow is stored as the reverse edge's
            # capacity; every request node is above the batch nodes.
            if edge.cap < 0 or edge.to <= batch_node:
                continue
            if edge.to >= 1 + batch_count and edge.to <= batch_count + request_count:
                used = graph[edge.to][edge.rev].cap
                if used:
                    request_id = requests[edge.to - (1 + batch_count)]["request_id"]
                    result[request_id][batch_id] = result[request_id].get(batch_id, 0) + used

    for request_id, allocations in result.items():
        if sum(allocations.values()) != demands[request_id]:
            raise FundingError(
                "internal allocation solver error",
                {"reason": "SOLVER_BALANCE_MISMATCH"},
            )
    return result


def allocate_with_forced(
    requests: list[dict[str, Any]],
    batches: dict[str, dict[str, Any]],
    forced: dict[str, dict[str, int]],
) -> dict[str, dict[str, int]]:
    """Combine exact forced allocations for one request with a free solve.

    The forced request is removed from the flexible set and its amounts are
    deducted from each affected batch's supply.  The remaining pending set is
    then checked as a whole; if it is still fundable the combined result is
    returned.  This makes an explicit batch swap transactional: it cannot put
    the other pending requests into an impossible position.
    """

    forced_request_ids = set(forced)
    remaining_requests: list[dict[str, Any]] = []
    reduced: dict[str, dict[str, Any]] = {}
    for batch_id, batch in batches.items():
        reduced[batch_id] = {
            "supply_cents": int(batch["supply_cents"]),
            "scope": batch["scope"],
        }

    by_id = {item["request_id"]: item for item in requests}
    for request_id in forced_request_ids:
        if request_id not in by_id:
            raise FundingError("forced request is not part of the pending set")
        item = by_id[request_id]
        allocations = forced[request_id]
        if set(allocations) - set(reduced):
            raise FundingError("forced batch does not exist")
        if sum(allocations.values()) != int(item["amount_cents"]):
            raise FundingError("forced allocation must cover the request amount exactly")
        for batch_id, amount in allocations.items():
            if amount < 0:
                raise FundingError("forced allocation cannot be negative")
            if amount > 0:
                if (item["payee_org"], item["purpose"]) not in scope_pairs(
                    reduced[batch_id]["scope"]
                ):
                    raise FundingError(
                        "forced batch does not allow this organization/purpose pair",
                        {"reason": "PURPOSE_NOT_ALLOWED"},
                        code="PURPOSE_NOT_ALLOWED",
                    )
                reduced[batch_id]["supply_cents"] -= amount
                if reduced[batch_id]["supply_cents"] < 0:
                    raise FundingError(
                        "forced allocation exceeds remaining batch money",
                        {"reason": "TOTAL_SUPPLY_EXCEEDED"},
                        code="TOTAL_SUPPLY_EXCEEDED",
                    )

    for item in requests:
        if item["request_id"] not in forced_request_ids:
            remaining_requests.append(item)

    solved = solve_allocations(remaining_requests, reduced) if remaining_requests else {}
    solved.update(forced)
    return solved
