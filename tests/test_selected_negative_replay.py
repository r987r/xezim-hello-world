"""Archive negative replay rejects stale claims and changed compiler inputs."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import selected_negative_replay as replay
from design_netlist import _compiler_args
from selected_preprocessor import context_sha256, verify_metadata_context
from soc_netlist_negatives import CASES, DEFAULT_CASES, mutate_top, replace_filelist
from tests.test_selected_preprocessor import compiler_context_fixture, fixture_runner_pin


def encoded(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


class NegativeArchiveTests(unittest.TestCase):
    def setUp(self):
        pin = fixture_runner_pin()
        pin.start()
        self.addCleanup(pin.stop)
        self.profile = getattr(self, "PROFILE", "chip-boot")
        self.names = getattr(self, "CASE_NAMES", DEFAULT_CASES)
        self.prefix = ".tools/connect46/rtl-negatives/"
        self.parent = ".tools/connect46/"
        self.root = "/build/repo"
        self.group = ".tools/connect46/rtl-negatives"
        self.top_name = "gen/chip/soc_top.sv"
        self.top = ("module soc_top #(parameter bit ProbeEnable=0)(input logic clk_i, rst_ni" +
                    (", input logic gmii_rx_clk" if self.profile == replay.COMBINED else "") + ");\n" +
                    "\n".join(CASES[n].before for n in DEFAULT_CASES) + "\nendmodule\n").encode()
        source_sha = {self.top_name: replay._sha(self.top)}
        sources = [self.root + "/" + self.top_name]
        self.filelist = ("+define+SELECTED=1\n" + sources[0] + "\n").encode()
        self.plan = {"sources": sources, "top": "full_chip_tb", "engine": "cocotb-verilator",
                     "defines": ["SELECTED=1"]}
        self.netbin = self.root + "/.tools/slang-netlist-build/tools/driver/slang-netlist"
        self.repbin = self.root + "/.tools/slang-netlist-build/tools/report/slang-report"
        self.context = compiler_context_fixture(self.plan)
        self.context.update(plan_text=encoded(self.plan).decode(), plan_sha256=replay._sha(encoded(self.plan)),
                            filelist_sha256=replay._sha(self.filelist))
        context_digest = context_sha256(self.context)
        self.params = {"ProbeEnable": "1'b0" if self.profile == replay.COMBINED else "1'b1"}
        self.ast = {"kind": "Parameter", "name": "ProbeEnable", "type": "bit",
                    "isLocal": False, "isPort": True, "value": self.params["ProbeEnable"]}
        self.source_list = Path(self.root + "/.tools/runs/example/sources.f")
        hardware_command = _compiler_args(self.netbin, "soc_top", self.source_list, context=self.context)
        query = _compiler_args(self.repbin, "full_chip_tb", self.source_list, context=self.context)
        query += ["--ast-json", self.root + "/.tools/connect46/graph.parameter-ProbeEnable.json",
                  "--scope", "full_chip_tb.dut.ProbeEnable"]
        parameter_source = {
            "evidence": "elaborated_simulation_instance_parameters", "instance": "full_chip_tb.dut",
            "top_source": self.top_name, "top_source_sha256": source_sha[self.top_name],
            "filelist_sha256": replay._sha(self.filelist), "plan_sha256": replay._sha(encoded(self.plan)),
            "parameters_sha256": replay._sha(json.dumps(self.params, sort_keys=True, separators=(",", ":")).encode()),
            "effective_compiler_context_sha256": context_digest,
            "queries": [{"name": "ProbeEnable", "command": query,
                         "output": "graph.parameter-ProbeEnable.json", "output_sha256": replay._sha(encoded(self.ast))}],
        }
        selection = {"schema_version": 1, "profile": self.profile, "top": "full_chip_tb",
                     "filelist_sha256": replay._sha(self.filelist), "plan_sha256": replay._sha(encoded(self.plan)),
                     "selected_source_sha256": source_sha, "source_count": 1,
                     "evidence": "original_selected_sources_not_elaborated_or_wired"}
        self.metadata = {**selection, "evidence": "elaborated_slang_netlist_inputs_attested",
                         "output_sha256": "c" * 64, "parameter_scope": "selected_simulation_instance",
                         "mode": "netlist", "hardware_only_elaboration": True,
                         "elaborated_top": "soc_top", "selected_simulation_top": "full_chip_tb",
                         "output": self.root + "/.tools/connect46/graph.json",
                         "effective_compiler_context": copy.deepcopy(self.context),
                         "parameter_overrides": self.params, "selected_parameter_source": parameter_source,
                         "command": [*hardware_command, "-GProbeEnable=" + self.params["ProbeEnable"], "--threads", "1",
                                     "--save-netlist", self.root + "/.tools/connect46/graph.json"]}
        verify_metadata_context(self.metadata, selection={**selection, "plan": self.plan})
        self.manifest = {"source_sha256": source_sha, "source_count": 1, "compiled_top": "full_chip_tb",
                         "selected_soc_top": self.top_name, "include_headers_sha256": {"rtl/types.svh": "d" * 64}}
        self.contract = {"schema_version": 3, "links": [
            {"name": name, "source": CASES[name].source, "destination": CASES[name].destination,
             "source_width": CASES[name].width, "destination_width": CASES[name].width}
            for name in self.names]}
        self.receipt = {"profile": self.profile, "graph_sha256": self.metadata["output_sha256"],
                        "filelist_sha256": selection["filelist_sha256"], "contract_sha256": replay._sha(encoded(self.contract)),
                        "selected_rtl_manifest_sha256": replay._sha(encoded(self.manifest)),
                        "inputs_prefix": self.parent + "inputs/", "exporter_commit": "6" * 40,
                        "exporter_patch_sha256": replay._sha(b"reviewed patch\n"),
                        "exporter_binaries": {"netlist": "a" * 64, "report": "b" * 64}}
        self.entries = {
            self.prefix + "original/soc_top.sv": self.top,
            self.prefix + "original/sources.f": self.filelist,
            self.prefix + "original/selected-rtl-manifest.json": encoded(self.manifest),
            self.prefix + "original/netlist.meta.json": encoded(self.metadata),
            self.prefix + "original/contract.json": encoded(self.contract),
            self.parent + "inputs/plan.json": encoded(self.plan),
            self.parent + "exporter.patch": b"reviewed patch\n",
            self.parent + "exporter-patch.sha256": (self.receipt["exporter_patch_sha256"] +
                       "  toolchains/patches/slang-netlist-port-coordinates.patch\n").encode(),
            self.parent + "exporter-commit.txt": (self.receipt["exporter_commit"] + "\n").encode(),
            self.parent + "exporter-binaries.sha256": (("a" * 64) +
                "  .tools/slang-netlist-build/tools/driver/slang-netlist\n" + ("b" * 64) +
                "  .tools/slang-netlist-build/tools/report/slang-report\n").encode(),
        }
        negative_parameters = copy.deepcopy(parameter_source)
        q = negative_parameters["queries"][0]
        q["output"] = "parameter-selection.json.parameter-ProbeEnable.json"
        q["command"][q["command"].index("--ast-json") + 1] = self.root + "/" + self.group + "/original/" + q["output"]
        self.entries[self.prefix + "original/" + q["output"]] = encoded(self.ast)
        self.report = {"schema_version": 1, "profile": self.profile, "evidence": replay.REPORT_EVIDENCE,
                       "requested_cases": list(self.names), "all_requested_cases_rejected": True,
                       "all_original_inputs_unchanged": True, "cdc_qualified": False, "noc_routed_traffic_observed": False,
                       "original_netlist_sha256": self.receipt["graph_sha256"],
                       "original_contract_sha256": self.receipt["contract_sha256"],
                       "original_selected_manifest_sha256": self.receipt["selected_rtl_manifest_sha256"],
                       "original_selection": selection, "unchanged_include_headers_sha256": self.manifest["include_headers_sha256"],
                       "producer": {"netlist_binary": self.netbin, "report_binary": self.repbin,
                                    "netlist_binary_sha256": "a" * 64, "report_binary_sha256": "b" * 64},
                       "effective_compiler_context": copy.deepcopy(self.context),
                       "parameter_overrides": self.params, "selected_parameter_source": negative_parameters,
                       "cases": []}
        for name in self.names:
            folder = self.prefix + name + "/"
            relative = self.group + "/" + name + "/soc_top.sv"
            changed = mutate_top(self.top, CASES[name], self.profile)
            changed_list = replace_filelist(self.filelist, Path(sources[0]), Path(self.root + "/" + relative))
            command = replay._replace_arg(self.metadata["command"], "-f", self.root + "/" + self.group + "/" + name + "/sources.f")
            command = replay._replace_arg(command, "--save-netlist", self.root + "/" + self.group + "/" + name + "/netlist.json")
            proof = {"rejected": True, "expected_link": name, "evidence": replay.PROOF_EVIDENCE,
                     "diagnostic": name + ": missing enabled driver for original destination bit"}
            graph = encoded({"fixture": name})
            row = {"name": name, "source_count": 1, "unchanged_source_count": 0, "compiler_exit_code": 0,
                   "expected_rejected_link": name, "command": command,
                   "evidence": "deliberately_mutated_selected_top_not_original_RTL", "proof": proof,
                   "source_substitution": {"original": self.top_name, "original_sha256": source_sha[self.top_name],
                                           "negative": relative, "negative_sha256": replay._sha(changed)},
                   "negative_filelist_sha256": replay._sha(changed_list), "graph_sha256": replay._sha(graph)}
            self.report["cases"].append(row)
            self.entries.update({folder + "soc_top.sv": changed, folder + "sources.f": changed_list,
                                 folder + "netlist.json": graph, folder + "proof.json": encoded(proof),
                                 folder + "mutation.json": encoded(row)})
        self.original_entries = copy.deepcopy(self.entries)
        self.original_report = copy.deepcopy(self.report)

    def reset(self):
        self.entries = copy.deepcopy(self.original_entries)
        self.report = copy.deepcopy(self.original_report)

    def run_archive(self, semantic=None):
        self.entries[self.prefix + "report.json"] = encoded(self.report)
        output = io.BytesIO()
        with ZipFile(output, "w") as archive:
            for name, raw in self.entries.items():
                archive.writestr(name, raw)
        output.seek(0)
        def reprove(path, contract, case, link):
            self.assertEqual(json.loads(path.read_text()), {"fixture": case})
            self.assertEqual(contract, self.contract)
            return semantic if semantic is not None else link + ": missing enabled driver for original destination bit"
        with ZipFile(output) as archive, patch.object(replay, "_reprove", side_effect=reprove) as proof:
            value = replay.replay_negative_archive(archive, self.prefix, self.receipt,
                                                    self.metadata, self.manifest, self.contract)
            self.assertEqual(proof.call_count, len(self.names))
            return value

    def test_valid_final_archive_rehashes_and_reproves_every_required_case(self):
        from soc_netlist_ports import verified_parameters
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            for query in self.metadata["selected_parameter_source"]["queries"]:
                (directory / query["output"]).write_bytes(encoded(self.ast))
            selected = {**self.report["original_selection"], "source_list": self.source_list, "plan": self.plan}
            self.assertEqual(verified_parameters(self.metadata, directory, selected), self.params)
        value = self.run_archive()
        self.assertEqual(value["reverified_case_count"], 4)
        self.assertEqual(value["requested_cases"], list(DEFAULT_CASES))
        self.assertFalse(value["cdc_qualified"])
        self.assertFalse(value["runtime_traffic_observed"])
        self.assertEqual(value["effective_compiler_context_sha256"], context_sha256(self.context))
        self.assertTrue(all(row["claimed_proof_sha256"] for row in value["cases"]))

    def test_archive_root_prefix_does_not_change_original_compiler_coordinates(self):
        self.entries = {name.removeprefix(self.parent): raw for name, raw in self.entries.items()}
        self.prefix = "rtl-negatives/"
        self.receipt["inputs_prefix"] = "inputs/"
        self.assertEqual(self.run_archive()["reverified_case_count"], 4)

    def test_partial_duplicate_foreign_or_inflated_final_reports_rejected(self):
        for key, value in (("requested_cases", ["wrong_root_clock"]), ("all_requested_cases_rejected", False),
                           ("all_original_inputs_unchanged", 1), ("profile", "chip-ethernet-ddr-pcie"),
                           ("original_netlist_sha256", "0" * 64), ("cdc_qualified", True)):
            self.reset();self.report[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.run_archive()
        self.reset();self.report["cases"][1] = copy.deepcopy(self.report["cases"][0])
        with self.assertRaises(ValueError):self.run_archive()

    def test_source_filelist_graph_and_proof_tampering_rejected(self):
        folder = self.prefix + DEFAULT_CASES[0] + "/"
        for member in ("soc_top.sv", "sources.f", "netlist.json", "proof.json", "mutation.json"):
            self.reset();self.entries[folder + member] += b"\nCHANGED\n"
            with self.subTest(member=member), self.assertRaises(ValueError):self.run_archive()

    def test_fresh_hash_does_not_authorize_another_RTL_mutation_or_filelist(self):
        name = DEFAULT_CASES[0];folder = self.prefix + name + "/"
        for kind in ("source", "filelist"):
            self.reset();row = self.report["cases"][0]
            if kind == "source":
                self.entries[folder + "soc_top.sv"] += b"// unrelated source change\n"
                row["source_substitution"]["negative_sha256"] = replay._sha(self.entries[folder + "soc_top.sv"])
            else:
                self.entries[folder + "sources.f"] += b"/unselected/source.sv\n"
                row["negative_filelist_sha256"] = replay._sha(self.entries[folder + "sources.f"])
            self.entries[folder + "mutation.json"] = encoded(row)
            with self.subTest(kind=kind), self.assertRaises(ValueError):self.run_archive()

    def test_producer_parameter_and_selected_inventory_drift_rejected(self):
        for kind in ("binary", "patch", "parameter", "header", "plan"):
            self.reset()
            if kind == "binary":self.report["producer"]["netlist_binary_sha256"] = "f" * 64
            elif kind == "patch":self.entries[self.parent + "exporter.patch"] += b"changed"
            elif kind == "parameter":self.report["parameter_overrides"] = {"ProbeEnable": "1'b0"}
            elif kind == "header":self.report["unchanged_include_headers_sha256"] = {}
            else:self.entries[self.parent + "inputs/plan.json"] = encoded({**self.plan, "top": "foreign"})
            with self.subTest(kind=kind), self.assertRaises(ValueError):self.run_archive()

    def test_parameter_AST_must_agree_even_when_its_claimed_hash_is_updated(self):
        query = self.report["selected_parameter_source"]["queries"][0]
        raw = encoded({**self.ast, "value": "1'b0"})
        self.entries[self.prefix + "original/" + query["output"]] = raw
        query["output_sha256"] = replay._sha(raw)
        with self.assertRaises(ValueError):self.run_archive()

    def test_effective_context_digest_and_all_compiler_defines_are_bound(self):
        for kind in ("context", "digest", "query_define", "case_define"):
            self.reset()
            if kind == "context":
                self.report["effective_compiler_context"]["additional_defines"].pop("COCOTB_SIM")
            elif kind == "digest":
                self.report["selected_parameter_source"]["effective_compiler_context_sha256"] = "f" * 64
            elif kind == "query_define":
                self.report["selected_parameter_source"]["queries"][0]["command"].remove("-DCOCOTB_SIM=1")
            else:
                row = self.report["cases"][0]
                row["command"].remove("-DCOCOTB_SIM=1")
                self.entries[self.prefix + row["name"] + "/mutation.json"] = encoded(row)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.run_archive()

    def test_old_context_free_receipt_is_not_accepted(self):
        for document in (self.metadata, self.report):
            document.pop("effective_compiler_context")
            document["selected_parameter_source"].pop("effective_compiler_context_sha256")
        self.entries[self.prefix + "original/netlist.meta.json"] = encoded(self.metadata)
        with self.assertRaisesRegex(ValueError, "effective compiler context"):
            self.run_archive()

    def test_command_flag_drift_and_fresh_semantic_disagreement_rejected(self):
        row = self.report["cases"][0];row["command"].append("-GProbeEnable=1'b1")
        self.entries[self.prefix + row["name"] + "/mutation.json"] = encoded(row)
        with self.assertRaises(ValueError):self.run_archive()
        self.reset()
        with self.assertRaisesRegex(ValueError, "fresh semantic replay"):
            self.run_archive(semantic="different current rejection")

    def test_missing_final_report_never_falls_back_to_progress(self):
        output = io.BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr(self.prefix + "negative-evidence.json", encoded(self.report))
        output.seek(0)
        with ZipFile(output) as archive, self.assertRaisesRegex(ValueError, "missing exact"):
            replay.replay_negative_archive(archive, self.prefix, self.receipt,
                                           self.metadata, self.manifest, self.contract)


class SemanticReplayTests(unittest.TestCase):
    def test_combined_selection_requires_exactly_its_one_actual_foreign_clock_case(self):
        fixture = NegativeArchiveTests()
        fixture.PROFILE = replay.COMBINED
        fixture.CASE_NAMES = ("cross_domain_clock",)
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        value = fixture.run_archive()
        self.assertEqual(value["requested_cases"], ["cross_domain_clock"])
        self.assertEqual(value["reverified_case_count"], 1)
        fixture.report["requested_cases"] = ["wrong_root_clock"]
        with self.assertRaises(ValueError):
            fixture.run_archive()

    def test_native_checker_must_reject_the_exact_named_case(self):
        class EvidenceError(ValueError):pass
        for message, accepted in (("awready_disconnect: missing enabled driver for original destination bit", True),
                                  ("another: missing enabled driver for original destination bit", False),
                                  ("awready_disconnect: malformed JSON", False), (None, False)):
            def prove(*args):
                if message is not None:raise EvidenceError(message)
                return {}
            modules = {"real_netlist_contract": types.SimpleNamespace(ConnectivityEvidenceError=EvidenceError),
                       "soc_netlist_ports": types.SimpleNamespace(prove_contract=prove)}
            with self.subTest(message=message), patch.dict(sys.modules, modules):
                if accepted:
                    self.assertEqual(replay._reprove(Path("unused"), {}, "awready_disconnect", "awready_disconnect"), message)
                else:
                    with self.assertRaises(ValueError):
                        replay._reprove(Path("unused"), {}, "awready_disconnect", "awready_disconnect")


if __name__ == "__main__":
    unittest.main()
