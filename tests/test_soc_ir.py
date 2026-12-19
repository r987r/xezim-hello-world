"""#165 canonical SoC schema, source-topology agreement and fail-closed drift."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import soc_ir


class SocIRTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.soc = yaml.safe_load((ROOT / "config/soc.yaml").read_text())
        cls.graph = json.loads((ROOT / "gen/diagrams/noc-topology.json").read_text())
        cls.knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())

    def test_real_generated_graph_and_bus_address_contracts(self):
        result = soc_ir.compile_ir(self.soc, self.graph)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["project"], self.soc["name"])
        self.assertEqual(result["buses"]["data"]["data_bits"], 64)
        self.assertEqual(len(result["instances"]), len(self.graph["instances"]))
        self.assertEqual(len(result["links"]), len(self.graph["connections"]))
        self.assertEqual(len(result["subsystems"]), len(self.soc["subsystems"]))
        self.assertIn("data:memory0.ddr0", {r["plane"] + ":" + r["name"]
                                          for r in result["address_map"]})
        self.assertIn("not_rtl_elaboration", result["evidence"])
        self.assertTrue(soc_ir.verify_ir(result, self.soc, self.graph))

    def test_canonical_semantics_ignore_named_row_order(self):
        original = soc_ir.compile_ir(self.soc, self.graph)
        changed = copy.deepcopy(self.soc)
        changed["subsystems"].reverse()
        changed["memory_targets"].reverse()
        changed["address_map"]["data"].reverse()
        for net in changed["networks"].values():
            if "outputs" in net:
                net["outputs"].reverse()
            if "reachable_subsystems" in net:
                net["reachable_subsystems"].reverse()
        self.assertEqual(soc_ir.compile_ir(changed, self.graph), original)

    def test_source_ir_preserves_emitter_order_and_isolates_values(self):
        for path in ("config/soc.yaml",
                     "config/projects/ethernet-cpu-ddr-pcie/soc.yaml"):
            with self.subTest(path=path):
                source = yaml.safe_load((ROOT / path).read_text())
                ir = soc_ir.compile_source_ir(source)
                self.assertEqual(soc_ir.emitter_config(ir), source)
                reordered = copy.deepcopy(source)
                reordered["subsystems"].reverse()
                reordered["memory_targets"].reverse()
                changed = soc_ir.compile_source_ir(reordered)
                self.assertEqual(ir["canonical_config_sha256"],
                                 changed["canonical_config_sha256"])
                self.assertEqual(soc_ir.emitter_config(changed), reordered)
                resolved = soc_ir.emitter_config(ir)
                resolved["subsystems"][0]["name"] = "mutated"
                self.assertEqual(soc_ir.emitter_config(ir), source)

    def test_source_ir_rejects_tampered_values_and_order(self):
        ir = soc_ir.compile_source_ir(self.soc)
        bad = copy.deepcopy(ir)
        bad["config"]["subsystems"][0]["name"] = "foreign"
        with self.assertRaises(soc_ir.SocIRError):
            soc_ir.emitter_config(bad)
        bad = copy.deepcopy(ir)
        bad["emission_order"]["subsystems"].pop()
        bad["source_ir_sha256"] = soc_ir.digest({
            k: v for k, v in bad.items() if k != "source_ir_sha256"})
        with self.assertRaisesRegex(soc_ir.SocIRError, "emission order"):
            soc_ir.emitter_config(bad)

    def test_reject_dropped_link_unknown_port_or_missing_instance(self):
        for kind in ("duplicate", "missing", "foreign_port", "foreign_subsystem"):
            doc = copy.deepcopy(self.graph)
            cfg = copy.deepcopy(self.soc)
            if kind == "duplicate":
                doc["connections"].append(copy.deepcopy(doc["connections"][0]))
            if kind == "missing":
                doc["connections"][0]["to"]["instance"] = "missing_target"
            if kind == "foreign_port":
                doc["connections"][0]["from"]["port"] = ""
            if kind == "foreign_subsystem":
                cfg["subsystems"][0]["name"] = "unimplemented_soc"
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                soc_ir.compile_ir(cfg, doc)

    def test_reject_source_config_change_even_when_graph_unchanged(self):
        result = soc_ir.compile_ir(self.soc, self.graph)
        changed = copy.deepcopy(self.soc)
        changed["buses"]["data"]["data_bits"] = 128
        with self.assertRaisesRegex(soc_ir.SocIRError, "differs"):
            soc_ir.verify_ir(result, changed, self.graph)

    def test_reject_address_overlap_using_existing_validator(self):
        changed = copy.deepcopy(self.soc)
        changed["address_map"]["data"][3]["base"] = changed["address_map"]["data"][2]["base"]
        with self.assertRaises(ValueError):
            soc_ir.compile_ir(changed, self.graph)

    def test_json_is_stable_and_check_rejects_tampered_snapshot(self):
        result = soc_ir.compile_ir(self.soc, self.graph)
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "soc-ir.json"
            dest.write_bytes(soc_ir.encoded(result))
            self.assertEqual(dest.read_bytes(), soc_ir.encoded(
                soc_ir.compile_ir(self.soc, self.graph)))
            tampered = json.loads(dest.read_text())
            tampered["instances"][0]["module"] = "fabricated_chip"
            with self.assertRaisesRegex(soc_ir.SocIRError, "differs"):
                soc_ir.verify_ir(tampered, self.soc, self.graph)

    def test_build_plan_resolves_actual_typed_ports_links_and_routes(self):
        plan = soc_ir.compile_build_ir(self.soc, self.knobs)
        self.assertEqual(soc_ir.validate_build_ir(plan, self.soc, self.knobs), plan)
        self.assertEqual(soc_ir.validate_build_ir(json.loads(soc_ir.encoded(plan))), plan)
        ports = {row["id"]: row for row in plan["noc_ports"]}
        for link in plan["noc_links"]:
            source = ports[link["from"]["network"] + "." + link["from"]["endpoint"]]
            target = ports[link["to"]["network"] + "." + link["to"]["endpoint"]]
            self.assertEqual((source["direction"], target["direction"]), ("output", "input"))
            self.assertEqual((source["role"], target["role"]), ("initiator", "target"))
            self.assertFalse(source["exposed"])
            self.assertFalse(target["exposed"])
            for key in ("protocol", "addr_width", "data_width", "id_width", "user_width", "clock", "reset"):
                self.assertEqual(source[key], target[key], (link["id"], key))
                self.assertEqual(source[key], link[key], (link["id"], key))
        route = plan["noc_routes"]["compute0_local_data.cpu"]
        expected = next(row for row in route if row["base"] == 0x11000000)
        self.assertEqual(expected["destination"], "s_compute1_local_data_sram")
        self.assertEqual(expected["networks"],
                         ["compute0_local_data", "global_data", "compute1_local_data"])
        self.assertEqual(plan["source_locks"], soc_ir.load_source_locks(ROOT))
        self.assertIn("not_elaborated", plan["evidence"])

    def test_existing_project_and_selected_litedram_preserve_source_backend(self):
        import ddr_chip
        direct = yaml.safe_load((ROOT / "config/projects/ethernet-cpu-ddr-pcie/soc.yaml").read_text())
        selected = ddr_chip.variant_configuration(self.soc)
        for cfg, variant in ((direct, "default"), (selected, "ethernet-ddr-pcie")):
            with self.subTest(variant=variant, project=cfg["name"]):
                plan = soc_ir.compile_build_ir(cfg, self.knobs, variant=variant)
                self.assertEqual(soc_ir.emitter_config(plan["source_ir"]), cfg)
                self.assertEqual(plan["variant"], variant)
                self.assertEqual(soc_ir.validate_build_ir(plan), plan)
        backend = next(row["simulation"]["backend"] for row in selected["memory_targets"]
                       if row["name"] == "memory0.ddr0")
        self.assertEqual(backend, "litedram_sim")

    def test_resigned_graph_corruption_is_not_a_valid_build_plan(self):
        original = soc_ir.compile_build_ir(self.soc, self.knobs)
        for corruption in ("endpoint", "link", "width", "route", "clock", "reset", "claim"):
            with self.subTest(corruption=corruption):
                changed = copy.deepcopy(original)
                if corruption == "endpoint":
                    changed["noc_links"][0]["to"]["endpoint"] = "missing_required_port"
                elif corruption == "link":
                    changed["noc_links"].append(copy.deepcopy(changed["noc_links"][0]))
                elif corruption == "width":
                    changed["noc_ports"][0]["id_width"] += 1
                elif corruption == "route":
                    changed["noc_routes"]["compute0_local_data.cpu"][0]["destination"] = "foreign_target"
                elif corruption in ("clock", "reset"):
                    changed["noc_ports"][0][corruption] = "foreign_domain"
                else:
                    changed["runtime_pass"] = True
                changed["build_ir_sha256"] = soc_ir.digest({
                    key: value for key, value in changed.items() if key != "build_ir_sha256"})
                with self.assertRaisesRegex(soc_ir.SocIRError, "resolved typed NoC plan"):
                    soc_ir.validate_build_ir(changed)

    def test_invalid_source_selection_fails_before_any_output(self):
        import floonoc_gen
        for corruption in ("protocol", "address", "clock", "reset", "backend", "id_budget"):
            with self.subTest(corruption=corruption), tempfile.TemporaryDirectory() as tmp:
                cfg, knobs = copy.deepcopy(self.soc), copy.deepcopy(self.knobs)
                if corruption == "protocol":
                    cfg["buses"]["data"]["protocol"] = "axi4_lite"
                elif corruption == "address":
                    cfg["address_map"]["data"][1]["base"] = cfg["address_map"]["data"][0]["base"]
                elif corruption in ("clock", "reset"):
                    cfg["subsystems"][0][corruption + "_domain"] = "unresolved"
                elif corruption == "backend":
                    cfg["fabrics"]["global_config"]["backend"] = "unregistered"
                else:
                    knobs["fabric_parameters"]["global_data"]["MaxUniqueIds"] = 17
                output = Path(tmp) / "absent"
                with self.assertRaises(ValueError):
                    floonoc_gen.generate_all(cfg, knobs, output, "never-run-invalid-plan")
                self.assertFalse(output.exists())

    def test_stale_plan_inputs_and_source_locks_fail_before_output(self):
        import floonoc_gen
        original = soc_ir.compile_build_ir(self.soc, self.knobs)
        cfg = copy.deepcopy(self.soc)
        cfg["boot"]["flash_slot_stride"] *= 2
        with self.assertRaisesRegex(soc_ir.SocIRError, "selected SoC"):
            soc_ir.validate_build_ir(original, soc=cfg)
        knobs = copy.deepcopy(self.knobs)
        knobs["fabric_parameters"]["local_data"]["MaxTxns"] += 1
        with self.assertRaisesRegex(soc_ir.SocIRError, "interface contracts"):
            soc_ir.validate_build_ir(original, knobs=knobs)
        locks = soc_ir.load_source_locks(ROOT)
        locks["config/ip.lock.yaml"] = "0" * 64
        stale = soc_ir.compile_build_ir(self.soc, self.knobs, locks=locks)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "absent"
            with self.assertRaisesRegex(ValueError, "source locks differ"):
                floonoc_gen.generate_all(self.soc, self.knobs, output,
                                         "never-run-stale-lock", build_ir=stale)
            self.assertFalse(output.exists())

    def test_source_locks_come_from_named_regular_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(soc_ir.SocIRError, "source lock"):
                soc_ir.load_source_locks(root)
            for relative in soc_ir.BUILD_LOCK_FILES:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((ROOT / relative).read_bytes())
            self.assertEqual(soc_ir.load_source_locks(root), soc_ir.load_source_locks(ROOT))
            (root / "Bender.lock").unlink()
            (root / "Bender.lock").symlink_to(ROOT / "Bender.lock")
            with self.assertRaisesRegex(soc_ir.SocIRError, "source lock"):
                soc_ir.load_source_locks(root)


if __name__ == "__main__":
    unittest.main()
