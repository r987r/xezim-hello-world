"""Fast pre-simulation gate for the full real-CPU C DMA firmware image.

The same compiler, source list, linker, memory configuration and ELF entry
are used by the later full-chip RTL run. This catches unresolved RV32I
runtime symbols BEFORE the much slower NoC/DMA Verilator build.
"""
import copy
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import yaml

from tools.cpu_dma_firmware import compile_firmware

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


class CpuDmaFirmwareTests(unittest.TestCase):
    def test_supplied_plan_preserves_compiled_pcie_cpu_firmware_and_rtl(self):
        if not all(shutil.which(t) for t in ("clang", "ld.lld", "llvm-objcopy")):
            self.skipTest("LLVM cross toolchain unavailable")
        from tools import cpu_dma_firmware, full_chip_gen
        from soc_ir import compile_build_ir
        cfg = yaml.safe_load((ROOT / "config/soc.yaml").read_text())
        knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())
        noc = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())
        plan = compile_build_ir(cfg, knobs, variant="pcie-host")
        original_cfg, original_plan = copy.deepcopy(cfg), copy.deepcopy(plan)
        image_prefix = f"gen/projects/{cfg['name']}/variants/pcie-host/rtl"
        with tempfile.TemporaryDirectory() as temporary:
            legacy, planned = Path(temporary) / "legacy", Path(temporary) / "planned"
            legacy_manifest = cpu_dma_firmware.prepare(
                cfg, noc, ROOT / "gen/noc/floonoc", legacy,
                pcie_host_mode=True, image_prefix=image_prefix)
            # Wrap the real emitter: this is still a full C compile and chip
            # generation, while also checking custody of the supplied plan.
            with patch.object(full_chip_gen, "emit", wraps=full_chip_gen.emit) as emit_chip:
                planned_manifest = cpu_dma_firmware.prepare(
                    cfg, noc, ROOT / "gen/noc/floonoc", planned,
                    pcie_host_mode=True, image_prefix=image_prefix, build_ir=plan)
            emit_chip.assert_called_once()
            self.assertIs(emit_chip.call_args.kwargs["build_ir"], plan)
            self.assertEqual(legacy_manifest, planned_manifest)
            files = {path.relative_to(legacy) for path in legacy.rglob("*") if path.is_file()}
            self.assertEqual(files, {path.relative_to(planned) for path in planned.rglob("*")
                                     if path.is_file()})
            self.assertTrue({Path(name) for name in (
                "cpu_dma.elf", "cpu_dma.bin", "flash.hex", "soc_top.sv",
                "full_chip_tb.sv", "full_chip_dma_tb.sv", "manifest.json", "firmware.json")}
                <= files)
            for name in sorted(files):
                self.assertEqual((legacy / name).read_bytes(), (planned / name).read_bytes(), str(name))
            binary = (planned / "cpu_dma.bin").read_bytes()
            self.assertTrue(binary)
            self.assertEqual(planned_manifest["cpu_dma_firmware"]["sha256"],
                             hashlib.sha256(binary).hexdigest())
        self.assertEqual(cfg, original_cfg)
        self.assertEqual(plan, original_plan)

    def test_stale_supplied_plan_fails_before_c_compile_or_output(self):
        from tools import cpu_dma_firmware
        from soc_ir import compile_build_ir
        original_cfg = yaml.safe_load((ROOT / "config/soc.yaml").read_text())
        original_knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())
        noc = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())
        for mutation in ("cfg", "knobs", "source_locks", "missing_noc"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                cfg, knobs = copy.deepcopy(original_cfg), copy.deepcopy(original_knobs)
                plan = compile_build_ir(cfg, knobs, variant="pcie-host")
                noc_root = ROOT / "gen/noc/floonoc"
                if mutation == "cfg":
                    # The PCIe overlay cannot excuse a stale original input.
                    cfg["boot"]["flash_slot_stride"] = 512
                    reason = "differs from selected SoC input"
                elif mutation == "knobs":
                    knobs["defaults"]["axi4"]["max_burst_beats"] = 8
                    plan = compile_build_ir(cfg, knobs, variant="pcie-host")
                    reason = "differs from selected interface contracts"
                elif mutation == "source_locks":
                    locks = copy.deepcopy(plan["source_locks"])
                    locks["Bender.lock"] = "0" * 64
                    plan = compile_build_ir(cfg, knobs, variant="pcie-host", locks=locks)
                    reason = "source locks differ from current checkout"
                else:
                    noc_root = Path(temporary) / "missing-noc"
                    reason = "missing/non-regular generated FlooNoC source"
                out = Path(temporary) / "rejected"
                with patch.object(cpu_dma_firmware, "compile_firmware",
                                  side_effect=AssertionError("C compile must not run")) as compile_c:
                    with self.assertRaisesRegex(ValueError, reason):
                        cpu_dma_firmware.prepare(
                            cfg, noc, noc_root, out, pcie_host_mode=True,
                            image_prefix=f"gen/projects/{cfg['name']}/variants/pcie-host/rtl",
                            build_ir=plan)
                    compile_c.assert_not_called()
                self.assertFalse(out.exists())

    def test_combined_cpu_dma_pcie_c_image_links(self):
        # The same real C, SRAM allocator and iDMA driver; the PCIe/DDR
        # transfer only compiles into the opt-in PCIe host variant.
        if not all(shutil.which(t) for t in ("clang", "ld.lld", "llvm-objcopy")):
            self.skipTest("LLVM cross toolchain unavailable")
        cfg=yaml.safe_load((ROOT/"config/soc.yaml").read_text())
        pcie=int(next(r["base"] for r in cfg["address_map"]["data"]
                      if r["name"]=="pcie0.sram"),0)
        with tempfile.TemporaryDirectory() as tmp:
            image=compile_firmware(cfg,Path(tmp),pcie_host_mode=True)
            self.assertEqual(image["defines"]["SOC_PCIE_SRAM"],pcie)
            self.assertGreater(len(image["data"]),0)
            self.assertLess(len(image["data"]),image["flash_limit"]-0x1000)
            self.assertTrue((Path(tmp)/"cpu_dma.elf").is_file())

    def test_full_c_image_links_at_real_boot_hook(self):
        if not all(shutil.which(t) for t in ("clang", "ld.lld", "llvm-objcopy")):
            self.skipTest("LLVM cross toolchain unavailable")
        cfg = yaml.safe_load((ROOT/"config/soc.yaml").read_text())
        base = int(next(r["base"] for r in cfg["address_map"]["data"]
                        if r["name"] == "boot.flash"), 0)
        with tempfile.TemporaryDirectory() as tmp:
            build = compile_firmware(cfg, Path(tmp))
            self.assertEqual(build["hook"], base + 0x1000)
            self.assertGreater(len(build["data"]), 0)
            self.assertTrue((Path(tmp)/"cpu_dma.elf").is_file())
            self.assertTrue((Path(tmp)/"cpu_dma.bin").is_file())
            self.assertEqual(len(build["sha256"]), 64)
