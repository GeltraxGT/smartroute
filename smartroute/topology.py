"""Deterministic topology generation for SmartRoute.

``generate(kind, n, seed)`` returns exactly::

    {"nodes": {id: (x, y), ...},
     "links": [{"a": a, "b": b, "base_latency_ms": float, "capacity": float},
               ...]}

Node ids are ints ``0 .. n-1``.  Links are undirected (``a < b``, no
duplicates, no self-loops); the simulator expands each into two directed
link states.  ``capacity`` is in packets per tick.  Every generated
topology is connected.  Same ``(kind, n, seed)`` always yields the same
topology.
"""

from __future__ import annotations

import math
import random

KINDS = ("grid", "random", "ring-of-clusters")


def _link(a, b, base_latency_ms, capacity):
    if a > b:
        a, b = b, a
    return {
        "a": a,
        "b": b,
        "base_latency_ms": round(float(base_latency_ms), 3),
        "capacity": round(float(capacity), 3),
    }


def _dedupe(links):
    seen = {}
    for link in links:
        if link["a"] == link["b"]:
            continue
        seen.setdefault((link["a"], link["b"]), link)
    return [seen[key] for key in sorted(seen)]


def _dist(p, q):
    return math.hypot(p[0] - q[0], p[1] - q[1])


def _grid(n, rng):
    cols = math.ceil(math.sqrt(n))
    nodes = {}
    for i in range(n):
        row, col = divmod(i, cols)
        nodes[i] = (float(col * 10), float(row * 10))
    links = []
    for i in range(n):
        row, col = divmod(i, cols)
        if col + 1 < cols and i + 1 < n:
            links.append(_link(i, i + 1, 4.0 + rng.uniform(0.0, 4.0),
                               rng.uniform(4.0, 7.0)))
        if i + cols < n:
            links.append(_link(i, i + cols, 4.0 + rng.uniform(0.0, 4.0),
                               rng.uniform(4.0, 7.0)))
    return nodes, links


def _random(n, rng):
    nodes = {i: (rng.uniform(0.0, 100.0), rng.uniform(0.0, 100.0))
             for i in range(n)}
    links = []

    def add(a, b):
        d = _dist(nodes[a], nodes[b])
        links.append(_link(a, b, 2.0 + 0.25 * d + rng.uniform(0.0, 2.0),
                           rng.uniform(4.0, 7.0)))

    # Random spanning tree first: connectivity by construction.
    for i in range(1, n):
        add(i, rng.randrange(i))
    # Extra edges to each node's nearest neighbours for path diversity.
    for i in range(n):
        nearest = sorted((j for j in range(n) if j != i),
                         key=lambda j: (_dist(nodes[i], nodes[j]), j))
        for j in nearest[:3]:
            add(i, j)
    return nodes, links


def _ring_of_clusters(n, rng):
    n_clusters = max(2, min(6, n // 5)) if n >= 4 else 1
    # Balanced cluster sizes, node ids assigned cluster by cluster.
    sizes = [n // n_clusters + (1 if c < n % n_clusters else 0)
             for c in range(n_clusters)]
    clusters = []
    nodes = {}
    next_id = 0
    for c, size in enumerate(sizes):
        angle = 2.0 * math.pi * c / n_clusters
        cx, cy = 50.0 + 38.0 * math.cos(angle), 50.0 + 38.0 * math.sin(angle)
        members = []
        for _ in range(size):
            nodes[next_id] = (cx + rng.uniform(-8.0, 8.0),
                              cy + rng.uniform(-8.0, 8.0))
            members.append(next_id)
            next_id += 1
        clusters.append(members)

    links = []

    def add(a, b, lo, hi):
        links.append(_link(a, b, rng.uniform(lo, hi), rng.uniform(4.0, 7.0)))

    for members in clusters:
        if len(members) == 1:
            continue
        # Intra-cluster ring plus spokes to the first member.
        for i, a in enumerate(members):
            add(a, members[(i + 1) % len(members)], 2.0, 6.0)
        for a in members[2:]:
            add(members[0], a, 2.0, 6.0)
    if n_clusters > 1:
        # Two independent inter-cluster links per adjacent pair, so a
        # single link failure never partitions the ring.
        for c in range(n_clusters):
            here = clusters[c]
            nxt = clusters[(c + 1) % n_clusters]
            add(here[0], nxt[0], 10.0, 18.0)
            add(here[-1], nxt[-1], 10.0, 18.0)
    return nodes, links


_GENERATORS = {
    "grid": _grid,
    "random": _random,
    "ring-of-clusters": _ring_of_clusters,
}


def generate(kind, n, seed=42):
    """Generate a connected topology of ``n`` nodes.

    ``kind`` is one of ``"grid"``, ``"random"``, ``"ring-of-clusters"``.
    Returns ``{"nodes": {id: (x, y)}, "links": [link, ...]}`` where each
    link is ``{"a", "b", "base_latency_ms", "capacity"}`` with ``a < b``.
    Deterministic given ``seed``.
    """
    if kind not in _GENERATORS:
        raise ValueError(
            "unknown topology kind %r (expected one of %s)"
            % (kind, ", ".join(KINDS)))
    n = int(n)
    if n < 1:
        raise ValueError("n must be >= 1, got %r" % (n,))
    rng = random.Random("smartroute-topology:%s:%d:%s" % (kind, n, seed))
    nodes, links = _GENERATORS[kind](n, rng)
    return {"nodes": nodes, "links": _dedupe(links)}
