"""Independent generation has exact input evidence, never a regression result."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import hardware_build
import generate_hardware
from run_workspace import reserve_materialized_run
from selected_rtl_provenance import archive_selected_filelist
from test_identity import OPTIONAL_SOURCE_LOCKS, SOURCE_LOCKS, selected


class HardwareBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="hardware-inputs-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for name in (*SOURCE_LOCKS, *OPTIONAL_SOURCE_LOCKS, "config/soc.yaml",
                     hardware_build.INPUT, "config/regression.yaml"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)
        self.definition = yaml.safe_load((self.root / "config/regression.yaml").read_text())[
            "tests"][hardware_build.PROFILE]
        self.build = hardware_build.load_build(root=self.root)
        self.output = self.root / ".tools/hardware-builds/ethernet-ddr-pcie/independent"
        self.output.mkdir(parents=True)
        self.headers = self.root / "rtl/include"
        self.headers.mkdir(parents=True)
        (self.headers / "ports.svh").write_text("`define FIXTURE_WIDTH 64\n")
        self.external = []
        for index in range(309):
            source = self.root / f"rtl/fixture_{index:03d}.sv"
            source.write_text(f"module fixture_{index:03d}; endmodule\n")
            self.external.append(str(source))
        self.sources = self.materialize(self.output)
        self.seal_generation()
        plan = {**self.definition, "source_target": self.definition["sources"], "args": []}
        identity = selected(hardware_build.PROFILE, plan, root=self.root,
                            run_id="local-012345abcdef")
        holder = {}

        def prepare(directory):
            holder["sources"] = self.materialize(directory)

        self.run, identity = reserve_materialized_run(
            self.root / ".tools/runs", identity, prepare, plan=plan)
        selected_plan = {
            **plan, "target": hardware_build.PROFILE, "stage": "files",
            "sources": holder["sources"], "includes": [str(self.headers)],
            "defines": ["TARGET_RTL"], "identity": identity,
        }
        (self.run / "plan.json").write_text(json.dumps(selected_plan) + "\n")
        self.run_manifest = archive_selected_filelist(
            self.root, hardware_build.PROFILE, self.definition, selected_plan,
            self.run / "sources.f", directory=self.run)

    def materialize(self, directory):
        variant = directory / "variant"
        (variant / "pcie").mkdir(parents=True)
        prefix = variant.relative_to(self.root).as_posix()
        (variant / "soc_top.sv").write_text(
            f'module soc_top; // {prefix}/flash.hex {prefix}/bootrom.hex\nendmodule\n')
        (variant / "full_chip_tb.sv").write_text(
            f'module full_chip_tb; // {prefix}/compute0.hex {prefix}/compute1.hex\nendmodule\n')
        (variant / "manifest.json").write_text(json.dumps({"file": prefix + "/flash.hex"}) + "\n")
        (variant / "pcie/pcie_axi_master.v").write_text("module pcie_axi_master; endmodule\n")
        for name in ("flash.hex", "bootrom.hex", "compute0.hex", "compute1.hex"):
            (variant / name).write_text("12345678\n")
        (variant / "cpu_dma.elf").write_bytes(b"fixture firmware input")
        sources = [str(variant / name) for name in (
            "soc_top.sv", "full_chip_tb.sv", "pcie/pcie_axi_master.v")] + self.external
        (directory / "sources.f").write_text(hardware_build.filelist_text(
            sources, [str(self.headers)], ["TARGET_RTL"]))
        return sources

    def seal_generation(self):
        manifest = generate_hardware.snapshot(
            self.root, self.output, self.build, self.sources,
            [str(self.headers)], ["TARGET_RTL"])
        (self.output / generate_hardware.MANIFEST).write_text(json.dumps(manifest) + "\n")
        return manifest

    def compare(self):
        return generate_hardware.compare_regression(self.root, self.output, self.run)

    def test_authored_build_does_not_require_regression_configuration(self):
        (self.root / "config/regression.yaml").unlink()
        self.assertEqual(hardware_build.load_build(root=self.root), self.build)
        actual = generate_hardware.verify_generation(self.root, self.output)
        self.assertEqual(actual["source_count"], 312)
        self.assertEqual(actual["evidence"], generate_hardware.EVIDENCE)
        self.assertFalse((self.output / "identity.json").exists())
        self.assertFalse((self.output / "result.json").exists())

    def test_independent_and_actual_files_archive_match_exact_inputs(self):
        report = self.compare()
        actual = generate_hardware.verify_generation(self.root, self.output)
        self.assertEqual(report["source_count"], 312)
        self.assertEqual(report["regression_manifest_sha256"], self.run_manifest["manifest_sha256"])
        self.assertNotEqual(actual["filelist_sha256"], self.run_manifest["filelist_sha256"])
        self.assertIn("not_execution", report["evidence"])

    def test_reordered_sources_rejected_even_with_fresh_generation_manifest(self):
        self.sources[-1], self.sources[-2] = self.sources[-2], self.sources[-1]
        (self.output / "sources.f").write_text(hardware_build.filelist_text(
            self.sources, [str(self.headers)], ["TARGET_RTL"]))
        self.seal_generation()
        with self.assertRaisesRegex(ValueError, "source mismatch.*filelist_sha256"):
            self.compare()

    def test_changed_generated_rtl_rejected_even_with_fresh_manifest(self):
        path = self.output / "variant/soc_top.sv"
        path.write_text(path.read_text() + "// changed RTL\n")
        self.seal_generation()
        with self.assertRaisesRegex(ValueError, "source mismatch.*source_sha256"):
            self.compare()

    def test_stale_header_firmware_and_missing_source_fail_before_comparison(self):
        for path in (self.headers / "ports.svh", self.output / "variant/flash.hex",
                     self.output / "variant/cpu_dma.elf"):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(original + b"changed")
                with self.assertRaisesRegex(ValueError, "changed after generation"):
                    self.compare()
                path.write_bytes(original)
        Path(self.sources[-1]).unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.compare()

    def test_unknown_or_duplicate_image_relocation_is_not_normalized(self):
        path = self.output / "variant/soc_top.sv"
        path.write_text(path.read_text() + self.output.relative_to(self.root).as_posix() +
                        "/variant/flash.hex\n")
        self.seal_generation()
        with self.assertRaisesRegex(ValueError, "one owned image"):
            self.compare()

    def test_regression_selection_and_shared_policy_cannot_drift(self):
        for key, value in (("ip", []), ("bender_targets", ["dma"]),
                           ("top", "soc_top"), ("args", ["changed"])):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "disagrees"):
                hardware_build.require_compatible_regression(
                    {**self.definition, key: value}, root=self.root)
        catalog = hardware_build.load_catalog(self.root)
        policy = copy.deepcopy(catalog["upstream_noc"])
        policy["exclude_paths"].append("changed")
        with self.assertRaisesRegex(ValueError, "disagree"):
            hardware_build.regression_noc_policy(policy, root=self.root)
        catalog["builds"][hardware_build.COMBINED]["firmware_options"]["combined_mode"] = False
        (self.root / hardware_build.INPUT).write_text(yaml.safe_dump(catalog))
        with self.assertRaisesRegex(ValueError, "source review"):
            hardware_build.load_build(root=self.root)

    def test_generation_manifest_cannot_be_presented_as_a_test_run(self):
        (self.output / "result.json").write_text('{"status":"PASS"}\n')
        with self.assertRaisesRegex(ValueError, "regression evidence"):
            generate_hardware.verify_generation(self.root, self.output)

    def test_source_resolver_rejects_stale_noc_geometry(self):
        # Keep all real network names and RTL files intact. A changed native
        # protocol width must fail before the source resolver can compile it.
        noc_root = self.root / "gen/noc/floonoc"
        shutil.copytree(ROOT / "gen/noc/floonoc", noc_root)
        with mock.patch.object(hardware_build, "ROOT", self.root):
            networks = hardware_build.noc_contracts()
            entry = networks["global_data"]
            path = noc_root / entry["config"]
            profile = yaml.safe_load(path.read_text())
            profile["protocols"][0]["id_width"] += 1
            path.write_text(yaml.safe_dump(profile))
            with self.assertRaisesRegex(ValueError, "profile|config"):
                hardware_build.noc_contracts()


if __name__ == "__main__":
    unittest.main()
