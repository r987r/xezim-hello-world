#!/usr/bin/env python3
"""Fail-closed per-profile slang-netlist / slang-report export.

Uses the attested compiler filelist produced by tools/regress.py.
No floating toolchain download and no fallback to guessed connectivity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess

from selected_rtl_provenance import selected, public_fields
from selected_preprocessor import effective_compiler_context, verify_context, context_sha256

ROOT = Path(__file__).resolve().parents[1]


def _compiler_args(executable: str, top: str, source_list: Path, *, context=None) -> list[str]:
    args = [executable, "--timescale", "1ns/1ps", "--relax-enum-conversions",
            "-Wno-error=multiple-always-assigns", "--top", top,
            "-f", str(source_list)]
    if context is not None:
        args += [f"-D{name}={value}" for name, value in sorted(verify_context(context).items())]
    return args


def _sram_warnings(stderr: str) -> list[str]:
    warnings = [line for line in stderr.splitlines()
                if "[-Wmultiple-always-assigns]" in line]
    if any(not re.search(
            r"(?:^|\s)\.tools/floonoc/\.bender/git/checkouts/"
            r"tech_cells_generic-[^/]+/src/rtl/tc_sram\.sv:[0-9]+:[0-9]+:"
            r" warning:", line) for line in warnings):
        raise ValueError("unexpected always_ff multi-driver warning outside pinned "
                         "tech_cells_generic tc_sram")
    return warnings


def _hardware_parameters(root: Path, attested: dict, top_path: str,
                         output: Path, report_binary: str, *, context=None) -> tuple[dict, dict]:
    """Query the selected simulation instance's evaluated port parameters.

    Only declaration names are read from the supported generated top header.
    Slang evaluates values in the selected testbench's dut using its ORIGINAL filelist,
    source-qualified effective simulator defines and parameter bindings. Neither defaults nor firmware mode names
    substitute for the compiler's result. An unfamiliar header fails closed.
    """
    context = effective_compiler_context(root, attested) if context is None else context
    verify_context(context, filelist_sha256=attested["filelist_sha256"])
    if context["plan_sha256"] != attested["plan_sha256"]:
        raise ValueError("parameter context differs from selected plan")
    source = root / top_path
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != attested["selected_source_sha256"][top_path]:
        raise ValueError("selected hardware parameter source changed")
    # The current emitter declares scalar bit parameters in its module header.
    # Refuse a changed declaration syntax instead of silently dropping a new
    # parameter that could select different generate blocks or wiring.
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", raw.decode(), flags=re.S)
    headers = list(re.finditer(r"\bmodule\s+soc_top\s*(.*?)\(\s*input\b", text, re.S))
    if len(headers) != 1:
        raise ValueError("unsupported selected hardware parameter declaration")
    header = headers[0]
    if re.search(r"\bparameter\b", text[header.end():]):
        raise ValueError("unsupported selected hardware body parameter declaration")
    declaration = header.group(1).strip()
    if not declaration:
        names = []
    else:
        match = re.fullmatch(r"#\s*\(\s*parameter\s+bit\s+(.+?)\s*\)\s*", declaration, re.S)
        if match is None:
            raise ValueError("unsupported selected hardware parameter declaration")
        names = []
        for item in match.group(1).split(","):
            parameter = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:[01]|1'[bB][01])\s*", item)
            if parameter is None or parameter.group(1) in names:
                raise ValueError("unsupported selected hardware parameter declaration")
            names.append(parameter.group(1))
    parameter_source = {
        "evidence": "elaborated_simulation_instance_parameters",
        "instance": attested["top"] + ".dut",
        "top_source": top_path,
        "top_source_sha256": attested["selected_source_sha256"][top_path],
        "filelist_sha256": attested["filelist_sha256"],
        "plan_sha256": attested["plan_sha256"],
        "effective_compiler_context_sha256": context_sha256(context),
        "queries": [],
    }
    if not names:
        parameter_source["parameters_sha256"] = hashlib.sha256(b"{}").hexdigest()
        return {}, parameter_source
    executable = shutil.which(report_binary)
    if not executable:
        raise ValueError("slang-report required to preserve selected hardware parameters")
    values = {}
    for name in names:
        report = output.with_name(output.name + ".parameter-" + name + ".json")
        report.unlink(missing_ok=True)
        command = _compiler_args(executable, attested["top"], attested["source_list"], context=context)
        command += ["--ast-json", str(report), "--scope", parameter_source["instance"] + "." + name]
        run = subprocess.run(command, cwd=root, capture_output=True, text=True,
                             timeout=600, check=False)
        log = report.with_name(report.name + ".stderr.log")
        log.write_text(run.stderr, encoding="utf-8")
        if run.returncode:
            report.unlink(missing_ok=True)
            raise ValueError(f"selected hardware parameter query failed for {name}; "
                             f"raw diagnostics: {log}:\n{run.stderr[-4000:]}")
        _sram_warnings(run.stderr)
        try:
            symbol = json.loads(report.read_text())
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ValueError("missing or invalid selected hardware parameter AST: " + name) from exc
        if (not isinstance(symbol, dict) or symbol.get("kind") != "Parameter"
                or symbol.get("name") != name or symbol.get("isLocal") is not False
                or symbol.get("isPort") is not True or symbol.get("type") != "bit"
                or symbol.get("value") not in ("1'b0", "1'b1", "0", "1")):
            raise ValueError("unsupported selected hardware parameter value: " + name)
        values[name] = "1'b1" if symbol["value"] in ("1'b1", "1") else "1'b0"
        parameter_source["queries"].append({
            "name": name, "command": command,
            "output": report.name,
            "output_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
            "tool_diagnostics": run.stderr.splitlines(),
        })
    parameter_source["parameters_sha256"] = hashlib.sha256(json.dumps(
        values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return values, parameter_source


def analyze(root: Path, profile: str, mode: str, output: Path,
            *, netlist_binary: str = "slang-netlist",
            report_binary: str = "slang-report", files_workspace: Path | None = None,
            hardware_top: str | None = None) -> dict:
    root = root.resolve()
    if mode not in ("netlist", "ports", "drivers", "variables"):
        raise ValueError(f"unsupported export mode: {mode}")
    attested = selected(root, profile, files_workspace=files_workspace)
    source_list = attested["source_list"]
    elaborated_top = attested["top"]
    if hardware_top is not None:
        # The boot regression selects a real soc_top.sv but runs it inside
        # full_chip_tb, which includes hierarchical $readmemh simulation
        # side effects and dozens of unrelated verification processes.
        # Export the *exact selected hardware* instead. Do not change
        # source closure, compiler-input hashes, top RTL, or invent ports.
        if (hardware_top != "soc_top"
                or attested["top"] not in ("full_chip_tb", "full_chip_dma_tb")):
            raise ValueError("hardware-only export requires real full-chip selected top")
        selected_tops = [name for name in attested["selected_source_sha256"]
                         if name.endswith("/soc_top.sv")]
        if len(selected_tops) != 1:
            raise ValueError("hardware-only source selection must contain one real SoC top")
        elaborated_top = hardware_top
    executable = shutil.which(netlist_binary if mode == "netlist" else report_binary)
    if not executable:
        raise ValueError("slang source-built binary not found (no fake report or fallback)")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()  # Prevent stale successful output after tool failure.
    # Never reuse diagnostics from a previous compiler invocation as proof of
    # the current selected source closure.
    stdout_log = output.with_name(output.name + ".failed.stdout.log")
    stderr_log = output.with_name(output.name + ".failed.stderr.log")
    meta_path = output.with_name(output.name + ".meta.json")
    for stale in (stdout_log, stderr_log, meta_path):
        if stale.exists():
            stale.unlink()
    context = effective_compiler_context(root, attested)
    parameters, parameter_source = {}, None
    if hardware_top is not None:
        parameters, parameter_source = _hardware_parameters(
            root, attested, selected_tops[0], output, report_binary, context=context)
    # Pinned third-party tech_cells_generic includes modules without local
    # timescale declarations. Slang requires a deterministic default in a
    # mixed-timescale compilation. This is an explicit compiler input, NOT
    # suppression of width/port/CDC or other elaboration diagnostics.
    # The pinned upstream common_cells cc_id_queue reset pattern fills an
    # enum-valued packed struct field using '0. Verilator accepts that RTL;
    # slang's default implicit-enum rule rejects it. This narrowly scoped,
    # documented compiler compatibility option accepts that conversion only,
    # leaving missing ports, widths, source provenance and real elaboration
    # errors fatal. It is not a lint waiver or wire-connectivity verdict.
    # Pinned tech_cells_generic tc_sram uses overlapping whole-array reset
    # and dynamic part-select writes. Retain a visible WARNING for this
    # specific upstream source and reject the diagnostic elsewhere.
    args = _compiler_args(executable, elaborated_top, source_list, context=context)
    args += [f"-G{name}={value}" for name, value in sorted(parameters.items())]
    if mode == "netlist":
        if hardware_top is not None:
            # Keep export resource usage bounded on hosted runners. This
            # changes graph worker count, not the attested compiler inputs.
            args += ["--threads", "1"]
        args += ["--save-netlist", str(output)]
    else:
        args += ["--" + mode, "--format", "json"]
    run = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=600,
                         check=False)
    if run.returncode:
        if output.exists():
            output.unlink()
        # Capture the *entire original Slang stdout/stderr in the same
        # source-selected artifact directory, not a truncated tail of
        # warnings that hides the first elaboration error.
        stdout_log.write_text(run.stdout, encoding="utf-8")
        stderr_log.write_text(run.stderr, encoding="utf-8")
        diagnostics = [line for line in (run.stderr + "\n" + run.stdout).splitlines()
                       if re.search(r"(?i)(?:^|\s)(?:%?error:|fatal error:)", line)]
        summary = "\n".join(diagnostics[:20])
        if not summary:
            summary = (run.stderr + "\n" + run.stdout)[-6000:]
        raise ValueError(f"{mode} failed for {profile} (exit {run.returncode}); "
                         f"raw logs: {stderr_log}, {stdout_log}:\n{summary}")
    # The only tolerated downgraded always_ff diagnostic is from the pinned
    # generic upstream SRAM simulation model. A new project-owned or other
    # upstream instance must still fail closed; keep originals in metadata.
    try:
        multi_driver_diags = _sram_warnings(run.stderr)
    except ValueError as exc:
        output.unlink(missing_ok=True)
        stderr_log.write_text(run.stderr, encoding="utf-8")
        raise ValueError(f"{exc}; raw diagnostics: {stderr_log}") from exc
    if mode != "netlist":
        output.write_text(run.stdout)
    if not output.is_file() or not output.stat().st_size:
        raise ValueError(f"{mode} returned no nonempty output for {profile}")
    try:
        report = json.loads(output.read_text())
    except (ValueError, UnicodeDecodeError) as exc:
        output.unlink()
        raise ValueError(f"{mode}: tool emitted invalid JSON") from exc
    if not isinstance(report, (dict, list)):
        output.unlink()
        raise ValueError(f"{mode}: unexpected top-level output")
    try:
        unchanged = (selected(root, profile, files_workspace=files_workspace) == attested
                     and effective_compiler_context(root, attested) == context)
    except ValueError:
        output.unlink()
        raise
    if not unchanged:
        output.unlink()
        raise ValueError("selected compiler inputs changed during export")
    meta = {**public_fields(attested), "mode": mode,
            "elaborated_top": elaborated_top,
            "selected_simulation_top": attested["top"],
            "hardware_only_elaboration": hardware_top is not None,
            "parameter_scope": ("selected_simulation_instance" if hardware_top
                                else "selected_simulation_top"),
            "parameter_overrides": parameters,
            "selected_parameter_source": parameter_source,
            "effective_compiler_context": context,
            "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "evidence": "elaborated_slang_netlist_inputs_attested",
            "output": str(output), "command": args,
            "tool_diagnostics": run.stderr.splitlines(),
            "upstream_sram_multi_driver_warnings": multi_driver_diags,
            "sram_driver_conformance_proven": not bool(multi_driver_diags)}
    meta_path.write_text(
        json.dumps(meta, indent=2) + "\n")
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--files-workspace", type=Path)
    parser.add_argument("--mode", choices=["netlist", "ports", "drivers", "variables"],
                        default="ports")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--hardware-top", choices=("soc_top",), default=None,
                        help="Elaborate actual selected SoC hardware, not its simulation testbench")
    parser.add_argument("--slang-netlist", default="slang-netlist")
    parser.add_argument("--slang-report", default="slang-report")
    args = parser.parse_args()
    result = analyze(args.root, args.profile, args.mode, args.output,
                     netlist_binary=args.slang_netlist, report_binary=args.slang_report,
                     files_workspace=args.files_workspace, hardware_top=args.hardware_top)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
