"""Safety and rejection semantics for actual-source netlist negative controls."""
import json
import hashlib
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import soc_netlist_negatives as negative


class SourceMutationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.original = self.root / "gen/chip/soc_top.sv"
        self.original.parent.mkdir(parents=True)
        self.top = ("module soc_top(input logic clk_i, rst_ni,\n"
                    "input logic gmii_rx_clk);\n" +
                    "\n".join(negative.CASES[name].before for name in negative.DEFAULT_CASES)
                    + "\nendmodule\n").encode()
        self.original.write_bytes(self.top)

    def test_each_case_changes_one_actual_connection_without_touching_original(self):
        for name, case in negative.CASES.items():
            with self.subTest(case=name):
                changed = negative.mutate_top(self.top, case, negative.COMBINED)
                self.assertNotEqual(changed, self.top)
                self.assertEqual(changed.replace(case.after.encode(), case.before.encode(), 1), self.top)
                self.assertEqual(self.original.read_bytes(), self.top)
        swap = negative.mutate_top(self.top, negative.CASES["rdata_bit_swap"], "chip-boot").decode()
        self.assertIn("r.data[63:2], m_compute1_local_data_cpu_rsp.r.data[0], "
                      "m_compute1_local_data_cpu_rsp.r.data[1]}", swap)
        truncated = negative.mutate_top(self.top, negative.CASES["awid_truncation"], "chip-boot").decode()
        self.assertIn(".aw.id[2:0]", truncated)

    def test_ambiguous_missing_or_include_sensitive_top_rejected(self):
        case = negative.CASES["awready_disconnect"]
        for top in (self.top + case.before.encode(), self.top.replace(case.before.encode(), b""),
                    b'`include "adjacent.svh"\n' + self.top):
            with self.subTest(top=top[:40]):
                with self.assertRaises(ValueError):
                    negative.mutate_top(top, case, "chip-boot")

    def test_existing_foreign_clock_requires_combined_input(self):
        case = negative.CASES["cross_domain_clock"]
        with self.assertRaisesRegex(ValueError, "combined design"):
            negative.mutate_top(self.top, case, "chip-boot")
        with self.assertRaisesRegex(ValueError, "existing GMII"):
            negative.mutate_top(self.top.replace(b"input logic gmii_rx_clk", b"input logic unrelated"),
                                case, negative.COMBINED)
        changed = negative.mutate_top(self.top, case, negative.COMBINED)
        self.assertIn(b".clk_i(gmii_rx_clk)", changed)
        self.assertNotIn("cross_domain_clock", negative.DEFAULT_CASES)

    def test_filelist_preserves_all_other_input_bytes_and_compiler_order(self):
        changed_path = self.root / ".tools/evidence with spaces/soc_top.sv"
        raw = ("+incdir+/fixed/include\n+define+REAL_SELECTED_BUILD\n"
               "/fixed/first.sv\n" + str(self.original) + "\n/fixed/last.sv\n").encode()
        changed = negative.replace_filelist(raw, self.original, changed_path)
        self.assertEqual(changed.replace(("'" + str(changed_path) + "'").encode(),
                                         str(self.original).encode()), raw)
        self.assertEqual(self.original.read_bytes(), self.top)
        for bad in (raw + str(self.original).encode(), raw.replace(str(self.original).encode(), b""),
                    raw.replace((str(self.original) + "\n").encode(),
                                (str(self.original) + " /extra.sv\n").encode())):
            with self.subTest(raw=bad[:40]):
                with self.assertRaises(ValueError):
                    negative.replace_filelist(bad, self.original, changed_path)

    def test_output_does_not_overwrite_or_escape_via_parent_symlink(self):
        created = negative._new_output(self.root, Path(".tools/negative-control"))
        sentinel = created / "original.txt"
        sentinel.write_text("retained evidence")
        with self.assertRaisesRegex(ValueError, "already exists"):
            negative._new_output(self.root, created)
        self.assertEqual(sentinel.read_text(), "retained evidence")
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / ".tools/redirect").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink ancestor"):
            negative._new_output(self.root, Path(".tools/redirect/new"))
        self.assertFalse((outside / "new").exists())
        with self.assertRaisesRegex(ValueError, "beneath"):
            negative._new_output(self.root, Path("gen/negative"))

    def test_contract_requires_one_exact_endpoint_and_current_width(self):
        case = negative.CASES["awid_truncation"]
        link = {"name": "compute1_data_awid", "source": case.source,
                "destination": case.destination, "source_width": 281, "destination_width": 4}
        spec = {"schema_version": 3, "links": [link]}
        self.assertEqual(negative.expected_link(spec, case), link["name"])
        for bad in ({**spec, "schema_version": 2}, {**spec, "links": []},
                    {**spec, "links": [link, link]},
                    {**spec, "links": [{**link, "destination_width": 3}]}):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    negative.expected_link(bad, case)

    def _compiler_context_fixture(self):
        context = {"schema_version": 1, "engine": "cocotb", "simulator": "verilator",
                   "effective_defines": ["COCOTB_SIM=1"]}
        digest = hashlib.sha256(json.dumps(context, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        selected_folder = self.root / ".tools/selected"
        selected_folder.mkdir(parents=True)
        sources = selected_folder / "sources.f"
        sources.write_text(str(self.original) + "\n")
        (selected_folder / "selected-rtl-manifest.json").write_text(json.dumps({"include_headers_sha256": {}}))
        attested = {"schema_version": 1, "profile": "chip-boot", "top": "full_chip_tb",
                    "selected_source_sha256": {"gen/chip/soc_top.sv": negative._sha(self.original)},
                    "source_list": sources, "source_count": 1,
                    "filelist_sha256": negative._sha(sources), "plan_sha256": "a" * 64}
        params = {"ProbeEnable": "1'b1"}
        parameter_source = {"effective_compiler_context_sha256": digest}
        query = Mock(return_value=(params, parameter_source))

        def compiler_args(binary, top, filelist, *, context=None):
            defines = context["effective_defines"] if context else []
            return [binary, "--top", top, "-f", str(filelist), *["-D" + name for name in defines]]

        compiler = Mock(side_effect=compiler_args)
        effective = Mock(return_value=context)
        frontend = types.SimpleNamespace(_compiler_args=compiler, _hardware_parameters=query,
                                         _sram_warnings=lambda _: [], effective_compiler_context=effective)
        binary = selected_folder / "slang-netlist"
        reporter = selected_folder / "slang-report"
        binary.write_bytes(b"unit frontend identity")
        reporter.write_bytes(b"unit report identity")
        graph = selected_folder / "netlist.json"
        graph.write_text("{}\n")
        metadata = {"effective_compiler_context": context, "selected_parameter_source": parameter_source,
                    "parameter_scope": "selected_simulation_instance", "parameter_overrides": params,
                    "output_sha256": negative._sha(graph),
                    "command": [*compiler_args(str(binary), "soc_top", sources, context=context),
                                "-GProbeEnable=1'b1", "--threads", "1", "--save-netlist", str(graph)]}
        meta = selected_folder / "netlist.meta.json"
        meta.write_text(json.dumps(metadata))
        case = negative.CASES["awready_disconnect"]
        contract = selected_folder / "contract.json"
        contract.write_text(json.dumps({"schema_version": 3, "links": [
            {"name": "compute1_data_awready", "source": case.source, "destination": case.destination,
             "source_width": 1, "destination_width": 84}]}))
        arguments = {"netlist": graph, "meta": meta, "contract": contract,
                     "output": self.root / ".tools/rtl-negatives", "netlist_binary": str(binary),
                     "report_binary": str(reporter), "cases": (case.name,)}
        return arguments, attested, context, frontend

    def test_runtime_context_reaches_parameter_query_and_every_negative_export(self):
        arguments, attested, context, frontend = self._compiler_context_fixture()
        original_list = attested["source_list"].read_bytes()

        def export(command, **kwargs):
            self.assertIn("-DCOCOTB_SIM=1", command)
            self.assertIn("-GProbeEnable=1'b1", command)
            Path(command[command.index("--save-netlist") + 1]).write_text("{}\n")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.dict(sys.modules, {"design_netlist": frontend}), \
                patch.object(negative, "selected", return_value=attested), \
                patch.object(negative.shutil, "which", side_effect=lambda name: name), \
                patch.object(negative, "_prove", return_value={"rejected": True}), \
                patch.object(negative.subprocess, "run", side_effect=export) as compiled:
            report = negative.run_negatives(self.root, "chip-boot", **arguments)
        self.assertEqual(report["effective_compiler_context"], context)
        self.assertEqual(frontend._hardware_parameters.call_args.kwargs["context"], context)
        self.assertEqual(frontend._compiler_args.call_count, 2)
        self.assertTrue(all(call.kwargs["context"] == context for call in frontend._compiler_args.call_args_list))
        compiled.assert_called_once()
        self.assertEqual(attested["source_list"].read_bytes(), original_list)
        self.assertEqual(self.original.read_bytes(), self.top)

    def test_stale_or_changed_runtime_context_fails_before_negative_export(self):
        arguments, attested, context, frontend = self._compiler_context_fixture()
        metadata = json.loads(arguments["meta"].read_text())
        metadata["effective_compiler_context"]["effective_defines"] = []
        arguments["meta"].write_text(json.dumps(metadata))
        with patch.dict(sys.modules, {"design_netlist": frontend}), \
                patch.object(negative, "selected", return_value=attested), \
                patch.object(negative, "_prove") as proof, \
                patch.object(negative.subprocess, "run") as compiled:
            with self.assertRaisesRegex(ValueError, "effective compiler context"):
                negative.run_negatives(self.root, "chip-boot", **arguments)
            proof.assert_not_called()
            compiled.assert_not_called()
        self.assertFalse(arguments["output"].exists())
        metadata["effective_compiler_context"] = context
        arguments["meta"].write_text(json.dumps(metadata))
        frontend.effective_compiler_context.side_effect = [context, {**context, "effective_defines": []}]
        with patch.dict(sys.modules, {"design_netlist": frontend}), \
                patch.object(negative, "selected", return_value=attested), \
                patch.object(negative.shutil, "which", side_effect=lambda name: name), \
                patch.object(negative, "_prove", return_value={}), \
                patch.object(negative.subprocess, "run") as compiled:
            with self.assertRaisesRegex(ValueError, "original selected inputs or producer changed"):
                negative.run_negatives(self.root, "chip-boot", **arguments)
            compiled.assert_not_called()


class ProofRejectionTests(unittest.TestCase):
    class ConnectivityError(ValueError):
        pass

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({"schema_version": 3, "links": []}))
        self.request = {"kind": "negative", "netlist": str(self.root / "graph.json"),
                        "contract": str(contract), "expected_link": "compute1_data_rdata",
                        "case": "rdata_bit_swap"}
        self.prove = Mock()
        self.audit = Mock()
        self.modules = patch.dict(sys.modules, {
            "real_netlist_contract": types.SimpleNamespace(ConnectivityEvidenceError=self.ConnectivityError),
            "soc_netlist_ports": types.SimpleNamespace(prove_contract=self.prove, audit=self.audit),
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def test_named_bit_mapping_or_missing_driver_rejection_is_required(self):
        for reason in ("bit identity mismatch at bit 0", "missing enabled driver for original destination bit",
                       "enabled driver has no exact destination Port binding",
                       "soc_top.u_noc.rdata full port width mismatch, expected=64, missing=[63], extra=[]"):
            message = "compute1_data_rdata: " + reason
            self.prove.side_effect = self.ConnectivityError(message)
            result = negative._proof_worker(self.request)
            self.assertTrue(result["rejected"])
            self.assertEqual(result["diagnostic"], message)
        self.audit.assert_not_called()

    def test_unrelated_failure_or_success_cannot_count_as_negative_evidence(self):
        for outcome in (
            self.ConnectivityError("another_link: bit identity mismatch"),
            self.ConnectivityError("another_link: bit identity mismatch; expected compute1_data_rdata"),
            self.ConnectivityError("prefixcompute1_data_rdata: bit identity mismatch"),
            self.ConnectivityError("compute1_data_rdata: malformed JSON"),
            ValueError("frontend failed"),
            None,
        ):
            with self.subTest(outcome=str(outcome)):
                self.prove.side_effect = outcome
                with self.assertRaises(ValueError):
                    negative._proof_worker(self.request)

    def test_awid_truncation_requires_the_observed_native_constant_high_bit(self):
        request = {**self.request, "case": "awid_truncation", "expected_link": "compute1_data_awid"}
        observed = "compute1_data_awid: missing/uncertified driver: Constant at destination bit 3"
        self.prove.side_effect = self.ConnectivityError(observed)
        self.assertTrue(negative._proof_worker(request)["rejected"])
        for bad in (observed.replace("bit 3", "bit 0"),
                    "compute1_data_awid: enabled edge: missing compiler symbol identity"):
            self.prove.side_effect = self.ConnectivityError(bad)
            with self.assertRaises(ValueError):
                negative._proof_worker(request)
        self.prove.side_effect = self.ConnectivityError(observed)
        with self.assertRaises(ValueError):
            negative._proof_worker({**request, "case": "rdata_bit_swap"})

    def test_positive_baseline_uses_full_source_audit(self):
        request = {**self.request, "kind": "positive", "root": str(self.root),
                   "profile": "chip-boot", "meta": str(self.root / "meta.json"),
                   "files_workspace": None}
        self.audit.return_value = {"verified_direct_port_bindings": 669}
        self.assertEqual(negative._proof_worker(request), self.audit.return_value)
        self.audit.assert_called_once_with(self.root, "chip-boot",
                                           netlist=Path(request["netlist"]), meta=Path(request["meta"]),
                                           contract_path=Path(request["contract"]), files_workspace=None)
        self.prove.assert_not_called()


if __name__ == "__main__":
    unittest.main()
