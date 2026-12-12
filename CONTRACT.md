# SmartRoute — binding contract

Simulation, not a real network stack. Python stdlib only. Deterministic given seed.

## Protocol design (all slices follow this)
- Link state per directed edge: base_latency_ms, queue_delay_ms (EWMA), loss_rate (EWMA), jitter_ms (EWMA), up/down, seq.
- Probe: `PROBE {src, dst, seq, sent_tick, path[]}`; gossip: `LINKSTATE {origin, seq, tick, links:[{a,b,cost,up}]}` flooded with seq dedupe.
- Scoring (lower better): `cost = ewma_latency + 2.0*queue_delay + 400*loss_rate + 0.5*jitter`.
  EWMA alpha=0.3. Down link cost = infinity.
- Routing: Dijkstra over *scored* costs (SmartRoute) vs Dijkstra over *base latency only, recomputed every 30 ticks* (static/BGP-style baseline).
- Loop prevention: path-vector visited set (packet dropped+counted if revisits node), TTL=64, link-state seq dedupe, feasibility: a next hop is only adopted if its advertised distance < current best distance via old successor OR link is direct (DUAL-style), preventing count-to-infinity.
- Probing/gossip cadence: SmartRoute probes every 2 ticks, gossip on change + every 5 ticks. Baseline reconverges every 30 ticks.
- Congestion model: each tick, link queue_delay grows with offered load/capacity, decays otherwise; packet latency = sum(base+queue) along path; loss if queue exceeds buffer.
- Failures: scenario schedule kills links at ticks; delivery ratio, mean/p95 latency of delivered packets, convergence = ticks from failure until delivery ratio over trailing 10 ticks >= 0.95 (or routes stable), measured identically for both protocols.

## Slice A (core) — `smartroute/topology.py`, `smartroute/protocol.py`, `smartroute/simulator.py`
- `topology.generate(kind, n, seed)` kinds: `grid`, `random`, `ring-of-clusters`; returns nodes {id:(x,y)}, links list of dicts {a,b,base_latency_ms,capacity}. Connected, undirected (two directed states).
- `protocol.link_cost(state)->float`, `protocol.ewma(old,sample,alpha=0.3)`, `protocol.dijkstra(nodes, adj_costs, src)->(dist,prev)`, `protocol.path_from(prev,src,dst)->list|None`, loop-freedom helpers.
- `simulator.run_scenario(topology, protocol_name, ticks, seed, failures, load_profile) -> dict` with keys: protocol, mean_latency_ms, p95_latency_ms, delivery_ratio, convergence_ticks (None if no failure), delivered, sent, dropped_loop, route_changes. protocol_name in {`smartroute`,`static`}. Same traffic/failures for both given same seed.
- Tests `tests/test_core.py`: scoring monotonicity, EWMA, Dijkstra correctness, loop freedom under failure, convergence finite, smartroute delivery >= static under failure scenario (seeded, must actually hold).

## Slice B (benchmark + CLI + SPEC) — `smartroute/benchmark.py`, `smartroute/cli.py`, `smartroute/__main__.py`, `bin/smartroute`, `SPEC.md`
- `benchmark.run_all(seed=42) -> dict` scenarios: steady, congestion hotspot, link failures x {grid,random,ring-of-clusters}; both protocols; JSON-serialisable.
- CLI: `python -m smartroute bench [--seed N] [--out results.json]`, `python -m smartroute sim --topology grid --protocol smartroute`; exit 0 ok, 2 bad args/scenario, 1 error.
- `SPEC.md` RFC-style: abstract, terminology, probe/gossip message formats (field tables), scoring function, loop prevention, failure handling, security considerations, honest limits.
- Tests `tests/test_benchmark.py`: run_all shape, determinism, CLI exit codes (mock/small).

## Slice C (web demo) — `web/index.html`, `web/smartroute.css`, `web/smartroute.js`
- Vanilla JS/canvas, no external resources. Animated network map: nodes/links, packets flowing along current best path, link colours by congestion, click a link (or Kill link button) to kill it and watch rerouting + convergence readout; toggle SmartRoute vs static baseline; loading state, keyboard accessible, reduced-motion respected.
- JS implements same scoring formula; standalone seeded topology in-page.
- Tests `tests/test_web_contract.py`: files exist, no external URLs, scoring constants present, kill/reroute hooks present.

## Integration (coordinator)
Run benchmark, ship `results/benchmark.json`, screenshots/GIF, full README with numbers vs baseline + honest limits, Pages verify.
