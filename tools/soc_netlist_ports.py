#!/usr/bin/env python3
"""Selected SoC RTL bit contracts with compiler-certified structural mappings.

Contracts bind elaborated Port paths, directions, widths, source input SHA,
and exact compiler bit coordinates. Direct bindings, transparent structural
assignments, and explicitly guarded assignments retain separate scopes.
These checks do not prove routed transactions, CDC safety, physical DDR, or
passive traffic. Internal DFI aliases have a separate selected-source proof.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

from real_netlist_contract import Link, _prove_link, ConnectivityEvidenceError
from signal_paths import read_graph, enumerate_ports, read_direct_port_evidence_v4
from selected_rtl_provenance import selected

ROOT = Path(__file__).resolve().parents[1]
HEXDIGEST = re.compile(r"[0-9a-f]{64}\Z")


def verified_parameters(metadata: dict, directory: Path, selection: dict) -> dict:
    """Bind evaluated values to the archived raw selected-instance AST queries."""
    from selected_preprocessor import verify_metadata_context
    try:
        verify_metadata_context(metadata, selection=selection)
    except ValueError as exc:
        raise ConnectivityEvidenceError("unqualified selected preprocessing context: " + str(exc)) from exc
    source = metadata.get("selected_parameter_source", {})
    top_sources = [name for name in selection["selected_source_sha256"] if name.endswith("/soc_top.sv")]
    if (metadata.get("parameter_scope") != "selected_simulation_instance" or len(top_sources) != 1
            or source.get("evidence") != "elaborated_simulation_instance_parameters"
            or source.get("instance") != selection["top"] + ".dut"
            or source.get("top_source") != top_sources[0]
            or source.get("top_source_sha256") != selection["selected_source_sha256"][top_sources[0]]
            or source.get("filelist_sha256") != selection["filelist_sha256"]
            or source.get("plan_sha256") != selection["plan_sha256"]
            or not isinstance(source.get("queries"), list) or len(source["queries"]) > 32):
        raise ConnectivityEvidenceError("SoC bit contract requires bound selected instance parameter evidence")
    values = {}
    for query in source["queries"]:
        name, output = query.get("name"), query.get("output")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in values
                or not isinstance(output, str) or Path(output).name != output):
            raise ConnectivityEvidenceError("invalid selected parameter query identity")
        raw = (directory / output).read_bytes()
        value = json.loads(raw)
        if (hashlib.sha256(raw).hexdigest() != query.get("output_sha256")
                or value.get("kind") != "Parameter" or value.get("name") != name
                or value.get("type") != "bit" or value.get("isLocal") is not False
                or value.get("isPort") is not True or value.get("value") not in ("1'b0", "1'b1", "0", "1")):
            raise ConnectivityEvidenceError("foreign selected parameter AST query: " + name)
        values[name] = "1'b1" if value["value"] in ("1'b1", "1") else "1'b0"
        command = query.get("command")
        if (not isinstance(command, list) or command.count("--scope") != 1
                or command[command.index("--scope") + 1] != source["instance"] + "." + name
                or command.count("--top") != 1 or command[command.index("--top") + 1] != selection["top"]
                or command.count("-f") != 1 or Path(command[command.index("-f") + 1]).resolve() != selection["source_list"].resolve()):
            raise ConnectivityEvidenceError("foreign selected parameter query command")
    digest = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if source.get("parameters_sha256") != digest or metadata.get("parameter_overrides") != values:
        raise ConnectivityEvidenceError("selected parameter values differ from raw AST evidence")
    return values


def _strict_links(contract: dict) -> list[Link]:
    if not isinstance(contract, dict) or contract.get("schema_version") not in (1, 2, 3):
        raise ConnectivityEvidenceError("invalid SoC direct-port contract schema")
    if contract["schema_version"] == 3:
        from port_bit_evidence import strict_links
        return strict_links(contract)
    declarations = contract.get("links")
    if not isinstance(declarations, list) or not declarations or len(declarations) > 2000:
        raise ConnectivityEvidenceError("missing/oversized SoC port contract")
    names, endpoints, rows = set(), set(), []
    for entry in declarations:
        if not isinstance(entry, dict) or set(entry) != {"name", "source", "destination", "width", "protocol"}:
            raise ConnectivityEvidenceError("malformed SoC direct port declaration")
        name, start, end, width, protocol = (entry[key] for key in
                                            ("name", "source", "destination", "width", "protocol"))
        if (not all(isinstance(x, str) and x and len(x) < 256 for x in (name, start, end, protocol))
                or type(width) is not int or not 1 <= width <= 4096
                or start == end or name in names or (start, end) in endpoints):
            raise ConnectivityEvidenceError("ambiguous/invalid SoC direct port identity")
        names.add(name)
        endpoints.add((start, end))
        rows.append(Link(name, protocol, "full", "selected_soc", 0,
                         start, end, False, width, width, 1))
    return rows


def prove_contract(netlist: Path, spec: dict, *, run_negatives: bool = False) -> dict:
    """Read original v4 nodes/edges once; callers must bind the input digests.

    The ordinary audit binds current selected source bytes. Historical replay
    must independently bind the original ZIP, metadata and graph digests.
    """
    declarations = _strict_links(spec)
    endpoints = {path for link in declarations for path in (link.source, link.destination)}
    if spec["schema_version"] == 3:
        from port_bit_evidence import Evidence, negative_controls
        evidence = Evidence.read(netlist, endpoints)
        proofs = [evidence.prove(link) for link in declarations]
        return {"checks": [proof for proof in proofs if proof["protocol"] not in ("clock", "reset")],
                "clock_reset_checks": [proof for proof in proofs if proof["protocol"] in ("clock", "reset")],
                "unrelated_overlapping_port_slice_paths": evidence.overlaps,
                "negative_controls": negative_controls(evidence, declarations, proofs) if run_negatives else [],
                "clock_reset_evidence": "declared_root_clock_identity_and_reset_dependency_not_cdc_safety"}
    ports, directed, overlaps = read_direct_port_evidence_v4(netlist, endpoints)
    proofs = [_prove_link(link, ports, directed) for link in declarations]
    return {"checks": proofs, "clock_reset_checks": [],
            "unrelated_overlapping_port_slice_paths": overlaps,
            "negative_controls": [],
            "clock_reset_evidence": "legacy_direct_only_no_clock_reset_contract"}


def audit(root: Path, profile: str, *, netlist: Path, meta: Path,
          contract_path: Path, files_workspace: Path | None = None,
          run_negatives: bool = False) -> dict:
    root = root.resolve()
    selection = selected(root, profile, files_workspace=files_workspace)
    if selection["top"] not in ("full_chip_tb", "full_chip_dma_tb"):
        raise ConnectivityEvidenceError("SoC direct port proof requires full-chip selected top")
    metadata = json.loads(meta.read_text())
    with netlist.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if (metadata.get("profile") != profile
            or metadata.get("top") != selection["top"]
            or metadata.get("mode") != "netlist"
            or metadata.get("evidence") != "elaborated_slang_netlist_inputs_attested"
            or metadata.get("output_sha256") != actual
            or metadata.get("filelist_sha256") != selection["filelist_sha256"]
            or metadata.get("plan_sha256") != selection["plan_sha256"]
            or metadata.get("selected_source_sha256") != selection["selected_source_sha256"]):
        raise ConnectivityEvidenceError("foreign/stale SoC netlist selected-source evidence")
    spec_raw = contract_path.read_bytes()
    spec = json.loads(spec_raw)
    if (spec.get("profile") != profile
            or spec.get("compiled_top") != selection["top"]
            or spec.get("filelist_sha256") != selection["filelist_sha256"]):
        raise ConnectivityEvidenceError("SoC port contract does not bind exact compiled variant")
    declarations = _strict_links(spec)
    boundary = {}
    proof_detail = {}
    if spec["schema_version"] in (2, 3):
        hardware_top = spec.get("elaborated_top")
        if (hardware_top != "soc_top"
                or metadata.get("elaborated_top") != hardware_top
                or metadata.get("selected_simulation_top") != selection["top"]
                or metadata.get("hardware_only_elaboration") is not True
                or any(not path.startswith(hardware_top + ".")
                       for link in declarations for path in (link.source, link.destination))):
            raise ConnectivityEvidenceError("SoC port contract does not bind hardware elaboration top")
        if spec["schema_version"] == 3:
            from soc_port_contract import for_selection
            from selected_preprocessor import verify_metadata_context
            verify_metadata_context(metadata, selection=selection,
                                    runner_source=(root / "tools/sim_cocotb.py").read_bytes())
            if spec != for_selection(root, profile, files_workspace=files_workspace):
                raise ConnectivityEvidenceError("SoC contract differs from selected source IR")
            verified_parameters(metadata, meta.parent, selection)
            proof_detail = prove_contract(netlist, spec, run_negatives=run_negatives)
            proofs = proof_detail.pop("checks")
            overlaps = proof_detail["unrelated_overlapping_port_slice_paths"]
            proof_detail.update({key: spec[key] for key in (
                "source_ir_sha256", "canonical_config_sha256", "protocol_boundaries",
                "unverified_boundaries", "limitations")})
            proof_detail["parameter_scope"] = metadata["parameter_scope"]
            proof_detail["parameter_overrides"] = metadata["parameter_overrides"]
            proof_detail["selected_parameter_source"] = metadata["selected_parameter_source"]
        else:
            endpoints = {path for link in declarations for path in (link.source, link.destination)}
            ports, directed, overlaps = read_direct_port_evidence_v4(netlist, endpoints)
            proofs = [_prove_link(link, ports, directed) for link in declarations]
        boundary = {"elaborated_top": hardware_top, "selected_simulation_top": selection["top"],
                    "unrelated_overlapping_port_slice_paths": overlaps}
    else:
        _, nodes, directed = read_graph(netlist)
        ports = {}
        for port in enumerate_ports(nodes):
            ports.setdefault(port["path"], []).append(port)
        proofs = [_prove_link(link, ports, directed) for link in declarations]
    direct = [row for row in proofs if spec["schema_version"] < 3
              or row.get("scope") == "exact_direct_port_binding_with_compiler_coordinates"]
    scopes = {}
    for row in proofs:
        scope = row.get("scope", "legacy_direct_port_bits")
        scopes[scope] = scopes.get(scope, 0) + 1
    return {
        "schema_version": 1,
        "profile": profile,
        "top": selection["top"],
        **boundary,
        **proof_detail,
        "selected_plan_sha256": selection["plan_sha256"],
        "selected_filelist_sha256": selection["filelist_sha256"],
        "netlist_sha256": actual,
        "contract_sha256": hashlib.sha256(spec_raw).hexdigest(),
        "verified_port_bindings": len(proofs),
        "verified_bit_positions": sum(x["connected_bit_count"] for x in proofs),
        "verified_direct_port_bindings": len(direct),
        "verified_direct_bit_positions": sum(x["connected_bit_count"] for x in direct),
        "verified_binding_scope_counts": scopes,
        "evidence": ("real_elaborated_selected_soc_port_bit_contracts" if spec["schema_version"] == 3
                     else "real_elaborated_selected_soc_direct_port_bits_only"),
        "noc_routed_traffic_observed": False,
        "cdc_qualified": False,
        "checks": proofs,
    }


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--profile", required=True)
    cli.add_argument("--files-workspace", type=Path)
    cli.add_argument("--root", type=Path, default=ROOT)
    cli.add_argument("--netlist", required=True, type=Path)
    cli.add_argument("--meta", required=True, type=Path)
    cli.add_argument("--contract", required=True, type=Path)
    cli.add_argument("--out", required=True, type=Path)
    cli.add_argument("--run-negatives", action="store_true")
    args = cli.parse_args()
    result = audit(args.root, args.profile, netlist=args.netlist,
                   meta=args.meta, contract_path=args.contract, files_workspace=args.files_workspace,
                   run_negatives=args.run_negatives)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(f"SOC BIT CONTRACT: {result['verified_port_bindings']} port-bit requirements "
          f"({result['verified_direct_port_bindings']} direct); "
          f"{result['verified_bit_positions']} original netlist bit positions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
