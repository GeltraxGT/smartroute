"""SmartRoute protocol primitives: scoring, EWMA, Dijkstra, loop freedom.

Scoring (lower is better), per directed link state::

    cost = ewma_latency + 2.0 * queue_delay + 400 * loss_rate + 0.5 * jitter

EWMA alpha is 0.3.  A down link costs infinity.
"""

from __future__ import annotations

import heapq
import math

ALPHA = 0.3
TTL = 64
QUEUE_WEIGHT = 2.0
LOSS_WEIGHT = 400.0
JITTER_WEIGHT = 0.5

_INF = float("inf")


def ewma(old, sample, alpha=ALPHA):
    """Exponentially weighted moving average: ``(1-alpha)*old + alpha*sample``."""
    return (1.0 - alpha) * old + alpha * sample


def _field(state, names, default=0.0):
    for name in names:
        if isinstance(state, dict):
            if name in state and state[name] is not None:
                return state[name]
        elif hasattr(state, name):
            value = getattr(state, name)
            if value is not None:
                return value
    return default


def link_cost(state):
    """Scored cost of one directed link state (``inf`` if down).

    ``state`` is a dict (or object) with fields ``ewma_latency_ms``
    (aliases ``ewma_latency``, ``latency_ms``, ``base_latency_ms``),
    ``queue_delay_ms``, ``loss_rate``, ``jitter_ms`` and ``up``
    (default True).  Missing numeric fields default to 0.
    """
    if not _field(state, ("up",), True):
        return _INF
    latency = _field(state, ("ewma_latency_ms", "ewma_latency",
                             "latency_ms", "base_latency_ms"))
    queue = _field(state, ("queue_delay_ms", "queue_delay", "queue"))
    loss = _field(state, ("loss_rate", "loss"))
    jitter = _field(state, ("jitter_ms", "jitter"))
    return (float(latency) + QUEUE_WEIGHT * float(queue)
            + LOSS_WEIGHT * float(loss) + JITTER_WEIGHT * float(jitter))


def _adjacency(nodes, adj_costs):
    """Normalise ``adj_costs`` to ``{node: {neighbour: cost}}``.

    Accepts a mapping of mappings, or a mapping keyed by ``(a, b)``
    directed-edge tuples.
    """
    adj = {node: {} for node in nodes}
    if not adj_costs:
        return adj
    for key, value in adj_costs.items():
        if isinstance(key, tuple) and len(key) == 2:
            a, b = key
            if a in adj and b in adj and value < _INF:
                adj[a][b] = float(value)
        else:
            if key not in adj:
                continue
            for neighbour, cost in value.items():
                if neighbour in adj and cost < _INF:
                    adj[key][neighbour] = float(cost)
    return adj


def dijkstra(nodes, adj_costs, src):
    """Dijkstra shortest paths from ``src``.

    ``nodes`` is an iterable of node ids (or a dict keyed by id).
    ``adj_costs`` is ``{node: {neighbour: cost}}`` (directed) or keyed
    by ``(a, b)`` edge tuples.  Infinite costs are treated as absent.
    Returns ``(dist, prev)``: ``dist[node]`` is the shortest cost
    (``inf`` if unreachable), ``prev[node]`` the predecessor on a
    shortest path (``None`` for ``src`` and unreachable nodes).
    Deterministic: neighbours are visited in sorted order and ties keep
    the smaller predecessor id.
    """
    node_list = list(nodes.keys()) if isinstance(nodes, dict) else list(nodes)
    adj = _adjacency(node_list, adj_costs)
    dist = {node: _INF for node in node_list}
    prev = {node: None for node in node_list}
    if src not in dist:
        raise ValueError("src %r is not in nodes" % (src,))
    dist[src] = 0.0
    heap = [(0.0, src)]
    settled = set()
    while heap:
        d, u = heapq.heappop(heap)
        if u in settled:
            continue
        settled.add(u)
        for v in sorted(adj[u]):
            nd = d + adj[u][v]
            if nd < dist[v] - 1e-12 or (
                    abs(nd - dist[v]) <= 1e-12 and prev[v] is not None
                    and u < prev[v]):
                dist[v] = nd
                prev[v] = u
                heapq.heappush(heap, (nd, v))
    return dist, prev


def path_from(prev, src, dst):
    """Reconstruct ``src -> ... -> dst`` from a ``prev`` map, or ``None``."""
    if src == dst:
        return [src]
    if prev.get(dst) is None:
        return None
    path = [dst]
    seen = {dst}
    node = dst
    while node != src:
        node = prev.get(node)
        if node is None or node in seen:
            return None
        seen.add(node)
        path.append(node)
    path.reverse()
    return path


def has_loop(path):
    """True if ``path`` revisits a node."""
    return len(set(path)) != len(path)


def is_loop_free(path):
    """True if ``path`` never revisits a node."""
    return not has_loop(path)


def path_vector_ok(path, next_hop):
    """Path-vector check: forwarding to ``next_hop`` must not revisit a
    node already in the packet's visited ``path``."""
    return next_hop not in path


def feasible_next_hop(old_dist, advertised_dist, is_direct=False):
    """DUAL-style feasibility condition.

    A new next hop is adopted only if its advertised distance to the
    destination is strictly less than the current best distance via the
    old successor, or the destination is a direct neighbour.  This
    prevents count-to-infinity.  With no old route (``old_dist`` is
    ``None``/infinite) any finite advertised distance is feasible.
    """
    if is_direct:
        return True
    if advertised_dist is None or math.isinf(advertised_dist):
        return False
    if old_dist is None or math.isinf(old_dist):
        return True
    return advertised_dist < old_dist


def make_probe(src, dst, seq, sent_tick, path=()):
    """PROBE message: ``{src, dst, seq, sent_tick, path[]}``."""
    return {"type": "PROBE", "src": src, "dst": dst, "seq": seq,
            "sent_tick": sent_tick, "path": list(path)}


def make_linkstate(origin, seq, tick, links):
    """LINKSTATE gossip message flooded with seq dedupe.

    ``links`` is an iterable of ``(a, b, cost, up)`` tuples or dicts
    with those keys.
    """
    entries = []
    for link in links:
        if isinstance(link, dict):
            entries.append({"a": link["a"], "b": link["b"],
                            "cost": link["cost"], "up": link.get("up", True)})
        else:
            a, b, cost, up = link
            entries.append({"a": a, "b": b, "cost": cost, "up": up})
    return {"type": "LINKSTATE", "origin": origin, "seq": seq,
            "tick": tick, "links": entries}


class LinkStateDB:
    """Link-state database with per-origin sequence dedupe.

    ``apply(message)`` returns True only if the message's ``seq`` is
    newer than the last seen from that origin; stale or duplicate
    gossip is dropped.
    """

    def __init__(self):
        self._seq = {}
        self.links = {}

    def apply(self, message):
        origin = message["origin"]
        if message["seq"] <= self._seq.get(origin, -1):
            return False
        self._seq[origin] = message["seq"]
        for link in message["links"]:
            self.links[(link["a"], link["b"])] = link
        return True

    def adjacency(self):
        """Scored adjacency ``{a: {b: cost}}`` from stored link states."""
        adj = {}
        for (a, b), link in self.links.items():
            adj.setdefault(a, {})
            if link.get("up", True) and link["cost"] < _INF:
                adj[a][b] = float(link["cost"])
        return adj
