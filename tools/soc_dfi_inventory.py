#!/usr/bin/env python3
"""Attest actual internal DFI/BankModel symbol geometry in selected full-chip RTL.

The generated LiteDRAM simulation core is one monolithic module. Its DFI nets
are internal symbols, not fabricated module Ports or verified physical wires.
This evidence accompanies the separate AXI/Wishbone and clock port contracts.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess

from selected_rtl_provenance import selected
from soc_netlist_ports import verified_parameters, ConnectivityEvidenceError

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "soc_top.u_ddr_real.u_controller"


def _catalog():
    source = ROOT / "rtl/memory/ddr4/dfi_probe_contract.py"
    spec = importlib.util.spec_from_file_location("selected_dfi_probe_contract", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return source, module


def declared_geometry(text: str) -> dict[str, int]:
    _, catalog = _catalog()
    names = catalog.verify_generated_signals(text)
    result = {}
    for name in names:
        matches = re.findall(r"(?m)^\s*(?:wire|reg)\s+(?:signed\s+)?"
                             r"(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s+)?"
                             + re.escape(name) + r"\s*(?:=|;)", text)
        if len(matches) != 1:
            raise ConnectivityEvidenceError("unsupported selected DFI symbol declaration: " + name)
        upper, lower = matches[0]
        result[name] = abs(int(upper) - int(lower)) + 1 if upper else 1
    return result


def validate_inventory(rows, expected):
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ConnectivityEvidenceError("selected DFI frontend inventory is incomplete")
    observed, result = set(), []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ConnectivityEvidenceError("invalid selected DFI frontend symbol")
        path = row["name"]
        short = path.removeprefix(SCOPE + ".")
        if (path != SCOPE + "." + short or short not in expected or short in observed
                or type(row.get("width")) is not int or row["width"] != expected[short]
                or row.get("kind") not in ("var", "wire")
                or type(row.get("drivers")) is not int or row["drivers"] < 0
                or not isinstance(row.get("location"), str) or not row["location"]
                or not isinstance(row.get("type"), str) or not row["type"]):
            raise ConnectivityEvidenceError("foreign/mismatched selected DFI frontend symbol: " + path)
        observed.add(short)
        result.append({"path": path, "width": row["width"], "type": row["type"],
                       "kind": row["kind"], "driver_count": row["drivers"], "location": row["location"]})
    if observed != set(expected):
        raise ConnectivityEvidenceError("selected DFI frontend symbol identities differ")
    return sorted(result, key=lambda row: row["path"])


def collect(root: Path, profile: str, *, netlist: Path, meta: Path, witness: Path,
            report_binary: str, output: Path, files_workspace: Path | None = None):
    from design_netlist import _compiler_args, _sram_warnings

    root, output = root.resolve(), output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    attestation = selected(root, profile, files_workspace=files_workspace)
    metadata = json.loads(meta.read_text())
    with netlist.open("rb") as stream:
        netlist_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    if (metadata.get("profile") != profile or metadata.get("mode") != "netlist"
            or metadata.get("elaborated_top") != "soc_top" or metadata.get("output_sha256") != netlist_sha
            or metadata.get("selected_source_sha256") != attestation["selected_source_sha256"]
            or metadata.get("filelist_sha256") != attestation["filelist_sha256"]
            or metadata.get("plan_sha256") != attestation["plan_sha256"]):
        raise ConnectivityEvidenceError("DFI inventory requires the exact selected full-chip graph")
    values = verified_parameters(metadata, meta.parent, attestation)
    sources = [name for name in attestation["selected_source_sha256"] if name.endswith("/soc_ddr4_sim.v")]
    if len(sources) != 1:
        raise ConnectivityEvidenceError("selected full-chip DDR simulation core missing or ambiguous")
    source = sources[0]
    expected = declared_geometry((root / source).read_text())
    proof = json.loads(witness.read_text())
    clock = [row for row in proof.get("clock_reset_checks", [])
             if row.get("protocol") == "clock" and row.get("source") == "soc_top.clk_i"
             and row.get("destination") == SCOPE + ".clk" and row.get("connected_bit_count") == 1]
    if (proof.get("netlist_sha256") != netlist_sha or proof.get("profile") != profile
            or proof.get("selected_filelist_sha256") != attestation["filelist_sha256"]
            or proof.get("selected_plan_sha256") != attestation["plan_sha256"] or len(clock) != 1):
        raise ConnectivityEvidenceError("DFI inventory requires the bound controller clock attachment proof")
    executable = shutil.which(report_binary)
    if not executable:
        raise ConnectivityEvidenceError("paired source-built slang-report is required for DFI inventory")
    raw = output.with_name(output.stem + ".frontend.json")
    raw.unlink(missing_ok=True)
    command = _compiler_args(executable, "soc_top", attestation["source_list"])
    command += [f"-G{name}={value}" for name, value in sorted(values.items())]
    command += ["--threads", "1", "--variables", "--format", "json", "--scope", SCOPE, "--output", str(raw)]
    for name in sorted(expected):
        command += ["--name", SCOPE + "." + name]
    run = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=600, check=False)
    output.with_name(output.name + ".stdout.log").write_text(run.stdout)
    output.with_name(output.name + ".stderr.log").write_text(run.stderr)
    if run.returncode:
        raise ConnectivityEvidenceError("selected DFI frontend query failed; original diagnostics retained")
    _sram_warnings(run.stderr)
    symbols = validate_inventory(json.loads(raw.read_text()), expected)
    after = selected(root, profile, files_workspace=files_workspace)
    if after["selected_source_sha256"] != attestation["selected_source_sha256"]:
        raise ConnectivityEvidenceError("selected RTL changed during DFI frontend query")
    catalog_source, _ = _catalog()
    result = {"schema_version": 1, "profile": profile,
              "evidence": "source_attested_frontend_internal_symbol_inventory",
              "scope": SCOPE, "plan_sha256": attestation["plan_sha256"],
              "filelist_sha256": attestation["filelist_sha256"], "netlist_sha256": netlist_sha,
              "selected_ddr_source": source,
              "selected_ddr_source_sha256": attestation["selected_source_sha256"][source],
              "parameter_scope": metadata["parameter_scope"], "parameter_overrides": values,
              "probe_catalog_source": catalog_source.relative_to(ROOT).as_posix(),
              "probe_catalog_sha256": hashlib.sha256(catalog_source.read_bytes()).hexdigest(),
              "frontend_binary_sha256": hashlib.sha256(Path(executable).read_bytes()).hexdigest(),
              "frontend_report": raw.name, "frontend_report_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
              "command": command, "symbol_count": len(symbols), "symbols": symbols,
              "controller_clock_attachment": {key: clock[0][key] for key in ("name", "source", "destination", "scope")},
              "port_witness_sha256": hashlib.sha256(witness.read_bytes()).hexdigest(),
              "bit_connectivity_proven": False, "cdc_qualified": False, "physical_ddr_proven": False,
              "limitations": ["Internal DFI/BankModel symbols are not module Ports",
                              "Symbol widths and driver counts do not prove wire identity, protocol behavior, or timing",
                              "Controller clock attachment does not certify every internal signal's clock-domain behavior"]}
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--files-workspace", type=Path)
    parser.add_argument("--netlist", type=Path, required=True)
    parser.add_argument("--meta", type=Path, required=True)
    parser.add_argument("--witness", type=Path, required=True)
    parser.add_argument("--slang-report", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = collect(args.root, args.profile, netlist=args.netlist, meta=args.meta,
                     witness=args.witness, report_binary=args.slang_report, output=args.out,
                     files_workspace=args.files_workspace)
    print(f"DFI SYMBOL INVENTORY: {result['symbol_count']} actual selected frontend symbols; no wire/CDC/PHY claim")


if __name__ == "__main__":
    main()
