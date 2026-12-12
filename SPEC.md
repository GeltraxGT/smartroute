# SmartRoute Protocol Specification

```
Network Working Group                                          SmartRoute
Request for Comments: XXXX                              Category: Experimental
                                                              December 2026

        SmartRoute: A Latency-Aware Routing Protocol (Simulation)
```

## Status of This Memo

This memo defines an experimental protocol for simulation and study. It
does not specify an Internet standard of any kind. Distribution of this
memo is unlimited.

SmartRoute is a **simulation**, implemented in Python (standard library
only) in this repository. It is not a real network stack: there are no
sockets, no wire encoding, and no interoperability with any deployed
routing protocol. Section 11 states the limits plainly.

## Abstract

SmartRoute is a latency-aware routing protocol that scores each directed
link by a weighted combination of exponentially-weighted moving averages
(EWMAs) of latency, queue delay, loss rate, and jitter, and routes with
Dijkstra's algorithm over those scored costs. Nodes learn link state by
active probing and by flooding link-state advertisements with sequence
number deduplication. Loop freedom is defended in depth: a path-vector
visited set, a time-to-live (TTL) bound, sequence-number deduplication,
and a DUAL-style feasibility condition on successor adoption. This
document specifies the message formats, the scoring function, the
routing and loop-prevention rules, congestion and failure handling, and
the benchmark methodology used to compare SmartRoute against a static,
base-latency-only baseline in the spirit of BGP-style reconvergence.

## Table of Contents

1. Introduction
2. Terminology
3. Architecture
4. Link State
5. Message Formats
6. Scoring Function
7. Routing and Loop Prevention
8. Congestion Handling
9. Failure Handling and Convergence
10. Security Considerations
11. Honest Limits
12. IANA Considerations
13. References

## 1. Introduction

Conventional interior routing (OSPF, IS-IS) and inter-domain routing
(BGP) optimise for administratively assigned costs or policy, not for
measured latency. A link that is topologically short but congested,
lossy, or jittery will keep attracting traffic until an operator or a
slow reconvergence timer intervenes.

SmartRoute asks a narrower question: if every node continuously measures
its links and gossips what it learns, how much better — in delivered
latency and delivery ratio — does routing get under congestion and link
failure, compared with a baseline that routes on base latency alone and
reconverges every 30 ticks? The protocol below is the smallest design
that makes that question answerable in simulation, and the benchmark
harness (`smartroute/benchmark.py`) is how the answer is measured.

Design goals, in order:

1. **Determinism.** Given a seed, every run is reproducible bit for bit.
   Comparisons between protocols are meaningless otherwise.
2. **Fair comparison.** SmartRoute and the baseline see identical
   topologies, traffic, and failure schedules for a given seed.
3. **Loop freedom under failure**, even while link-state information is
   stale or inconsistent between nodes.
4. **Simplicity.** One scoring function, one shortest-path algorithm,
   two message types.

Non-goals: policy routing, traffic engineering across administrative
domains, multipath load balancing, and any claim about real networks.

## 2. Terminology

The key words **MUST**, **MUST NOT**, **REQUIRED**, **SHALL**, **SHALL
NOT**, **SHOULD**, **SHOULD NOT**, **RECOMMENDED**, **MAY**, and
**OPTIONAL** in this document are to be interpreted as described in
RFC 2119. They constrain the simulation's behaviour so that independent
implementations produce comparable numbers; they impose no obligation on
any real network.

- **Node** — a simulated router, identified by a small integer id.
- **Link** — an undirected connection between two nodes. Each direction
  carries its own link state (Section 4); congestion and loss are
  directional phenomena.
- **Base latency** — the link's unloaded one-way latency in
  milliseconds, fixed at topology generation.
- **Capacity** — the link's offered-load capacity, in packets per tick.
- **Tick** — the simulation's discrete time step. All cadences in this
  document are expressed in ticks.
- **Probe** — an active measurement packet (Section 5.1).
- **Gossip / link-state advertisement (LSA)** — a flooded `LINKSTATE`
  message (Section 5.2).
- **Score / cost** — the scalar a link contributes to path cost
  (Section 6). Lower is better.
- **Successor** — a node's currently adopted next hop toward a
  destination.
- **Feasible successor** — a candidate next hop satisfying the
  feasibility condition of Section 7.4.
- **Static baseline** — the comparison protocol: Dijkstra over base
  latency only, recomputed every 30 ticks. "Static" refers to its cost
  inputs, not to frozen routes; it does reconverge, just slowly and
  blind to congestion.
- **Convergence** — after a failure, the number of ticks until the
  delivery ratio over the trailing 10 ticks reaches at least 0.95, or
  routes are stable, whichever the simulator observes first
  (Section 9).

## 3. Architecture

Each node maintains:

- a **link-state table**: per directed edge, the state of Section 4,
  learned from its own probes and from flooded `LINKSTATE` messages;
- a **routing table**: for each destination, the current successor,
  computed by Dijkstra over scored costs (Section 7.1);
- a **sequence cache**: the highest `LINKSTATE` sequence number seen per
  origin, for deduplication (Section 7.3).

The control loop runs on fixed cadences:

| Activity                  | SmartRoute            | Static baseline   |
|---------------------------|-----------------------|-------------------|
| Probing                   | every 2 ticks         | —                 |
| Link-state gossip         | on change + every 5 ticks | —             |
| Route recomputation       | on link-state change  | every 30 ticks    |
| Cost inputs               | scored (Section 6)    | base latency only |

Topologies are generated by `topology.generate(kind, n, seed)` with
`kind` in {`grid`, `random`, `ring-of-clusters`}. Every generated
topology is connected. A topology is a set of nodes `{id: (x, y)}` and a
list of links `{a, b, base_latency_ms, capacity}`; coordinates exist for
visualisation and for distance-based base latencies, and carry no
routing semantics.

## 4. Link State

State is kept per **directed** edge `a -> b`:

| Field            | Type  | Meaning                                            |
|------------------|-------|----------------------------------------------------|
| `base_latency_ms`| float | Unloaded one-way latency; fixed at generation.     |
| `queue_delay_ms` | float | EWMA of queueing delay observed on this edge.      |
| `loss_rate`      | float | EWMA of loss probability, in [0, 1].               |
| `jitter_ms`      | float | EWMA of latency variation (mean absolute deviation).|
| `up`             | bool  | Whether the edge is currently usable.              |
| `seq`            | int   | Sequence number of the last update to this state.  |

EWMA fields are updated with smoothing factor **alpha = 0.3**
(Section 6). A down edge has infinite cost and MUST NOT be selected as
a next hop.

## 5. Message Formats

Messages are simulated as structured values, not serialised bytes; the
field tables below are the format. Field order is presentation only.

### 5.1 PROBE

Sent by a node to measure the path to a destination. Probes are how
queue delay, loss, and jitter samples are obtained.

```
PROBE { src, dst, seq, sent_tick, path[] }
```

| Field       | Type       | Meaning                                             |
|-------------|------------|-----------------------------------------------------|
| `src`       | node id    | Originating node.                                   |
| `dst`       | node id    | Destination being measured.                         |
| `seq`       | int        | Per-source probe sequence number, strictly increasing. |
| `sent_tick` | int        | Tick at which the probe was sent.                   |
| `path`      | list of node ids | Path vector: nodes visited so far, in order.  |

Rules:

- A node forwarding a probe MUST append its own id to `path`.
- If a probe arrives at a node already present in `path`, it MUST be
  dropped and counted as a loop drop (`dropped_loop`). This is the
  path-vector loop defence of Section 7.2, and it applies to data
  packets identically.
- Probe replies (or, in simulation, the recorded traversal) yield the
  latency/loss samples that feed the EWMA fields of Section 4.
- SmartRoute nodes originate probes every 2 ticks.

### 5.2 LINKSTATE

Flooded advertisement of one origin node's view of its incident links.

```
LINKSTATE { origin, seq, tick, links: [ { a, b, cost, up }, ... ] }
```

| Field    | Type | Meaning                                                  |
|----------|------|----------------------------------------------------------|
| `origin` | node id | Node that originated this advertisement.              |
| `seq`    | int  | Per-origin sequence number, strictly increasing.         |
| `tick`   | int  | Tick at which the advertisement was originated.          |
| `links`  | list | Advertised directed edges, see below.                    |

Each entry in `links`:

| Field  | Type    | Meaning                                               |
|--------|---------|-------------------------------------------------------|
| `a`    | node id | Tail of the directed edge.                            |
| `b`    | node id | Head of the directed edge.                            |
| `cost` | float   | Scored cost per Section 6; infinite if the edge is down. |
| `up`   | bool    | Whether the edge is usable.                           |

Rules:

- A node MUST originate a `LINKSTATE` when any of its incident link
  states changes materially (including up/down transitions), and
  SHOULD re-originate every 5 ticks regardless, so that a lost flood
  self-heals.
- A receiving node MUST compare `seq` against its sequence cache for
  `origin`: an advertisement with `seq` less than or equal to the
  cached value is stale or a duplicate and MUST be discarded without
  forwarding. A newer advertisement MUST be installed, cached, and
  flooded onward to neighbours except the one it arrived from.
- Advertised `cost` is the origin's scored cost at origination time.
  Receivers MUST NOT recompute another node's advertised cost from
  their own measurements; mixing measurement domains breaks the
  feasibility reasoning of Section 7.4.

## 6. Scoring Function

The cost of a directed edge with state `s` is:

```
cost(s) = ewma_latency + 2.0 * queue_delay + 400 * loss_rate + 0.5 * jitter
```

where every term is in milliseconds (loss rate is a probability, scaled
by 400 ms so that 2.5% loss costs as much as 10 ms of latency), and:

- `ewma_latency` is the EWMA of measured one-way latency, initialised
  to `base_latency_ms`;
- `queue_delay`, `loss_rate`, and `jitter` are the EWMA fields of
  Section 4;
- a down edge has `cost = infinity`.

EWMA update, with **alpha = 0.3**:

```
ewma_new = (1 - alpha) * ewma_old + alpha * sample
```

Weight rationale: queue delay is doubled because it is the term routing
can actually relieve by moving traffic, and because it predicts near
future latency better than past latency does. Loss is weighted heavily
because a lost packet costs a retransmission, not a delay. Jitter is
weighted at half because it matters to interactive traffic but should
not dominate path choice. These weights are a stated, testable choice,
not a derived optimum; the benchmark exists partly so they can be
challenged with numbers.

The scoring function is monotone in every input: worsening any of
latency, queue delay, loss, or jitter never improves a link's cost.
Implementations MUST preserve monotonicity (it is unit-tested), since
non-monotone scoring can oscillate routes.

The static baseline does not score: its edge cost is `base_latency_ms`
alone, and a down edge is infinite.

## 7. Routing and Loop Prevention

### 7.1 Shortest paths

Routes are computed with Dijkstra's algorithm over scored costs
(SmartRoute) or base latencies (baseline), from the computing node to
all destinations, yielding distances and predecessors from which paths
and successors are derived. Ties SHOULD be broken deterministically
(e.g. by node id) so runs are reproducible.

### 7.2 Path vector and TTL

Every packet (probe or data) carries the path vector of nodes it has
visited and a TTL initialised to **64**, decremented at each hop.

- A packet arriving at a node already in its path vector MUST be
  dropped and counted in `dropped_loop`.
- A packet whose TTL reaches zero MUST be dropped (and counted as
  undelivered; if the drop is due to a loop it is also a loop drop).

These two rules bound the damage of any transient forwarding loop to at
most 64 hops and make loops observable in the metrics rather than
silent.

### 7.3 Sequence deduplication

`LINKSTATE` flooding is deduplicated by `(origin, seq)` as specified in
Section 5.2. This prevents flood storms, bounds gossip traffic to one
forwarding per node per advertisement, and ensures a node never rolls
its link-state table back to a staler view.

### 7.4 Feasibility condition (DUAL-style)

Dijkstra over a globally consistent link-state table is loop-free, but
during convergence nodes hold *different* tables, and naive successor
adoption can count to infinity. SmartRoute therefore adopts a new
successor for a destination only if at least one of the following
holds, in the style of EIGRP's Diffusing Update Algorithm (DUAL):

1. the candidate next hop's advertised distance to the destination is
   **strictly less than** the node's current best distance via its old
   successor (the candidate is provably closer, so forwarding to it
   cannot loop back); or
2. the candidate is directly connected (the link is local and its
   state is measured, not advertised).

If no candidate satisfies the condition, the node MUST retain its old
successor (or mark the destination unreachable if the old successor's
link is down) until fresher link state arrives. This trades a small
amount of convergence speed for a hard guarantee against count-to-
infinity.

## 8. Congestion Handling

Congestion is modelled per directed edge, per tick:

- Queue delay grows with offered load relative to capacity and decays
  toward zero when offered load falls below capacity.
- A packet's latency is the sum of `base_latency + queue_delay` over
  the edges it traverses.
- A packet is lost if the queue it joins exceeds the edge's buffer.

SmartRoute's response to congestion is indirect but continuous: rising
queue delay raises scored cost (Section 6, weight 2.0), gossip spreads
the news within a few ticks, and Dijkstra shifts subsequent packets to
cheaper paths, relieving the hotspot. EWMA smoothing (alpha = 0.3) is
the damping that keeps this feedback loop from oscillating every tick;
route changes are counted (`route_changes`) precisely so oscillation is
visible in benchmark output rather than assumed away.

The baseline, routing on base latency, cannot see congestion at all:
its routes through a hotspot persist until the 30-tick reconvergence,
and even then are recomputed from the same congestion-blind inputs.

## 9. Failure Handling and Convergence

Failure scenarios kill links on a schedule: at specified ticks, a
specified number of links go down (chosen deterministically from the
run seed, identically for both protocols). A killed link's directed
edges are marked down, cost infinity, in both directions.

On detecting a failure (directly, or via a flooded `LINKSTATE` with
`up = false`), a SmartRoute node recomputes routes subject to the
feasibility condition of Section 7.4. The baseline notices only at its
next 30-tick reconvergence.

**Convergence time** is measured identically for both protocols: ticks
from the failure until the delivery ratio over the trailing 10 ticks is
at least 0.95, or routes are stable. If a scenario has no failure,
`convergence_ticks` is null. If delivery never recovers (e.g. the
topology is partitioned), convergence is reported as the full remaining
run or null according to the simulator's contract — never silently as
zero.

Reported metrics per run: `mean_latency_ms` and `p95_latency_ms` over
delivered packets, `delivery_ratio`, `convergence_ticks`, `delivered`,
`sent`, `dropped_loop`, and `route_changes`.

## 10. Security Considerations

SmartRoute as specified has **no security mechanisms**, and in a real
network that would be disqualifying:

- `LINKSTATE` advertisements are unauthenticated. A malicious or buggy
  node could advertise zero-cost links and attract (blackhole) all
  traffic, or advertise a victim's links as down and partition it.
  A real deployment would require origin authentication (e.g. signed
  advertisements) and plausibility checks on advertised costs.
- Probes are unauthenticated and unrate-limited; they could be spoofed
  to poison EWMA state, or amplified. A real deployment would need
  probe authentication and rate limiting.
- The path vector reveals the route a packet took, which leaks topology
  information to any observer.
- Sequence numbers are unauthenticated, so a forged high `seq` could
  suppress legitimate advertisements via the deduplication cache.

Within this repository's simulation these are non-issues — there is no
adversary and no wire — but no part of this design should be lifted
into a real stack without addressing them.

## 11. Honest Limits

- **Simulation only.** No sockets, no serialisation, no real links, no
  real traffic. Numbers produced by the benchmark compare two simulated
  protocols under a stated congestion model; they say nothing directly
  about any production network.
- **The congestion model is stylised.** Queue delay as a smooth function
  of offered load/capacity, loss on buffer overflow, and latency as a
  sum over edges ignore burstiness, TCP feedback, packet sizes, and
  head-of-line blocking. Real congestion control (the endpoints') and
  routing (the network) interact; here only routing adapts.
- **The baseline is a strawman by design.** "Dijkstra on base latency,
  reconverge every 30 ticks" is BGP-*style* only in its slowness and
  blindness to measured latency. Real BGP carries policy, communities,
  and decades of operational tuning; real OSPF/IS-IS costs are often
  set from measured link properties. Beating this baseline is evidence
  that latency-aware scoring helps *in this model*, not that SmartRoute
  beats deployed routing.
- **Scale is small.** Benchmarks run tens of nodes for hundreds of
  ticks. Gossip flooding is O(edges) per advertisement; nothing here
  speaks to thousands of nodes, where flooding cost and EWMA staleness
  would dominate.
- **Weights are chosen, not derived.** The 2.0 / 400 / 0.5 coefficients
  and alpha = 0.3 are reasonable defaults, not optima. Different
  traffic mixes would want different weights.
- **No multipath, no QoS classes, no policy.** One successor per
  destination; all packets scored alike.
- **Determinism is a modelling choice.** Seeded randomness makes runs
  comparable and debuggable; real networks are not reproducible, and
  tail behaviour in simulation understates tail behaviour in reality.

## 12. IANA Considerations

This document has no IANA actions. For the record, and to prevent
collisions if this design is ever prototyped on a real wire, the
following private registries are defined within this simulation:

**Message types:**

| Value | Name        | Section |
|-------|-------------|---------|
| 1     | `PROBE`     | 5.1     |
| 2     | `LINKSTATE` | 5.2     |

**Scenario names** (benchmark harness):

| Name         | Meaning                                          |
|--------------|--------------------------------------------------|
| `steady`     | Moderate steady load, no failures.               |
| `congestion` | Over-capacity load concentrated on a hotspot.    |
| `failures`   | Link failures on a schedule under steady load.   |

**Topology kinds:** `grid`, `random`, `ring-of-clusters`.
**Protocol names:** `smartroute`, `static`.

New values in any of these registries require updating CONTRACT.md and
this section together, so the contract, the code, and the spec cannot
drift apart silently.

## 13. References

- RFC 2119 — Key words for use in RFCs to Indicate Requirement Levels.
- RFC 2328 — OSPF Version 2 (link-state flooding, sequence numbers).
- RFC 4271 — A Border Gateway Protocol 4 (path-vector loop detection).
- Garcia-Luna-Aceves, J.J. — "Loop-Free Routing Using Diffusing
  Computations", IEEE/ACM Transactions on Networking, 1993 (DUAL).
- Dijkstra, E.W. — "A Note on Two Problems in Connexion with Graphs",
  Numerische Mathematik, 1959.

---

*Companion documents: `CONTRACT.md` (binding slice contract),
`smartroute/benchmark.py` (benchmark harness), `smartroute/cli.py`
(command-line interface).*
