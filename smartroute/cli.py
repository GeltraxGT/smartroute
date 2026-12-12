"""Command-line interface for SmartRoute (Slice B).

Usage::

    python -m smartroute bench [--seed N] [--out results.json]
    python -m smartroute sim --topology grid --protocol smartroute
                             [--ticks N] [--seed N] [--scenario NAME]
                             [--nodes N]

``bin/smartroute`` is the same entry point as an executable script.

Exit codes (CONTRACT.md):

* ``0`` -- success (including ``--help``)
* ``2`` -- bad arguments or unknown scenario/topology/protocol
* ``1`` -- runtime error (core unavailable, simulator failure, I/O error)

:func:`main` returns the code instead of raising ``SystemExit`` so tests
can assert on it directly; ``__main__`` and ``bin/smartroute`` convert the
return value into the process exit status.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional, Sequence

from . import benchmark

__all__ = ["main", "build_parser"]

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


class _UsageError(Exception):
    """Raised instead of argparse's default ``SystemExit(2)``."""


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that raises on error and on --help.

    argparse normally calls ``sys.exit`` itself; raising lets :func:`main`
    own the exit code.  ``--help`` raises ``SystemExit(0)`` via
    :meth:`exit`, which :func:`main` also converts to a return value.
    """

    def error(self, message: str):  # noqa: D102 - argparse hook
        raise _UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser (exposed for tests and documentation)."""
    parser = _Parser(
        prog="smartroute",
        description=(
            "SmartRoute latency-aware routing simulation. "
            "Simulation only -- not a real network stack."
        ),
    )
    subparsers = parser.add_subparsers(dest="command")

    bench = subparsers.add_parser(
        "bench",
        help="run the full benchmark matrix "
             "(3 scenarios x 3 topologies x 2 protocols)",
    )
    bench.add_argument("--seed", type=int, default=42,
                       help="base seed for the whole matrix (default: 42)")
    bench.add_argument("--nodes", type=int, default=benchmark.DEFAULT_NODES,
                       help="nodes per topology "
                            f"(default: {benchmark.DEFAULT_NODES})")
    bench.add_argument("--out", metavar="FILE", default=None,
                       help="write full results as JSON to FILE; "
                            "without it, JSON goes to stdout")

    sim = subparsers.add_parser(
        "sim",
        help="run a single scenario/topology/protocol combination",
    )
    sim.add_argument("--topology", choices=benchmark.TOPOLOGIES,
                     default="grid",
                     help="topology kind (default: grid)")
    sim.add_argument("--protocol", choices=benchmark.PROTOCOLS,
                     default="smartroute",
                     help="protocol to run (default: smartroute)")
    sim.add_argument("--scenario", choices=tuple(benchmark.SCENARIOS),
                     default="steady",
                     help="scenario to run (default: steady)")
    sim.add_argument("--ticks", type=int, default=None,
                     help="ticks to simulate (default: scenario default)")
    sim.add_argument("--seed", type=int, default=42,
                     help="run seed (default: 42)")
    sim.add_argument("--nodes", type=int, default=benchmark.DEFAULT_NODES,
                     help="nodes in the topology "
                          f"(default: {benchmark.DEFAULT_NODES})")
    return parser


def _validate(args: argparse.Namespace) -> Optional[str]:
    """Return an error message for semantically bad args, else None.

    argparse ``choices`` already rejects unknown topology/protocol/scenario
    with a usage error; this covers the numeric ranges argparse cannot.
    """
    if getattr(args, "nodes", 1) < 2:
        return "--nodes must be at least 2"
    ticks = getattr(args, "ticks", None)
    if ticks is not None and ticks <= 0:
        return "--ticks must be a positive integer"
    return None


def _fmt(value, spec: str = ".2f") -> str:
    """Format a possibly-None metric for the bench summary table."""
    if value is None:
        return "n/a"
    return format(value, spec)


def _print_bench_summary(results: dict) -> None:
    """Human-readable per-scenario averages (the JSON carries the detail)."""
    print(f"SmartRoute benchmark  seed={results['seed']}  "
          f"nodes={results['nodes']}  runs={len(results['results'])}")
    header = (f"{'scenario':<12} {'protocol':<11} {'mean_ms':>9} "
              f"{'p95_ms':>9} {'delivery':>9}")
    print(header)
    print("-" * len(header))
    for scenario, block in results["summary"].items():
        for protocol in benchmark.PROTOCOLS:
            avg = block[protocol]
            print(f"{scenario:<12} {protocol:<11} "
                  f"{_fmt(avg['mean_latency_ms']):>9} "
                  f"{_fmt(avg['p95_latency_ms']):>9} "
                  f"{_fmt(avg['delivery_ratio'], '.3f'):>9}")
        delta = block["smartroute_vs_static"]
        print(f"{'':<12} {'vs static':<11} "
              f"{_fmt(delta['mean_latency_ms_reduction_pct'], '+.1f') + '%':>9} "
              f"{_fmt(delta['p95_latency_ms_reduction_pct'], '+.1f') + '%':>9} "
              f"{_fmt(delta['delivery_ratio_delta'], '+.3f'):>9}"
              "   (positive = smartroute better)")


def _cmd_bench(args: argparse.Namespace) -> int:
    results = benchmark.run_all(seed=args.seed, nodes=args.nodes)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2)
            fh.write("\n")
        _print_bench_summary(results)
        print(f"Full results written to {args.out}")
    else:
        json.dump(results, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return EXIT_OK


def _cmd_sim(args: argparse.Namespace) -> int:
    row = benchmark.run_single(
        topology_kind=args.topology,
        protocol=args.protocol,
        ticks=args.ticks,
        seed=args.seed,
        scenario=args.scenario,
        nodes=args.nodes,
    )
    json.dump(row, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return EXIT_OK


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point.  Returns 0 (ok), 2 (bad args) or 1 (error)."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(f"smartroute: error: {exc}", file=sys.stderr)
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    if not getattr(args, "command", None):
        parser.print_usage(sys.stderr)
        print("smartroute: error: a subcommand is required (bench|sim)",
              file=sys.stderr)
        return EXIT_USAGE

    problem = _validate(args)
    if problem:
        print(f"smartroute: error: {problem}", file=sys.stderr)
        return EXIT_USAGE

    try:
        if args.command == "bench":
            return _cmd_bench(args)
        return _cmd_sim(args)
    except ValueError as exc:
        # Unknown scenario/topology/protocol reaching the benchmark layer
        # (e.g. a future scenario rename) is a usage problem, not a crash.
        print(f"smartroute: error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:  # core unavailable, simulator failure, I/O, ...
        print(f"smartroute: error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
