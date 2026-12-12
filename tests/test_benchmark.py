"""Tests for Slice B: benchmark harness, CLI, and entry points.

Slice A (``smartroute.topology`` / ``smartroute.simulator``) may not be
merged yet, so these tests inject deterministic fake core modules through
the benchmark's dependency-injection parameters (and, for the CLI, by
patching ``smartroute.cli.benchmark``).  They therefore pass standalone,
before Slice A lands, and keep passing afterwards because the fakes --
not the real core -- are what is under test here.  The one test that
touches the real core asserts the honest failure mode when it is absent
and skips when it is present.
"""

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from smartroute import benchmark, cli  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --------------------------------------------------------------------------
# Fake Slice A core
# --------------------------------------------------------------------------

def make_fake_core():
    """Return (topology_module, simulator_module, calls) fakes.

    The fake simulator is a pure function of its arguments (plus a call
    log), so determinism assertions are meaningful: if run_all fed the
    two protocols different seeds/schedules, the log would show it.
    """
    calls = {"generate": [], "run_scenario": []}

    topology = types.ModuleType("fake_topology")

    def generate(kind, n, seed):
        calls["generate"].append((kind, n, seed))
        nodes = {i: (i % 6, i // 6) for i in range(n)}
        links = [{"a": i, "b": (i + 1) % n,
                  "base_latency_ms": 1.0 + (i % 5), "capacity": 100}
                 for i in range(n)]
        return {"kind": kind, "nodes": nodes, "links": links}

    topology.generate = generate

    simulator = types.ModuleType("fake_simulator")

    def run_scenario(topo, protocol_name, ticks, seed, failures, load_profile):
        calls["run_scenario"].append({
            "topology": topo,
            "protocol": protocol_name,
            "ticks": ticks,
            "seed": seed,
            "failures": failures,
            "load_profile": load_profile,
        })
        # Deterministic pseudo-metrics: smartroute a bit better, failures
        # hurt delivery, congestion raises latency.  Enough structure for
        # summary/delta assertions without pretending to be a simulator.
        load = load_profile.get("load", 0.4)
        hurt = 0.025 * len(failures)  # resolved {tick,a,b} events
        better = 0.8 if protocol_name == "smartroute" else 1.0
        mean = (10.0 + 20.0 * load) * better
        return {
            "protocol": protocol_name,
            "mean_latency_ms": mean,
            "p95_latency_ms": mean * 1.8,
            "delivery_ratio": max(0.0, 1.0 - hurt - (0.02 if protocol_name == "static" else 0.0)),
            "convergence_ticks": 12 if failures else None,
            "delivered": int(ticks * 0.95),
            "sent": ticks,
            "dropped_loop": 0,
            "route_changes": 3 if protocol_name == "smartroute" else 1,
        }

    simulator.run_scenario = run_scenario
    return topology, simulator, calls


def run_all_fake(seed=42):
    topology, simulator, calls = make_fake_core()
    results = benchmark.run_all(
        seed=seed, topology_module=topology, simulator_module=simulator
    )
    return results, calls


# --------------------------------------------------------------------------
# benchmark.run_all shape / determinism / fairness
# --------------------------------------------------------------------------

class TestRunAllShape(unittest.TestCase):
    def test_matrix_is_complete(self):
        results, _ = run_all_fake()
        self.assertEqual(results["seed"], 42)
        self.assertEqual(results["topologies"], list(benchmark.TOPOLOGIES))
        self.assertEqual(results["protocols"], list(benchmark.PROTOCOLS))
        self.assertEqual(set(results["scenarios"]),
                         {"steady", "congestion", "failures"})
        rows = results["results"]
        self.assertEqual(len(rows), 3 * 3 * 2)
        cells = {(r["scenario"], r["topology"], r["protocol"]) for r in rows}
        self.assertEqual(len(cells), 18)
        for scenario in benchmark.SCENARIOS:
            for topology in benchmark.TOPOLOGIES:
                for protocol in benchmark.PROTOCOLS:
                    self.assertIn((scenario, topology, protocol), cells)

    def test_rows_carry_contract_metrics(self):
        results, _ = run_all_fake()
        for row in results["results"]:
            for key in benchmark.REQUIRED_METRIC_KEYS:
                self.assertIn(key, row, f"{key} missing from {row}")
            self.assertIn("seed", row)
            self.assertIn("ticks", row)
            if row["scenario"] == "failures":
                self.assertIsNotNone(row["convergence_ticks"])
            else:
                self.assertIsNone(row["convergence_ticks"])

    def test_results_are_json_serialisable(self):
        results, _ = run_all_fake()
        text = json.dumps(results)  # must not raise
        self.assertEqual(json.loads(text)["seed"], 42)

    def test_summary_shape_and_deltas(self):
        results, _ = run_all_fake()
        summary = results["summary"]
        self.assertEqual(set(summary), set(benchmark.SCENARIOS))
        for block in summary.values():
            for protocol in benchmark.PROTOCOLS:
                for metric in ("mean_latency_ms", "p95_latency_ms",
                               "delivery_ratio"):
                    self.assertIsInstance(block[protocol][metric], float)
            delta = block["smartroute_vs_static"]
            # Fake core makes smartroute strictly better; deltas must say so.
            self.assertGreater(delta["mean_latency_ms_reduction_pct"], 0)
            self.assertGreater(delta["delivery_ratio_delta"], 0)

    def test_deterministic_for_same_seed(self):
        first, _ = run_all_fake(seed=7)
        second, _ = run_all_fake(seed=7)
        self.assertEqual(first, second)

    def test_seed_changes_cell_seeds(self):
        _, calls_a = run_all_fake(seed=1)
        _, calls_b = run_all_fake(seed=2)
        seeds_a = [c["seed"] for c in calls_a["run_scenario"]]
        seeds_b = [c["seed"] for c in calls_b["run_scenario"]]
        self.assertNotEqual(seeds_a, seeds_b)

    def test_both_protocols_get_identical_conditions(self):
        """Fairness: same seed, topology, failures, load per cell."""
        _, calls = run_all_fake()
        runs = calls["run_scenario"]
        self.assertEqual(len(runs), 18)
        for i in range(0, len(runs), 2):
            smart, static = runs[i], runs[i + 1]
            self.assertEqual({smart["protocol"], static["protocol"]},
                             {"smartroute", "static"})
            self.assertEqual(smart["seed"], static["seed"])
            self.assertEqual(smart["ticks"], static["ticks"])
            self.assertEqual(smart["failures"], static["failures"])
            self.assertEqual(smart["load_profile"], static["load_profile"])
            self.assertEqual(smart["topology"], static["topology"])
            # ...but not the same object: mutation must not leak across.
            self.assertIsNot(smart["topology"], static["topology"])

    def test_scenario_descriptors_passed_through(self):
        _, calls = run_all_fake()
        by_load = {(c["load_profile"]["kind"],
                    bool(c["failures"])) for c in calls["run_scenario"]}
        self.assertIn(("steady", False), by_load)       # steady
        self.assertIn(("congestion", False), by_load)   # congestion hotspot
        self.assertIn(("steady", True), by_load)        # failures


class TestRunSingleAndValidation(unittest.TestCase):
    def test_run_single_row(self):
        topology, simulator, _ = make_fake_core()
        row = benchmark.run_single(
            topology_kind="random", protocol="static", ticks=99, seed=5,
            scenario="failures",
            topology_module=topology, simulator_module=simulator,
        )
        self.assertEqual(row["topology"], "random")
        self.assertEqual(row["protocol"], "static")
        self.assertEqual(row["ticks"], 99)
        self.assertEqual(row["seed"], 5)
        json.dumps(row)

    def test_run_single_rejects_unknown_names(self):
        topology, simulator, _ = make_fake_core()
        for kwargs in ({"topology_kind": "mesh"},
                       {"protocol": "bgp"},
                       {"scenario": "meltdown"}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                benchmark.run_single(
                    topology_module=topology, simulator_module=simulator,
                    **kwargs,
                )

    def test_missing_metric_keys_are_rejected(self):
        topology, simulator, _ = make_fake_core()
        simulator.run_scenario = lambda *a: {"protocol": a[1]}
        with self.assertRaises(ValueError):
            benchmark.run_all(topology_module=topology,
                              simulator_module=simulator)

    def test_non_finite_metrics_become_none(self):
        topology, simulator, _ = make_fake_core()
        real = simulator.run_scenario

        def run_scenario(*args):
            metrics = real(*args)
            metrics["mean_latency_ms"] = float("inf")
            return metrics

        simulator.run_scenario = run_scenario
        results = benchmark.run_all(topology_module=topology,
                                    simulator_module=simulator)
        json.dumps(results)  # inf must not leak into the JSON
        self.assertTrue(all(r["mean_latency_ms"] is None
                            for r in results["results"]))

    def test_core_absent_is_a_clear_error(self):
        """Without Slice A, run_all fails loudly -- never fabricates data."""
        if importlib.util.find_spec("smartroute.topology") is not None:
            self.skipTest("Slice A core is present; absence path not testable")
        with self.assertRaises(benchmark.CoreUnavailableError):
            benchmark.run_all()


# --------------------------------------------------------------------------
# CLI exit codes and output
# --------------------------------------------------------------------------

class TestCLI(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_bench_to_stdout_is_json(self):
        results, _ = run_all_fake()
        with mock.patch.object(cli.benchmark, "run_all",
                               return_value=results) as run_all:
            code, out, _ = self.run_cli(["bench", "--seed", "42"])
        self.assertEqual(code, 0)
        run_all.assert_called_once()
        self.assertEqual(json.loads(out)["seed"], 42)

    def test_bench_out_writes_file_and_prints_summary(self):
        import tempfile
        results, _ = run_all_fake()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "results.json")
            with mock.patch.object(cli.benchmark, "run_all",
                                   return_value=results):
                code, out, _ = self.run_cli(
                    ["bench", "--seed", "42", "--out", path])
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["seed"], 42)
        self.assertIn("smartroute", out)
        self.assertIn("vs static", out)

    def test_sim_prints_json_row(self):
        topology, simulator, _ = make_fake_core()
        row = benchmark.run_single(
            topology_module=topology, simulator_module=simulator)
        with mock.patch.object(cli.benchmark, "run_single",
                               return_value=row) as run_single:
            code, out, _ = self.run_cli(
                ["sim", "--topology", "grid", "--protocol", "smartroute",
                 "--ticks", "50", "--seed", "3"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["protocol"], "smartroute")
        kwargs = run_single.call_args.kwargs
        self.assertEqual(kwargs["topology_kind"], "grid")
        self.assertEqual(kwargs["ticks"], 50)
        self.assertEqual(kwargs["seed"], 3)

    def test_bad_arguments_exit_2(self):
        for argv in (
            [],                                            # no subcommand
            ["frobnicate"],                                # unknown command
            ["sim", "--topology", "mesh"],                 # unknown topology
            ["sim", "--protocol", "bgp"],                  # unknown protocol
            ["sim", "--scenario", "meltdown"],             # unknown scenario
            ["sim", "--ticks", "0"],                       # non-positive ticks
            ["sim", "--ticks", "-5"],
            ["sim", "--nodes", "1"],                       # too few nodes
            ["bench", "--seed", "not-a-number"],           # unparsable int
            ["bench", "--bogus-flag"],                     # unknown flag
        ):
            code, _, err = self.run_cli(argv)
            self.assertEqual(code, 2, f"argv={argv} err={err!r}")

    def test_runtime_error_exits_1(self):
        with mock.patch.object(
                cli.benchmark, "run_all",
                side_effect=benchmark.CoreUnavailableError("no core")):
            code, _, err = self.run_cli(["bench"])
        self.assertEqual(code, 1)
        self.assertIn("no core", err)

    def test_help_exits_0(self):
        code, out, _ = self.run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("bench", out)


# --------------------------------------------------------------------------
# Entry points on disk
# --------------------------------------------------------------------------

class TestEntryPoints(unittest.TestCase):
    def test_bin_smartroute_is_executable(self):
        path = os.path.join(REPO_ROOT, "bin", "smartroute")
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)

    def test_python_dash_m_help_and_bad_command(self):
        help_run = subprocess.run(
            [sys.executable, "-m", "smartroute", "--help"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        bad_run = subprocess.run(
            [sys.executable, "-m", "smartroute", "frobnicate"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(bad_run.returncode, 2, bad_run.stderr)

    def test_bin_smartroute_help(self):
        run = subprocess.run(
            [os.path.join(REPO_ROOT, "bin", "smartroute"), "--help"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
