"""Merge-blocking ownership contract for #76 full-chip DMA.

PCIe Root Complex and TLP BFMs are allowed *outside* device RTL.
The full-chip test may not issue internal requester descriptors; the real
CPU/Config-NoC/CSR block must own that traffic. Isolated unit tests are
intentionally not included in this full-chip-only policy.
"""
import ast
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
import yaml

ROOT=Path(__file__).resolve().parents[1]


class OutboundOwnershipContract(unittest.TestCase):
    def test_no_internal_descriptor_pins_exported_to_fullchip(self):
        import sys
        sys.path.insert(0,str(ROOT/"tools"))
        import pcie_outbound
        external="\n".join(pcie_outbound.top_ports()+pcie_outbound.instance_ports())
        self.assertNotRegex(external,r"(s_axis_(read|write)_desc|m_axis_(read|write)_desc)")
        self.assertIn("tx_wr_req_tlp",external)
        self.assertIn("tx_rd_req_tlp",external)
        self.assertIn("rx_cpl_tlp",external)
        internal=pcie_outbound.csr_ports()
        for name in ("s_axis_read_desc_valid","s_axis_write_desc_valid",
                     "m_axis_read_desc_status_valid",
                     "m_axis_write_desc_status_valid"):
            self.assertEqual(internal[name],name)
        self.assertIn("dma_if_pcie",pcie_outbound.requester_lines())
        self.assertIn("logic s_axis_write_desc_valid;",pcie_outbound.requester_lines())

    def test_host_participant_never_issues_internal_descriptors(self):
        file=ROOT/"dv/pcie0/host_adapter.py"
        source=file.read_text()
        tree=ast.parse(source,filename=str(file))
        forbidden=re.compile(r"^(s_axis_(read|write)_desc|m_axis_(read|write)_desc)")
        for node in ast.walk(tree):
            if isinstance(node,ast.Attribute) and forbidden.match(node.attr):
                self.fail(f"Cocotb touches internal device DMA descriptor: {node.attr}")
            if isinstance(node,ast.Constant) and isinstance(node.value,str):
                self.assertNotRegex(node.value,r"^s_axis_(read|write)_desc")
        self.assertNotIn("DescSource",source)
        self.assertNotIn("define_stream",source)
        self.assertNotIn("self.out_wr_desc",source)
        self.assertNotIn("self.out_rd_desc",source)
        self.assertIn("self.bar.write(",source)
        self.assertIn("self.host_mem",source)

    def test_real_config_noc_owns_requester_and_firmware(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import full_chip_gen
        import pcie_outbound
        cfg = yaml.safe_load((ROOT / "config/soc.yaml").read_text())
        noc = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())
        flash = next(row for row in cfg["address_map"]["data"] if row["name"] == "boot.flash")
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            manifest = full_chip_gen.emit(
                cfg, noc, ROOT / "gen/noc/floonoc", out,
                cpu0_run_hook=int(flash["base"], 0) + 0x1000,
                cpu_dma_mode=True, pcie_host_mode=True, pcie_outbound_mode=True)
            gen = (out / "soc_top.sv").read_text()
        csr=(ROOT/"rtl/adapters/pcie_requester_axi_regs.sv").read_text()
        fw=(ROOT/"sw/dma/tests/cpu_dma_run.c").read_text()
        api=(ROOT/"sw/pcie/pcie_requester.h").read_text()
        build=(ROOT/"tools/regress.py").read_text()
        selected = next(row for row in manifest["peripheral_subsystems"]
                        if row["ip"] == "verilog_pcie")
        self.assertEqual(selected["csr_attachment"], "live_pcie_requester_axi4_lite")
        self.assertEqual(selected["csr_module"], "pcie_requester_axi_regs")
        self.assertEqual(selected["csr_instance"], "u_pcie_requester_csrs")
        block = re.search(r"pcie_requester_axi_regs\s*#\(.*?\)\s*u_pcie_requester_csrs\s*\((.*?)\n  \);",
                          gen, re.DOTALL)
        self.assertIsNotNone(block)
        self.assertIn(".cfg_req_i(s_pcie0_local_config_controller_regs_req)", block.group(1))
        self.assertIn(".cfg_rsp_o(s_pcie0_local_config_controller_regs_rsp)", block.group(1))
        for port, signal in pcie_outbound.csr_ports().items():
            self.assertIn(f".{port}({signal})", block.group(1))
        self.assertIn("pcie_requester_axi_regs.sv",build)
        self.assertIn("axi_to_axi_lite",csr)
        self.assertIn("s_axis_write_desc_valid = wr_pending_q",csr)
        self.assertIn("s_axis_read_desc_valid = rd_pending_q",csr)
        self.assertIn("#ifdef SOC_PCIE_OUTBOUND",fw)
        self.assertIn("soc_pcie_transfer(requester,false",fw)
        self.assertIn("soc_pcie_transfer(requester,true",fw)
        self.assertIn("soc_pcie_fence()",api)
        self.assertIn("SOC_PCIE_WR_COMMAND",api)
        self.assertIn("SOC_PCIE_RD_COMMAND",api)
        self.assertNotIn("requester_descriptor_control\":\"cocotb",(
            ROOT/"dv/pcie0/host_adapter.py").read_text())

    def test_one_canonical_passive_outbound_tlp_monitor(self):
        host=(ROOT/"dv/pcie0/host_adapter.py").read_text()
        boot=(ROOT/"dv/full_chip/test_boot.py").read_text()
        trace=(ROOT/"dv/pcie0/tlp_trace.py").read_text()
        self.assertNotIn("watch_outbound",host)
        self.assertNotIn("self.outbound_counters",host)
        self.assertNotIn("self.outbound_monitor",host)
        self.assertIn("host.tlp_capture = tlp_capture",boot)
        self.assertIn("self.tlp_capture.packets.counts",host)
        for source in ("pcie0.tx_wr_req","pcie0.tx_rd_req","pcie0.rx_cpl"):
            self.assertIn(source,trace)
        self.assertIn("def finish(self, *, close_trace=True)",trace)
        # The shared #34 trace is closed only by its original orchestrator.
        combined=(ROOT/"dv/integration/test_combined.py").read_text()
        self.assertIn("tlp.finish(close_trace=False)",combined)

    def test_isolated_requester_unit_test_is_allowed(self):
        smoke=(ROOT/"dv/pcie0/outbound_smoke.py").read_text()
        self.assertIn("DescSource",smoke)
        self.assertIn("isolated",smoke.lower())


if __name__=="__main__":
    unittest.main()
