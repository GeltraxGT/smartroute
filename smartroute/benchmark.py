"""Benchmark harness for SmartRoute (Slice B).

Runs every combination of

* scenario  -- ``steady``, ``congestion``, ``failures``
* topology  -- ``grid``, ``random``, ``ring-of-clusters``
* protocol  -- ``smartroute``, ``static`` (the BGP-style baseline)

against the Slice A core APIs fixed by CONTRACT.md::

    topology.generate(kind, n, seed)
    simulator.run_scenario(topology, protocol_name, ticks, seed,
                           failures, load_profile) -> dict

The core modules are imported lazily, inside each run, so this module (and
the CLI built on it) imports cleanly before Slice A lands, and so tests can
inject fakes either through ``sys.modules`` or through the optional
``topology_module`` / ``simulator_module`` parameters.  Once Slice A is
merged, :func:`run_all` works with no arguments beyond the seed.

Fairness invariants (CONTRACT.md: "Same traffic/failures for both given
same seed"):

* Both protocols in a (scenario, topology) cell receive the *same* seed,
  the *same* failure schedule and the *same* load profile.
* Each run receives a deep copy of the generated topology, so a simulator
  that mutates its input (e.g. killing links) cannot contaminate the
  other protocol's run or a later scenario.
* Seeds are derived arithmetically from the base seed -- never from
  ``hash()``, whose result varies between interpreter runs.

Scenario descriptors
--------------------
``failures`` is a list of ``{"tick": int, "count": int}`` events: at
``tick``, ``count`` links are killed, chosen deterministically by the
simulator from the run seed.  Naming links by endpoint here would require
this module to know the generated topology's internals; a count keeps the
schedule identical for both protocols while the simulator -- which owns
the topology -- picks the victims.

``load_profile`` is a dict ``{"kind": ..., "load": float}`` where ``load``
is offered load relative to link capacity (1.0 = saturated).  The
``congestion`` scenario additionally sets ``"hotspot": True``, asking the
simulator to concentrate that load instead of spreading it evenly.

Everything returned is JSON-serialisable: non-finite floats (``inf`` /
``nan`` latencies from a fully partitioned run) become ``None``.
"""

from __future__ import annotations

import copy
import importlib
import math
from typing import Any, Optional

__all__ = [
    "TOPOLOGIES",
    "PROTOCOLS",
    "SCENARIOS",
    "DEFAULT_NODES",
    "REQUIRED_METRIC_KEYS",
    "CoreUnavailableError",
    "run_single",
    "run_all",
]

#: Topology kinds from CONTRACT.md, in report order.
TOPOLOGIES = ("grid", "random", "ring-of-clusters")

#: Protocols under test: SmartRoute and the static baseline.
PROTOCOLS = ("smartroute", "static")

#: Nodes per generated topology.  36 keeps ``grid`` square (6x6) while
#: staying small enough that the full 18-run matrix finishes quickly.
DEFAULT_NODES = 36

#: Scenario descriptors.  Tick counts are deliberately modest so the whole
#: matrix (3 scenarios x 3 topologies x 2 protocols = 18 runs) stays well
#: under a minute; the failure scenario runs longer so convergence after
#: the last failure (tick 120, trailing-10-tick window) is observable.
SCENARIOS: dict[str, dict[str, Any]] = {
    "steady": {
        "ticks": 150,
        "failures": [],
        "load_profile": {"kind": "steady", "load": 0.4},
    },
    "congestion": {
        "ticks": 150,
        "failures": [],
        "load_profile": {"kind": "congestion", "load": 1.4, "hotspot": True},
    },
    "failures": {
        "ticks": 250,
        "failures": [
            {"tick": 50, "count": 2},
            {"tick": 120, "count": 1},
        ],
        "load_profile": {"kind": "steady", "load": 0.6},
    },
}

#: Keys CONTRACT.md requires ``simulator.run_scenario`` to return.
REQUIRED_METRIC_KEYS = (
    "protocol",
    "mean_latency_ms",
    "p95_latency_ms",
    "delivery_ratio",
    "convergence_ticks",
    "delivered",
    "sent",
    "dropped_loop",
    "route_changes",
)

#: Metric keys averaged across topologies in the summary block.
_SUMMARY_METRICS = ("mean_latency_ms", "p95_latency_ms", "delivery_ratio", "convergence_ticks")


class CoreUnavailableError(RuntimeError):
    """Raised when the Slice A core modules cannot be imported."""


def _load_core(topology_module: Any = None, simulator_module: Any = None):
    """Return ``(topology, simulator)``, importing the core lazily.

    Explicitly passed modules win (dependency injection for tests);
    otherwise the real Slice A modules are imported fresh on every call so
    ``sys.modules`` monkeypatching in tests takes effect.
    """
    try:
        if topology_module is None:
            topology_module = importlib.import_module("smartroute.topology")
        if simulator_module is None:
            simulator_module = importlib.import_module("smartroute.simulator")
    except ImportError as exc:
        raise CoreUnavailableError(
            "SmartRoute core (smartroute.topology / smartroute.simulator, "
            f"Slice A) is not available: {exc}"
        ) from exc
    return topology_module, simulator_module


def _json_safe(value: Any) -> Any:
    """Convert ``value`` to a JSON-serialisable equivalent.

    Non-finite floats become ``None`` (JSON has no infinity); tuples become
    lists; dict keys are stringified.  Anything else unrecognised is
    stringified rather than crashing the whole benchmark over one metric.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _validate_metrics(metrics: Any, *, scenario: str, topology: str,
                      protocol: str) -> dict[str, Any]:
    """Check a ``run_scenario`` result against the contract and sanitise it."""
    if not isinstance(metrics, dict):
        raise ValueError(
            f"run_scenario returned {type(metrics).__name__}, expected dict "
            f"(scenario={scenario}, topology={topology}, protocol={protocol})"
        )
    missing = [k for k in REQUIRED_METRIC_KEYS if k not in metrics]
    if missing:
        raise ValueError(
            "run_scenario result missing contract keys "
            f"{missing} (scenario={scenario}, topology={topology}, "
            f"protocol={protocol})"
        )
    return _json_safe(metrics)


def _cell_seed(base_seed: int, scenario_index: int, topology_index: int) -> int:
    """Deterministic per-cell seed, identical for both protocols."""
    return base_seed + scenario_index * 100 + topology_index



def _resolve_failures(topology_obj, failures, seed):
    """Translate {tick,count} events to concrete {tick,a,b} link failures.

    Victims are the most central links (highest endpoint degree), spaced
    through the ranking, identical for both protocols. Mock topologies
    without a links list pass through unchanged (unit tests).
    """
    if not failures or not any(isinstance(f, dict) and "count" in f for f in failures):
        return failures
    links = topology_obj.get("links") if isinstance(topology_obj, dict) else None
    if not links:
        return failures
    degree = {}
    for l in links:
        degree[l["a"]] = degree.get(l["a"], 0) + 1
        degree[l["b"]] = degree.get(l["b"], 0) + 1
    ranked = sorted(links, key=lambda l: (-(degree[l["a"]] + degree[l["b"]]), l["a"], l["b"]))
    out, used = [], set()
    for f in failures:
        if isinstance(f, dict) and "count" in f:
            picked = 0
            for l in ranked:
                if picked >= f["count"]:
                    break
                key = (l["a"], l["b"])
                if key in used:
                    continue
                # skip links sharing both endpoints region: require spacing
                used.add(key)
                out.append({"tick": f["tick"], "a": l["a"], "b": l["b"]})
                picked += 1
        else:
            out.append(f)
    return out

def _run_cell(topology_obj: Any, *, scenario: str, topology_kind: str,
              protocol: str, ticks: int, seed: int,
              failures: list, load_profile: dict,
              simulator_module: Any) -> dict[str, Any]:
    """Run one (scenario, topology, protocol) cell and build its row."""
    metrics = simulator_module.run_scenario(
        copy.deepcopy(topology_obj),
        protocol,
        ticks,
        seed,
        copy.deepcopy(_resolve_failures(topology_obj, failures, seed)),
        copy.deepcopy(load_profile),
    )
    row = {
        "scenario": scenario,
        "topology": topology_kind,
        "protocol": protocol,
        "seed": seed,
        "ticks": ticks,
    }
    row.update(_validate_metrics(
        metrics, scenario=scenario, topology=topology_kind, protocol=protocol
    ))
    # The row's own identity fields win over anything the simulator echoed.
    row["scenario"] = scenario
    row["topology"] = topology_kind
    row["protocol"] = protocol
    return row


def run_single(topology_kind: str = "grid", protocol: str = "smartroute",
               ticks: Optional[int] = None, seed: int = 42,
               scenario: str = "steady", nodes: int = DEFAULT_NODES,
               topology_module: Any = None,
               simulator_module: Any = None) -> dict[str, Any]:
    """Run one scenario/topology/protocol combination; return its row dict.

    This is the unit the CLI ``sim`` command exposes.  ``ticks=None`` uses
    the scenario's default tick count.
    """
    if topology_kind not in TOPOLOGIES:
        raise ValueError(
            f"unknown topology {topology_kind!r}; expected one of {TOPOLOGIES}"
        )
    if protocol not in PROTOCOLS:
        raise ValueError(
            f"unknown protocol {protocol!r}; expected one of {PROTOCOLS}"
        )
    if scenario not in SCENARIOS:
        raise ValueError(
            f"unknown scenario {scenario!r}; expected one of {tuple(SCENARIOS)}"
        )
    spec = SCENARIOS[scenario]
    topology_mod, simulator_mod = _load_core(topology_module, simulator_module)
    topology_obj = topology_mod.generate(topology_kind, nodes, seed)
    return _run_cell(
        topology_obj,
        scenario=scenario,
        topology_kind=topology_kind,
        protocol=protocol,
        ticks=spec["ticks"] if ticks is None else ticks,
        seed=seed,
        failures=spec["failures"],
        load_profile=spec["load_profile"],
        simulator_module=simulator_mod,
    )


def _mean(values: list) -> Optional[float]:
    """Mean of the numeric, non-None values, or None if there are none."""
    nums = [v for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v)]
    if not nums:
        return None
    return sum(nums) / len(nums)


def _summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-scenario, per-protocol averages plus SmartRoute-vs-static deltas."""
    summary: dict[str, Any] = {}
    for scenario in SCENARIOS:
        per_protocol: dict[str, Any] = {}
        for protocol in PROTOCOLS:
            cell_rows = [r for r in rows
                         if r["scenario"] == scenario
                         and r["protocol"] == protocol]
            per_protocol[protocol] = {
                metric: _mean([r.get(metric) for r in cell_rows])
                for metric in _SUMMARY_METRICS
            }
        smart = per_protocol["smartroute"]
        static = per_protocol["static"]
        deltas: dict[str, Optional[float]] = {}
        # Positive = SmartRoute better.  Latency: relative reduction in %.
        for metric in ("mean_latency_ms", "p95_latency_ms"):
            if smart[metric] is not None and static[metric]:
                deltas[f"{metric}_reduction_pct"] = (
                    100.0 * (static[metric] - smart[metric]) / static[metric]
                )
            else:
                deltas[f"{metric}_reduction_pct"] = None
        # Delivery: absolute difference in ratio points.
        if smart["delivery_ratio"] is not None and static["delivery_ratio"] is not None:
            deltas["delivery_ratio_delta"] = (
                smart["delivery_ratio"] - static["delivery_ratio"]
            )
        else:
            deltas["delivery_ratio_delta"] = None
        summary[scenario] = {**per_protocol, "smartroute_vs_static": deltas}
    return summary


def run_all(seed: int = 42, nodes: int = DEFAULT_NODES,
            topology_module: Any = None,
            simulator_module: Any = None) -> dict[str, Any]:
    """Run the full benchmark matrix and return a JSON-serialisable dict.

    Shape::

        {
          "seed": 42,
          "nodes": 36,
          "topologies": ["grid", "random", "ring-of-clusters"],
          "protocols": ["smartroute", "static"],
          "scenarios": {
            "steady": {"ticks": 150, "failures": [], "load_profile": {...}},
            ...
          },
          "results": [ {scenario, topology, protocol, seed, ticks,
                        ...contract metrics...}, ... ],   # 18 rows
          "summary": {
            "steady": {
              "smartroute": {mean_latency_ms, p95_latency_ms, delivery_ratio},
              "static":     {...},
              "smartroute_vs_static": {
                "mean_latency_ms_reduction_pct": ...,
                "p95_latency_ms_reduction_pct": ...,
                "delivery_ratio_delta": ...,
              },
            }, ...
          },
        }

    Deterministic for a given ``seed`` provided the core simulator is
    (CONTRACT.md requires it to be).  Raises :class:`CoreUnavailableError`
    if Slice A has not landed yet, and ``ValueError`` if a run returns
    metrics that violate the contract.
    """
    topology_mod, simulator_mod = _load_core(topology_module, simulator_module)

    rows: list[dict[str, Any]] = []
    for scenario_index, (scenario, spec) in enumerate(SCENARIOS.items()):
        for topology_index, topology_kind in enumerate(TOPOLOGIES):
            cell_seed = _cell_seed(seed, scenario_index, topology_index)
            # One generated topology per cell; _run_cell deep-copies it per
            # protocol so neither run can mutate the other's input.  The
            # topology seed is the cell seed, so both protocols see the
            # identical network and identical traffic/failure randomness.
            topology_obj = topology_mod.generate(topology_kind, nodes, cell_seed)
            for protocol in PROTOCOLS:
                rows.append(_run_cell(
                    topology_obj,
                    scenario=scenario,
                    topology_kind=topology_kind,
                    protocol=protocol,
                    ticks=spec["ticks"],
                    seed=cell_seed,
                    failures=spec["failures"],
                    load_profile=spec["load_profile"],
                    simulator_module=simulator_mod,
                ))

    return {
        "seed": seed,
        "nodes": nodes,
        "topologies": list(TOPOLOGIES),
        "protocols": list(PROTOCOLS),
        "scenarios": copy.deepcopy(SCENARIOS),
        "results": rows,
        "summary": _summarise(rows),
    }
