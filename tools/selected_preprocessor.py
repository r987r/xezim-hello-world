"""Capture and replay the selected simulator's original preprocessing context.

The source filelist remains immutable. The pinned Cocotb runner and native
Verilator preprocessing provide its additional defines, with original bytes
retained for independent archive replay. This is compiler context, not traffic.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import subprocess

EVIDENCE = "source_qualified_selected_simulator_preprocessor_context"
COCOTB_VERSION = "1.9.2"
# Original v1.9.2 cocotb/runner.py; verified against the published wheel bytes.
COCOTB_RUNNER_SHA256 = "b0fed84bb82cf265ef3fdfacaa829d244d829b9b7afa102e0eadec16c9c9880b"
PROBE_SOURCE = "/dev/stdin"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def context_sha256(context):
    return sha(json.dumps(context, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _source(value, label):
    if (not isinstance(value, dict) or not isinstance(value.get("source_text"), str)
            or sha(value["source_text"].encode()) != value.get("source_sha256")):
        raise ValueError("invalid original " + label + " source receipt")
    return value["source_text"]


def _adapter_options(text):
    tree = ast.parse(text)
    runners = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Name) and node.func.id == "get_runner"]
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "build"
             and isinstance(node.func.value, ast.Name) and node.func.value.id == "runner"]
    if (len(runners) != 1 or len(runners[0].args) != 1
            or ast.literal_eval(runners[0].args[0]) != "verilator" or len(calls) != 1):
        raise ValueError("unsupported selected Cocotb adapter runner")
    keywords = {item.arg: item.value for item in calls[0].keywords}
    supported = {"sources", "includes", "defines", "build_args", "hdl_toplevel",
                 "build_dir", "always", "waves", "log_file"}
    expected = {"sources": "plan['sources']", "includes": "plan['includes']",
                "defines": "defines", "hdl_toplevel": "plan['top']"}
    if any(key not in keywords or ast.dump(keywords[key]) != ast.dump(ast.parse(value, mode="eval").body)
           for key, value in expected.items()) or set(keywords) - supported:
        raise ValueError("unsupported selected Cocotb adapter build selection")
    if "waves" not in keywords or ast.literal_eval(keywords["waves"]) is not False:
        raise ValueError("unsupported selected Cocotb adapter tracing options")
    definition = ast.parse("dict(d.split('=', 1) if '=' in d else (d, '1') for d in plan['defines'])", mode="eval").body
    assignments = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "defines" for target in node.targets)]
    if len(assignments) != 1 or ast.dump(assignments[0]) != ast.dump(definition):
        raise ValueError("unsupported selected Cocotb adapter define transformation")
    options = ast.literal_eval(keywords.get("build_args"))
    if (not isinstance(options, list) or any(not isinstance(x, str) for x in options)
            or any(x not in ("--timing", "--assert", "-Wno-fatal") for x in options)):
        raise ValueError("unsupported selected Cocotb adapter compiler options")
    return options


def _runner_defines(text):
    if sha(text.encode()) != COCOTB_RUNNER_SHA256:
        raise ValueError("Cocotb runner bytes differ from pinned 1.9.2 source")
    tree = ast.parse(text)
    classes = [x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == "Verilator"]
    methods = [x for cls in classes for x in cls.body if isinstance(x, ast.FunctionDef) and x.name == "_build_command"]
    if len(methods) != 1:
        raise ValueError("missing pinned Verilator build command")
    flags = [x.value for x in ast.walk(methods[0]) if isinstance(x, ast.Constant)
             and isinstance(x.value, str) and x.value.startswith("-D")]
    if not flags or any(not re.fullmatch(r"-D[A-Za-z_][A-Za-z0-9_]*=\S+", x) for x in flags):
        raise ValueError("unsupported pinned runner preprocessor flag")
    return flags


def _plan_defines(plan):
    values = plan.get("defines", [])
    if (not isinstance(values, list) or any(not isinstance(x, str) for x in values)
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:=[^\r\n]*)?", x) for x in values)):
        raise ValueError("unsupported selected plan preprocessor defines")
    result = {}
    for item in values:
        name, sep, value = item.partition("=")
        if name in result:
            raise ValueError("duplicate selected plan preprocessor define")
        result[name] = value if sep else "1"
    return result


def _native_defines(raw):
    result = {}
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("missing native preprocessor output")
    for line in raw.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"`define ([A-Za-z_][A-Za-z0-9_]*)(?:[ \t]+(.*))?", line)
        if match is None or match[1] in result:
            raise ValueError("ambiguous native preprocessor output")
        result[match[1]] = match[2] or ""
    return dict(sorted(result.items()))


def verify_context(context, *, plan=None, filelist_sha256=None, runner_source=None):
    """Reconstruct effective defines from retained original source/output bytes."""
    if (not isinstance(context, dict) or context.get("schema_version") != 1
            or not isinstance(context.get("plan_text"), str)
            or sha(context["plan_text"].encode()) != context.get("plan_sha256")
            or not re.fullmatch(r"[0-9a-f]{64}", str(context.get("filelist_sha256")))
            or filelist_sha256 is not None and context["filelist_sha256"] != filelist_sha256):
        raise ValueError("effective compiler context differs from selected inputs")
    original_plan = json.loads(context["plan_text"])
    if not isinstance(original_plan, dict) or plan is not None and original_plan != plan:
        raise ValueError("effective compiler context differs from selected plan")
    engine = original_plan.get("engine")
    if context.get("engine") != engine:
        raise ValueError("effective compiler context changed selected engine")
    declared = _plan_defines(original_plan)
    if engine != "cocotb-verilator":
        if (context.get("evidence") != "original_filelist_context_not_simulator_preprocessing"
                or context.get("additional_defines") != {}):
            raise ValueError("unqualified compiler context cannot add simulator defines")
        return {}
    if context.get("evidence") != EVIDENCE:
        raise ValueError("missing source-qualified simulator context")
    adapter = context.get("adapter")
    adapter_text = _source(adapter, "selected adapter")
    if (adapter.get("path") != "tools/sim_cocotb.py"
            or runner_source is not None and adapter_text.encode() != runner_source):
        raise ValueError("selected simulator adapter differs from original source")
    options = _adapter_options(adapter_text)
    runner = context.get("cocotb")
    runner_text = _source(runner, "pinned Cocotb runner")
    if runner.get("version") != COCOTB_VERSION:
        raise ValueError("unqualified Cocotb version")
    flags = _runner_defines(runner_text) + [f"-D{name}={value}" for name, value in declared.items()]
    native = context.get("native")
    if (not isinstance(native, dict) or not isinstance(native.get("executable"), str)
            or not isinstance(native.get("binary"), str)
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(native.get(key))) for key in
                   ("executable_sha256", "binary_sha256", "stdout_sha256"))
            or not isinstance(native.get("version_output"), str) or not native["version_output"].strip()
            or native.get("version_command") != [native["executable"], "--version"]
            or native.get("command") != [native["executable"], *options, "-E", "--dump-defines",
                                         "--language", "1800-2017", *flags, PROBE_SOURCE]
            or native.get("input") != "\n" or native.get("exit_code") != 0
            or not isinstance(native.get("stdout"), str)
            or sha(native["stdout"].encode()) != native["stdout_sha256"]):
        raise ValueError("invalid original native preprocessor receipt")
    definitions = _native_defines(native["stdout"])
    if any(definitions.get(name) != value for name, value in declared.items()):
        raise ValueError("native preprocessor differs from selected plan defines")
    # Literal runner flags precede selected plan overrides, as in the pinned runner.
    expected_runner = dict(flag[2:].split("=", 1) for flag in _runner_defines(runner_text))
    expected_runner.update(declared)
    if any(definitions.get(name) != value for name, value in expected_runner.items()):
        raise ValueError("native preprocessing dropped a selected runner define")
    additional = {name: value for name, value in definitions.items() if name not in declared}
    if context.get("additional_defines") != additional:
        raise ValueError("effective defines differ from original native preprocessing")
    return additional


def effective_compiler_context(root: Path, attested: dict) -> dict:
    """Capture native built-ins under this plan's actual pinned runner options."""
    plan_raw = attested["source_list"].with_name("plan.json").read_bytes()
    if sha(plan_raw) != attested["plan_sha256"]:
        raise ValueError("selected compiler plan changed before context query")
    plan = json.loads(plan_raw)
    context = {"schema_version": 1, "engine": plan.get("engine"), "plan_text": plan_raw.decode(),
               "plan_sha256": attested["plan_sha256"], "filelist_sha256": attested["filelist_sha256"]}
    if plan.get("engine") != "cocotb-verilator":
        context.update(evidence="original_filelist_context_not_simulator_preprocessing", additional_defines={})
        verify_context(context, plan=plan, filelist_sha256=attested["filelist_sha256"])
        return context
    adapter = (root / "tools/sim_cocotb.py").read_bytes()
    options = _adapter_options(adapter.decode())
    try:
        distribution = importlib.metadata.distribution("cocotb")
    except importlib.metadata.PackageNotFoundError as exc:
        raise ValueError("pinned cocotb==1.9.2 required for selected simulator context") from exc
    if distribution.version != COCOTB_VERSION:
        raise ValueError("pinned cocotb==1.9.2 required for selected simulator context")
    runner = Path(distribution.locate_file("cocotb/runner.py")).read_bytes()
    flags = _runner_defines(runner.decode()) + [f"-D{name}={value}" for name, value in _plan_defines(plan).items()]
    executable = shutil.which("verilator")
    if not executable:
        raise ValueError("native Verilator required for selected preprocessing context")
    executable = str(Path(executable).resolve())
    binary = Path(executable).with_name("verilator_bin")
    if not binary.is_file():
        raise ValueError("native Verilator binary identity unavailable")
    command = [executable, *options, "-E", "--dump-defines", "--language", "1800-2017", *flags, PROBE_SOURCE]
    version_command = [executable, "--version"]
    version = subprocess.run(version_command, capture_output=True, text=True, timeout=60, check=True)
    native = subprocess.run(command, input="\n", capture_output=True, text=True, timeout=60, check=False)
    if native.returncode:
        raise ValueError("selected native preprocessing failed: " + native.stderr[-2000:])
    declared = _plan_defines(plan)
    context.update(evidence=EVIDENCE,
        adapter={"path": "tools/sim_cocotb.py", "source_text": adapter.decode(), "source_sha256": sha(adapter)},
        cocotb={"version": distribution.version, "source_text": runner.decode(), "source_sha256": sha(runner)},
        native={"executable": executable, "executable_sha256": sha(Path(executable).read_bytes()),
                "binary": str(binary), "binary_sha256": sha(binary.read_bytes()),
                "version_command": version_command, "version_output": version.stdout,
                "command": command, "input": "\n", "stdout": native.stdout,
                "stdout_sha256": sha(native.stdout.encode()), "stderr": native.stderr, "exit_code": native.returncode},
        additional_defines={name: value for name, value in _native_defines(native.stdout).items() if name not in declared})
    verify_context(context, plan=plan, filelist_sha256=attested["filelist_sha256"], runner_source=adapter)
    return context


def verify_metadata_context(metadata, *, selection=None, runner_source=None):
    """Bind the native context to every positive compiler and parameter command."""
    context = metadata.get("effective_compiler_context")
    definitions = verify_context(context, plan=(selection or {}).get("plan"),
                                 filelist_sha256=metadata.get("filelist_sha256"), runner_source=runner_source)
    source = metadata.get("selected_parameter_source", {})
    if (context.get("evidence") != EVIDENCE or context["plan_sha256"] != metadata.get("plan_sha256")
            or selection is not None and any(context.get(key) != selection.get(key)
                                            for key in ("plan_sha256", "filelist_sha256"))
            or source.get("effective_compiler_context_sha256") != context_sha256(context)):
        raise ValueError("selected parameters lack original effective compiler context")
    command = metadata.get("command")
    if not isinstance(command, list) or not command or command.count("-f") != 1:
        raise ValueError("missing selected hardware compiler command")
    source_list = Path(command[command.index("-f") + 1])
    from design_netlist import _compiler_args
    expected = _compiler_args(command[0], metadata.get("elaborated_top"), source_list, context=context)
    expected += [f"-G{name}={value}" for name, value in sorted(metadata.get("parameter_overrides", {}).items())]
    if metadata.get("mode") == "netlist":
        if metadata.get("hardware_only_elaboration") is True:
            expected += ["--threads", "1"]
        expected += ["--save-netlist", metadata.get("output")]
    elif metadata.get("mode") in ("ports", "drivers", "variables"):
        expected += ["--" + metadata["mode"], "--format", "json"]
    else:
        raise ValueError("unsupported selected compiler output mode")
    if command != expected:
        raise ValueError("hardware compiler command differs from effective context")
    for query in source.get("queries", []):
        args = query.get("command")
        if not isinstance(args, list) or not args:
            raise ValueError("missing selected parameter compiler command")
        expected = _compiler_args(args[0], metadata.get("selected_simulation_top"), source_list, context=context)
        expected += ["--ast-json", str(Path(metadata["output"]).parent / query["output"]),
                     "--scope", source["instance"] + "." + query["name"]]
        if args != expected:
            raise ValueError("parameter compiler command differs from effective context")
    return definitions


def context_summary(context):
    """Compact source-qualified labels for the existing comparison snapshot."""
    additional = verify_context(context)
    if context.get("evidence") != EVIDENCE:
        raise ValueError("filelist-only context cannot qualify simulator parameters")
    return {"evidence": EVIDENCE, "engine": context["engine"], "context_sha256": context_sha256(context),
            "adapter_source_sha256": context["adapter"]["source_sha256"],
            "cocotb_version": context["cocotb"]["version"],
            "cocotb_runner_sha256": context["cocotb"]["source_sha256"],
            "native_executable_sha256": context["native"]["executable_sha256"],
            "native_binary_sha256": context["native"]["binary_sha256"],
            "native_version": context["native"]["version_output"].strip(),
            "defines": {**additional, **_plan_defines(json.loads(context["plan_text"]))}}


def validate_context_summary(summary, *, expected_sha256):
    """Validate the compact labels after the raw artifact has been replayed."""
    hashes = ("context_sha256", "adapter_source_sha256", "cocotb_runner_sha256",
              "native_executable_sha256", "native_binary_sha256")
    if (not isinstance(summary, dict) or summary.get("evidence") != EVIDENCE
            or summary.get("engine") != "cocotb-verilator"
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(summary.get(key))) for key in hashes)
            or summary["context_sha256"] != expected_sha256
            or summary.get("cocotb_version") != COCOTB_VERSION
            or summary["cocotb_runner_sha256"] != COCOTB_RUNNER_SHA256
            or not isinstance(summary.get("native_version"), str) or not summary["native_version"].strip()
            or not isinstance(summary.get("defines"), dict)
            or not {"COCOTB_SIM", "VERILATOR"} <= summary["defines"].keys()
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                   or not isinstance(value, str) or "\n" in value or "\r" in value
                   for name, value in summary["defines"].items())):
        raise ValueError("unqualified selected preprocessing summary")
    return summary
