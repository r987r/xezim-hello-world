#!/usr/bin/env python3
"""Prove the selected controller/PHY-model DFI internal symbol boundary.

The generated LiteDRAM simulation core is one monolithic module. Its DFI nets
are internal symbols, not fabricated module Ports. Exact continuous aliases
are proved from native compiler certificates and original enabled edges;
model consumers, external observers, and unconsumed fields stay distinct.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

from port_bit_evidence import SymbolEvidence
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


def declared_geometry(text: str, names=None) -> dict[str, int]:
    _, catalog = _catalog()
    probes = catalog.verify_generated_signals(text)
    names = probes if names is None else names
    result = {}
    for name in names:
        matches = re.findall(r"(?m)^\s*(?:wire|reg)\s+(?:signed\s+)?"
                             r"(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s+)?"
                             + re.escape(name) + r"\s*(?:=|;)", text)
        if len(matches) != 1:
            raise ConnectivityEvidenceError("unsupported selected DFI symbol declaration: " + name)
        upper, lower = matches[0]
        if upper and (int(lower) != 0 or int(upper) < int(lower)):
            raise ConnectivityEvidenceError("unsupported selected DFI declaration coordinates: " + name)
        result[name] = int(upper) + 1 if upper else 1
    return result


def validate_inventory(rows, expected, *, scope=SCOPE):
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ConnectivityEvidenceError("selected DFI frontend inventory is incomplete")
    observed, result = set(), []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ConnectivityEvidenceError("invalid selected DFI frontend symbol")
        path = row["name"]
        short = path.removeprefix(scope + ".")
        if (path != scope + "." + short or short not in expected or short in observed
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


def _geometry(text, scope=SCOPE):
    _, catalog = _catalog()
    links = catalog.boundary_signal_pairs()
    boundary_names = {row[key] for row in links for key in ("source", "destination")}
    probes = set(catalog.signal_names())
    expected = declared_geometry(text, sorted(probes | boundary_names))
    declarations = []
    for row in links:
        if expected[row["source"]] != expected[row["destination"]]:
            raise ConnectivityEvidenceError(row["name"] + ": selected DFI endpoint declarations differ in width")
        declarations.append({**row, "source": scope + "." + row["source"],
                             "destination": scope + "." + row["destination"],
                             "width": expected[row["source"]]})
    return expected, probes, boundary_names, declarations


def _negative_controls(evidence, declarations, proofs):
    pair = next((row, proof) for row, proof in zip(declarations, proofs)
                if row["field"] == "wrdata" and row["phase"] == 0)
    link, proof = pair
    node_id = proof["assignment_identity_witness"]["node"]
    results = []
    for name in ("missing_ingress", "wrong_field", "truncated_field", "competing_destination_driver"):
        node = copy.deepcopy(evidence.nodes[node_id])
        if name == "missing_ingress":
            altered = evidence.altered(removed=evidence.incoming[node_id])
        elif name == "wrong_field":
            other = next(row for row in declarations if row["field"] == "wrdata" and row["phase"] == 1)
            node["bitIdentity"]["sourceSymbol"]["path"] = other["source"]
            altered = evidence.altered(nodes={node_id: node})
        elif name == "truncated_field":
            node["bitIdentity"]["sourceBounds"][1] -= 1
            node["bitIdentity"]["destinationBounds"][1] -= 1
            altered = evidence.altered(nodes={node_id: node})
        else:
            original = proof["original_egress_edges"][0]
            foreign = proof["original_ingress_edges"][0]["source"]
            edge = {key: value for key, value in original.items() if key != "edge_index"}
            edge.update(source=foreign, bounds=[0, 0])
            altered = evidence.altered(edges={max(evidence.edges) + 1: edge})
        try:
            altered.prove(link)
        except ConnectivityEvidenceError as error:
            results.append({"name": name, "contract": link["name"], "result": "rejected",
                            "rejection": str(error),
                            "scope": "mutation_of_original_selected_symbol_projection_not_RTL_reexport"})
        else:
            raise ConnectivityEvidenceError("DFI negative control was not rejected: " + name)
    return results


def prove_boundary(netlist, rows, source_text, *, scope=SCOPE, source_file=None, run_negatives=True):
    """Replay exact aliases; source selection and artifact hashes are caller gates."""
    expected, probes, boundary_names, declarations = _geometry(source_text, scope)
    inventory = validate_inventory(rows, expected, scope=scope)
    if source_file is not None and any(row["location"].rsplit(":", 2)[0] != source_file for row in inventory):
        raise ConnectivityEvidenceError("DFI frontend symbols are not declared in the selected controller source")
    symbols = {row["path"]: row for row in inventory if row["path"].removeprefix(scope + ".") in boundary_names}
    evidence = (SymbolEvidence(netlist, symbols) if isinstance(netlist, dict)
                else SymbolEvidence.read(netlist, symbols))
    proofs = [evidence.prove(link) for link in declarations]
    connectivity = {
        "scope": "static_controller_to_phy_model_internal_alias_boundary",
        "declared_alias_count": len(proofs),
        "declared_bit_count": sum(row["declared_bit_count"] for row in proofs),
        "consumed_alias_count": sum(row["consumer_observed"] for row in proofs),
        "consumed_bit_count": sum(row["consumed_bit_count"] for row in proofs),
        "model_consumed_alias_count": sum(row["internal_model_consumer_observed"] for row in proofs),
        "model_consumed_bit_count": sum(row["internal_model_consumed_bit_count"] for row in proofs),
        "observation_only_alias_count": sum(row["outside_controller_only"] for row in proofs),
        "observation_only_bit_count": sum(row["consumed_bit_count"] for row in proofs if row["outside_controller_only"]),
        "unconsumed_fields": [row["name"] for row in proofs if not row["consumer_observed"]],
        "model_unconsumed_fields": [row["name"] for row in proofs if not row["internal_model_consumer_observed"]],
        "checks": proofs,
        "negative_controls": _negative_controls(evidence, declarations, proofs) if run_negatives else [],
    }
    return {"probe_symbol_count": len(probes),
            "probe_inventory": [row for row in inventory if row["path"].removeprefix(scope + ".") in probes],
            "boundary_symbol_count": len(symbols), "boundary_symbols": list(symbols.values()),
            "frontend_symbol_count": len(inventory), "connectivity": connectivity}


def _digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _clock_attachment(proof, *, netlist_sha, profile, plan_sha, filelist_sha):
    clock = [row for row in proof.get("clock_reset_checks", [])
             if row.get("protocol") == "clock" and row.get("source") == "soc_top.clk_i"
             and row.get("destination") == SCOPE + ".clk" and row.get("connected_bit_count") == 1]
    if (proof.get("netlist_sha256") != netlist_sha or proof.get("profile") != profile
            or proof.get("selected_filelist_sha256") != filelist_sha
            or proof.get("selected_plan_sha256") != plan_sha or len(clock) != 1):
        raise ConnectivityEvidenceError("DFI boundary requires the bound controller clock attachment proof")
    return {key: clock[0][key] for key in ("name", "source", "destination", "scope")}


def _verified_context(metadata, *, plan=None, runner_source=None):
    from selected_preprocessor import context_sha256, verify_context

    context = metadata.get("effective_compiler_context")
    try:
        defines = verify_context(context, plan=plan, filelist_sha256=metadata["filelist_sha256"],
                                 runner_source=runner_source)
    except (KeyError, ValueError) as error:
        raise ConnectivityEvidenceError("DFI selected preprocessing context is invalid: " + str(error)) from error
    if context.get("plan_sha256") != metadata["plan_sha256"]:
        raise ConnectivityEvidenceError("DFI preprocessing context has a foreign selected plan")
    return context, defines, context_sha256(context)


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
    context, _, context_sha = _verified_context(
        metadata, plan=json.loads(attestation["source_list"].with_name("plan.json").read_text()),
        runner_source=(root / "tools/sim_cocotb.py").read_bytes())
    sources = [name for name in attestation["selected_source_sha256"] if name.endswith("/soc_ddr4_sim.v")]
    if len(sources) != 1:
        raise ConnectivityEvidenceError("selected full-chip DDR simulation core missing or ambiguous")
    source = sources[0]
    source_text = (root / source).read_text()
    expected, _, _, _ = _geometry(source_text)
    proof = json.loads(witness.read_text())
    clock = _clock_attachment(proof, netlist_sha=netlist_sha, profile=profile,
                              plan_sha=attestation["plan_sha256"], filelist_sha=attestation["filelist_sha256"])
    executable = shutil.which(report_binary)
    if not executable:
        raise ConnectivityEvidenceError("paired source-built slang-report is required for DFI inventory")
    raw = output.with_name(output.stem + ".frontend.json")
    raw.unlink(missing_ok=True)
    command = _compiler_args(executable, "soc_top", attestation["source_list"], context=context)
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
    detail = prove_boundary(netlist, json.loads(raw.read_text()), source_text, source_file=source)
    after = selected(root, profile, files_workspace=files_workspace)
    if after["selected_source_sha256"] != attestation["selected_source_sha256"]:
        raise ConnectivityEvidenceError("selected RTL changed during DFI frontend query")
    catalog_source, _ = _catalog()
    source_copy = output.with_name(output.stem + ".selected-controller.v")
    shutil.copyfile(root / source, source_copy)
    if _digest(source_copy) != attestation["selected_source_sha256"][source]:
        raise ConnectivityEvidenceError("selected DFI source copy differs from the elaboration")
    result = {"schema_version": 2, "profile": profile,
              "evidence": "source_attested_selected_dfi_internal_alias_connectivity",
              "scope": SCOPE, "plan_sha256": attestation["plan_sha256"],
              "filelist_sha256": attestation["filelist_sha256"], "netlist_sha256": netlist_sha,
              "selected_ddr_source": source,
              "selected_ddr_source_sha256": attestation["selected_source_sha256"][source],
              "selected_ddr_source_copy": source_copy.name,
              "parameter_scope": metadata["parameter_scope"], "parameter_overrides": values,
              "effective_compiler_context_sha256": context_sha,
              "probe_catalog_source": catalog_source.relative_to(ROOT).as_posix(),
              "probe_catalog_sha256": _digest(catalog_source),
              "frontend_binary_sha256": _digest(executable),
              "frontend_report": raw.name, "frontend_report_sha256": _digest(raw),
              "command": command, **detail,
              "controller_clock_attachment": clock,
              "graph_metadata_sha256": _digest(meta), "port_witness_sha256": _digest(witness),
              "bit_connectivity_proven": True, "cdc_qualified": False, "physical_ddr_proven": False,
              "limitations": ["Internal DFI/BankModel symbols are not module Ports",
                              "Exact continuous aliases do not prove the procedural controller mux, protocol behavior, or timing",
                              "Outside-controller observation edges are separate from internal PHY-model consumers",
                              "Unconsumed simulation-model fields have certified declared aliases but no downstream behavior claim",
                              "Controller clock attachment does not certify every internal signal's clock-domain behavior"]}
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def _adjacent(directory, name):
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        raise ConnectivityEvidenceError("DFI receipt requires an explicit adjacent artifact basename")
    return Path(directory) / name


def _command_selection(metadata):
    command = metadata.get("command", [])
    if (not isinstance(command, list) or command.count("-f") != 1
            or command.index("-f") + 1 >= len(command)):
        raise ConnectivityEvidenceError("DFI graph lacks its exact selected filelist command")
    return {"top": metadata["selected_simulation_top"],
            "source_list": Path(command[command.index("-f") + 1]),
            **{key: metadata[key] for key in ("selected_source_sha256", "filelist_sha256", "plan_sha256")}}


def replay(inventory_path: Path, *, netlist: Path, meta: Path, witness: Path):
    """Validate archived bytes and independently re-prove the selected DFI cut."""
    inventory = json.loads(inventory_path.read_text())
    metadata = json.loads(meta.read_text())
    proof = json.loads(witness.read_text())
    digest = _digest(netlist)
    if (inventory.get("schema_version") != 2
            or inventory.get("evidence") != "source_attested_selected_dfi_internal_alias_connectivity"
            or inventory.get("scope") != SCOPE or inventory.get("bit_connectivity_proven") is not True
            or inventory.get("cdc_qualified") is not False or inventory.get("physical_ddr_proven") is not False
            or metadata.get("mode") != "netlist" or metadata.get("elaborated_top") != "soc_top"
            or metadata.get("hardware_only_elaboration") is not True
            or metadata.get("output_sha256") != digest or inventory.get("netlist_sha256") != digest
            or inventory.get("graph_metadata_sha256") != _digest(meta)
            or inventory.get("port_witness_sha256") != _digest(witness)
            or any(inventory.get(key) != metadata.get(key) for key in ("profile", "plan_sha256", "filelist_sha256"))):
        raise ConnectivityEvidenceError("DFI archive does not bind the original selected graph and port witness")
    selection = _command_selection(metadata)
    context, _, context_sha = _verified_context(metadata)
    if inventory.get("effective_compiler_context_sha256") != context_sha:
        raise ConnectivityEvidenceError("DFI archive effective compiler context digest differs")
    values = verified_parameters(metadata, meta.parent, selection)
    if (inventory.get("parameter_scope") != metadata["parameter_scope"]
            or inventory.get("parameter_overrides") != values):
        raise ConnectivityEvidenceError("DFI archive selected parameter values differ")
    source = inventory.get("selected_ddr_source")
    selected_sources = [name for name in selection["selected_source_sha256"] if name.endswith("/soc_ddr4_sim.v")]
    if selected_sources != [source] or inventory.get("selected_ddr_source_sha256") != selection["selected_source_sha256"].get(source):
        raise ConnectivityEvidenceError("DFI archived controller is not the selected source")
    controller = _adjacent(inventory_path.parent, inventory.get("selected_ddr_source_copy"))
    frontend = _adjacent(inventory_path.parent, inventory.get("frontend_report"))
    if (_digest(controller) != inventory["selected_ddr_source_sha256"]
            or _digest(frontend) != inventory.get("frontend_report_sha256")):
        raise ConnectivityEvidenceError("DFI archived source/frontend bytes differ from their digests")
    catalog, _ = _catalog()
    if (inventory.get("probe_catalog_source") != catalog.relative_to(ROOT).as_posix()
            or inventory.get("probe_catalog_sha256") != _digest(catalog)):
        raise ConnectivityEvidenceError("DFI archive declaration catalog differs from the replay checker")
    expected, _, _, _ = _geometry(controller.read_text())
    command = inventory.get("command", [])
    if not isinstance(command, list) or not command or any(not isinstance(value, str) for value in command):
        raise ConnectivityEvidenceError("invalid original DFI frontend query command")
    def option(flag):
        if command.count(flag) != 1 or command.index(flag) + 1 >= len(command):
            raise ConnectivityEvidenceError("missing/ambiguous DFI frontend option: " + flag)
        return command[command.index(flag) + 1]
    from design_netlist import _compiler_args
    original_output = option("--output")
    exact_command = _compiler_args(command[0], "soc_top", selection["source_list"], context=context)
    exact_command += [f"-G{name}={value}" for name, value in sorted(values.items())]
    exact_command += ["--threads", "1", "--variables", "--format", "json", "--scope", SCOPE,
                      "--output", original_output]
    for name in sorted(expected):
        exact_command += ["--name", SCOPE + "." + name]
    if Path(original_output).name != frontend.name or command != exact_command:
        raise ConnectivityEvidenceError("DFI frontend query differs from the selected graph scope and inputs")
    clock = _clock_attachment(proof, netlist_sha=digest, profile=inventory["profile"],
                              plan_sha=inventory["plan_sha256"], filelist_sha=inventory["filelist_sha256"])
    if inventory.get("controller_clock_attachment") != clock:
        raise ConnectivityEvidenceError("DFI controller clock attachment differs from the bound port proof")
    detail = prove_boundary(netlist, json.loads(frontend.read_text()), controller.read_text(), source_file=source)
    if any(inventory.get(key) != value for key, value in detail.items()):
        raise ConnectivityEvidenceError("DFI archived proof differs from original frontend/graph replay")
    return inventory


def replay_archive(archive, inventory_member: str, *, netlist: Path,
                   metadata_raw: bytes, witness_raw: bytes):
    """Extract only receipt-named adjacent bytes and replay; no archive path trust."""
    member = PurePosixPath(inventory_member)
    if (member.is_absolute() or ".." in member.parts or member.as_posix() != inventory_member
            or archive.namelist().count(inventory_member) != 1):
        raise ConnectivityEvidenceError("invalid/missing/duplicate DFI inventory archive member")
    raw = archive.read(inventory_member)
    inventory = json.loads(raw)
    metadata = json.loads(metadata_raw)
    with tempfile.TemporaryDirectory(prefix="dfi-original-replay-") as temporary:
        directory = Path(temporary)
        inventory_path = directory / member.name
        inventory_path.write_bytes(raw)
        meta = directory / "graph.meta.json"
        witness = directory / "port-witness.json"
        if inventory_path in (meta, witness):
            raise ConnectivityEvidenceError("DFI archive basename collides with replay metadata")
        meta.write_bytes(metadata_raw)
        witness.write_bytes(witness_raw)
        files = [inventory.get("selected_ddr_source_copy"), inventory.get("frontend_report")]
        files += [row.get("output") for row in metadata.get("selected_parameter_source", {}).get("queries", [])]
        if len(files) != len(set(files)):
            raise ConnectivityEvidenceError("duplicate DFI source/frontend/parameter artifact names")
        for name in files:
            target = _adjacent(directory, name)
            if target in (inventory_path, meta, witness):
                raise ConnectivityEvidenceError("DFI archive artifact basename collision")
            original = (member.parent / name).as_posix()
            if archive.namelist().count(original) != 1:
                raise ConnectivityEvidenceError("missing/duplicate original DFI archive member: " + original)
            if archive.getinfo(original).file_size > 32 * 1024 * 1024:
                raise ConnectivityEvidenceError("oversized DFI source/frontend/parameter artifact")
            target.write_bytes(archive.read(original))
        return replay(inventory_path, netlist=netlist, meta=meta, witness=witness)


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
    connected = result["connectivity"]
    print(f"DFI INTERNAL ALIASES: {connected['declared_alias_count']} fields / {connected['declared_bit_count']} bits; "
          f"{connected['model_consumed_alias_count']} model consumers, "
          f"{connected['observation_only_alias_count']} observation only, "
          f"{len(connected['unconsumed_fields'])} unconsumed; no CDC/physical PHY claim")


if __name__ == "__main__":
    main()
