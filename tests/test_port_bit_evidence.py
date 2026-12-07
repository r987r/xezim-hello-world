"""Adversarial structural semantics, separate from real compiler CI evidence."""
import copy
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from port_bit_evidence import BitLink, Evidence
from real_netlist_contract import ConnectivityEvidenceError


class ExactBitIdentityTests(unittest.TestCase):
    def fixture(self):
        return {"version": 4, "fileTable": [], "nodes": [
            {"id": 1, "kind": "Port", "path": "soc_top.source.data", "name": "data",
             "direction": "Out", "bounds": [0, 15], "bindings": [
                 {"portBounds": [0, 15], "symbolBounds": [0, 15], "symbol": {"path": "soc_top.a"}}]},
            {"id": 2, "kind": "Assignment", "bitIdentity": {
                "sourceSymbol": {"path": "soc_top.a"}, "sourceBounds": [8, 11],
                "destinationSymbol": {"path": "soc_top.b"}, "destinationBounds": [20, 23]}},
            {"id": 3, "kind": "Port", "path": "soc_top.sink.data", "name": "data",
             "direction": "In", "bounds": [0, 3], "bindings": [
                 {"portBounds": [0, 3], "symbolBounds": [20, 23], "symbol": {"path": "soc_top.b"}}]},
            {"id": 4, "kind": "Constant", "value": "4'b0000"}], "edges": [
                {"source": 1, "target": 2, "bounds": [8, 11], "symbol": {"path": "soc_top.a"}, "disabled": False},
                {"source": 2, "target": 3, "bounds": [20, 23], "symbol": {"path": "soc_top.b"}, "disabled": False}]}

    def link(self):
        return BitLink("data", "soc_top.source.data", "soc_top.sink.data", "axi4", 16, 4,
                       (8, 11), (0, 3), "Out", "In", "r", "data")

    def prove(self, graph):
        return Evidence(graph, {self.link().source, self.link().destination}).prove(self.link())

    def test_certified_alias_requires_both_original_enabled_edges(self):
        graph = self.fixture()
        proof = self.prove(graph)
        self.assertEqual(proof["connected_bit_count"], 4)
        self.assertEqual(proof["source_slice"], [8, 11])
        self.assertEqual(proof["assignment_identity_witnesses"][0]["node"], 2)
        self.assertEqual(proof["scope"], "exact_structural_port_binding_via_compiler_bit_identity")
        for index in (0, 1):
            with self.subTest(edge=index):
                bad = copy.deepcopy(graph)
                bad["edges"][index]["disabled"] = True
                with self.assertRaisesRegex(ConnectivityEvidenceError, "missing enabled"):
                    self.prove(bad)

    def test_dependency_and_dynamic_condition_are_not_identity(self):
        for mutation in ("missing_certificate", "competing_assignment_input", "control_kind", "foreign_source"):
            with self.subTest(mutation=mutation):
                bad = self.fixture()
                if mutation == "missing_certificate":
                    bad["nodes"][1].pop("bitIdentity")
                elif mutation == "competing_assignment_input":
                    bad["edges"].append({"source": 4, "target": 2, "bounds": [0, 0], "symbol": {"path": "soc_top.choose"}})
                elif mutation == "control_kind":
                    bad["edges"][0]["edgeKind"] = "If"
                else:
                    bad["edges"][0]["source"] = 4
                with self.assertRaises(ConnectivityEvidenceError):
                    self.prove(bad)

    def test_extra_destination_driver_is_rejected_even_with_complete_good_route(self):
        bad = self.fixture()
        bad["edges"].append({"source": 4, "target": 3, "bounds": [20, 20], "symbol": {"path": "soc_top.b"}})
        with self.assertRaisesRegex(ConnectivityEvidenceError, "uncertified driver"):
            self.prove(bad)

    def test_same_width_bit_swap_does_not_hide_in_coalesced_edge_range(self):
        bad = self.fixture()
        bad["nodes"][2]["bindings"] = [
            {"portBounds": [0, 0], "symbolBounds": [21, 21], "symbol": {"path": "soc_top.b"}},
            {"portBounds": [1, 1], "symbolBounds": [20, 20], "symbol": {"path": "soc_top.b"}},
            {"portBounds": [2, 3], "symbolBounds": [22, 23], "symbol": {"path": "soc_top.b"}}]
        self.assertEqual(bad["edges"][1]["bounds"], [20, 23])
        with self.assertRaisesRegex(ConnectivityEvidenceError, "bit identity mismatch"):
            self.prove(bad)

    def test_missing_coordinates_and_unconnected_source_replica_fail_closed(self):
        bad = self.fixture()
        bad["nodes"][0].pop("bindings")
        with self.assertRaisesRegex(ConnectivityEvidenceError, "no exact source Port binding"):
            self.prove(bad)
        bad = self.fixture()
        bad["nodes"].append({**copy.deepcopy(bad["nodes"][0]), "id": 5})
        with self.assertRaisesRegex(ConnectivityEvidenceError, "source replica"):
            self.prove(bad)

    def test_intermediate_ports_are_structural_and_overlaps_are_rejected(self):
        graph = self.fixture()
        graph["nodes"][1] = {"id": 2, "kind": "Port", "path": "soc_top.middle.data", "name": "data",
                              "direction": "In", "bounds": [0, 3], "bindings": [
                                  {"portBounds": [0, 3], "symbolBounds": [8, 11], "symbol": {"path": "soc_top.a"}}]}
        graph["nodes"][2]["bindings"] = [{"portBounds": [0, 3], "symbolBounds": [0, 3],
                                           "symbol": {"path": "soc_top.middle.data"}}]
        graph["edges"][1].update(bounds=[0, 3], symbol={"path": "soc_top.middle.data"})
        proof = self.prove(graph)
        self.assertEqual(proof["scope"], "exact_structural_port_binding_via_compiler_bit_identity")
        self.assertEqual(proof["assignment_identity_witnesses"], [])
        graph["nodes"].append({**copy.deepcopy(graph["nodes"][1]), "id": 5, "bounds": [2, 5]})
        with self.assertRaisesRegex(ConnectivityEvidenceError, "overlapping intermediate"):
            self.prove(graph)

    def test_real_zero_extension_shape_is_a_named_constant_driver_rejection(self):
        graph = self.fixture()
        graph["nodes"][2]["bindings"] = []
        graph["edges"][1].update(source=4, symbol={}, bounds=[0, 3])
        with self.assertRaisesRegex(ConnectivityEvidenceError, "data: missing/uncertified driver: Constant at destination bit 0"):
            self.prove(graph)

    def guarded_fixture(self):
        graph = self.fixture()
        identity = graph["nodes"][1].pop("bitIdentity")
        condition = {"symbol": {"path": "soc_top.choose"}, "bounds": [0, 0]}
        graph["nodes"][1]["bitDependencies"] = [
            {**identity, "condition": {**condition, "value": 0}},
            {"destinationSymbol": identity["destinationSymbol"], "destinationBounds": identity["destinationBounds"],
             "constantBits": "0000", "condition": {**condition, "value": 1}}]
        graph["nodes"][3].update(value="4'b0", width=4)
        graph["nodes"].append({"id": 5, "kind": "Port", "path": "soc_top.choose", "name": "choose",
                               "direction": "In", "bounds": [0, 0]})
        graph["edges"] += [{"source": 5, "target": 2, "bounds": [0, 0], "symbol": {"path": "soc_top.choose"}},
                           {"source": 4, "target": 2, "bounds": [0, 0], "symbol": {}}]
        return graph

    def guarded_proof(self, graph, condition=None):
        link = replace(self.link(), relationship="guarded_identity", condition=condition or
                       {"symbol": "soc_top.choose", "bounds": [0, 0], "value": 0})
        return Evidence(graph, {link.source, link.destination}).prove(link)

    def test_conditional_certificate_is_explicit_and_keeps_all_original_arm_edges(self):
        graph = self.guarded_fixture()
        proof = self.guarded_proof(graph)
        self.assertEqual(proof["scope"], "conditional_structural_bit_identity_under_declared_guard")
        self.assertEqual(proof["condition"]["value"], 0)
        self.assertEqual(len(proof["directed_enabled_edge_witnesses"]), 4)
        self.assertEqual(len(proof["conditional_assignment_witnesses"]), 1)
        with self.assertRaisesRegex(ConnectivityEvidenceError, "explicit declared guard"):
            self.prove(graph)
        with self.assertRaisesRegex(ConnectivityEvidenceError, "conditional arm is constant"):
            self.guarded_proof(graph, {"symbol": "soc_top.choose", "bounds": [0, 0], "value": 1})

    def test_conditional_proof_rejects_missing_or_foreign_predicate_and_constant(self):
        for mutation in ("predicate_missing", "constant_missing", "foreign_predicate", "wrong_constant", "extra_driver"):
            with self.subTest(mutation=mutation):
                graph = self.guarded_fixture()
                if mutation == "predicate_missing":
                    graph["edges"][2]["disabled"] = True
                elif mutation == "constant_missing":
                    graph["edges"][3]["disabled"] = True
                elif mutation == "foreign_predicate":
                    graph["nodes"][4]["path"] = "soc_top.foreign"
                elif mutation == "wrong_constant":
                    graph["nodes"][3]["value"] = "4'b1"
                else:
                    graph["edges"].append({"source": 1, "target": 2, "bounds": [0, 0], "symbol": {"path": "soc_top.other"}})
                with self.assertRaises(ConnectivityEvidenceError):
                    self.guarded_proof(graph)


if __name__ == "__main__":
    unittest.main()
