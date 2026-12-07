#!/usr/bin/env python3
"""Re-export deliberately damaged copies of the selected SoC RTL.

The ordinary selected-source audit must pass first. Each negative compiler
filelist then replaces exactly one selected soc_top.sv with an isolated copy.
These artifacts are explicitly negative evidence, never a selected run archive
or an attestation that changed RTL is the original selected design.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

from selected_rtl_provenance import public_fields, selected

ROOT = Path(__file__).resolve().parents[1]
COMBINED = "chip-ethernet-ddr-pcie"


@dataclass(frozen=True)
class Mutation:
    name: str
    before: str
    after: str
    source: str
    destination: str
    width: int
    explanation: str
    combined_only: bool = False


_RDATA = "m_compute1_local_data_cpu_rsp.r.data"
_CLOCK = ") u_edge_compute1 (\n    .clk_i(clk_i),"
CASES = {
    item.name: item for item in (
        Mutation(
            "awready_disconnect",
            ".m_compute1_local_data_cpu_awready(m_compute1_local_data_cpu_rsp.aw_ready),",
            ".m_compute1_local_data_cpu_awready(),",
            "soc_top.u_noc.m_compute1_local_data_cpu_awready",
            "soc_top.u_edge_compute1.data_rsp_i", 1,
            "Disconnect the actual NoC AWREADY output from the CPU response struct."),
        Mutation(
            "rdata_bit_swap",
            f".m_compute1_local_data_cpu_rdata({_RDATA}),",
            f".m_compute1_local_data_cpu_rdata({{{_RDATA}[63:2], {_RDATA}[0], {_RDATA}[1]}}),",
            "soc_top.u_noc.m_compute1_local_data_cpu_rdata",
            "soc_top.u_edge_compute1.data_rsp_i", 64,
            "Swap RDATA bits 0 and 1 while preserving its width and covered bit set."),
        Mutation(
            "awid_truncation",
            ".m_compute1_local_data_cpu_awid(m_compute1_local_data_cpu_req.aw.id),",
            ".m_compute1_local_data_cpu_awid(m_compute1_local_data_cpu_req.aw.id[2:0]),",
            "soc_top.u_edge_compute1.data_req_o",
            "soc_top.u_noc.m_compute1_local_data_cpu_awid", 4,
            "Truncate the four-bit AWID actual connection to three bits."),
        Mutation(
            "wrong_root_clock", _CLOCK, _CLOCK.replace("clk_i(clk_i)", "clk_i(rst_ni)"),
            "soc_top.clk_i", "soc_top.u_edge_compute1.clk_i", 1,
            "Connect the CPU edge clock to reset; this tests root binding, not CDC safety."),
        Mutation(
            "cross_domain_clock", _CLOCK, _CLOCK.replace("clk_i(clk_i)", "clk_i(gmii_rx_clk)"),
            "soc_top.clk_i", "soc_top.u_edge_compute1.clk_i", 1,
            "Connect the CPU edge clock directly to the existing GMII RX root clock without a CDC boundary.",
            combined_only=True),
    )
}
DEFAULT_CASES = tuple(name for name, case in CASES.items() if not case.combined_only)


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _new_output(root: Path, output: Path) -> Path:
    """Reject symlink ancestors and existing evidence before the first write."""
    output = Path(os.path.abspath(output if output.is_absolute() else root / output))
    if not output.is_relative_to(root / ".tools") or output == root / ".tools":
        raise ValueError("negative evidence output must be beneath this checkout's .tools")
    for ancestor in (output, *output.parents):
        if ancestor == root:
            break
        if ancestor.is_symlink():
            raise ValueError("negative evidence output has a symlink ancestor")
    if output.exists():
        raise ValueError("negative evidence output already exists; choose a fresh directory")
    output.mkdir(parents=True)
    return output


def mutate_top(raw: bytes, case: Mutation, profile: str) -> bytes:
    text = raw.decode("utf-8")
    if case.combined_only and profile != COMBINED:
        raise ValueError("cross_domain_clock requires the selected combined design")
    # Moving a file with local includes could change preprocessing. The selected
    # generated top currently has none; fail closed if its emitter changes.
    if re.search(r"`include\b", text):
        raise ValueError("selected top with local includes is unsupported by negative copy")
    if case.combined_only and not re.search(r"\binput\s+(?:logic\s+)?gmii_rx_clk\b", text):
        raise ValueError("selected combined top lacks its existing GMII RX clock input")
    if text.count(case.before) != 1:
        raise ValueError("negative mutation anchor is missing or ambiguous: " + case.name)
    return text.replace(case.before, case.after, 1).encode("utf-8")


def expected_link(spec: dict, case: Mutation) -> str:
    if spec.get("schema_version") != 3:
        raise ValueError("actual RTL negatives require the selected source-IR bit contract")
    links = [link for link in spec["links"]
             if link.get("source") == case.source and link.get("destination") == case.destination]
    if len(links) != 1:
        raise ValueError("negative case lacks one exact selected contract: " + case.name)
    link = links[0]
    # Both endpoint coordinate systems are independently declared by schema 3.
    if min(link["source_width"], link["destination_width"]) != case.width:
        raise ValueError("negative case no longer matches selected field geometry: " + case.name)
    return link["name"]


def replace_filelist(raw: bytes, original: Path, replacement: Path) -> bytes:
    """Keep every source, flag and byte except one complete source token."""
    text = raw.decode("utf-8")
    tokens = shlex.split(text)
    if tokens.count(str(original)) != 1:
        raise ValueError("negative filelist must contain the selected top exactly once")
    # The original canonical Bender adapter writes one shlex-quoted token per
    # line. Preserve that format instead of regenerating other compiler inputs.
    lines = text.splitlines(keepends=True)
    indexes = [i for i, line in enumerate(lines) if shlex.split(line) == [str(original)]]
    if len(indexes) != 1:
        raise ValueError("selected top is not one standalone compiler filelist entry")
    index = indexes[0]
    ending = "\r\n" if lines[index].endswith("\r\n") else "\n" if lines[index].endswith("\n") else ""
    lines[index] = shlex.quote(str(replacement)) + ending
    changed = "".join(lines)
    expected = [str(replacement) if token == str(original) else token for token in tokens]
    if shlex.split(changed) != expected:
        raise ValueError("negative filelist changed inputs beyond the selected top")
    return changed.encode("utf-8")


def accepted_rejection(message: str, link: str, *, case: str | None = None) -> bool:
    """A generic frontend/parser failure is not an observed wiring rejection."""
    prefix = link + ": "
    if not message.startswith(prefix):
        return False
    detail = message[len(prefix):]
    # The real four-to-three-bit AWID mutation zero-extends formal bit 3.
    # The checker identifies an original native Constant driver explicitly;
    # missing symbol metadata alone must never satisfy this negative control.
    if case == "awid_truncation" and detail == "missing/uncertified driver: Constant at destination bit 3":
        return True
    return detail.startswith((
        "bit identity mismatch", "missing enabled driver for original destination bit",
        "enabled driver has no exact destination Port binding")) or bool(re.fullmatch(
            r"soc_top\.[A-Za-z0-9_.$\[\]]+ full port width mismatch, expected=[0-9]+, "
            r"missing=\[[0-9, ]*\], extra=\[[0-9, ]*\]", detail))


def _proof_worker(request: dict) -> dict:
    # Loaded only in the isolated proof process, which releases the large graph
    # before the next actual compiler invocation.
    from real_netlist_contract import ConnectivityEvidenceError
    from soc_netlist_ports import audit, prove_contract
    if request["kind"] == "positive":
        return audit(Path(request["root"]), request["profile"],
                     netlist=Path(request["netlist"]), meta=Path(request["meta"]),
                     contract_path=Path(request["contract"]),
                     files_workspace=Path(request["files_workspace"]) if request["files_workspace"] else None)
    if request["kind"] != "negative":
        raise ValueError("unknown proof worker request")
    try:
        prove_contract(Path(request["netlist"]), json.loads(Path(request["contract"]).read_text()))
    except ConnectivityEvidenceError as exc:
        message = str(exc)
        if not accepted_rejection(message, request["expected_link"], case=request["case"]):
            raise ValueError("negative failed for an unrelated or unsupported reason: " + message) from exc
        return {"rejected": True, "expected_link": request["expected_link"],
                "diagnostic": message,
                "evidence": "actual_mutated_RTL_reexport_rejected_by_original_bit_contract"}
    raise ValueError("negative RTL was incorrectly accepted: " + request["case"])


_WORKER = """import json,sys
from pathlib import Path
from soc_netlist_negatives import _proof_worker
value=_proof_worker(json.loads(Path(sys.argv[1]).read_text()))
Path(sys.argv[2]).write_text(json.dumps(value,indent=2,sort_keys=True)+'\\n')
"""


def _prove(request: dict, folder: Path) -> dict:
    request_path, result_path = folder / "proof-request.json", folder / "proof.json"
    _write_json(request_path, request)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(Path(p).resolve()) for p in sys.path if p))
    command = [sys.executable, "-c", _WORKER, str(request_path), str(result_path)]
    run = subprocess.run(command, capture_output=True, text=True, env=env,
                         timeout=600, check=False)
    (folder / "proof.stdout.log").write_text(run.stdout)
    (folder / "proof.stderr.log").write_text(run.stderr)
    if run.returncode or not result_path.is_file():
        raise ValueError("bit-contract proof failed; see " + str(folder / "proof.stderr.log"))
    return json.loads(result_path.read_text())


def run_negatives(root: Path, profile: str, *, netlist: Path, meta: Path,
                  contract: Path, output: Path, netlist_binary: str = "slang-netlist",
                  report_binary: str = "slang-report", files_workspace: Path | None = None,
                  cases: tuple[str, ...] = DEFAULT_CASES) -> dict:
    from design_netlist import (_compiler_args, _hardware_parameters, _sram_warnings,
                               effective_compiler_context)
    root = root.resolve()
    if profile not in ("chip-boot", COMBINED):
        raise ValueError("actual SoC RTL negatives support the existing default and combined selections")
    if not cases or len(set(cases)) != len(cases) or any(name not in CASES for name in cases):
        raise ValueError("negative cases must be nonempty, unique, known names")
    if files_workspace is not None:
        files_workspace = (root / files_workspace).resolve()
    attested = selected(root, profile, files_workspace=files_workspace)
    top_names = [name for name in attested["selected_source_sha256"] if name.endswith("/soc_top.sv")]
    if len(top_names) != 1 or attested["top"] != "full_chip_tb":
        raise ValueError("negative input must be the real selected full-chip SoC")
    top_path = root / top_names[0]
    original_top = top_path.read_bytes()
    original_filelist = attested["source_list"].read_bytes()
    manifest_path = attested["source_list"].with_name("selected-rtl-manifest.json")
    original_manifest = manifest_path.read_bytes()  # Already verified by selected().
    source_manifest = json.loads(original_manifest)
    spec_raw, metadata_raw = contract.read_bytes(), meta.read_bytes()
    spec, metadata = json.loads(spec_raw), json.loads(metadata_raw)
    context = effective_compiler_context(root, attested)
    context_sha256 = hashlib.sha256(json.dumps(
        context, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (metadata.get("effective_compiler_context") != context
            or not isinstance(metadata.get("selected_parameter_source"), dict)
            or metadata["selected_parameter_source"].get("effective_compiler_context_sha256") != context_sha256):
        raise ValueError("positive export lacks the exact selected effective compiler context")
    mutations = {name: (mutate_top(original_top, CASES[name], profile), expected_link(spec, CASES[name]))
                 for name in cases}
    executable, reporter = shutil.which(netlist_binary), shutil.which(report_binary)
    if not executable or not reporter:
        raise ValueError("source-built slang-netlist and slang-report are required")
    executable, reporter = str(Path(executable).resolve()), str(Path(reporter).resolve())
    producer = {"netlist_binary": executable, "netlist_binary_sha256": _sha(Path(executable)),
                "report_binary": reporter, "report_binary_sha256": _sha(Path(reporter))}
    output = _new_output(root, output)
    baseline = output / "original"
    baseline.mkdir()
    (baseline / "soc_top.sv").write_bytes(original_top)
    (baseline / "sources.f").write_bytes(original_filelist)
    (baseline / "selected-rtl-manifest.json").write_bytes(original_manifest)
    (baseline / "contract.json").write_bytes(spec_raw)
    (baseline / "netlist.meta.json").write_bytes(metadata_raw)
    request = {"root": str(root), "profile": profile,
               "netlist": str(netlist.resolve()), "meta": str(meta.resolve()),
               "contract": str((baseline / "contract.json").resolve()),
               "files_workspace": str(files_workspace) if files_workspace else None}
    _prove(dict(request, kind="positive"), baseline)
    parameters, parameter_source = _hardware_parameters(
        root, attested, top_names[0], baseline / "parameter-selection.json", reporter,
        context=context)
    if (metadata.get("parameter_scope") != "selected_simulation_instance"
            or parameters != metadata.get("parameter_overrides")
            or parameter_source.get("effective_compiler_context_sha256") != context_sha256):
        raise ValueError("positive export does not use the actual selected instance parameters")
    args = _compiler_args(executable, "soc_top", attested["source_list"], context=context)
    args += [f"-G{name}={value}" for name, value in sorted(parameters.items())]
    args += ["--threads", "1", "--save-netlist", str(netlist.resolve())]
    original_command = metadata.get("command")
    if (not isinstance(original_command, list) or len(original_command) != len(args)
            or Path(original_command[0]).resolve() != Path(executable)
            or original_command[1:] != args[1:]):
        raise ValueError("negative compiler flags differ from the original selected export")

    def unchanged() -> None:
        if (selected(root, profile, files_workspace=files_workspace) != attested
                or effective_compiler_context(root, attested) != context
                or manifest_path.read_bytes() != original_manifest
                or contract.read_bytes() != spec_raw or meta.read_bytes() != metadata_raw
                or (baseline / "contract.json").read_bytes() != spec_raw
                or _sha(netlist) != metadata["output_sha256"]
                or _sha(Path(executable)) != producer["netlist_binary_sha256"]
                or _sha(Path(reporter)) != producer["report_binary_sha256"]):
            raise ValueError("original selected inputs or producer changed during negative reexport")

    results = []
    summary = {"schema_version": 1, "profile": profile,
               "evidence": "deliberate_RTL_reexport_negatives_not_selected_design_attestation",
               "original_selection": public_fields(attested),
               "original_netlist_sha256": metadata["output_sha256"],
               "original_contract_sha256": hashlib.sha256(spec_raw).hexdigest(),
               "original_selected_manifest_sha256": hashlib.sha256(original_manifest).hexdigest(),
               "unchanged_include_headers_sha256": source_manifest["include_headers_sha256"],
               "producer": producer, "parameter_overrides": parameters,
               "effective_compiler_context": context,
               "selected_parameter_source": parameter_source,
               "requested_cases": list(cases), "cases": results,
               "all_requested_cases_rejected": False, "all_original_inputs_unchanged": False,
               "cdc_qualified": False, "noc_routed_traffic_observed": False}
    _write_json(output / "negative-evidence.json", summary)
    for name, (changed_top, link) in mutations.items():
        unchanged()
        folder = output / name
        folder.mkdir()
        replacement = folder / "soc_top.sv"
        replacement.write_bytes(changed_top)
        changed_filelist = replace_filelist(original_filelist, top_path, replacement)
        source_list = folder / "sources.f"
        source_list.write_bytes(changed_filelist)
        (folder / "source.diff").write_text("".join(difflib.unified_diff(
            original_top.decode().splitlines(keepends=True), changed_top.decode().splitlines(keepends=True),
            fromfile=top_names[0], tofile=replacement.relative_to(root).as_posix())))
        graph = folder / "netlist.json"
        command = _compiler_args(executable, "soc_top", source_list, context=context)
        command += [f"-G{key}={value}" for key, value in sorted(parameters.items())]
        command += ["--threads", "1", "--save-netlist", str(graph)]
        record = {"name": name, "explanation": CASES[name].explanation,
                  "expected_rejected_link": link, "source_count": attested["source_count"],
                  "unchanged_source_count": attested["source_count"] - 1,
                  "source_substitution": {"original": top_names[0],
                                          "original_sha256": attested["selected_source_sha256"][top_names[0]],
                                          "negative": replacement.relative_to(root).as_posix(),
                                          "negative_sha256": _sha(replacement)},
                  "negative_filelist_sha256": _sha(source_list), "command": command,
                  "evidence": "deliberately_mutated_selected_top_not_original_RTL"}
        _write_json(folder / "mutation.json", record)
        print("Re-exporting actual RTL negative: " + name, flush=True)
        compiled = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                  timeout=600, check=False)
        (folder / "compiler.stdout.log").write_text(compiled.stdout)
        (folder / "compiler.stderr.log").write_text(compiled.stderr)
        unchanged()
        if compiled.returncode or not graph.is_file() or graph.stat().st_size == 0:
            raise ValueError("negative must elaborate successfully before connectivity rejection: " + name)
        record["upstream_sram_multi_driver_warnings"] = _sram_warnings(compiled.stderr)
        record["graph_sha256"] = _sha(graph)
        record["compiler_exit_code"] = compiled.returncode
        _write_json(folder / "mutation.json", record)
        record["proof"] = _prove(dict(request, kind="negative", case=name,
                                      netlist=str(graph), expected_link=link), folder)
        if (_sha(replacement) != record["source_substitution"]["negative_sha256"]
                or source_list.read_bytes() != changed_filelist
                or _sha(graph) != record["graph_sha256"]):
            raise ValueError("negative compiler artifacts changed during proof: " + name)
        unchanged()
        results.append(record)
        _write_json(folder / "mutation.json", record)
        _write_json(output / "negative-evidence.json", summary)
    unchanged()
    summary["all_requested_cases_rejected"] = True
    summary["all_original_inputs_unchanged"] = True
    _write_json(output / "negative-evidence.json", summary)
    _write_json(output / "report.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--profile", required=True, choices=("chip-boot", COMBINED))
    parser.add_argument("--files-workspace", type=Path)
    parser.add_argument("--netlist", required=True, type=Path)
    parser.add_argument("--meta", required=True, type=Path)
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--netlist-binary", default="slang-netlist")
    parser.add_argument("--report-binary", default="slang-report")
    parser.add_argument("--cases", nargs="+", choices=tuple(CASES), default=DEFAULT_CASES)
    args = parser.parse_args()
    result = run_negatives(args.root, args.profile, netlist=args.netlist, meta=args.meta,
                           contract=args.contract, output=args.out,
                           netlist_binary=args.netlist_binary, report_binary=args.report_binary,
                           files_workspace=args.files_workspace, cases=tuple(args.cases))
    print(f"RTL NEGATIVE CONTRACT: {len(result['cases'])} actual source mutations rejected; "
          "all original selected inputs unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
