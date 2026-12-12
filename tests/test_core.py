"""Slice A core tests: topology, protocol primitives, simulator."""

import math
import unittest

from smartroute import protocol, simulator, topology


def _connected(topo):
    adj = {node: set() for node in topo["nodes"]}
    for link in topo["links"]:
        adj[link["a"]].add(link["b"])
        adj[link["b"]].add(link["a"])
    seen, stack = set(), [next(iter(adj))]
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(adj[node] - seen)
    return seen == set(adj)


class TestTopology(unittest.TestCase):
    def test_kinds_connected_and_shaped(self):
        for kind in ("grid", "random", "ring-of-clusters"):
            for n in (2, 5, 16, 25, 36):
                topo = topology.generate(kind, n, seed=42)
                self.assertEqual(set(topo), {"nodes", "links"})
                self.assertEqual(sorted(topo["nodes"]), list(range(n)))
                for x, y in topo["nodes"].values():
                    self.assertIsInstance(x, float)
                    self.assertIsInstance(y, float)
                seen = set()
                for link in topo["links"]:
                    self.assertEqual(
                        set(link),
                        {"a", "b", "base_latency_ms", "capacity"})
                    self.assertLess(link["a"], link["b"])
                    self.assertGreater(link["base_latency_ms"], 0)
                    self.assertGreater(link["capacity"], 0)
                    self.assertNotIn((link["a"], link["b"]), seen)
                    seen.add((link["a"], link["b"]))
                self.assertTrue(_connected(topo), (kind, n))

    def test_deterministic(self):
        for kind in topology.KINDS:
            self.assertEqual(topology.generate(kind, 25, seed=7),
                             topology.generate(kind, 25, seed=7))
        self.assertNotEqual(topology.generate("random", 25, seed=1),
                            topology.generate("random", 25, seed=2))

    def test_invalid(self):
        with self.assertRaises(ValueError):
            topology.generate("hypercube", 10)
        with self.assertRaises(ValueError):
            topology.generate("grid", 0)


class TestProtocol(unittest.TestCase):
    def _state(self, **kw):
        state = {"ewma_latency_ms": 10.0, "queue_delay_ms": 5.0,
                 "loss_rate": 0.01, "jitter_ms": 4.0, "up": True}
        state.update(kw)
        return state

    def test_scoring_formula(self):
        # 10 + 2*5 + 400*0.01 + 0.5*4 = 26
        self.assertAlmostEqual(protocol.link_cost(self._state()), 26.0)

    def test_scoring_monotonicity(self):
        base = protocol.link_cost(self._state())
        for field, worse in (("ewma_latency_ms", 20.0),
                             ("queue_delay_ms", 15.0),
                             ("loss_rate", 0.05),
                             ("jitter_ms", 14.0)):
            self.assertGreater(
                protocol.link_cost(self._state(**{field: worse})), base,
                field)

    def test_down_link_infinite(self):
        self.assertEqual(protocol.link_cost(self._state(up=False)),
                         math.inf)

    def test_ewma(self):
        self.assertAlmostEqual(protocol.ewma(0.0, 10.0), 3.0)  # alpha .3
        self.assertAlmostEqual(protocol.ewma(10.0, 10.0), 10.0)
        value = 0.0
        for _ in range(50):
            value = protocol.ewma(value, 10.0)
        self.assertAlmostEqual(value, 10.0, places=3)
        self.assertAlmostEqual(protocol.ewma(0.0, 10.0, alpha=0.5), 5.0)

    def test_dijkstra(self):
        adj = {0: {1: 1.0, 2: 4.0}, 1: {2: 2.0, 3: 5.0},
               2: {3: 1.0}, 3: {}, 4: {}}
        dist, prev = protocol.dijkstra([0, 1, 2, 3, 4], adj, 0)
        self.assertEqual(dist[3], 4.0)  # 0-1-2-3
        self.assertEqual(protocol.path_from(prev, 0, 3), [0, 1, 2, 3])
        self.assertEqual(protocol.path_from(prev, 0, 0), [0])
        self.assertEqual(dist[4], math.inf)
        self.assertIsNone(protocol.path_from(prev, 0, 4))

    def test_loop_helpers(self):
        self.assertTrue(protocol.is_loop_free([0, 1, 2]))
        self.assertTrue(protocol.has_loop([0, 1, 2, 1]))
        self.assertTrue(protocol.path_vector_ok([0, 1], 2))
        self.assertFalse(protocol.path_vector_ok([0, 1], 1))
        self.assertTrue(protocol.feasible_next_hop(10.0, 9.0))
        self.assertFalse(protocol.feasible_next_hop(10.0, 10.0))
        self.assertTrue(protocol.feasible_next_hop(10.0, 99.0,
                                                   is_direct=True))
        self.assertTrue(protocol.feasible_next_hop(math.inf, 5.0))
        self.assertFalse(protocol.feasible_next_hop(10.0, math.inf))

    def test_linkstate_seq_dedupe(self):
        db = protocol.LinkStateDB()
        msg = protocol.make_linkstate(1, 5, 10, [(1, 2, 3.0, True)])
        self.assertTrue(db.apply(msg))
        self.assertFalse(db.apply(msg))  # duplicate seq dropped
        stale = protocol.make_linkstate(1, 4, 11, [(1, 2, 1.0, True)])
        self.assertFalse(db.apply(stale))
        newer = protocol.make_linkstate(1, 6, 12, [(1, 2, 7.0, True)])
        self.assertTrue(db.apply(newer))
        self.assertEqual(db.adjacency(), {1: {2: 7.0}})


class TestSimulator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.topo = topology.generate("grid", 25, seed=42)
        cls.failures = [(100, 12, 13), (100, 12, 17)]

    def test_result_shape_and_invalid_protocol(self):
        result = simulator.run_scenario(self.topo, "smartroute",
                                        ticks=50, seed=42)
        self.assertEqual(
            set(result),
            {"protocol", "mean_latency_ms", "p95_latency_ms",
             "delivery_ratio", "convergence_ticks", "delivered", "sent",
             "dropped_loop", "route_changes"})
        self.assertIsNone(result["convergence_ticks"])  # no failure
        with self.assertRaises(ValueError):
            simulator.run_scenario(self.topo, "ospf", ticks=50)

    def test_determinism_and_identical_traffic(self):
        kwargs = dict(ticks=200, seed=42, failures=self.failures)
        first = simulator.run_scenario(self.topo, "smartroute", **kwargs)
        second = simulator.run_scenario(self.topo, "smartroute", **kwargs)
        self.assertEqual(first, second)
        static = simulator.run_scenario(self.topo, "static", **kwargs)
        self.assertEqual(first["sent"], static["sent"])

    def test_failure_smartroute_beats_static(self):
        kwargs = dict(ticks=200, seed=42, failures=self.failures)
        smart = simulator.run_scenario(self.topo, "smartroute", **kwargs)
        static = simulator.run_scenario(self.topo, "static", **kwargs)
        self.assertGreaterEqual(smart["delivery_ratio"],
                                static["delivery_ratio"])
        self.assertGreater(smart["delivery_ratio"],
                           static["delivery_ratio"])
        for result in (smart, static):
            self.assertIsNotNone(result["convergence_ticks"])
            self.assertTrue(math.isfinite(result["convergence_ticks"]))
        self.assertLess(smart["convergence_ticks"],
                        static["convergence_ticks"])

    def test_loop_freedom_under_failure(self):
        for name in ("smartroute", "static"):
            result = simulator.run_scenario(
                self.topo, name, ticks=200, seed=42,
                failures=self.failures)
            self.assertEqual(result["dropped_loop"], 0, name)

    def test_congestion_smartroute_lower_latency(self):
        kwargs = dict(ticks=200, seed=42, load_profile="congestion")
        smart = simulator.run_scenario(self.topo, "smartroute", **kwargs)
        static = simulator.run_scenario(self.topo, "static", **kwargs)
        self.assertLess(smart["mean_latency_ms"],
                        static["mean_latency_ms"])
        self.assertLess(smart["p95_latency_ms"], static["p95_latency_ms"])
        self.assertGreater(smart["delivery_ratio"],
                           static["delivery_ratio"])
        self.assertEqual(smart["sent"], static["sent"])

    def test_steady_delivery(self):
        for name in ("smartroute", "static"):
            result = simulator.run_scenario(self.topo, name, ticks=200,
                                            seed=42)
            self.assertGreaterEqual(result["delivery_ratio"], 0.99, name)
            self.assertGreater(result["mean_latency_ms"], 0)

    def test_failure_input_forms_and_restore(self):
        dict_form = [{"tick": 50, "a": 12, "b": 13},
                     {"tick": 80, "a": 12, "b": 13, "up": True}]
        result = simulator.run_scenario(self.topo, "smartroute",
                                        ticks=120, seed=42,
                                        failures=dict_form)
        self.assertGreater(result["delivery_ratio"], 0.95)
        self.assertIsNotNone(result["convergence_ticks"])

    def test_other_topologies_failure_delivery(self):
        for kind in ("random", "ring-of-clusters"):
            topo = topology.generate(kind, 25, seed=42)
            link = topo["links"][len(topo["links"]) // 2]
            kwargs = dict(ticks=200, seed=42,
                          failures=[(95, link["a"], link["b"])])
            smart = simulator.run_scenario(topo, "smartroute", **kwargs)
            static = simulator.run_scenario(topo, "static", **kwargs)
            self.assertGreaterEqual(smart["delivery_ratio"],
                                    static["delivery_ratio"], kind)
            self.assertEqual(smart["dropped_loop"], 0, kind)


if __name__ == "__main__":
    unittest.main()
