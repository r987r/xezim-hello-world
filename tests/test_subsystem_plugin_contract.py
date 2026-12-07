import unittest
from tools.subsystem_plugin_contract import Implementation, Port, SubsystemContract, Registry


class SubsystemPluginContractTests(unittest.TestCase):
    def setUp(self):
        self.r = Registry()
        for kind, direction, role, clock in [
            ("ethernet", "output", "initiator", "mac_clk"),
            ("pcie", "input", "target", "pcie_clk"),
        ]:
            self.r.register(SubsystemContract(
                kind, (clock,), (Port("axi", "axi4", direction, role, 64, clock),),
                "emitter_" + kind))

    def test_clock_crossing_requires_proven_adapter(self):
        with self.assertRaisesRegex(ValueError, "clock-domain"):
            self.r.check_link("ethernet", "axi", "pcie", "axi")
        self.assertEqual(self.r.check_link("ethernet", "axi", "pcie", "axi", cdc=True),
                         {"protocol": "axi4", "bits": 64, "cdc_required": True,
                          "evidence": "declarative_only"})

    def test_unknown_and_duplicate_refused(self):
        with self.assertRaises(ValueError):
            self.r.resolve("none")
        with self.assertRaises(ValueError):
            self.r.register(self.r.resolve("pcie"))
        with self.assertRaises(ValueError):
            self.r.check_link("ethernet", "missing", "pcie", "axi")

    def test_nonexistent_clock_and_duplicate_ports_refused(self):
        with self.assertRaisesRegex(ValueError, "port clock"):
            SubsystemContract("x", ("clk",),
                              (Port("a", "axi4", "input", "target", 64, "other"),), "x")
        p = Port("a", "axi4", "input", "target", 64, "clk")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            SubsystemContract("x", ("clk",), (p,p), "x")

    def test_concrete_bindings_check_address_id_user_and_reset(self):
        from dataclasses import replace
        source = Port("source", "axi4", "output", "initiator", 64, "soc",
                      addr_width=64, id_width=4, user_width=1, reset="soc")
        destination = replace(source, name="sink", direction="input", role="target")
        self.assertEqual(self.r.check_ports(source, destination)["bits"], 64)
        for field, value in (("addr_width", 32), ("id_width", 3),
                             ("user_width", 2), ("reset", "other")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "mismatch"):
                self.r.check_ports(source, replace(destination, **{field: value}))

    def test_implementation_registration_requires_known_type_and_safe_sources(self):
        contract = Implementation("existing", "ethernet", "existing", "existing",
                                  ("rtl/existing.sv",), ("pinned_provider",))
        self.r.register_implementation(contract)
        self.assertIs(self.r.implementation("existing"), contract)
        with self.assertRaisesRegex(ValueError, "duplicate implementation"):
            self.r.register_implementation(contract)
        with self.assertRaisesRegex(ValueError, "registered emitter/source"):
            self.r.implementation("unknown")
        for path in ("/tmp/source.sv", "../source.sv", "rtl/../source.sv"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "repository-relative"):
                Implementation("x", "ethernet", "x", "x", (path,))


if __name__ == "__main__":
    unittest.main()
