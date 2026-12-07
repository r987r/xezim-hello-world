"""Exact selected RTL comparisons use verified generated archives."""
import hashlib
import copy
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from zipfile import ZipFile
import yaml
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from selected_rtl_provenance import archive_selected_filelist
from design_explorer import selected_variant_diff, selected_variant_markdown
from design_explorer import (elaborated_port_signatures, elaborated_variant_difference,
                             elaborated_variant_markdown, validate_elaborated_snapshot,
                             elaborated_binding_key, selected_csr_windows, _semantic_snapshot_digest)
from historical_ports import selected_review_documents, verify_parameter_queries


def make(root, content):
    top = root / "gen/chip/soc_top.sv"
    top.parent.mkdir(parents=True)
    top.write_text(content)
    tb = root / "dv/full_chip_tb.sv"
    tb.parent.mkdir(parents=True)
    tb.write_text("module full_chip_tb; endmodule\n")
    out = root / ".tools/regression/example"
    out.mkdir(parents=True)
    sources = [str(top), str(tb)]
    flist = out / "sources.f"
    flist.write_text("\n".join(sources) + "\n")
    test = {"engine":"cocotb-verilator", "sources":"noc", "top":"full_chip_tb"}
    (root / "config").mkdir()
    (root / "config/regression.yaml").write_text(yaml.safe_dump({"tests":{"example":test}}))
    ident = {"legacy_target":"example", "identity_sha256":"test",
             "config_sha256":"test",
             "selection":{"filelist_sha256":hashlib.sha256(flist.read_bytes()).hexdigest()}}
    plan = {**test, "target":"example", "source_target":"noc",
            "sources":sources, "includes":[], "defines":[], "args":[], "identity":ident}
    (out / "plan.json").write_text(json.dumps(plan))
    (out / "identity.json").write_text(json.dumps(ident))
    archive_selected_filelist(root, "example", test, plan, flist)
    return top


class SelectedVariantDiffTests(unittest.TestCase):
    def setUp(self):
        self.temp_a, self.temp_b = TemporaryDirectory(), TemporaryDirectory()
        self.addCleanup(self.temp_a.cleanup)
        self.addCleanup(self.temp_b.cleanup)
        self.a, self.b = Path(self.temp_a.name), Path(self.temp_b.name)
        self.src_a = make(self.a, "module soc_top; wire a; endmodule\n")
        self.src_b = make(self.b, "module soc_top; wire b; endmodule\n")

    def test_real_archive_diff_and_text(self):
        v = selected_variant_diff(self.a,"example",self.b,"example")
        self.assertTrue(v["selected_soc_top_text"]["changed"])
        self.assertIn("gen/chip/soc_top.sv", v["rtl_sources"]["changed"])
        self.assertIn("wire a", selected_variant_markdown(v))
        self.assertIn("wire b", selected_variant_markdown(v))
        self.assertIn("not elaboration", selected_variant_markdown(v))

    def test_selected_compiler_contract_tracks_actual_top_and_filelist(self):
        result = selected_variant_diff(self.a, "example", self.b, "example")
        selected = result["selected_compiler_contract"]
        self.assertEqual(selected["evidence"], "compiler_source_selected_not_elaborated")
        self.assertIn("filelist_sha256", selected["changed"])
        self.assertNotIn("identity_sha256", selected["changed"])
        self.assertNotIn("manifest_sha256", selected["changed"])
        md = selected_variant_markdown(result)
        self.assertIn("Selected compiler and hardware selection", md)
        self.assertIn("filelist_sha256", md)
        self.assertIn("not physical pin proof", md)

    def test_foreign_source_fails_closed(self):
        self.src_b.write_text("module soc_top; wire forged; endmodule\n")
        with self.assertRaisesRegex(ValueError,"modified"):
            selected_variant_diff(self.a,"example",self.b,"example")
        self.src_b.write_text("module soc_top; wire b; endmodule\n")
        folder = self.b / ".tools/regression/example"
        manifest = json.loads((folder / "selected-rtl-manifest.json").read_text())
        (self.b / manifest["archive"] / "gen/chip/soc_top.sv").write_text("forged")
        with self.assertRaisesRegex(ValueError,"mismatch"):
            selected_variant_diff(self.a,"example",self.b,"example")


class ExplicitCombinedReviewTests(unittest.TestCase):
    profile = "chip-ethernet-ddr-pcie"

    def setUp(self):
        from run_workspace import reserve_materialized_run
        from test_identity import selected as identity
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "config").mkdir()
        (self.root / "config/soc.yaml").write_text("name: test_soc\n")
        self.definition = yaml.safe_load((ROOT / "config/regression.yaml").read_text())["tests"][self.profile]
        self.tests = {self.profile: self.definition}
        (self.root / "config/regression.yaml").write_text(yaml.safe_dump({"tests": self.tests}))
        self.first, self.second = [
            self.prepare(i, identity, reserve_materialized_run) for i in (1, 2)
        ]

    def prepare(self, i, identity, reserve):
        seed = identity(self.profile, self.definition, run_id=f"local-{i:012x}", root=ROOT)
        def write(folder):
            top = folder / "variant/soc_top.sv"
            top.parent.mkdir()
            top.write_text(f"module soc_top; wire v{i}; endmodule\n")
            (folder / "sources.f").write_text(str(top) + "\n")
        folder, ident = reserve(self.root / ".tools/runs", seed, write, plan=self.definition)
        filelist = folder / "sources.f"
        plan = {**self.definition, "target": self.profile, "source_target": "noc",
                "stage": "files", "identity": ident,
                "sources": filelist.read_text().splitlines(), "includes": [], "defines": [], "args": []}
        (folder / "plan.json").write_text(json.dumps(plan))
        archive_selected_filelist(self.root, self.profile, self.definition, plan, filelist, directory=folder)
        return folder

    def test_exact_explicit_readers_ignore_other_preparation(self):
        from hardware_variants import catalog
        from lint_rtl import verify_plan
        from selected_rtl_provenance import selected
        for folder in (self.first, self.second):
            self.assertEqual(selected(self.root, self.profile, files_workspace=folder)["source_list"],
                             folder / "sources.f")
            self.assertEqual(verify_plan(self.root, self.profile, "full_chip_tb", files_workspace=folder),
                             folder / "sources.f")
        diff = selected_variant_diff(self.root, self.profile, self.root, self.profile,
                                     before_workspace=self.first, after_workspace=self.second)
        self.assertTrue(diff["selected_soc_top_text"]["changed"])
        self.assertNotEqual(diff["before"]["sha"], diff["after"]["sha"])
        self.assertEqual(catalog(self.root, self.tests)["variants"][0]["verified_profiles"], [])
        with self.assertRaisesRegex(ValueError, "--files-workspace"):
            catalog(self.root, self.tests, require_resolved=True)
        self.assertEqual(catalog(self.root, self.tests, files_workspace=self.first)["variants"][0]
                         ["verified_profiles"], [self.profile])

    def test_no_implicit_selection_mirrors_or_dirty_files(self):
        from selected_rtl_provenance import selected
        with self.assertRaisesRegex(ValueError, "--files-workspace"):
            selected(self.root, self.profile)
        with self.assertRaisesRegex(ValueError, "checkout-owned"):
            selected(self.root, self.profile, files_workspace=self.root.parent)
        (self.first / "result.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "files-only"):
            selected(self.root, self.profile, files_workspace=self.first)
        (self.second / "variant/soc_top.sv").write_text("unverified")
        with self.assertRaisesRegex(ValueError, "modified"):
            selected(self.root, self.profile, files_workspace=self.second)
        mirror = self.root / ".tools/regression" / self.profile
        mirror.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "mirror forbidden"):
            selected(self.root, self.profile, files_workspace=self.second)


class ElaboratedSemanticDiffTests(unittest.TestCase):
    def setUp(self):
        self.record = json.loads((ROOT / "config/design-a-historical-ports.json").read_text())
        self.before = self.record["default"]["semantic_snapshot"]
        self.after = self.record["opt_in"]["semantic_snapshot"]

    def resign(self, value):
        value["snapshot_sha256"] = _semantic_snapshot_digest(
            {k: v for k, v in value.items() if k != "snapshot_sha256"})
        return value

    def test_actual_retained_ports_and_binding_semantics_preserve_evidence_scope(self):
        result = elaborated_variant_difference(self.before, self.after)
        self.assertEqual(set(result["ports"]["added"]), self.after["ports"].keys() - self.before["ports"].keys())
        self.assertEqual(result["direct_bindings"]["before"], self.before["direct_bindings"])
        self.assertEqual(result["direct_bindings"]["after"], self.after["direct_bindings"])
        for category in ("clock_reset_bindings", "csr_map"):
            if any(value[category]["status"] == "unavailable" for value in (self.before, self.after)):
                self.assertEqual(result[category]["status"], "unavailable")
        self.assertFalse(result["cdc_qualified"])
        self.assertFalse(result["runtime_traffic_observed"])
        md = elaborated_variant_markdown(result)
        if not result["parameter_selection"]["matches_simulation_parameters"]:
            self.assertIn("standalone hardware-top defaults", md)
        else:
            self.assertIn("compiler-evaluated selected simulation instances", md)
        self.assertIn(self.before["source"]["graph_sha256"], md)

    def test_slice_replica_and_named_source_order_are_not_hardware_changes(self):
        self.assertEqual(
            elaborated_port_signatures({"top.bus": [["Out", 31, 16], ["Out", 0, 15], ["Out", 31, 16]]}),
            elaborated_port_signatures({"top.bus": [["Out", 31, 0]]}))
        after = copy.deepcopy(self.before)
        for key in ("ports", "direct_bindings", "source_files", "source_locks"):
            after[key] = dict(reversed(list(after[key].items())))
        cfg = after["declarations"]["configuration"]
        cfg["subsystems"].reverse()
        cfg["address_map"]["data"].reverse()
        result = elaborated_variant_difference(self.before, self.resign(after))
        self.assertFalse(result["ports"]["changed"])
        self.assertFalse(result["direct_bindings"]["changed"])
        self.assertFalse(result["declarations"]["changed"])

    def test_real_width_change_and_declared_csr_change_keep_separate_tiers(self):
        after = copy.deepcopy(self.before)
        name = next(k for k, p in after["ports"].items() if p["width"] > 8)
        after["ports"][name]["bounds"][1] -= 1
        after["ports"][name]["width"] -= 1
        cfg = after["declarations"]["configuration"]
        cfg["address_map"]["config"][0]["base"] = "0x70000000"
        result = elaborated_variant_difference(self.before, self.resign(after))
        self.assertIn("width", result["ports"]["changed"][name])
        self.assertIn("address_map", result["declarations"]["changed"])
        self.assertEqual(result["declarations"]["evidence"], self.before["declarations"]["evidence"])
        self.assertEqual(after["csr_map"], self.before["csr_map"])

    def test_packed_endpoint_fields_are_distinct_semantic_bindings(self):
        from design_explorer import elaborated_binding_key

        before = copy.deepcopy(self.before)
        sample = copy.deepcopy(next(iter(before["direct_bindings"].values())))
        before["direct_bindings"] = {}
        for field, low in (("valid", 0), ("ready", 1)):
            row = {**sample, "protocol": "axi4", "channel": "aw", "field": field,
                   "packed_slice": [low, low], "connected_bit_count": 1}
            before["direct_bindings"][elaborated_binding_key(row)] = row
        after = copy.deepcopy(before)
        changed = next(key for key in after["direct_bindings"] if "/ready]" in key)
        after["direct_bindings"][changed]["packed_slice"] = [2, 2]
        result = elaborated_variant_difference(self.resign(before), self.resign(after))
        self.assertEqual(result["direct_bindings"]["unchanged"], 1)
        self.assertEqual(set(result["direct_bindings"]["changed"]), {changed})
        self.assertIn("packed_slice", result["direct_bindings"]["changed"][changed])

    def test_partial_overlap_gap_and_direction_conflict_fail_closed(self):
        for rows in ([["In", 0, 15], ["In", 8, 31]],
                     [["In", 0, 7], ["In", 16, 31]],
                     [["In", 0, 15], ["Out", 16, 31]]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                elaborated_port_signatures({"top.bus": rows})

    def test_projection_tampering_foreign_run_and_unproven_parameter_promotion_rejected(self):
        bad = copy.deepcopy(self.before)
        bad["source"]["graph_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            validate_elaborated_snapshot(bad)
        with self.assertRaisesRegex(ValueError, "another graph"):
            validate_elaborated_snapshot(self.before, self.record["opt_in"])
        bad = copy.deepcopy(self.before)
        bad["parameter_selection"]["simulation_parameters_attested"] = not bad["parameter_selection"]["simulation_parameters_attested"]
        with self.assertRaisesRegex(ValueError, "parameter selection"):
            validate_elaborated_snapshot(self.resign(bad))
        bad = copy.deepcopy(self.before)
        bad["cdc_qualified"] = True
        with self.assertRaisesRegex(ValueError, "evidence tier"):
            validate_elaborated_snapshot(self.resign(bad))

    def test_connection_clock_and_csr_changes_remain_distinct(self):
        before, after = copy.deepcopy(self.before), copy.deepcopy(self.before)
        old_name, binding = next(iter(after["direct_bindings"].items()))
        del after["direct_bindings"][old_name]
        binding["destination"] += "_other"
        after["direct_bindings"][elaborated_binding_key(binding)] = binding
        for snapshot, clock, address in ((before, "soc_top.clk_i", "0x40000000"),
                                         (after, "soc_top.ddr_clk_i", "0x40000004")):
            snapshot["clock_reset_bindings"] = {
                "status": "available", "evidence": "selected_clock_reset_dependencies_not_polarity_or_cdc_safety",
                "values": {clock + " -> soc_top.u_noc.clk_i": {
                    "source": clock, "destination": "soc_top.u_noc.clk_i", "protocol": "clock"}}}
            snapshot["csr_map"] = {
                "status": "available", "evidence": "hash_verified_selected_csr_map_not_runtime_access",
                "sha256": "a" * 64,
                "values": {"register:boot.reset_ctrl.control": {"address": address}}}
            self.resign(snapshot)
        result = elaborated_variant_difference(before, after)
        self.assertEqual(len(result["direct_bindings"]["removed"]), 1)
        self.assertEqual(len(result["direct_bindings"]["added"]), 1)
        self.assertEqual(len(result["clock_reset_bindings"]["added"]), 1)
        self.assertIn("address", result["csr_map"]["changed"]["register:boot.reset_ctrl.control"])
        self.assertFalse(result["ports"]["changed"])
        self.assertFalse(result["cdc_qualified"])
        after["clock_reset_bindings"]["evidence"] = "cdc_qualified"
        with self.assertRaisesRegex(ValueError, "evidence tier"):
            elaborated_variant_difference(before, self.resign(after))

    def test_selected_parameter_values_compare_with_their_own_provenance(self):
        before, after = copy.deepcopy(self.before), copy.deepcopy(self.before)
        for snapshot, enabled in ((before, "1'b0"), (after, "1'b1")):
            overrides = {"DmaEnable": enabled}
            snapshot["parameter_selection"] = {
                "scope": "selected_simulation_instance", "simulation_parameters_attested": True,
                "overrides": overrides, "source": {
                    "evidence": "elaborated_simulation_instance_parameters",
                    "instance": snapshot["source"]["simulation_top"] + ".dut",
                    "filelist_sha256": snapshot["source"]["filelist_sha256"],
                    "plan_sha256": "1" * 64, "top_source_sha256": "2" * 64,
                    "parameters_sha256": _semantic_snapshot_digest(overrides)},
                "queries": [{"name": "DmaEnable", "output": "parameter-DmaEnable.json", "output_sha256": "3" * 64}]}
            self.resign(snapshot)
        result = elaborated_variant_difference(before, after)
        self.assertTrue(result["parameter_selection"]["matches_simulation_parameters"])
        self.assertEqual(result["parameter_selection"]["changes"]["DmaEnable"],
                         {"before": "1'b0", "after": "1'b1"})
        after["parameter_selection"]["source"]["filelist_sha256"] = "4" * 64
        with self.assertRaisesRegex(ValueError, "parameter selection"):
            elaborated_variant_difference(before, self.resign(after))

    def test_selected_csr_window_change_is_not_a_register_map_claim(self):
        before, after = copy.deepcopy(self.before), copy.deepcopy(self.before)
        for snapshot, size in ((before, "0x1000"), (after, "0x4000")):
            declaration = snapshot["declarations"]
            declaration["evidence"] = "hash_verified_selected_configuration_not_wiring"
            window = next(row for row in declaration["configuration"]["address_map"]["config"]
                          if row["name"] == "memory0.ctrl")
            window["size"] = size
            snapshot["csr_windows"] = {
                "status": "available", "evidence": "hash_verified_selected_csr_apertures_not_register_behavior",
                "sha256": declaration["sha256"], "values": selected_csr_windows(declaration["configuration"])}
            snapshot["csr_map"] = {"status": "unavailable", "reason": "not declared by this selected plan"}
            self.resign(snapshot)
        result = elaborated_variant_difference(before, after)
        self.assertEqual(result["csr_windows"]["changed"]["memory0.ctrl"]["size"],
                         {"before": "0x1000", "after": "0x4000"})
        self.assertEqual(result["csr_map"]["status"], "unavailable")
        self.assertFalse(result["runtime_traffic_observed"])
        changed = copy.deepcopy(after)
        changed["csr_windows"]["values"]["memory0.ctrl"]["size"] = "0x9000"
        with self.assertRaisesRegex(ValueError, "differ from selected configuration"):
            validate_elaborated_snapshot(self.resign(changed))
        config = copy.deepcopy(before["declarations"]["configuration"])
        config["address_map"]["config"].reverse()
        for row in config["address_map"]["config"]:
            row["base"], row["size"] = int(row["base"], 0), int(row["size"], 0)
        self.assertEqual(selected_csr_windows(config), before["csr_windows"]["values"])

    def test_structural_binding_compares_both_endpoint_bit_coordinates(self):
        before = copy.deepcopy(self.before)
        row = copy.deepcopy(next(iter(before["direct_bindings"].values())))
        row.pop("packed_slice")
        row.update(source_slice=[0, 31], destination_slice=[64, 95], source_port_width=64,
                   destination_port_width=128, connected_bit_count=32, protocol="axi4",
                   channel="w", field="data", scope="exact_structural_port_binding_via_compiler_bit_identity")
        key = elaborated_binding_key(row)
        before["direct_bindings"] = {key: row}
        after = copy.deepcopy(before)
        after["direct_bindings"][key]["destination_slice"] = [65, 96]
        result = elaborated_variant_difference(self.resign(before), self.resign(after))
        self.assertEqual(set(result["direct_bindings"]["changed"][key]), {"destination_slice"})
        after["direct_bindings"][key]["destination_slice"] = [128, 159]
        with self.assertRaisesRegex(ValueError, "bit coordinates"):
            validate_elaborated_snapshot(self.resign(after))

    def test_conditional_binding_guard_change_is_visible_and_never_unconditional(self):
        before = copy.deepcopy(self.before)
        key, row = next(iter(before["direct_bindings"].items()))
        row["scope"] = "conditional_structural_bit_identity_under_declared_guard"
        row["condition"] = {"symbol": "soc_top.ddr_init_mode_i", "bounds": [0, 0], "value": 0}
        after = copy.deepcopy(before)
        after["direct_bindings"][key]["condition"]["value"] = 1
        result = elaborated_variant_difference(self.resign(before), self.resign(after))
        self.assertEqual(set(result["direct_bindings"]["changed"][key]), {"condition"})
        after["direct_bindings"][key]["scope"] = "exact_structural_port_binding_via_compiler_bit_identity"
        with self.assertRaisesRegex(ValueError, "unconditional binding cannot assume"):
            validate_elaborated_snapshot(self.resign(after))
        del before["direct_bindings"][key]["condition"]
        with self.assertRaisesRegex(ValueError, "conditional-binding guard"):
            validate_elaborated_snapshot(self.resign(before))


class SelectedArchiveSemanticEvidenceTests(unittest.TestCase):
    def archive(self, members):
        buffer = BytesIO()
        with ZipFile(buffer, "w") as output:
            for name, raw in members.items():
                output.writestr(name, raw)
        result = ZipFile(buffer)
        self.addCleanup(result.close)
        return result

    def test_compiler_coordinate_snapshot_keeps_clock_identity_and_reset_dependency_distinct(self):
        from historical_ports import semantic_snapshot

        receipt = json.loads((ROOT / "config/design-a-historical-ports.json").read_text())["default"]
        witness = {"profile": receipt["profile"], "netlist_sha256": receipt["graph_sha256"],
                   "selected_filelist_sha256": receipt["filelist_sha256"],
                   "elaborated_top": receipt["elaborated_top"], "selected_simulation_top": receipt["simulation_top"],
                   "evidence": "real_elaborated_selected_soc_port_bit_contracts", "cdc_qualified": False,
                   "noc_routed_traffic_observed": False, "checks": [],
                   "clock_reset_evidence": "declared_root_clock_identity_and_reset_dependency_not_cdc_safety",
                   "clock_reset_checks": []}
        for protocol, source, scope in (
                ("clock", "clk_i", "exact_direct_port_binding_with_compiler_coordinates"),
                ("reset", "rst_ni", "root_reset_dependency_not_polarity_or_timing")):
            witness["clock_reset_checks"].append({
                "source": "soc_top." + source, "destination": "soc_top.u_edge_compute0." + source,
                "protocol": protocol, "channel": "full", "field": "full", "scope": scope,
                "source_port_width": 1, "destination_port_width": 1, "connected_bit_count": 1,
                "source_slice": [0, 0], "destination_slice": [0, 0], "packed_slice": [0, 0]})
        manifest = {"archive": ".tools/runs/fixture/selected-rtl/sources.tar.gz", "source_sha256": {}}
        identity = {"selection": {"soc_sha256": "a" * 64, "source_lock_sha256": {}}}
        snapshot = semantic_snapshot(receipt["ports"], witness, manifest, identity, receipt)
        self.assertEqual(snapshot["evidence"], "selected_elaborated_ports_and_static_bindings")
        clocks = snapshot["clock_reset_bindings"]["values"]
        self.assertEqual({row["scope"] for row in clocks.values()},
                         {row["scope"] for row in witness["clock_reset_checks"]})
        self.assertTrue(all(row["source_slice"] == row["destination_slice"] == [0, 0] for row in clocks.values()))
        witness["clock_reset_evidence"] = "cdc_qualified"
        with self.assertRaisesRegex(ValueError, "clock/reset dependency evidence"):
            semantic_snapshot(receipt["ports"], witness, manifest, identity, receipt)

    def test_source_review_requires_selected_hashes_paths_and_csr_configuration(self):
        base, selected = b"name: source\n", b"name: selected\n"
        raw = {"base_soc": base, "selected_soc": selected,
               "csr_map": json.dumps({"schema_version": 1, "instances": [],
                   "config_sha256": hashlib.sha256(selected).hexdigest()}).encode()}
        paths = {"base_soc": "config/soc.yaml", "selected_soc": "variant/soc.yaml", "csr_map": "variant/csr-map.json"}
        review = {"schema_version": 1, "profile": "chip-boot", "filelist_sha256": "a" * 64,
                  "plan_sha256": "b" * 64, "documents": {
                      key: {"source_path": paths[key], "archive_path": "source-review/" + key,
                            "sha256": hashlib.sha256(value).hexdigest()} for key, value in raw.items()}}
        receipt = {"profile": "chip-boot", "source_review_member": "evidence/source-review.json", "filelist_sha256": "a" * 64}
        identity = {"selection": {"soc_sha256": hashlib.sha256(base).hexdigest()}}
        plan = {"report": {"address_map": {"config": paths["selected_soc"], "csr_map": paths["csr_map"]}}}
        def read(description, documents=raw):
            members = {"evidence/source-review.json": json.dumps(description),
                       **{"evidence/source-review/" + key: value for key, value in documents.items()}}
            return selected_review_documents(self.archive(members), receipt, {"plan_sha256": "b" * 64}, identity, plan)
        self.assertEqual(read(review)["selected_soc"]["document"]["name"], "selected")
        bad = copy.deepcopy(review)
        bad["documents"]["selected_soc"]["source_path"] = "foreign/soc.yaml"
        with self.assertRaisesRegex(ValueError, "selected plan"):
            read(bad)
        bad["documents"]["selected_soc"] = {**review["documents"]["selected_soc"], "archive_path": "../selected_soc"}
        with self.assertRaisesRegex(ValueError, "selected plan"):
            read(bad)
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            read(review, {**raw, "selected_soc": b"name: changed\n"})
        bad_raw = {**raw, "csr_map": json.dumps({"config_sha256": "c" * 64}).encode()}
        bad = copy.deepcopy(review)
        bad["documents"]["csr_map"]["sha256"] = hashlib.sha256(bad_raw["csr_map"]).hexdigest()
        with self.assertRaisesRegex(ValueError, "CSR map does not match"):
            read(bad, bad_raw)

    def test_parameter_override_is_rechecked_against_original_ast_bytes(self):
        value = {"kind": "Parameter", "name": "DmaEnable", "type": "bit", "isLocal": False,
                 "isPort": True, "value": "1'b1"}
        raw = json.dumps(value).encode()
        query = {"name": "DmaEnable", "output": "graph.parameter-DmaEnable.json",
                 "output_sha256": hashlib.sha256(raw).hexdigest()}
        meta = {"parameter_scope": "selected_simulation_instance", "parameter_overrides": {"DmaEnable": "1'b1"},
                "selected_parameter_source": {"queries": [query]}}
        archive = self.archive({"evidence/" + query["output"]: raw})
        verify_parameter_queries(archive, "evidence/graph.json", meta)
        bad = copy.deepcopy(meta)
        bad["parameter_overrides"]["DmaEnable"] = "1'b0"
        with self.assertRaisesRegex(ValueError, "differs from original"):
            verify_parameter_queries(archive, "evidence/graph.json", bad)
        altered = self.archive({"evidence/" + query["output"]: raw + b"\n"})
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            verify_parameter_queries(altered, "evidence/graph.json", meta)
        bad["selected_parameter_source"]["queries"][0]["output"] = "../foreign.json"
        with self.assertRaisesRegex(ValueError, "query path"):
            verify_parameter_queries(archive, "evidence/graph.json", bad)
