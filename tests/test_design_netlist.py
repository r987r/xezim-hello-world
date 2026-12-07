"""Tests of external Slang tool adapters without pretending vendor binaries ran."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import design_netlist
import design_elaborate


class ExternalAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "config").mkdir()
        (self.root / ".tools/regression/fake").mkdir(parents=True)
        (self.root / "config/regression.yaml").write_text(
            "schema_version: 1\ntests:\n  fake:\n    top: fake_tb\n")
        (self.root / "fake.sv").write_text("module fake_tb(input logic clk); endmodule\n")
        (self.root / ".tools/regression/fake/sources.f").write_text("fake.sv\n")
        (self.root / ".tools/regression/fake/plan.json").write_text(json.dumps({
            "target":"fake", "top":"fake_tb", "source_target":"noc",
            "sources":["fake.sv"]}))
        (self.root / "config/regression.yaml").write_text(
            "schema_version: 1\\ntests:\\n  fake:\\n    top: fake_tb\\n    sources: noc\\n".replace("\\n","\n"))

    def test_fail_closed_missing_binary(self):
        with patch("design_netlist.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "source-built binary not found"):
                design_netlist.analyze(self.root, "fake", "ports",
                                       self.root / "out/ports.json")
        with patch("design_elaborate.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "executable not found"):
                design_elaborate.analyze(self.root, "fake")

    def test_export_uses_real_profile_and_output(self):
        outfile = self.root / "out/ports.json"
        def run(argv, **kwargs):
            self.assertEqual(argv[1:9], ["--timescale", "1ns/1ps",
                                           "--relax-enum-conversions",
                                           "-Wno-error=multiple-always-assigns",
                                           "--top", "fake_tb", "-f",
                                           str(self.root / ".tools/regression/fake/sources.f")])
            self.assertEqual(argv[-3:], ["--ports", "--format", "json"])
            return subprocess.CompletedProcess(argv, 0, '[{"name":"fake_tb.clk","direction":"input"}]', "")
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run", side_effect=run):
            meta = design_netlist.analyze(self.root, "fake", "ports", outfile)
        self.assertEqual(meta["evidence"], "elaborated_slang_netlist_inputs_attested")
        self.assertEqual(meta["command"][1:4],
                         ["--timescale", "1ns/1ps", "--relax-enum-conversions"])
        self.assertEqual(json.loads((outfile.parent / (outfile.name + ".meta.json")).read_text())
                         ["command"], meta["command"])
        self.assertIn("fake.sv",meta["selected_source_sha256"])
        self.assertEqual(meta["source_count"],1)
        self.assertIn("plan_sha256",meta)
        self.assertEqual(json.loads(outfile.read_text())[0]["name"], "fake_tb.clk")
        self.assertTrue((outfile.parent / (outfile.name + ".meta.json")).exists())

    def test_selected_hardware_top_preserves_original_filelist_and_provenance(self):
        (self.root / "config/regression.yaml").write_text(
            "schema_version: 1\\ntests:\\n  fake:\\n    top: full_chip_tb\\n    sources: noc\\n".replace("\\n", "\n"))
        (self.root / "fake.sv").write_text(
            "module soc_top(input logic clk); endmodule\\n"
            "module full_chip_tb; soc_top dut(); endmodule\\n".replace("\\n", "\n"))
        generated = self.root / "selected/soc_top.sv"
        generated.parent.mkdir(parents=True)
        generated.write_text("module soc_top(input logic clk); endmodule\n")
        source_list = self.root / ".tools/regression/fake/sources.f"
        source_list.write_text("fake.sv\nselected/soc_top.sv\n")
        plan_path = self.root / ".tools/regression/fake/plan.json"
        plan = json.loads(plan_path.read_text())
        plan["top"] = "full_chip_tb"
        plan["sources"] = ["fake.sv", "selected/soc_top.sv"]
        plan_path.write_text(json.dumps(plan))
        out = self.root / "out/real-hardware.json"
        def run(argv, **kwargs):
            self.assertEqual(argv[argv.index("--top") + 1], "soc_top")
            self.assertEqual(argv[argv.index("-f") + 1], str(source_list))
            return subprocess.CompletedProcess(argv, 0, '[{"path":"soc_top"}]', "")
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run", side_effect=run):
            result = design_netlist.analyze(self.root, "fake", "ports", out,
                                            hardware_top="soc_top")
        self.assertEqual(result["top"], "full_chip_tb")
        self.assertEqual(result["selected_simulation_top"], "full_chip_tb")
        self.assertEqual(result["elaborated_top"], "soc_top")
        self.assertTrue(result["hardware_only_elaboration"])
        self.assertEqual(result["source_count"], 2)

        def run_netlist(argv, **kwargs):
            self.assertEqual(argv[argv.index("--threads") + 1], "1")
            self.assertEqual(argv[argv.index("-f") + 1], str(source_list))
            Path(argv[argv.index("--save-netlist") + 1]).write_text('{"version":4}')
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch("design_netlist.shutil.which", return_value="/mock/slang-netlist"), \
             patch("design_netlist.subprocess.run", side_effect=run_netlist):
            design_netlist.analyze(self.root, "fake", "netlist", out,
                                   hardware_top="soc_top")
        for invalid in ("full_chip_tb", "invented_top"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "hardware-only"):
                design_netlist.analyze(self.root, "fake", "ports", out,
                                       hardware_top=invalid)
        generated.unlink()
        with self.assertRaisesRegex(ValueError, "source missing"):
            design_netlist.analyze(self.root, "fake", "ports", out,
                                   hardware_top="soc_top")

    def test_tool_failure_removes_stale_output(self):
        outfile = self.root / "netlist.json"
        outfile.write_text('{"stale":true}')
        sidecar = outfile.with_name(outfile.name + ".meta.json")
        sidecar.write_text('{"stale":true}')
        with patch("design_netlist.shutil.which", return_value="/mock/slang-netlist"), \
             patch("design_netlist.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "bad RTL")):
            with self.assertRaisesRegex(ValueError, "bad RTL"):
                design_netlist.analyze(self.root, "fake", "netlist", outfile)
        self.assertFalse(outfile.exists())
        self.assertFalse(sidecar.exists())

    def prepare_parameter_fixture(self):
        (self.root / "config/regression.yaml").write_text(
            "schema_version: 1\ntests:\n  fake:\n    top: full_chip_tb\n    sources: noc\n")
        (self.root / "fake.sv").write_text(
            "module full_chip_tb; soc_top #(.DmaEnable(1'b1)) dut(); endmodule\n")
        top = self.root / "selected/soc_top.sv"
        top.parent.mkdir(parents=True)
        top.write_text("module soc_top #(parameter bit ProbeEnable = 0, "
                       "DmaEnable = 0, DmaTestMode = 0) (input logic clk); endmodule\n")
        source_list = self.root / ".tools/regression/fake/sources.f"
        source_list.write_text("fake.sv\nselected/soc_top.sv\n")
        plan_path = source_list.with_name("plan.json")
        plan = json.loads(plan_path.read_text())
        plan.update(top="full_chip_tb", sources=["fake.sv", "selected/soc_top.sv"])
        plan_path.write_text(json.dumps(plan))
        return top, source_list, self.root / "out/hardware.json"

    def test_selected_simulation_parameter_values_reach_hardware_export(self):
        top, source_list, outfile = self.prepare_parameter_fixture()
        expected = {"ProbeEnable": "1'b0", "DmaEnable": "1'b1", "DmaTestMode": "1'b0"}
        queried = []

        def run(argv, **kwargs):
            self.assertEqual(argv[argv.index("-f") + 1], str(source_list))
            if "--ast-json" in argv:
                self.assertEqual(argv[argv.index("--top") + 1], "full_chip_tb")
                scope = argv[argv.index("--scope") + 1]
                self.assertTrue(scope.startswith("full_chip_tb.dut."))
                name = scope.rsplit(".", 1)[1]
                queried.append(name)
                Path(argv[argv.index("--ast-json") + 1]).write_text(json.dumps({
                    "name": name, "kind": "Parameter", "type": "bit",
                    "value": expected[name], "isLocal": False, "isPort": True,
                }))
                return subprocess.CompletedProcess(argv, 0, "", "")
            self.assertEqual(argv[argv.index("--top") + 1], "soc_top")
            self.assertEqual({a for a in argv if a.startswith("-G")},
                             {f"-G{k}={v}" for k, v in expected.items()})
            return subprocess.CompletedProcess(argv, 0, '[{"path":"soc_top"}]', "")

        with patch("design_netlist.shutil.which", side_effect=lambda name: "/mock/" + name), \
             patch("design_netlist.subprocess.run", side_effect=run):
            result = design_netlist.analyze(self.root, "fake", "ports", outfile,
                                            hardware_top="soc_top")
        self.assertEqual(set(queried), set(expected))
        self.assertEqual(result["parameter_overrides"], expected)
        self.assertEqual(result["parameter_scope"], "selected_simulation_instance")
        self.assertEqual(result["selected_parameter_source"]["instance"], "full_chip_tb.dut")
        self.assertEqual(len(result["selected_parameter_source"]["queries"]), 3)
        for query in result["selected_parameter_source"]["queries"]:
            self.assertTrue((outfile.parent / query["output"]).is_file())

    def test_missing_or_invalid_parameter_query_cannot_reuse_stale_graph(self):
        _, _, outfile = self.prepare_parameter_fixture()
        outfile.parent.mkdir()
        for problem in ("tool_failure", "missing_ast", "wrong_symbol", "unknown_value"):
            with self.subTest(problem=problem):
                outfile.write_text('{"stale":true}')
                sidecar = outfile.with_name(outfile.name + ".meta.json")
                sidecar.write_text('{"stale":true}')

                def run(argv, **kwargs):
                    self.assertIn("--ast-json", argv)
                    if problem == "tool_failure":
                        return subprocess.CompletedProcess(argv, 1, "", "unresolved DUT parameter")
                    if problem != "missing_ast":
                        Path(argv[argv.index("--ast-json") + 1]).write_text(json.dumps({
                            "name": "ProbeEnable", "kind": "Variable" if problem == "wrong_symbol" else "Parameter",
                            "type": "bit", "value": "1'bx" if problem == "unknown_value" else "1'b0",
                            "isLocal": False, "isPort": True,
                        }))
                    return subprocess.CompletedProcess(argv, 0, "", "")

                with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
                     patch("design_netlist.subprocess.run", side_effect=run), \
                     self.assertRaisesRegex(ValueError, "parameter"):
                    design_netlist.analyze(self.root, "fake", "netlist", outfile,
                                           hardware_top="soc_top")
                self.assertFalse(outfile.exists())
                self.assertFalse(sidecar.exists())

    def test_effective_cocotb_defines_reach_both_parameter_query_and_hardware_export(self):
        import hashlib
        from tests.test_selected_preprocessor import compiler_context_fixture, fixture_runner_pin
        from selected_preprocessor import context_sha256, verify_metadata_context
        _, source_list, outfile = self.prepare_parameter_fixture()
        plan_file = source_list.with_name("plan.json")
        plan = json.loads(plan_file.read_text())
        plan.update(engine="cocotb-verilator", defines=["TARGET_RTL"])
        plan_file.write_text(json.dumps(plan))
        context = compiler_context_fixture(plan)
        context["filelist_sha256"] = hashlib.sha256(source_list.read_bytes()).hexdigest()
        seen = []
        def run(argv, **kwargs):
            self.assertIn("-DCOCOTB_SIM=1", argv)
            self.assertIn("-DVERILATOR=1", argv)
            self.assertIn("-DVERILATOR_TIMING=1", argv)
            seen.append(argv)
            if "--ast-json" in argv:
                name = argv[argv.index("--scope") + 1].rsplit(".", 1)[-1]
                Path(argv[argv.index("--ast-json") + 1]).write_text(json.dumps({
                    "kind": "Parameter", "name": name, "type": "bit", "isLocal": False,
                    "isPort": True, "value": "1'b1" if name == "ProbeEnable" else "1'b0"}))
                return subprocess.CompletedProcess(argv, 0, "", "")
            self.assertIn("-GProbeEnable=1'b1", argv)
            return subprocess.CompletedProcess(argv, 0, '[{"path":"soc_top"}]', "")
        with fixture_runner_pin(), patch("design_netlist.effective_compiler_context", return_value=context), \
                patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
                patch("design_netlist.subprocess.run", side_effect=run):
            result = design_netlist.analyze(self.root, "fake", "ports", outfile, hardware_top="soc_top")
            verify_metadata_context(result)
        self.assertEqual(len(seen), 4)
        self.assertEqual(result["parameter_overrides"]["ProbeEnable"], "1'b1")
        self.assertEqual(result["selected_parameter_source"]["effective_compiler_context_sha256"], context_sha256(context))
        self.assertEqual(source_list.read_text(), "fake.sv\nselected/soc_top.sv\n")

    def test_changed_parameter_declaration_is_not_silently_dropped(self):
        top, _, outfile = self.prepare_parameter_fixture()
        top.write_text(top.read_text().replace("ProbeEnable = 0", "ProbeEnable = compute_default()"))
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run") as run, \
             self.assertRaisesRegex(ValueError, "parameter declaration"):
            design_netlist.analyze(self.root, "fake", "netlist", outfile,
                                   hardware_top="soc_top")
        run.assert_not_called()

    def test_error_excerpt_preserves_first_real_elaboration_error_and_full_raw_log(self):
        outfile = self.root / "out/netlist.json"
        outfile.parent.mkdir(parents=True, exist_ok=True)
        upstream = ("vendor.sv:22:8: error: unresolved physical RTL module\n"
                    + "upstream warning, not the first actual error\n" * 2000)
        bad = subprocess.CompletedProcess([], 1, "Slang stdout diagnostic\n", upstream)
        with patch("design_netlist.shutil.which", return_value="/mock/slang-netlist"), \
             patch("design_netlist.subprocess.run", return_value=bad):
            with self.assertRaisesRegex(ValueError, "unresolved physical RTL module"):
                design_netlist.analyze(self.root, "fake", "netlist", outfile)
        self.assertFalse(outfile.exists())
        self.assertEqual((outfile.parent / (outfile.name + ".failed.stderr.log")).read_text(),
                         upstream)
        self.assertEqual((outfile.parent / (outfile.name + ".failed.stdout.log")).read_text(),
                         "Slang stdout diagnostic\n")
        # A corrected invocation must not accidentally publish or retain
        # failure diagnostics from the previous selected source contract.
        good = subprocess.CompletedProcess([], 0, '[{"path":"fake_tb"}]', "")
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run", return_value=good):
            design_netlist.analyze(self.root, "fake", "ports", outfile)
        self.assertTrue(outfile.exists())
        self.assertFalse((outfile.parent / (outfile.name + ".failed.stderr.log")).exists())
        self.assertFalse((outfile.parent / (outfile.name + ".failed.stdout.log")).exists())

    def test_pinned_sram_warning_is_visible_but_foreign_driver_fails_closed(self):
        outfile = self.root / "out/ports.json"
        source = (".tools/floonoc/.bender/git/checkouts/"
                  "tech_cells_generic-b0f716d46ad601f4/src/rtl/tc_sram.sv:")
        pinned = (source + "159:19: warning: variable 'sram' written "
                  "by multiple always_ff [-Wmultiple-always-assigns]\n")
        foreign = ("rtl/adapters/axi_sram_target.sv:55:45: warning: "
                   "two writers [-Wmultiple-always-assigns]\n")
        ok = '[{"name":"fake_tb.clk","direction":"input"}]'
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0, ok, pinned)):
            result = design_netlist.analyze(self.root, "fake", "ports", outfile)
        self.assertEqual(result["upstream_sram_multi_driver_warnings"], [pinned.strip()])
        self.assertFalse(result["sram_driver_conformance_proven"])
        self.assertTrue(outfile.exists())
        with patch("design_netlist.shutil.which", return_value="/mock/slang-report"), \
             patch("design_netlist.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0, ok, foreign)):
            with self.assertRaisesRegex(ValueError, "outside pinned"):
                design_netlist.analyze(self.root, "fake", "ports", outfile)
        self.assertFalse(outfile.exists())

    def test_selected_elaborated_hierarchy_rejects_foreign_source_and_duplicates(self):
        import hashlib
        selected = {"fake.sv": hashlib.sha256(
            (self.root / "fake.sv").read_bytes()).hexdigest()}
        def record(path="fake_tb", module="fake_tb", source="fake.sv"):
            return {"path": path, "module": module, "source": source}
        qualified = design_elaborate.audit_selected_hierarchy(
            self.root, "fake_tb", [record()], selected)
        self.assertEqual(qualified[0]["source_sha256"], selected["fake.sv"])
        self.assertFalse("elaborated" in qualified[0]["evidence"]
                         and qualified[0]["evidence"].endswith("hardware_proven"))
        with self.assertRaisesRegex(ValueError, "unselected RTL"):
            (self.root / "unselected.sv").write_text("module extra; endmodule")
            design_elaborate.audit_selected_hierarchy(
                self.root, "fake_tb",
                [record(), record("fake_tb.u_other", "extra", "unselected.sv")],
                selected)
        with self.assertRaisesRegex(ValueError, "duplicate elaborated instance"):
            design_elaborate.audit_selected_hierarchy(
                self.root, "fake_tb", [record(), record()], selected)
        with self.assertRaisesRegex(ValueError, "omitted the required root"):
            design_elaborate.audit_selected_hierarchy(
                self.root, "fake_tb", [record("fake_tb.u_child")], selected)
        with self.assertRaisesRegex(ValueError, "missing required"):
            design_elaborate.audit_selected_hierarchy(
                self.root, "fake_tb", [record(source="")], selected)
        with self.assertRaisesRegex(ValueError, "changed since"):
            (self.root / "fake.sv").write_text("module fake_tb; wire changed; endmodule")
            design_elaborate.audit_selected_hierarchy(
                self.root, "fake_tb", [record()], selected)

    def test_elaboration_custom_format(self):
        def run(argv, **kwargs):
            self.assertIn("--custom-format", argv)
            self.assertIn("|||", argv[-1])
            return subprocess.CompletedProcess(argv, 0,
                                               "fake_tb|||fake_tb|||fake.sv\n", "")
        with patch("design_elaborate.shutil.which", return_value="/mock/slang-hier"), \
             patch("design_elaborate.subprocess.run", side_effect=run):
            result = design_elaborate.analyze(self.root, "fake")
        self.assertEqual(result["instances"][0]["module"], "fake_tb")
        self.assertEqual(result["evidence"], "elaborated_slang_hier_inputs_attested")
        self.assertEqual(result["source_count"],1)
        self.assertFalse(result["bit_level_connectivity_proven"])
        self.assertEqual(len(result["source_hierarchy_sha256"]), 64)

    def test_source_plan_and_filelist_provenance_fail_closed(self):
        from selected_rtl_provenance import selected
        import hashlib
        valid=selected(self.root,"fake")
        self.assertEqual(valid["selected_source_sha256"]["fake.sv"],
                         hashlib.sha256((self.root/"fake.sv").read_bytes()).hexdigest())
        planfile=self.root/".tools/regression/fake/plan.json"
        plan=json.loads(planfile.read_text())
        plan["top"]="another_top"
        planfile.write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError,"disagrees"):
            selected(self.root,"fake")
        plan["top"]="fake_tb"
        planfile.write_text(json.dumps(plan))
        (self.root/"fake.sv").unlink()
        with self.assertRaisesRegex(ValueError,"selected source missing"):
            selected(self.root,"fake")
        (self.root/"fake.sv").write_text("module fake_tb; endmodule")
        identity={"legacy_target":"fake","selection":{"filelist_sha256":"0"*64}}
        (self.root/".tools/regression/fake/identity.json").write_text(json.dumps(identity))
        with self.assertRaisesRegex(ValueError,"filelist SHA mismatch"):
            selected(self.root,"fake")



if __name__ == "__main__":
    unittest.main()
