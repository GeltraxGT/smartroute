"""Tick-based SmartRoute vs static-baseline simulation.

Both protocols face *identical* physics: the same pre-generated traffic
(same seed => same packets), the same failure schedule, the same queue /
loss / latency model.  Only routing knowledge and cadence differ:

- ``smartroute``: probes every 2 ticks update per-link EWMA estimates
  (latency, queue, loss, jitter; a failed probe marks the link down).
  Link-state gossip floods on detected change (effective the next tick)
  and every 5 ticks; routes are Dijkstra over scored costs
  (see :mod:`smartroute.protocol`) from the gossiped snapshot.
- ``static``: Dijkstra over base latency only, recomputed every 30
  ticks from the topology as known at that moment (down links excluded
  only once a recompute observes them).  Between recomputes routes are
  frozen, however congested or broken the chosen links become.

Physics per tick: packets walk hop by hop along the current next-hop
table (path-vector visited set + TTL=64; revisiting a node drops the
packet and counts ``dropped_loop``).  Traversing a down link drops the
packet.  Packet latency is ``sum(base_latency + queue_delay)`` along the
path.  A link whose queue exceeds the buffer drops packets with
probability growing in the excess (deterministic per packet/link/tick,
so the same packet on the same link at the same tick has the same fate
under either protocol).  End of tick, each directed link's queue grows
when offered load exceeds capacity and decays otherwise.

Inputs
------
``topology``: the dict returned by ``topology.generate`` (a
``(nodes, links)`` tuple is also accepted).

``failures``: iterable of ``(tick, a, b)`` (link a-b goes down at
``tick``), ``(tick, a, b, up)`` with ``up=True`` to restore, or dicts
``{"tick": t, "a": a, "b": b, "up": bool}``.  ``None`` means none.

``load_profile``: ``None``/``"steady"`` for background traffic only;
``"congestion"``/``"hotspot"`` adds a hotspot flow between the
topology's diameter endpoints; or a dict with any of
``packets_per_tick``, ``kind`` (``"steady"``/``"hotspot"``),
``hotspot_pair`` ``(src, dst)``, ``hotspot_packets_per_tick``.
A plain number is taken as ``packets_per_tick``.

``convergence_ticks``: ticks from the first failure until the delivery
ratio over the trailing 10 ticks (window entirely at/after the failure)
is >= 0.95 *and* no route in the table still points over a down link
(routes have actually reconverged, not merely a low-impact failure
hiding inside the delivery window), measured identically for both
protocols; ``None`` if there was no failure.  If it never recovers
within the run, the censored horizon ``ticks - first_failure_tick`` is
returned.
"""

from __future__ import annotations

import hashlib
import random

from . import protocol as _proto

PROBE_INTERVAL = 2
GOSSIP_INTERVAL = 5
STATIC_INTERVAL = 30
QUEUE_CAP_MS = 120.0
BUFFER_MS = 60.0
MAX_LOSS = 0.2
_GOSSIP_CHANGE_RATIO = 0.5  # relative scored-cost change that triggers gossip
_HYSTERESIS = 0.92  # new next hop must beat old successor's cost by >8%

_INF = float("inf")


def _parse_topology(topology):
    if isinstance(topology, dict):
        nodes, links = topology["nodes"], topology["links"]
    else:
        nodes, links = topology
    node_ids = sorted(nodes.keys()) if isinstance(nodes, dict) else sorted(nodes)
    norm_links = []
    for link in links:
        a, b = link["a"], link["b"]
        if a > b:
            a, b = b, a
        norm_links.append({
            "a": a, "b": b,
            "base_latency_ms": float(link["base_latency_ms"]),
            "capacity": float(link.get("capacity", 5.0)),
        })
    return node_ids, norm_links


def _parse_failures(failures):
    events = []
    if not failures:
        return events
    if isinstance(failures, dict):
        items = []
        for tick, pairs in failures.items():
            for pair in pairs:
                items.append((tick, pair[0], pair[1]))
        failures = items
    for item in failures:
        if isinstance(item, dict):
            tick = item["tick"]
            if "link" in item:
                a, b = item["link"]
            else:
                a, b = item["a"], item["b"]
            up = item.get("up", False)
        else:
            tick, a, b = item[0], item[1], item[2]
            up = item[3] if len(item) > 3 else False
        if a > b:
            a, b = b, a
        events.append((int(tick), a, b, bool(up)))
    return sorted(events)


def _parse_load(load_profile, node_ids, links):
    n = len(node_ids)
    cfg = {"packets_per_tick": max(6, min(30, n)),
           "hotspot_pair": None, "hotspot_packets_per_tick": 0}
    if load_profile is None:
        return cfg
    if isinstance(load_profile, (int, float)):
        cfg["packets_per_tick"] = int(load_profile)
        return cfg
    if isinstance(load_profile, str):
        load_profile = {"kind": load_profile}
    if not isinstance(load_profile, dict):
        raise ValueError("unsupported load_profile %r" % (load_profile,))
    if "packets_per_tick" in load_profile:
        cfg["packets_per_tick"] = int(load_profile["packets_per_tick"])
    kind = load_profile.get("kind", load_profile.get("type", "steady"))
    pair = load_profile.get("hotspot_pair")
    if pair is None and "hotspot_src" in load_profile:
        pair = (load_profile["hotspot_src"], load_profile["hotspot_dst"])
    extra = load_profile.get(
        "hotspot_packets_per_tick",
        load_profile.get("extra_per_tick", load_profile.get("hotspot_rate")))
    if kind in ("congestion", "hotspot") or pair is not None or extra:
        if pair is None:
            pair = _diameter_pair(node_ids, links)
        cfg["hotspot_pair"] = (pair[0], pair[1])
        cfg["hotspot_packets_per_tick"] = (
            int(extra) if extra else max(8, n // 2))
    elif kind not in ("steady", "background", "normal"):
        raise ValueError("unknown load_profile kind %r" % (kind,))
    return cfg


def _diameter_pair(node_ids, links):
    adj = {node: {} for node in node_ids}
    for link in links:
        adj[link["a"]][link["b"]] = link["base_latency_ms"]
        adj[link["b"]][link["a"]] = link["base_latency_ms"]

    def farthest(src):
        dist, _ = _proto.dijkstra(node_ids, adj, src)
        return max(node_ids, key=lambda node: (dist[node], -node))

    a = farthest(node_ids[0])
    return a, farthest(a)


def _loss_probability(queue_ms):
    if queue_ms <= BUFFER_MS:
        return 0.0
    return min(MAX_LOSS, (queue_ms - BUFFER_MS) / 300.0)


def _packet_lost(seed, tick, packet_id, a, b, probability):
    if probability <= 0.0:
        return False
    digest = hashlib.sha256(
        ("%s:%d:%d:%s-%s" % (seed, tick, packet_id, a, b)).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64 < probability


def run_scenario(topology, protocol_name="smartroute", ticks=200, seed=42,
                 failures=None, load_profile=None):
    """Run one scenario; returns the contract metrics dict.

    Keys: ``protocol``, ``mean_latency_ms``, ``p95_latency_ms``,
    ``delivery_ratio``, ``convergence_ticks``, ``delivered``, ``sent``,
    ``dropped_loop``, ``route_changes``.  Deterministic given ``seed``;
    the same seed gives both protocols identical traffic and failures.
    """
    if protocol_name not in ("smartroute", "static"):
        raise ValueError("protocol_name must be 'smartroute' or 'static', "
                         "got %r" % (protocol_name,))
    ticks = int(ticks)
    if ticks < 1:
        raise ValueError("ticks must be >= 1, got %r" % (ticks,))
    node_ids, links = _parse_topology(topology)
    if len(node_ids) < 2:
        raise ValueError("topology needs at least 2 nodes")
    events = _parse_failures(failures)
    load = _parse_load(load_profile, node_ids, links)
    smart = protocol_name == "smartroute"

    # True directed link state (the physics both protocols face).
    true = {}
    for link in links:
        for a, b in ((link["a"], link["b"]), (link["b"], link["a"])):
            true[(a, b)] = {
                "base": link["base_latency_ms"],
                "capacity": link["capacity"],
                "queue": 0.0, "jitter": 0.0, "up": True,
            }
    # SmartRoute's probed estimates; static's known-up snapshot.
    estimate = {edge: {"ewma_latency_ms": st["base"], "queue_delay_ms": 0.0,
                       "loss_rate": 0.0, "jitter_ms": 0.0, "up": True}
                for edge, st in true.items()}
    known_up = {edge: True for edge in true}
    last_gossiped_cost = {edge: _proto.link_cost(est)
                          for edge, est in estimate.items()}

    # Pre-generate identical traffic for either protocol.
    rng = random.Random("smartroute-traffic:%s" % (seed,))
    traffic = []
    packet_id = 0
    for _tick in range(ticks):
        packets = []
        for _ in range(load["packets_per_tick"]):
            src = rng.choice(node_ids)
            dst = rng.choice(node_ids)
            while dst == src:
                dst = rng.choice(node_ids)
            packets.append((packet_id, src, dst))
            packet_id += 1
        if load["hotspot_pair"] is not None:
            src, dst = load["hotspot_pair"]
            for _ in range(load["hotspot_packets_per_tick"]):
                packets.append((packet_id, src, dst))
                packet_id += 1
        traffic.append(packets)

    events_by_tick = {}
    for tick, a, b, up in events:
        events_by_tick.setdefault(tick, []).append((a, b, up))
    first_failure = min((tick for tick, _a, _b, up in events if not up),
                        default=None)

    next_hop = {src: {} for src in node_ids}
    dist_table = {src: {} for src in node_ids}
    route_changes = 0

    def recompute(adj):
        """All-pairs next hops from adjacency snapshot ``adj``.

        A changed next hop is adopted only if it passes the DUAL-style
        feasibility check (advertised distance < previous best distance,
        or direct), unless the old successor link is known down or there
        was no old route; otherwise the old successor is kept for this
        cycle.  Returns the number of next-hop changes.
        """
        nonlocal next_hop, dist_table
        all_dist, all_prev = {}, {}
        for src in node_ids:
            dist, prev = _proto.dijkstra(node_ids, adj, src)
            all_dist[src], all_prev[src] = dist, prev
        changes = 0
        new_next, new_dist = {}, {}
        for src in node_ids:
            new_next[src], new_dist[src] = {}, {}
            for dst in node_ids:
                if dst == src:
                    continue
                path = _proto.path_from(all_prev[src], src, dst)
                candidate = path[1] if path and len(path) > 1 else None
                old = next_hop[src].get(dst)
                old_dist = dist_table[src].get(dst, _INF)
                chosen, chosen_dist = candidate, all_dist[src][dst]
                if (candidate is not None and old is not None
                        and candidate != old
                        and adj.get(src, {}).get(old) is not None):
                    old_path = _proto.path_from(all_prev[old], old, dst)
                    if old_path is not None and src not in old_path:
                        cost_via_old = adj[src][old] + all_dist[old][dst]
                        # Adopt only if DUAL-feasible and a clear
                        # (>8%) improvement over the old successor's
                        # current cost; otherwise keep the successor
                        # this cycle (damps route flapping/herding).
                        if not (_proto.feasible_next_hop(
                                old_dist, all_dist[candidate][dst],
                                is_direct=(candidate == dst))
                                and all_dist[src][dst]
                                < _HYSTERESIS * cost_via_old):
                            chosen = old
                            chosen_dist = cost_via_old
                if old is not None and chosen != old:
                    changes += 1
                new_next[src][dst] = chosen
                new_dist[src][dst] = chosen_dist
        next_hop, dist_table = new_next, new_dist
        return changes

    def smart_adjacency():
        adj = {node: {} for node in node_ids}
        for (a, b), est in estimate.items():
            cost = _proto.link_cost(est)
            if cost < _INF:
                adj[a][b] = cost
        return adj

    def static_adjacency():
        adj = {node: {} for node in node_ids}
        for (a, b), st in true.items():
            if known_up[(a, b)]:
                adj[a][b] = st["base"]
        return adj

    sent = delivered = dropped_loop = 0
    latencies = []
    per_tick = []  # (sent, delivered)
    routes_clean = []  # per tick: no next hop over a down link
    pending_gossip_since = None

    for tick in range(ticks):
        # Control-plane snapshots observe state up to the previous tick,
        # so a failure landing exactly on a recompute/gossip tick still
        # costs at least one tick of stale routing.
        pre_event_up = {edge: st["up"] for edge, st in true.items()}
        for a, b, up in events_by_tick.get(tick, ()):
            if (a, b) in true:
                true[(a, b)]["up"] = up
                true[(b, a)]["up"] = up

        if smart:
            if tick == 0:
                recompute(smart_adjacency())
            else:
                # Periodic gossip, plus on-change gossip whose flood
                # lands the tick after the detecting probe.
                if tick % GOSSIP_INTERVAL == 0 or (
                        pending_gossip_since is not None
                        and tick > pending_gossip_since):
                    route_changes += recompute(smart_adjacency())
                    last_gossiped_cost = {
                        edge: _proto.link_cost(est)
                        for edge, est in estimate.items()}
                    pending_gossip_since = None
        else:
            if tick % STATIC_INTERVAL == 0:
                known_up = pre_event_up
                route_changes += recompute(static_adjacency())

        # Forward this tick's packets over the frozen route snapshot.
        tick_sent = tick_delivered = 0
        offered = {edge: 0 for edge in true}
        for pid, src, dst in traffic[tick]:
            sent += 1
            tick_sent += 1
            node, visited, latency, hops = src, [src], 0.0, 0
            while node != dst:
                if hops >= _proto.TTL:
                    dropped_loop += 1
                    break
                hop = next_hop[node].get(dst)
                if hop is None:
                    break  # no route known: dropped
                if not _proto.path_vector_ok(visited, hop):
                    dropped_loop += 1
                    break
                st = true.get((node, hop))
                if st is None or not st["up"]:
                    break  # stale route onto a down link: dropped
                offered[(node, hop)] += 1
                if _packet_lost(seed, tick, pid, node, hop,
                                _loss_probability(st["queue"])):
                    break  # buffer-overflow loss
                latency += st["base"] + st["queue"]
                visited.append(hop)
                node = hop
                hops += 1
            else:
                delivered += 1
                tick_delivered += 1
                latencies.append(latency)
            # while/else: else runs only when node == dst (delivered);
            # a break above means dropped, already accounted in sent.
        per_tick.append((tick_sent, tick_delivered))
        routes_clean.append(all(
            hop is None or true[(src, hop)]["up"]
            for src in node_ids for hop in next_hop[src].values()))

        # Queue dynamics: grow under overload, decay otherwise.
        for edge, st in true.items():
            old_queue = st["queue"]
            if not st["up"]:
                st["queue"] = 0.0
            else:
                utilisation = offered[edge] / st["capacity"]
                if utilisation > 1.0:
                    st["queue"] = min(QUEUE_CAP_MS,
                                      old_queue + (utilisation - 1.0) * 10.0)
                else:
                    st["queue"] = old_queue * (0.5 + 0.35 * utilisation)
            st["jitter"] = abs(st["queue"] - old_queue) * 0.5

        # Probes at the end of even ticks sample true link state into
        # EWMA estimates; a detected change gossips effective next tick.
        if smart and tick % PROBE_INTERVAL == 0:
            for edge, st in true.items():
                est = estimate[edge]
                if not st["up"]:
                    if est["up"]:
                        est["up"] = False
                        if pending_gossip_since is None:
                            pending_gossip_since = tick
                    continue
                if not est["up"]:
                    est["up"] = True
                    if pending_gossip_since is None:
                        pending_gossip_since = tick
                est["ewma_latency_ms"] = _proto.ewma(
                    est["ewma_latency_ms"], st["base"] + st["queue"])
                est["queue_delay_ms"] = _proto.ewma(
                    est["queue_delay_ms"], st["queue"])
                est["loss_rate"] = _proto.ewma(
                    est["loss_rate"], _loss_probability(st["queue"]))
                est["jitter_ms"] = _proto.ewma(
                    est["jitter_ms"], st["jitter"])
                cost = _proto.link_cost(est)
                old_cost = last_gossiped_cost[edge]
                if old_cost > 0 and abs(cost - old_cost) / old_cost \
                        > _GOSSIP_CHANGE_RATIO:
                    if pending_gossip_since is None:
                        pending_gossip_since = tick

    latencies.sort()
    if latencies:
        mean_latency = sum(latencies) / len(latencies)
        rank = max(1, -(-95 * len(latencies) // 100))  # ceil(0.95 * n)
        p95_latency = latencies[rank - 1]
    else:
        mean_latency = p95_latency = 0.0

    convergence = None
    if first_failure is not None:
        convergence = ticks - first_failure  # censored horizon
        for tick in range(first_failure, ticks):
            if tick - first_failure < 9 and tick != ticks - 1:
                continue
            window = per_tick[max(first_failure, tick - 9):tick + 1]
            w_sent = sum(s for s, _d in window)
            w_delivered = sum(d for _s, d in window)
            if w_sent and w_delivered / w_sent >= 0.95 \
                    and routes_clean[tick]:
                convergence = tick - first_failure
                break

    return {
        "protocol": protocol_name,
        "mean_latency_ms": round(mean_latency, 3),
        "p95_latency_ms": round(p95_latency, 3),
        "delivery_ratio": round(delivered / sent, 6) if sent else 0.0,
        "convergence_ticks": convergence,
        "delivered": delivered,
        "sent": sent,
        "dropped_loop": dropped_loop,
        "route_changes": route_changes,
    }

