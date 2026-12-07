"""Original preprocessing receipts and command parity, without a fake RTL PASS."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import selected_preprocessor as context

FIXTURE_RUNNER = 'class Verilator:\n    def _build_command(self):\n        return ["-DCOCOTB_SIM=1"]\n'


def compiler_context_fixture(plan=None):
    """Synthetic receipt; tests explicitly substitute its reviewed runner SHA."""
    plan = plan or {"engine": "cocotb-verilator", "top": "full_chip_tb", "defines": ["TARGET_RTL"]}
    raw = json.dumps(plan)
    adapter = (ROOT / "tools/sim_cocotb.py").read_text()
    flags = ["-DCOCOTB_SIM=1"] + [f"-D{k}={v}" for k, v in context._plan_defines(plan).items()]
    definitions = {"COCOTB_SIM": "1", "VERILATOR": "1", "VERILATOR_TIMING": "1", **context._plan_defines(plan)}
    stdout = "".join(f"`define {k} {v}\n" for k, v in sorted(definitions.items()))
    return {"schema_version": 1, "evidence": context.EVIDENCE, "engine": plan["engine"],
            "plan_text": raw, "plan_sha256": context.sha(raw.encode()), "filelist_sha256": "a" * 64,
            "adapter": {"path": "tools/sim_cocotb.py", "source_text": adapter,
                        "source_sha256": context.sha(adapter.encode())},
            "cocotb": {"version": "1.9.2", "source_text": FIXTURE_RUNNER,
                       "source_sha256": context.sha(FIXTURE_RUNNER.encode())},
            "native": {"executable": "/fixture/verilator", "executable_sha256": "b" * 64,
                       "binary": "/fixture/verilator_bin", "binary_sha256": "c" * 64,
                       "version_command": ["/fixture/verilator", "--version"], "version_output": "fixture\n",
                       "command": ["/fixture/verilator", "--timing", "--assert", "-Wno-fatal", "-E", "--dump-defines",
                                   "--language", "1800-2017", *flags, "/dev/stdin"],
                       "input": "\n", "stdout": stdout, "stdout_sha256": context.sha(stdout.encode()),
                       "stderr": "", "exit_code": 0},
            "additional_defines": {k: v for k, v in definitions.items() if k not in context._plan_defines(plan)}}


def fixture_runner_pin():
    return patch("selected_preprocessor.COCOTB_RUNNER_SHA256", context.sha(FIXTURE_RUNNER.encode()))


def compiler_metadata_fixture(overrides=None):
    """Raw AST/command fixture; callers keep fixture_runner_pin active."""
    from design_netlist import _compiler_args
    receipt = compiler_context_fixture()
    overrides = {"DmaEnable": "1'b1"} if overrides is None else overrides
    source_list, output = Path("/original/sources.f"), "/original/graph.json"
    original_sources = {"gen/soc_top.sv": "2" * 64}
    queries, originals = [], {}
    for name, value in sorted(overrides.items()):
        basename = "graph.parameter-" + name + ".json"
        raw = json.dumps({"kind": "Parameter", "name": name, "type": "bit", "isLocal": False,
                          "isPort": True, "value": value}).encode()
        originals[basename] = raw
        queries.append({"name": name, "output": basename, "output_sha256": context.sha(raw),
            "command": _compiler_args("/original/slang-report", "full_chip_tb", source_list, context=receipt) + [
                "--ast-json", "/original/" + basename, "--scope", "full_chip_tb.dut." + name]})
    metadata = {"effective_compiler_context": receipt, "filelist_sha256": receipt["filelist_sha256"],
        "plan_sha256": receipt["plan_sha256"], "top": "full_chip_tb", "elaborated_top": "soc_top",
        "selected_simulation_top": "full_chip_tb", "selected_source_sha256": original_sources,
        "parameter_scope": "selected_simulation_instance", "parameter_overrides": overrides,
        "hardware_only_elaboration": True, "mode": "netlist", "output": output,
        "selected_parameter_source": {"evidence": "elaborated_simulation_instance_parameters",
            "instance": "full_chip_tb.dut", "top_source": "gen/soc_top.sv", "top_source_sha256": "2" * 64,
            "filelist_sha256": receipt["filelist_sha256"], "plan_sha256": receipt["plan_sha256"],
            "parameters_sha256": context.context_sha256(overrides), "queries": queries,
            "effective_compiler_context_sha256": context.context_sha256(receipt)}}
    metadata["command"] = _compiler_args("/original/slang-netlist", "soc_top", source_list, context=receipt) + [
        *[f"-G{name}={value}" for name, value in sorted(overrides.items())], "--threads", "1", "--save-netlist", output]
    return metadata, originals


class SelectedPreprocessorTests(unittest.TestCase):
    def setUp(self):
        pin = fixture_runner_pin()
        pin.start()
        self.addCleanup(pin.stop)

    def test_raw_plan_adapter_runner_and_native_receipts_reconstruct_effective_defines(self):
        receipt = compiler_context_fixture()
        self.assertEqual(context.verify_context(receipt), {
            "COCOTB_SIM": "1", "VERILATOR": "1", "VERILATOR_TIMING": "1"})
        summary = context.context_summary(receipt)
        self.assertEqual(summary["context_sha256"], context.context_sha256(receipt))
        self.assertEqual(summary["defines"]["TARGET_RTL"], "1")
        self.assertEqual(summary["cocotb_version"], "1.9.2")
        self.assertNotIn("source_text", summary)
        context.validate_context_summary(summary, expected_sha256=context.context_sha256(receipt))
        with self.assertRaisesRegex(ValueError, "unqualified"):
            context.validate_context_summary(summary, expected_sha256="0" * 64)

    def test_missing_changed_or_self_resigned_original_receipts_fail_closed(self):
        changes = [lambda c: c.update(plan_text=c["plan_text"] + "\n"),
                   lambda c: c.update(engine="verilator-lint"),
                   lambda c: c["adapter"].update(source_text=c["adapter"]["source_text"] + "\n"),
                   lambda c: c["cocotb"].update(version="2.0.0"),
                   lambda c: c["native"].update(stdout=c["native"]["stdout"] + "`define FOREIGN 1\n"),
                   lambda c: c["native"]["command"].remove("--timing"),
                   lambda c: c["additional_defines"].pop("COCOTB_SIM")]
        for change in changes:
            with self.subTest(change=change):
                receipt = compiler_context_fixture()
                change(receipt)
                with self.assertRaises(ValueError):
                    context.verify_context(receipt)
        receipt = compiler_context_fixture()
        receipt["cocotb"]["source_text"] = FIXTURE_RUNNER.replace("=1", "=0")
        receipt["cocotb"]["source_sha256"] = context.sha(receipt["cocotb"]["source_text"].encode())
        with self.assertRaisesRegex(ValueError, "pinned 1.9.2"):
            context.verify_context(receipt)
        receipt = compiler_context_fixture()
        receipt["native"]["stdout"] = receipt["native"]["stdout"].replace("`define COCOTB_SIM 1\n", "")
        receipt["native"]["stdout_sha256"] = context.sha(receipt["native"]["stdout"].encode())
        receipt["additional_defines"].pop("COCOTB_SIM")
        with self.assertRaisesRegex(ValueError, "dropped a selected runner define"):
            context.verify_context(receipt)
        with self.assertRaisesRegex(ValueError, "adapter differs"):
            context.verify_context(compiler_context_fixture(), runner_source=b"foreign source")

    def test_positive_and_parameter_commands_cannot_drop_or_override_effective_defines(self):
        from design_netlist import _compiler_args
        receipt = compiler_context_fixture()
        source_list = Path("/original/sources.f")
        output = "/original/graph.json"
        parameters = {"ProbeEnable": "1'b1"}
        query = {"name": "ProbeEnable", "output": "graph.parameter-ProbeEnable.json"}
        query["command"] = _compiler_args("/original/slang-report", "full_chip_tb", source_list, context=receipt) + [
            "--ast-json", "/original/" + query["output"], "--scope", "full_chip_tb.dut.ProbeEnable"]
        metadata = {"effective_compiler_context": receipt, "filelist_sha256": receipt["filelist_sha256"],
                    "plan_sha256": receipt["plan_sha256"], "elaborated_top": "soc_top", "selected_simulation_top": "full_chip_tb",
                    "parameter_overrides": parameters, "hardware_only_elaboration": True, "mode": "netlist", "output": output,
                    "selected_parameter_source": {"instance": "full_chip_tb.dut", "queries": [query],
                        "effective_compiler_context_sha256": context.context_sha256(receipt)}}
        metadata["command"] = _compiler_args("/original/slang-netlist", "soc_top", source_list, context=receipt) + [
            "-GProbeEnable=1'b1", "--threads", "1", "--save-netlist", output]
        context.verify_metadata_context(metadata)
        for target in ("hardware", "query", "digest"):
            bad = copy.deepcopy(metadata)
            if target == "hardware":
                bad["command"].append("-UCOCOTB_SIM")
            elif target == "query":
                bad["selected_parameter_source"]["queries"][0]["command"].remove("-DCOCOTB_SIM=1")
            else:
                bad["selected_parameter_source"]["effective_compiler_context_sha256"] = "d" * 64
            with self.assertRaises(ValueError):
                context.verify_metadata_context(bad)

    def test_adapter_extra_define_or_new_parameter_path_is_not_silently_ignored(self):
        original = (ROOT / "tools/sim_cocotb.py").read_text()
        self.assertEqual(context._adapter_options(original), ["--timing", "--assert", "-Wno-fatal"])
        for changed in (original.replace("defines=defines,", "defines=defines, parameters={'x': 1},"),
                        original.replace("waves=False", "waves=True"),
                        original.replace("else (d, '1')", "else (d, '0')")):
            with self.assertRaises(ValueError):
                context._adapter_options(changed)
