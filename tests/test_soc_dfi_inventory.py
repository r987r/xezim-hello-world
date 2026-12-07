"""DFI declaration/inventory validation does not stand in for wire proof."""
import copy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from soc_dfi_inventory import SCOPE, declared_geometry, validate_inventory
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


if __name__ == "__main__":
    unittest.main()
