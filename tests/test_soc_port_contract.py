"""Coordinate and source-IR negatives; actual graph qualification stays in CI."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from soc_ir import compile_source_ir
from soc_port_contract import axi_layout, lite_layout, build_contract, _ddr_port_catalog
from soc_netlist_ports import prove_contract, _strict_links
from real_netlist_contract import ConnectivityEvidenceError


class GeneratedSocPortContractTests(unittest.TestCase):
    def setUp(self):
        self.config = yaml.safe_load((ROOT / "config/soc.yaml").read_text())
        self.noc = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())

    def spec(self):
        return build_contract(compile_source_ir(self.config), self.noc,
                              profile="chip-boot", compiled_top="full_chip_tb",
                              filelist_sha256="a" * 64)

    def test_pulp_packed_coordinates_keep_all_payload_and_id_bits(self):
        (request_width, request), (response_width, response) = axi_layout(64, 64, 4)
        self.assertEqual((request_width, response_width), (281, 84))
        self.assertEqual(request["awid"], (277, 280))
        self.assertEqual(request["wdata"], (112, 175))
        self.assertEqual(response["awready"], (83, 83))
        self.assertEqual(response["rid"], (68, 71))
        # The old exporter clips this actual mapping to [4:63]. The expected
        # contract must preserve all 64 source bits, not adopt its bad output.
        self.assertEqual(response["rdata"], (4, 67))
        self.assertEqual(axi_layout(32, 32, 1)[1][1]["rdata"], (4, 35))
        request, response = lite_layout(32, 32)
        self.assertEqual((request[0], response[0]), (111, 41))
        self.assertEqual(response[1]["arready"], (35, 35))
        self.assertEqual(response[1]["rdata"], (3, 34))
        self.assertEqual(response[1]["rvalid"], (0, 0))

    def test_configured_cpu_identity_is_reused_not_compute1_allowlist(self):
        renamed = "worker7"
        for row in self.config["subsystems"]:
            if row["name"] == "compute1":
                row["name"] = renamed
        self.config["boot"]["secondary"] = renamed
        for row in self.noc["masters"] + self.noc["slaves"]:
            row["name"] = row["name"].replace("compute1", renamed)
            row["network"] = row["network"].replace("compute1", renamed)
        spec = self.spec()
        self.assertTrue(any(row["source"] == "soc_top.u_id_mux_worker7.mst_req_o"
                            for row in spec["links"]))
        self.assertFalse(any("compute1" in row["source"] for row in spec["links"]))
        self.assertEqual({row["plane"] for row in spec["protocol_boundaries"]}, {"config", "data"})

    def test_missing_noc_identity_and_forged_source_ir_fail_closed(self):
        self.noc["masters"] = [row for row in self.noc["masters"]
                               if row["name"] != "m_compute1_local_data_cpu"]
        with self.assertRaisesRegex(ValueError, "missing selected CPU NoC"):
            self.spec()
        ir = compile_source_ir(self.config)
        ir["config"]["subsystems"][0]["name"] = "foreign"
        with self.assertRaisesRegex(ValueError, "source IR identity"):
            build_contract(ir, self.noc, profile="chip-boot", compiled_top="full_chip_tb",
                           filelist_sha256="a" * 64)

    def fixture(self, spec):
        """Native-v4-shaped fixture with explicit parent signal coordinates."""
        nodes = {}
        edges = []
        for link in _strict_links(spec):
            for path, width, direction in (
                    (link.source, link.source_width, link.source_direction),
                    (link.destination, link.destination_width, link.destination_direction)):
                if path not in nodes:
                    nodes[path] = dict(id=len(nodes) + 1, kind="Port", path=path,
                                       name=path.rsplit(".", 1)[1], direction=direction,
                                       bounds=[0, width - 1], bindings=[])
            actual = list(link.source_slice if link.source_width >= link.destination_width else link.destination_slice)
            symbol = link.source if link.source_direction == "In" else "fixture." + link.name
            for path, bounds in ((link.source, link.source_slice), (link.destination, link.destination_slice)):
                if path != symbol:
                    nodes[path]["bindings"].append(dict(portBounds=list(bounds), symbolBounds=actual, symbol={"path": symbol}))
            edges.append(dict(source=nodes[link.source]["id"], target=nodes[link.destination]["id"],
                              bounds=actual, symbol={"path": symbol}, edgeKind="None", disabled=False))
        return dict(version=4, nodes=list(nodes.values()), edges=edges, fileTable=[])

    def test_original_coordinate_projection_and_negative_controls(self):
        spec = self.spec()
        graph = self.fixture(spec)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "graph.json"
            path.write_text(json.dumps(graph))
            result = prove_contract(path, spec, run_negatives=True)
            self.assertEqual(len(result["checks"]), 775)
            self.assertEqual(len(result["clock_reset_checks"]), 43)
            self.assertEqual(len(result["negative_controls"]), 10)
            self.assertTrue(all(row["rejected"] for row in result["negative_controls"]))
            # Reproduce the measured old-exporter truncation with legitimate
            # remaining low bits; a green two-bundle control cannot hide it.
            source = next(node["id"] for node in graph["nodes"]
                          if node["path"] == "soc_top.u_noc.m_compute1_local_data_cpu_rdata")
            edge = next(edge for edge in graph["edges"] if edge["source"] == source)
            edge["bounds"] = [4, 63]
            path.write_text(json.dumps(graph))
            with self.assertRaisesRegex(ConnectivityEvidenceError, r"compute1_data_rdata: missing enabled driver"):
                prove_contract(path, spec)

    def test_scalar_input_source_is_only_exact_root_clock_or_reset(self):
        spec = self.spec()
        clock = next(row for row in spec["links"] if row["protocol"] == "clock")
        clock["source"] = "soc_top.other_clock"
        with self.assertRaisesRegex(ConnectivityEvidenceError, "root clock/reset"):
            _strict_links(spec)
        spec = self.spec()
        signal = next(row for row in spec["links"] if row["field"] == "id")
        signal["source_direction"] = "In"
        with self.assertRaisesRegex(ConnectivityEvidenceError, "input source must be an enclosing"):
            _strict_links(spec)

    def test_wrong_local_width_or_bit_offset_is_rejected(self):
        spec = self.spec()
        lane = next(row for row in spec["links"] if row["name"] == "compute1_wb1_to_mux_request")
        self.assertEqual(lane["destination_slice"], [111, 221])
        self.assertEqual((lane["source_width"], lane["destination_width"]), (111, 222))
        bad = copy.deepcopy(spec)
        next(row for row in bad["links"] if row["name"] == lane["name"])["destination_slice"] = [110, 221]
        with self.assertRaisesRegex(ConnectivityEvidenceError, "ambiguous exact SoC geometry"):
            _strict_links(bad)

    def test_noc_contract_reuses_selected_network_protocols_and_endpoint_catalog(self):
        directory = ROOT / "gen/noc/floonoc"
        manifest = json.loads((directory / "manifest.json").read_text())
        catalog = {}
        for name, record in manifest["networks"].items():
            value = yaml.safe_load((directory / record["config"]).read_text())
            catalog[name] = {"protocols": value["protocols"], "endpoints": value["endpoints"], "plane": record["plane"]}
        spec = build_contract(compile_source_ir(self.config), self.noc, profile="chip-boot",
                              compiled_top="full_chip_tb", filelist_sha256="a" * 64,
                              noc_network_catalog=catalog)
        self.assertEqual(len(_strict_links(spec)), 2021)
        self.assertEqual(len([row for row in spec["links"] if row["name"].startswith("noc_link_")]), 38)
        for protocol in catalog["global_config"]["protocols"]:
            protocol["id_width"] += 1
        with self.assertRaisesRegex(ValueError, "inter-network AXI geometry mismatch"):
            build_contract(compile_source_ir(self.config), self.noc, profile="chip-boot",
                           compiled_top="full_chip_tb", filelist_sha256="a" * 64,
                           noc_network_catalog=catalog)

    def test_selected_optin_has_explicit_guards_peripheral_domains_and_ddr_wishbone(self):
        directory = ROOT / "gen/projects/xezim_soc_dv/variants/ethernet-ddr-pcie"
        chip = json.loads((directory / "rtl/manifest.json").read_text())
        # Declaration-only unit geometry; actual selected opt-in closure is
        # generated and re-elaborated in CI, not fabricated from this fixture.
        noc = self.noc
        widths = _ddr_port_catalog().emitted_port_widths((directory / "controller/gateware/soc_ddr4_sim.v").read_text())
        spec = build_contract(compile_source_ir(self.config), noc, profile="chip-ethernet-ddr-pcie",
                              compiled_top="full_chip_tb", filelist_sha256="a" * 64,
                              chip_manifest=chip, ddr_port_widths=widths)
        _strict_links(spec)
        guarded = [row for row in spec["links"] if row["relationship"] == "guarded_identity"]
        self.assertEqual(len(guarded), 78)
        self.assertEqual({row["condition"]["symbol"] for row in guarded},
                         {"soc_top.ddr_init_mode_i", "soc_top.ddr_negative_mode_i"})
        self.assertEqual(set(spec["clock_domains"]), {"soc", "gmii_rx", "gmii_tx"})
        self.assertEqual(len([row for row in spec["links"] if row["name"].startswith("ddr_wb_ctrl_")]), 11)
        self.assertEqual(len([row for row in spec["links"] if row["protocol"] == "pcie-tlp"]), 17)


class SourceReviewAttachmentArchiveTests(unittest.TestCase):
    def test_archives_exact_selected_actor_manifest_with_original_plan_identity(self):
        import hashlib
        from unittest.mock import patch
        from soc_port_contract import archive_source_review
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "config").mkdir()
            (root / "config/soc.yaml").write_text("name: example\n")
            selected = root / "selected"
            selected.mkdir()
            chip = (ROOT / "gen/chip/manifest.json").read_bytes()
            (selected / "manifest.json").write_bytes(chip)
            (selected / "plan.json").write_text(json.dumps({"report": {
                "address_map": {"config": "config/soc.yaml"},
                "axi": {"actors": "selected/manifest.json"}}}))
            with patch("soc_port_contract.selected", return_value={"source_list": selected / "sources.f",
                       "plan_sha256": "a" * 64, "filelist_sha256": "b" * 64}):
                result = archive_source_review(root, "chip-boot", root / "evidence")
            document = result["documents"]["chip_manifest"]
            self.assertEqual(document["source_path"], "selected/manifest.json")
            self.assertEqual(document["sha256"], hashlib.sha256(chip).hexdigest())
            self.assertEqual((root / "evidence" / document["archive_path"]).read_bytes(), chip)
            self.assertEqual(result["filelist_sha256"], "b" * 64)


if __name__ == "__main__":
    unittest.main()
