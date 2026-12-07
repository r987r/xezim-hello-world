"""Recheck archived actual-RTL negative exports after positive source replay.

The caller has verified ZIP ownership, paths, limits and the positive historical
receipt. This module reads exact members only; it never uses paths from an
artifact to access the local checkout or treats a claimed rejection as proof.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import tempfile
from zipfile import ZipFile

from soc_netlist_negatives import CASES, COMBINED, DEFAULT_CASES, accepted_rejection, expected_link, mutate_top, replace_filelist

REPORT_EVIDENCE = "deliberate_RTL_reexport_negatives_not_selected_design_attestation"
PROOF_EVIDENCE = "actual_mutated_RTL_reexport_rejected_by_original_bit_contract"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _relative(value: str) -> PurePosixPath:
    if (not isinstance(value, str) or not value or "\\" in value
            or PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts
            or PurePosixPath(value).as_posix() != value):
        raise ValueError("unsafe negative archive coordinate")
    return PurePosixPath(value)


def _read(archive: ZipFile, member: str) -> bytes:
    _relative(member)
    try:
        return archive.read(member)
    except KeyError as exc:
        raise ValueError("missing exact negative archive member: " + member) from exc


def _json(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid archived " + label) from exc
    if not isinstance(value, dict):
        raise ValueError("invalid archived " + label)
    return value


def _replace_arg(command, option, value):
    if (not isinstance(command, list) or any(not isinstance(x, str) for x in command)
            or command.count(option) != 1 or command.index(option) + 1 == len(command)):
        raise ValueError("invalid original compiler command")
    result = list(command)
    result[result.index(option) + 1] = value
    return result


def _sum_lines(raw: bytes) -> dict:
    result = {}
    for line in raw.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](\S+)", line)
        if not match or match[2] in result:
            raise ValueError("invalid or duplicate exporter checksum record")
        result[match[2]] = match[1]
    return result


def _reprove(path: Path, contract: dict, case: str, link: str) -> str:
    from real_netlist_contract import ConnectivityEvidenceError
    from soc_netlist_ports import prove_contract
    try:
        prove_contract(path, contract)
    except ConnectivityEvidenceError as exc:
        message = str(exc)
        if not accepted_rejection(message, link, case=case):
            raise ValueError("negative replay failed for an unrelated reason: " + message) from exc
        return message
    raise ValueError("archived negative RTL was incorrectly accepted: " + case)


def _parameters(archive, original, report, metadata, root_coordinate, group_coordinate):
    overrides = report.get("parameter_overrides")
    source, before = report.get("selected_parameter_source"), metadata.get("selected_parameter_source")
    if (metadata.get("parameter_scope") != "selected_simulation_instance"
            or not isinstance(overrides, dict) or overrides != metadata.get("parameter_overrides")
            or not isinstance(source, dict) or not isinstance(before, dict)):
        raise ValueError("negative export parameters differ from selected positive export")
    context = report.get("effective_compiler_context")
    if (not isinstance(context, dict) or not context
            or context != metadata.get("effective_compiler_context")):
        raise ValueError("negative effective compiler context differs from positive export")
    context_sha256 = _sha(json.dumps(context, sort_keys=True, separators=(",", ":")).encode())
    if source.get("effective_compiler_context_sha256") != context_sha256:
        raise ValueError("negative parameter query lacks its effective compiler context digest")
    for key in ("evidence", "instance", "top_source", "top_source_sha256", "filelist_sha256",
                "plan_sha256", "parameters_sha256", "effective_compiler_context_sha256"):
        if key not in source or source[key] != before.get(key):
            raise ValueError("negative parameter provenance differs: " + key)
    if source["parameters_sha256"] != _sha(json.dumps(overrides, sort_keys=True, separators=(",", ":")).encode()):
        raise ValueError("negative parameter map digest mismatch")
    queries = source.get("queries")
    originals = before.get("queries")
    if (not isinstance(queries, list) or not isinstance(originals, list)
            or len(queries) != len(overrides) or len(originals) != len(overrides)
            or any(not isinstance(q, dict) for q in queries + originals)
            or {q.get("name") for q in queries} != set(overrides)
            or {q.get("name") for q in originals} != set(overrides)):
        raise ValueError("missing or duplicate negative parameter queries")
    by_name = {q["name"]: q for q in originals}
    seen = set()
    for query in queries:
        output = _relative(query.get("output"))
        if len(output.parts) != 1 or str(output) in seen:
            raise ValueError("invalid or duplicate negative parameter AST output")
        seen.add(str(output))
        raw = _read(archive, original + str(output))
        value = _json(raw, "negative parameter AST")
        if (_sha(raw) != query.get("output_sha256") or value.get("kind") != "Parameter"
                or value.get("name") != query["name"] or value.get("type") != "bit"
                or value.get("isLocal") is not False or value.get("isPort") is not True
                or value.get("value") not in ("0", "1", "1'b0", "1'b1")):
            raise ValueError("negative parameter AST bytes or identity mismatch")
        normalized = "1'b1" if value["value"] in ("1", "1'b1") else "1'b0"
        if overrides[query["name"]] != normalized:
            raise ValueError("negative override differs from evaluated parameter AST")
        command = _replace_arg(by_name[query["name"]].get("command"), "--ast-json",
                               str(root_coordinate / group_coordinate / "original" / output))
        if (query.get("command") != command or not command
                or command[0] != report["producer"]["report_binary"]):
            raise ValueError("negative parameter query command differs from original compiler selection")


def replay_negative_archive(archive: ZipFile, prefix: str, receipt: dict,
                            metadata: dict, manifest: dict, contract: dict) -> dict:
    """Rehash and semantically reprove every required final negative graph.

    receipt is the verified historical-ports envelope. Its exporter_commit,
    exporter_patch_sha256 and exporter_binaries ({netlist, report}) are supplied
    by the collector after checking the current pinned producer patch.
    """
    if not isinstance(prefix, str) or not prefix.endswith("/"):
        raise ValueError("negative archive prefix must be an exact directory")
    prefix_path = _relative(prefix[:-1])
    parent = str(prefix_path.parent)
    parent = "" if parent == "." else parent + "/"
    original = prefix + "original/"
    raw_report = _read(archive, prefix + "report.json")
    report = _json(raw_report, "final negative report")
    profile = receipt.get("profile")
    required = list(DEFAULT_CASES) if profile == "chip-boot" else ["cross_domain_clock"] if profile == COMBINED else None
    rows = report.get("cases")
    if (required is None or type(report.get("schema_version")) is not int or report["schema_version"] != 1
            or report.get("profile") != profile or report.get("evidence") != REPORT_EVIDENCE
            or report.get("requested_cases") != required
            or report.get("all_requested_cases_rejected") is not True
            or report.get("all_original_inputs_unchanged") is not True
            or report.get("cdc_qualified") is not False or report.get("noc_routed_traffic_observed") is not False
            or not isinstance(rows, list) or len(rows) != len(required)
            or any(not isinstance(row, dict) for row in rows)
            or [row.get("name") for row in rows] != required):
        raise ValueError("incomplete, foreign or inflated final RTL-negative report")
    if (report.get("original_netlist_sha256") != receipt.get("graph_sha256")
            or report["original_netlist_sha256"] != metadata.get("output_sha256")
            or report.get("original_contract_sha256") != receipt.get("contract_sha256")
            or report.get("original_selected_manifest_sha256") != receipt.get("selected_rtl_manifest_sha256")):
        raise ValueError("negative report belongs to another positive source/graph receipt")
    for name, expected, sha in (
        ("contract.json", contract, receipt.get("contract_sha256")),
        ("selected-rtl-manifest.json", manifest, receipt.get("selected_rtl_manifest_sha256")),
        ("netlist.meta.json", metadata, None),
    ):
        raw = _read(archive, original + name)
        if _json(raw, name) != expected or (sha is not None and _sha(raw) != sha):
            raise ValueError("negative original input copy differs from positive receipt: " + name)
    selection = report.get("original_selection")
    keys = ("schema_version", "profile", "top", "filelist_sha256", "plan_sha256", "selected_source_sha256", "source_count")
    if (not isinstance(selection, dict) or any(selection.get(key) != metadata.get(key) for key in keys)
            or selection.get("evidence") != "original_selected_sources_not_elaborated_or_wired"
            or selection.get("selected_source_sha256") != manifest.get("source_sha256")
            or selection.get("source_count") != manifest.get("source_count")
            or selection.get("top") != manifest.get("compiled_top")
            or selection.get("filelist_sha256") != receipt.get("filelist_sha256")
            or report.get("unchanged_include_headers_sha256") != manifest.get("include_headers_sha256")):
        raise ValueError("negative selected source inventory differs from original positive inputs")
    sources = selection["selected_source_sha256"]
    tops = [name for name in sources if name.endswith("/soc_top.sv")]
    if len(tops) != 1 or tops[0] != manifest.get("selected_soc_top"):
        raise ValueError("negative archive lacks one exact selected SoC top")
    top_relative = _relative(tops[0])
    original_top = _read(archive, original + "soc_top.sv")
    if _sha(original_top) != sources[tops[0]]:
        raise ValueError("negative original top bytes differ from selected source hash")
    filelist = _read(archive, original + "sources.f")
    if _sha(filelist) != receipt["filelist_sha256"]:
        raise ValueError("negative original filelist differs from positive receipt")
    plan_raw = _read(archive, receipt["inputs_prefix"] + "plan.json")
    plan = _json(plan_raw, "selected input plan")
    if _sha(plan_raw) != selection["plan_sha256"]:
        raise ValueError("negative original plan differs from positive input archive")
    candidates = [token for token in shlex.split(filelist.decode())
                  if token.endswith("/" + str(top_relative)) and PurePosixPath(token).is_absolute()]
    if len(candidates) != 1 or candidates[0] not in plan.get("sources", []):
        raise ValueError("cannot bind original SoC top to its exact compiler source token")
    original_coordinate = PurePosixPath(candidates[0])
    root_coordinate = PurePosixPath(candidates[0][:-len(str(top_relative))])

    binaries = _sum_lines(_read(archive, parent + "exporter-binaries.sha256"))
    binary_names = {"netlist": ".tools/slang-netlist-build/tools/driver/slang-netlist",
                    "report": ".tools/slang-netlist-build/tools/report/slang-report"}
    if set(binaries) != set(binary_names.values()):
        raise ValueError("unexpected exporter binary checksum inventory")
    producer = report.get("producer")
    if not isinstance(producer, dict):
        raise ValueError("missing negative producer identity")
    for kind, binary in binary_names.items():
        if (binaries[binary] != receipt.get("exporter_binaries", {}).get(kind)
                or producer.get(kind + "_binary_sha256") != binaries[binary]
                or producer.get(kind + "_binary") != str(root_coordinate / binary)):
            raise ValueError("negative exporter binary differs from verified producer: " + kind)
    patch = _read(archive, parent + "exporter.patch")
    patch_sum = _sum_lines(_read(archive, parent + "exporter-patch.sha256"))
    if (patch_sum != {"toolchains/patches/slang-netlist-port-coordinates.patch": _sha(patch)}
            or _sha(patch) != receipt.get("exporter_patch_sha256")
            or _read(archive, parent + "exporter-commit.txt").decode().strip() != receipt.get("exporter_commit")):
        raise ValueError("negative producer patch or commit differs from verified exporter")
    first_substitution = rows[0].get("source_substitution", {})
    group = _relative(first_substitution.get("negative")).parent.parent
    if group.name != "rtl-negatives":
        raise ValueError("negative source copies are outside their declared RTL-negative directory")
    _parameters(archive, original, report, metadata, root_coordinate, group)
    command = metadata.get("command")
    if (not isinstance(command, list) or not command or command[0] != producer["netlist_binary"]
            or command.count("-f") != 1 or command.count("--save-netlist") != 1):
        raise ValueError("positive exporter command does not bind the negative producer")
    result = []
    with tempfile.TemporaryDirectory(prefix="selected-negative-replay-") as temporary:
        graph_path = Path(temporary) / "netlist.json"
        for name, row in zip(required, rows):
            case = CASES[name]
            member = prefix + name + "/"
            raw_mutation = _read(archive, member + "mutation.json")
            raw_proof = _read(archive, member + "proof.json")
            proof = _json(raw_proof, "negative proof")
            link = expected_link(contract, case)
            source = row.get("source_substitution")
            if (not isinstance(source, dict) or source.get("original") != str(top_relative)
                    or source.get("original_sha256") != sources[str(top_relative)]
                    or source.get("negative") != str(group / name / "soc_top.sv")
                    or row.get("expected_rejected_link") != link
                    or type(row.get("source_count")) is not int or row["source_count"] != selection["source_count"]
                    or type(row.get("unchanged_source_count")) is not int or row["unchanged_source_count"] != selection["source_count"] - 1
                    or type(row.get("compiler_exit_code")) is not int or row["compiler_exit_code"] != 0
                    or row.get("evidence") != "deliberately_mutated_selected_top_not_original_RTL"
                    or _json(raw_mutation, "mutation receipt") != row or row.get("proof") != proof
                    or proof.get("evidence") != PROOF_EVIDENCE or proof.get("rejected") is not True
                    or proof.get("expected_link") != link
                    or not accepted_rejection(proof.get("diagnostic", ""), link, case=name)):
                raise ValueError("invalid or inconsistent negative case receipt: " + name)
            mutated = _read(archive, member + "soc_top.sv")
            if _sha(mutated) != source.get("negative_sha256") or mutated != mutate_top(original_top, case, profile):
                raise ValueError("negative source is not the exact declared RTL mutation: " + name)
            changed_list = _read(archive, member + "sources.f")
            negative_coordinate = root_coordinate / group / name / "soc_top.sv"
            if (_sha(changed_list) != row.get("negative_filelist_sha256")
                    or changed_list != replace_filelist(filelist, Path(str(original_coordinate)), Path(str(negative_coordinate)))):
                raise ValueError("negative compiler filelist changes more than one selected source: " + name)
            expected_command = _replace_arg(command, "-f", str(negative_coordinate.with_name("sources.f")))
            expected_command = _replace_arg(expected_command, "--save-netlist", str(negative_coordinate.with_name("netlist.json")))
            if row.get("command") != expected_command:
                raise ValueError("negative export changed selected compiler flags: " + name)
            graph_sha = hashlib.sha256()
            try:
                with archive.open(member + "netlist.json") as incoming, graph_path.open("wb") as outgoing:
                    for block in iter(lambda: incoming.read(1024 * 1024), b""):
                        outgoing.write(block)
                        graph_sha.update(block)
            except KeyError as exc:
                raise ValueError("missing exact negative graph: " + name) from exc
            if graph_sha.hexdigest() != row.get("graph_sha256") or graph_path.stat().st_size == 0:
                raise ValueError("negative graph digest mismatch: " + name)
            diagnostic = _reprove(graph_path, contract, name, link)
            if diagnostic != proof["diagnostic"]:
                raise ValueError("claimed negative proof differs from fresh semantic replay: " + name)
            graph_path.unlink()
            result.append({"name": name, "graph_sha256": graph_sha.hexdigest(),
                           "source_sha256": _sha(mutated), "filelist_sha256": _sha(changed_list),
                           "mutation_receipt_sha256": _sha(raw_mutation), "claimed_proof_sha256": _sha(raw_proof),
                           "reverified_diagnostic": diagnostic})
    return {"schema_version": 1, "evidence": "replayed_actual_RTL_negative_exports",
            "profile": profile, "requested_cases": required, "reverified_case_count": len(result),
            "receipt_sha256": _sha(raw_report), "original_netlist_sha256": receipt["graph_sha256"],
            "original_contract_sha256": receipt["contract_sha256"],
            "exporter_commit": receipt["exporter_commit"], "exporter_patch_sha256": _sha(patch),
            "exporter_binaries": dict(receipt["exporter_binaries"]), "cases": result,
            "effective_compiler_context_sha256": _sha(json.dumps(
                report["effective_compiler_context"], sort_keys=True, separators=(",", ":")).encode()),
            "cdc_qualified": False, "noc_routed_traffic_observed": False, "runtime_traffic_observed": False}
