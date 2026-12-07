"""Adversarial DFI boundary fixtures; real selected compiler CI remains separate."""
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from soc_dfi_inventory import (SCOPE, _catalog, _geometry, declared_geometry,
                               prove_boundary, replay_archive, validate_inventory)
from real_netlist_contract import ConnectivityEvidenceError


class DfiSymbolInventoryTests(unittest.TestCase):
    def setUp(self):
        source = ROOT / "gen/projects/xezim_soc_dv/variants/ethernet-ddr-pcie/controller/gateware/soc_ddr4_sim.v"
        self.expected = declared_geometry(source.read_text())
        self.rows = [{"name": SCOPE + "." + name, "width": width, "type": "logic", "kind": "wire",
                      "drivers": 1, "location": "selected-controller.v:1:1"}
                     for name, width in self.expected.items()]

    def test_existing_probe_catalog_preserves_real_declared_widths(self):
        self.assertEqual(len(self.expected), 72)
        self.assertEqual(self.expected["soc_ddrphy_dfi_p0_address"], 15)
        self.assertEqual(self.expected["soc_ddrphy_dfi_p0_bank"], 4)
        self.assertEqual(len(validate_inventory(self.rows, self.expected)), 72)

    def test_wrong_width_missing_duplicate_and_foreign_symbols_are_rejected(self):
        for mutation in ("width", "missing", "duplicate", "foreign", "driver_count"):
            with self.subTest(mutation=mutation):
                rows = copy.deepcopy(self.rows)
                if mutation == "width":
                    rows[0]["width"] += 1
                elif mutation == "missing":
                    rows.pop()
                elif mutation == "duplicate":
                    rows[1] = rows[0]
                elif mutation == "foreign":
                    rows[0]["name"] = rows[0]["name"].replace("soc_top", "other_top")
                else:
                    rows[0]["drivers"] = -1
                with self.assertRaises(ConnectivityEvidenceError):
                    validate_inventory(rows, self.expected)


class DfiInternalAliasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (ROOT / "gen/projects/xezim_soc_dv/variants/ethernet-ddr-pcie/controller/gateware/soc_ddr4_sim.v").read_text()
        cls.expected, _, _, cls.declarations = _geometry(cls.text)

    def setUp(self):
        from tests.test_selected_preprocessor import fixture_runner_pin
        pin = fixture_runner_pin()
        pin.start()
        self.addCleanup(pin.stop)

    def fixture(self):
        """Explicit native-shape fixtures, never substituted for a compiler export."""
        source_file = "selected/soc_ddr4_sim.v"
        location = {"fileIndex": 0, "line": 1, "column": 1}
        rows = [{"name": SCOPE + "." + name, "width": width, "type": "logic", "kind": "wire",
                 "drivers": 1, "location": source_file + ":1:1"} for name, width in self.expected.items()]
        nodes, edges = [], []
        for index, row in enumerate(self.declarations):
            start, alias, end = index * 3 + 1, index * 3 + 2, index * 3 + 3
            source = {"path": row["source"], "location": location}
            destination = {"path": row["destination"], "location": location}
            bounds = [0, row["width"] - 1]
            nodes += [{"id": start, "kind": "Assignment", "location": location},
                      {"id": alias, "kind": "Assignment", "location": location, "bitIdentity": {
                          "sourceSymbol": source, "sourceBounds": bounds,
                          "destinationSymbol": destination, "destinationBounds": bounds}}]
            edges.append({"source": start, "target": alias, "bounds": bounds,
                          "symbol": source, "disabled": False, "edgeKind": "None"})
            if row["consumer_required"] or row["field"] in ("act_n", "rddata_en", "wrdata_en"):
                # Outside-controller read-only observation remains a different class.
                consumer_location = {**location, "fileIndex": 0 if row["consumer_required"] else 1}
                nodes.append({"id": end, "kind": "Assignment", "location": consumer_location})
                edges.append({"source": alias, "target": end, "bounds": bounds,
                              "symbol": destination, "disabled": False, "edgeKind": "None"})
        return {"version": 4, "fileTable": [source_file, "rtl/passive_probe.sv"],
                "nodes": nodes, "edges": edges}, rows

    def test_complete_boundary_distinguishes_model_observation_and_unused_fields(self):
        graph, rows = self.fixture()
        proof = prove_boundary(graph, rows, self.text)
        self.assertEqual((proof["probe_symbol_count"], proof["boundary_symbol_count"], proof["frontend_symbol_count"]), (72, 128, 160))
        boundary = proof["connectivity"]
        self.assertEqual((boundary["declared_alias_count"], boundary["declared_bit_count"]), (64, 1208))
        self.assertEqual((boundary["model_consumed_alias_count"], boundary["model_consumed_bit_count"]), (40, 1184))
        self.assertEqual((boundary["observation_only_alias_count"], boundary["observation_only_bit_count"]), (12, 12))
        self.assertEqual(len(boundary["unconsumed_fields"]), 12)
        self.assertEqual({row["consumer_class"] for row in boundary["checks"]}, {"model", "observation_only", "unconsumed"})
        self.assertEqual(len(boundary["negative_controls"]), 4)
        self.assertFalse(any(node["kind"] in ("Port", "Variable") for node in graph["nodes"]))

    def test_certificates_never_replace_native_edges_or_frontend_geometry(self):
        for mutation in ("ingress", "egress", "wrong_field", "width", "extra_driver", "frontend_driver", "location", "conditional"):
            with self.subTest(mutation=mutation):
                graph, rows = self.fixture()
                alias = graph["nodes"][1]
                if mutation == "ingress":
                    graph["edges"][0]["disabled"] = True
                elif mutation == "egress":
                    graph["edges"][1]["disabled"] = True
                elif mutation == "wrong_field":
                    alias["bitIdentity"]["sourceSymbol"]["path"] = self.declarations[16]["source"]
                elif mutation == "width":
                    target = next(row for row in rows if row["name"] == self.declarations[0]["destination"])
                    target["width"] -= 1
                elif mutation == "extra_driver":
                    graph["edges"].append({**graph["edges"][1], "source": 1})
                elif mutation == "frontend_driver":
                    target = next(row for row in rows if row["name"] == self.declarations[0]["destination"])
                    target["drivers"] = 2
                elif mutation == "location":
                    alias["bitIdentity"]["sourceSymbol"]["location"] = {"fileIndex": 1, "line": 1, "column": 1}
                else:
                    alias["bitDependencies"] = []
                with self.assertRaises(ConnectivityEvidenceError):
                    prove_boundary(graph, rows, self.text, run_negatives=False)

    def archive_fixture(self, directory):
        from design_netlist import _compiler_args
        from tests.test_selected_preprocessor import compiler_context_fixture
        graph, rows = self.fixture()
        native = json.dumps(graph, sort_keys=True).encode()
        graph_path = directory / "graph.json"
        graph_path.write_bytes(native)
        digest = lambda data: hashlib.sha256(data).hexdigest()
        source_name = "selected/soc_ddr4_sim.v"
        source = self.text.encode()
        frontend = json.dumps(rows).encode()
        # Explicit fixture pin substitution lives only in setUp; this never
        # stands in for the CI producer's real pinned runner/native receipts.
        context = compiler_context_fixture({"engine": "cocotb-verilator", "top": "full_chip_dma_tb", "defines": []})
        context["filelist_sha256"] = "1" * 64
        plan_sha = context["plan_sha256"]
        context_sha = digest(json.dumps(context, sort_keys=True, separators=(",", ":")).encode())
        meta = {"profile": "chip-ethernet-ddr-pcie", "mode": "netlist", "elaborated_top": "soc_top",
                "hardware_only_elaboration": True, "selected_simulation_top": "full_chip_dma_tb",
                "parameter_scope": "selected_simulation_instance", "parameter_overrides": {},
                "output_sha256": digest(native), "filelist_sha256": "1" * 64, "plan_sha256": plan_sha,
                "effective_compiler_context": context,
                "selected_source_sha256": {source_name: digest(source), "selected/soc_top.sv": "3" * 64},
                "output": "/original/graph.json",
                "command": _compiler_args("slang-netlist", "soc_top", Path("/original/sources.f"), context=context)
                           + ["--threads", "1", "--save-netlist", "/original/graph.json"]}
        meta["selected_parameter_source"] = {
            "evidence": "elaborated_simulation_instance_parameters", "instance": "full_chip_dma_tb.dut",
            "top_source": "selected/soc_top.sv", "top_source_sha256": "3" * 64,
            "filelist_sha256": "1" * 64, "plan_sha256": plan_sha, "queries": [],
            "effective_compiler_context_sha256": context_sha,
            "parameters_sha256": digest(b"{}")}
        clock = {"name": "ddr_clock", "source": "soc_top.clk_i", "destination": SCOPE + ".clk",
                 "scope": "exact_direct_port_binding_with_compiler_coordinates", "protocol": "clock", "connected_bit_count": 1}
        witness = {"profile": meta["profile"], "netlist_sha256": digest(native),
                   "selected_filelist_sha256": "1" * 64, "selected_plan_sha256": plan_sha,
                   "clock_reset_checks": [clock]}
        metadata_raw, witness_raw = json.dumps(meta).encode(), json.dumps(witness).encode()
        catalog, _ = _catalog()
        command = _compiler_args("slang-report", "soc_top", Path("/original/sources.f"), context=context)
        command += ["--threads", "1", "--variables", "--format", "json", "--scope", SCOPE,
                    "--output", "/original/dfi.frontend.json"]
        for name in sorted(self.expected):
            command += ["--name", SCOPE + "." + name]
        inventory = {"schema_version": 2, "evidence": "source_attested_selected_dfi_internal_alias_connectivity",
                     "scope": SCOPE, "profile": meta["profile"], "bit_connectivity_proven": True,
                     "cdc_qualified": False, "physical_ddr_proven": False, "netlist_sha256": digest(native),
                     "graph_metadata_sha256": digest(metadata_raw), "port_witness_sha256": digest(witness_raw),
                     "filelist_sha256": "1" * 64, "plan_sha256": plan_sha,
                     "effective_compiler_context_sha256": context_sha,
                     "parameter_scope": meta["parameter_scope"], "parameter_overrides": {},
                     "selected_ddr_source": source_name, "selected_ddr_source_sha256": digest(source),
                     "selected_ddr_source_copy": "dfi.controller.v", "frontend_report": "dfi.frontend.json",
                     "frontend_report_sha256": digest(frontend), "probe_catalog_source": catalog.relative_to(ROOT).as_posix(),
                     "probe_catalog_sha256": digest(catalog.read_bytes()), "command": command,
                     "controller_clock_attachment": {key: clock[key] for key in ("name", "source", "destination", "scope")},
                     **prove_boundary(graph, rows, self.text)}
        files = {"actual/dfi-inventory.json": json.dumps(inventory).encode(),
                 "actual/dfi.controller.v": source, "actual/dfi.frontend.json": frontend}
        return graph_path, metadata_raw, witness_raw, files

    def test_offline_replay_binds_exact_archived_frontend_source_graph_and_clock(self):
        with tempfile.TemporaryDirectory() as temporary:
            graph, metadata, witness, files = self.archive_fixture(Path(temporary))
            for mutation in (None, "source_bytes", "frontend_bytes", "proof", "metadata", "witness", "path", "context", "command_defines", "command_undef"):
                with self.subTest(mutation=mutation):
                    content = dict(files)
                    meta_raw, witness_raw = metadata, witness
                    if mutation == "source_bytes":
                        content["actual/dfi.controller.v"] += b"\n// changed\n"
                    elif mutation == "frontend_bytes":
                        content["actual/dfi.frontend.json"] += b"\n"
                    elif mutation in ("proof", "path", "context", "command_defines", "command_undef"):
                        inventory = json.loads(content["actual/dfi-inventory.json"])
                        if mutation == "proof":
                            inventory["connectivity"]["model_consumed_alias_count"] = 64
                        elif mutation == "path":
                            inventory["selected_ddr_source_copy"] = "../dfi.controller.v"
                        elif mutation == "context":
                            inventory["effective_compiler_context_sha256"] = "f" * 64
                        elif mutation == "command_defines":
                            inventory["command"].append("-DCOCOTB_SIM=1")
                        else:
                            inventory["command"].append("-UCOCOTB_SIM")
                        content["actual/dfi-inventory.json"] = json.dumps(inventory).encode()
                    elif mutation == "metadata":
                        meta_raw += b"\n"
                    elif mutation == "witness":
                        witness_raw += b"\n"
                    stream = io.BytesIO()
                    with zipfile.ZipFile(stream, "w") as archive:
                        for name, raw in content.items():
                            archive.writestr(name, raw)
                    stream.seek(0)
                    with zipfile.ZipFile(stream) as archive:
                        if mutation is None:
                            result = replay_archive(archive, "actual/dfi-inventory.json", netlist=graph,
                                                    metadata_raw=meta_raw, witness_raw=witness_raw)
                            self.assertEqual(result["connectivity"]["declared_bit_count"], 1208)
                        else:
                            with self.assertRaises(ConnectivityEvidenceError):
                                replay_archive(archive, "actual/dfi-inventory.json", netlist=graph,
                                               metadata_raw=meta_raw, witness_raw=witness_raw)


if __name__ == "__main__":
    unittest.main()
