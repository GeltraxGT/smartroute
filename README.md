# SmartRoute

**What if routing knew how the network actually feels right now?**

SmartRoute is a latency-aware routing protocol *simulation*: nodes probe path quality, gossip link-state with congestion signals, and route around failures and hotspots automatically — benchmarked against a static shortest-path (Dijkstra/BGP-style) baseline facing identical traffic, failures and congestion physics. Only routing knowledge and cadence differ.

![Demo](docs/screenshots/demo.png)
![Kill a link, watch rerouting](docs/screenshots/reroute.gif)

**Live demo:** https://geltraxgt.github.io/smartroute/ — click a link to kill it, toggle SmartRoute vs static, watch convergence.

## How it works

- **Probe + gossip:** `PROBE` messages measure links; `LINKSTATE` gossip floods scored costs with sequence dedupe (SmartRoute probes every 2 ticks, gossips on change + every 5; the static baseline recomputes base-latency Dijkstra every 30 ticks).
- **Scoring:** `cost = ewma_latency + 2.0·queue_delay + 400·loss_rate + 0.5·jitter` (EWMA α=0.3, down link = ∞). Dijkstra runs over scored costs, not just distance.
- **Loop prevention:** path-vector visited set, TTL=64, link-state seq dedupe, DUAL-style feasibility condition + hysteresis against flapping.
- Full RFC-style spec: [SPEC.md](SPEC.md) — message formats, scoring rationale, security considerations.

## Benchmark (seed 42, 36 nodes, 18 runs, `results/benchmark.json`)

Averages across grid / random / ring-of-clusters topologies:

| Scenario | Protocol | Mean latency | p95 latency | Delivery | Convergence |
|---|---|---:|---:|---:|---:|
| Steady | SmartRoute | 24.6 ms | 42.2 ms | 1.000 | — |
| Steady | static | 26.4 ms | 49.7 ms | 1.000 | — |
| Congestion hotspot | SmartRoute | **102.4 ms** | **343.7 ms** | **0.988** | — |
| Congestion hotspot | static | 155.1 ms | 676.4 ms | 0.735 | — |
| Link failures | SmartRoute | 25.8 ms | 45.4 ms | **0.999** | **9 ticks** |
| Link failures | static | 27.2 ms | 54.3 ms | 0.983 | 15 ticks |

Under congestion SmartRoute cuts mean latency 34%, p95 latency 49%, and delivers 98.8% vs 73.5%. Under failures it converges in 9 ticks vs 15 and loses almost nothing. In steady state the advantage is small (7% mean) — as it should be: there is little to route around.

Reproduce: `python3 -m smartroute bench --seed 42 --out results/benchmark.json`
Single run: `python3 -m smartroute sim --topology grid --protocol smartroute --scenario failures`

## Honest limits

- **Simulation, not a real network stack.** No sockets, no kernel, no wire compatibility with anything. The congestion model is stylised (queue grows with utilisation, buffer-overflow loss); scoring weights are chosen, not derived.
- The static baseline is a stated strawman (30-tick recompute, base latency only) — real BGP/OSPF/IS-IS and modern SD-WAN/QUIC multipath do much more. SmartRoute's ideas (probing, congestion-aware cost, fast gossip) exist in production systems; this is a small, readable model of them, not a claim of invention.
- Small scale (tens of nodes), deterministic seeded traffic, route flapping under hotspot load is real and reported (`route_changes`), not hidden.

## What it could become

Per-flow multipath splitting by score, learned scoring weights, adversarial-gossip resistance (signed link-state), a real UDP overlay prototype on localhost, and head-to-head against ECMP and shortest-path with faster reconvergence.

Crazy Concepts "Future Stack" — small production-theory prototypes of things that could change the stack. MIT licence.
