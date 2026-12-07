#!/usr/bin/env python3
"""Replay source-bound Design A elaboration snapshots and semantic differences."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import tempfile
from zipfile import ZipFile

RECORD = Path("config/design-a-historical-ports.json")


def digest(stream):
    sha = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        sha.update(block)
    return sha.hexdigest()


def projection(ports, top):
    signatures = {}
    prefix = top + "."
    for port in ports:
        path = port["path"]
        if path.startswith(prefix) and "." not in path[len(prefix):]:
            signatures.setdefault(path, set()).add((port["direction"], *port["bounds"]))
    if not signatures:
        raise ValueError(f"no immediate top-level Ports under {top}")
    return {path: [list(s) for s in sorted(values)] for path, values in sorted(signatures.items())}


def counts(record):
    default = record["default"]["ports"]
    opt_in = record["opt_in"]["ports"]
    shared = default.keys() & opt_in.keys()
    unchanged = sum(default[path] == opt_in[path] for path in shared)
    return dict(default=len(default), opt_in=len(opt_in),
                unchanged=unchanged, changed=len(shared) - unchanged,
                default_only=len(default.keys() - opt_in.keys()),
                opt_in_only=len(opt_in.keys() - default.keys()))


def selected_review_documents(archive, receipt, meta, identity, plan, *, contract=None, manifest=None):
    """Read only hash-bound documents from the selected static export archive."""
    member = receipt.get("source_review_member")
    if member is None:
        return {}
    review = json.loads(archive.read(member))
    if (review.get("schema_version") != 1 or review.get("profile") != receipt["profile"]
            or review.get("filelist_sha256") != receipt["filelist_sha256"]
            or review.get("plan_sha256") != meta["plan_sha256"]
            or not isinstance(review.get("documents"), dict)):
        raise ValueError("source-review documents belong to another selected invocation")
    maps = plan.get("report", {}).get("address_map", {})
    expected = {"base_soc": "config/soc.yaml", "selected_soc": maps.get("config"),
                "csr_map": maps.get("csr_map"),
                "chip_manifest": plan.get("report", {}).get("axi", {}).get("actors")}
    result = {}
    for kind, entry in review["documents"].items():
        if kind not in expected or not isinstance(entry, dict):
            raise ValueError("unknown selected source-review document")
        if not entry.get("archive_path"):
            continue  # Explicitly missing/not-declared is unavailable, not empty.
        path = PurePosixPath(entry["archive_path"])
        if (path.is_absolute() or ".." in path.parts or str(path) in ("", ".")
                or entry.get("source_path") != expected[kind]):
            raise ValueError("source-review path differs from selected plan")
        raw = archive.read(str(PurePosixPath(member).parent / path))
        if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
            raise ValueError("selected source-review document digest mismatch")
        if kind == "base_soc" and entry["sha256"] != identity["selection"]["soc_sha256"]:
            raise ValueError("base SoC document differs from selected identity")
        if kind.endswith("soc"):
            import yaml
            document = yaml.safe_load(raw)
        else:
            document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError("invalid selected source-review document")
        result[kind] = {**entry, "document": document}
    if "csr_map" in result and ("selected_soc" not in result or
            result["csr_map"]["document"].get("config_sha256") != result["selected_soc"]["sha256"]):
        raise ValueError("selected CSR map does not match selected configuration")
    if "chip_manifest" in result:
        chip = result["chip_manifest"]
        generated = (manifest or {}).get("generated_sha256", {})
        if (not isinstance(contract, dict)
                or chip["sha256"] != contract.get("selected_chip_manifest_sha256")
                or chip["document"].get("top") != contract.get("elaborated_top")
                or (chip["source_path"] in generated and generated[chip["source_path"]] != chip["sha256"])
                or (chip["source_path"] != "gen/chip/manifest.json" and chip["source_path"] not in generated)):
            raise ValueError("selected chip manifest differs from original source/contract identity")
    return result


def verify_parameter_queries(archive, graph, metadata, *, plan_raw=None, source_root=None):
    """Bind evaluated override values to the original compiler AST bytes."""
    if metadata.get("parameter_scope") is None:
        return  # Earlier exports made no selected-instance parameter claim.
    from selected_preprocessor import verify_metadata_context
    selection = None
    if plan_raw is not None:
        if (hashlib.sha256(plan_raw).hexdigest() != metadata.get("plan_sha256")
                or metadata.get("effective_compiler_context", {}).get("plan_text", "").encode() != plan_raw):
            raise ValueError("selected preprocessing context differs from original archived plan")
        selection = {"plan": json.loads(plan_raw), "plan_sha256": metadata["plan_sha256"],
                     "filelist_sha256": metadata["filelist_sha256"]}
    verify_metadata_context(metadata, selection=selection,
        runner_source=(Path(source_root) / "tools/sim_cocotb.py").read_bytes() if source_root is not None else None)
    source = metadata.get("selected_parameter_source", {})
    overrides = metadata.get("parameter_overrides")
    queries = source.get("queries")
    if (metadata["parameter_scope"] != "selected_simulation_instance"
            or not isinstance(overrides, dict) or not isinstance(queries, list)
            or len(queries) != len(overrides)
            or any(not isinstance(query, dict) for query in queries)
            or {query.get("name") for query in queries} != set(overrides)):
        raise ValueError("missing selected parameter query evidence")
    for query in queries:
        output = query.get("output")
        if (not isinstance(output, str) or output in ("", ".", "..")
                or PurePosixPath(output).name != output):
            raise ValueError("invalid archived parameter query path")
        raw = archive.read(str(PurePosixPath(graph).parent / output))
        if hashlib.sha256(raw).hexdigest() != query.get("output_sha256"):
            raise ValueError("selected parameter query digest mismatch")
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("kind") != "Parameter"
                or value.get("name") != query["name"] or value.get("type") != "bit"
                or value.get("isLocal") is not False or value.get("isPort") is not True
                or value.get("value") not in ("0", "1", "1'b0", "1'b1")):
            raise ValueError("invalid selected parameter AST")
        normalized = "1'b1" if value["value"] in ("1", "1'b1") else "1'b0"
        if overrides[query["name"]] != normalized:
            raise ValueError("parameter override differs from original compiler AST")


def semantic_snapshot(ports, witness, manifest, identity, receipt, *, source_root=None, metadata=None,
                      project="xezim_soc_dv", review_documents=None, dfi_inventory=None):
    """Retain exact evidence tiers; unavailable archived maps stay unavailable."""
    from design_explorer import (elaborated_port_signatures, elaborated_binding_key, normalized_configuration, selected_csr_windows,
                                 selected_attachment_states,
                                 _semantic_snapshot_digest, validate_elaborated_snapshot)

    required = ("profile", "tested_head", "run_id", "attempt", "graph_sha256",
                "filelist_sha256", "selected_rtl_manifest_sha256", "elaborated_top", "simulation_top")
    source = {key: receipt[key] for key in required}
    if (witness.get("profile") != source["profile"]
            or witness.get("netlist_sha256") != source["graph_sha256"]
            or witness.get("selected_filelist_sha256") != source["filelist_sha256"]
            or witness.get("elaborated_top") != source["elaborated_top"]
            or witness.get("selected_simulation_top") != source["simulation_top"]
            or witness.get("evidence") not in ("real_elaborated_selected_soc_direct_port_bits_only",
                                               "real_elaborated_selected_soc_port_bit_contracts")
            or witness.get("cdc_qualified") is not False
            or witness.get("noc_routed_traffic_observed") is not False):
        raise ValueError("direct witness belongs to another selected graph or evidence tier")

    def bindings(checks):
        result = {}
        for check in checks:
            # Original graph IDs and textual check names can change between
            # elaborations without changing any hardware binding.
            key = elaborated_binding_key(check)
            if key in result:
                raise ValueError("duplicate direct binding in semantic snapshot")
            result[key] = {field: check[field] for field in (
                "source", "destination", "channel", "connected_bit_count",
                "source_port_width", "destination_port_width", "scope")}
            for field in ("protocol", "field", "packed_slice", "source_slice", "destination_slice"):
                if field in check:
                    result[key][field] = check[field]
            if check.get("condition") is not None:
                result[key]["condition"] = check["condition"]
        return dict(sorted(result.items()))

    selection = identity["selection"]
    archive_path = PurePosixPath(manifest["archive"])
    if archive_path.parent.name != "selected-rtl":
        raise ValueError("unrecognized selected source archive coordinate")
    run_root = archive_path.parents[1].as_posix() + "/"
    def coordinate(path):
        if path.startswith(run_root):
            return "@selected/" + path[len(run_root):]
        if path.startswith(".tools/runs/"):
            raise ValueError("foreign run coordinate in selected source manifest")
        return path
    sources = {}
    for path, sha in manifest["source_sha256"].items():
        name = coordinate(path)
        if name in sources:
            raise ValueError("ambiguous normalized selected source coordinate")
        sources[name] = {"sha256": sha}
    declarations = {"status": "unavailable",
                    "reason": "base configuration bytes were not retained in the archive"}
    if source_root is not None:
        config = Path(source_root) / "config/soc.yaml"
        if config.is_file() and hashlib.sha256(config.read_bytes()).hexdigest() == selection["soc_sha256"]:
            import yaml
            declarations = {"status": "available",
                "evidence": "hash_verified_base_configuration_not_selected_wiring",
                "sha256": selection["soc_sha256"], "path": "config/soc.yaml",
                "configuration": normalized_configuration(yaml.safe_load(config.read_text()))}
    review_documents = review_documents or {}
    base_config = review_documents.get("base_soc")
    if base_config is not None:
        declarations = {"status": "available",
            "evidence": "hash_verified_base_configuration_not_selected_wiring",
            "sha256": base_config["sha256"], "path": base_config["source_path"],
            "configuration": normalized_configuration(base_config["document"])}
    selected_config = review_documents.get("selected_soc")
    if selected_config is not None:
        declarations = {"status": "available",
            "evidence": "hash_verified_selected_configuration_not_wiring",
            "sha256": selected_config["sha256"], "path": selected_config["source_path"],
            "configuration": normalized_configuration(selected_config["document"])}
    csr_windows = None
    if selected_config is not None:
        windows = selected_csr_windows(selected_config["document"])
        csr_windows = ({"status": "available",
                        "evidence": "hash_verified_selected_csr_apertures_not_register_behavior",
                        "sha256": selected_config["sha256"], "values": windows}
                       if windows is not None else
                       {"status": "unavailable", "reason": "selected source does not declare a CSR aperture plane"})
    csr = {"status": "unavailable",
           "reason": "selected CSR map bytes are absent; a plan path is not a CSR value"}
    if "csr_map" in review_documents:
        document = review_documents["csr_map"]
        if (document["document"].get("schema_version") != 1
                or not isinstance(document["document"].get("instances"), list)):
            raise ValueError("invalid selected CSR map schema")
        values = {}
        for instance in document["document"].get("instances", []):
            name = instance["name"]
            key = "region:" + name
            if key in values:
                raise ValueError("duplicate selected CSR region")
            values[key] = {k: v for k, v in instance.items() if k != "registers"}
            for register in instance.get("registers", []):
                key = "register:" + name + "." + register["name"]
                if key in values:
                    raise ValueError("duplicate selected CSR register")
                values[key] = dict(register)
        if not values:
            raise ValueError("selected CSR map has no named regions or registers")
        csr = {"status": "available", "evidence": "hash_verified_selected_csr_map_not_runtime_access",
               "sha256": document["sha256"], "values": dict(sorted(values.items()))}
    clocks = {"status": "unavailable",
              "reason": "the selected artifact has no verified clock/reset contract"}
    if witness.get("clock_reset_checks"):
        if witness.get("clock_reset_evidence") not in (
                "direct_root_port_dependencies_not_polarity_or_cdc_proof",
                "declared_root_clock_identity_and_reset_dependency_not_cdc_safety"):
            raise ValueError("invalid selected clock/reset dependency evidence")
        clocks = {"status": "available", "evidence": "selected_clock_reset_dependencies_not_polarity_or_cdc_safety",
                  "values": bindings(witness["clock_reset_checks"])}
    parameters = {
        "scope": "standalone_hardware_top_defaults", "simulation_parameters_attested": False,
        "reason": "historical hardware-only exports did not retain the simulation instance parameter overrides"}
    if metadata is not None and metadata.get("parameter_scope") is not None:
        from selected_preprocessor import context_summary, verify_metadata_context
        verify_metadata_context(metadata,
            runner_source=(Path(source_root) / "tools/sim_cocotb.py").read_bytes() if source_root is not None else None)
        parameter_source = metadata.get("selected_parameter_source", {})
        overrides = metadata.get("parameter_overrides")
        if (metadata["parameter_scope"] != "selected_simulation_instance"
                or parameter_source.get("evidence") != "elaborated_simulation_instance_parameters"
                or parameter_source.get("instance") != receipt["simulation_top"] + ".dut"
                or parameter_source.get("top_source") != manifest["selected_soc_top"]
                or parameter_source.get("top_source_sha256") != manifest["source_sha256"].get(manifest["selected_soc_top"])
                or parameter_source.get("filelist_sha256") != receipt["filelist_sha256"]
                or parameter_source.get("plan_sha256") != witness["selected_plan_sha256"]
                or not isinstance(overrides, dict)
                or parameter_source.get("parameters_sha256") != _semantic_snapshot_digest(overrides)):
            raise ValueError("parameter overrides are not bound to the selected simulation")
        parameters = {"scope": "selected_simulation_instance", "simulation_parameters_attested": True,
                      "overrides": overrides,
                      "effective_preprocessor_context": context_summary(metadata["effective_compiler_context"]),
                      "source": {k: v for k, v in parameter_source.items() if k != "queries"},
                      "queries": [{k: q[k] for k in ("name", "output", "output_sha256")}
                                  for q in parameter_source["queries"]]}
    body = {"schema_version": 1, "project": project, "source": source,
            "evidence": ("selected_elaborated_ports_and_static_bindings"
                         if witness["evidence"] == "real_elaborated_selected_soc_port_bit_contracts" else
                         "selected_elaborated_ports_and_direct_bindings"),
            "parameter_selection": parameters,
            "ports": elaborated_port_signatures(ports),
            "direct_bindings": bindings(witness["checks"]),
            "clock_reset_bindings": clocks,
            "declarations": declarations,
            "csr_map": csr,
            "source_files": dict(sorted(sources.items())),
            "source_locks": {name: {"sha256": sha} for name, sha in sorted(selection["source_lock_sha256"].items())},
            "runtime_traffic_observed": False, "cdc_qualified": False}
    if "protocol_boundaries" in witness:
        body["contract_scope"] = {key: witness[key] for key in
                                  ("protocol_boundaries", "unverified_boundaries", "limitations")}
    if witness.get("negative_controls"):
        body["negative_controls"] = witness["negative_controls"]
    if csr_windows is not None:
        body["csr_windows"] = csr_windows
    if dfi_inventory is not None:
        if (dfi_inventory.get("schema_version") != 2
                or dfi_inventory.get("evidence") != "source_attested_selected_dfi_internal_alias_connectivity"
                or dfi_inventory.get("profile") != receipt["profile"]
                or dfi_inventory.get("netlist_sha256") != receipt["graph_sha256"]
                or dfi_inventory.get("filelist_sha256") != receipt["filelist_sha256"]
                or parameters.get("simulation_parameters_attested") is not True
                or dfi_inventory.get("effective_compiler_context_sha256") !=
                   parameters.get("source", {}).get("effective_compiler_context_sha256")
                or dfi_inventory.get("parameter_overrides") != parameters.get("overrides")):
            raise ValueError("DFI boundary belongs to another selected elaboration")
        native = dfi_inventory["connectivity"]
        values = {}
        for check in native["checks"]:
            key = check["name"]
            if key in values:
                raise ValueError("duplicate selected DFI alias")
            values[key] = {field: check[field] for field in (
                "phase", "field", "source", "destination", "source_slice", "destination_slice",
                "declared_bit_count", "consumed_bit_count", "internal_model_consumed_bit_count",
                "consumer_class", "scope")}
        selected_source = coordinate(dfi_inventory["selected_ddr_source"])
        body["dfi_boundary"] = {"status": "available",
            "evidence": "selected_internal_dfi_alias_identity_not_phy_behavior",
            "source_file": selected_source, "source_sha256": dfi_inventory["selected_ddr_source_sha256"],
            "graph_sha256": receipt["graph_sha256"],
            "effective_compiler_context_sha256": dfi_inventory["effective_compiler_context_sha256"],
            "frontend_report_sha256": dfi_inventory["frontend_report_sha256"],
            "values": dict(sorted(values.items())),
            "runtime_traffic_observed": False, "cdc_qualified": False, "physical_ddr_proven": False}
    if "chip_manifest" in review_documents:
        chip = review_documents["chip_manifest"]
        body["source_attachments"] = {
            "status": "available", "evidence": "hash_verified_selected_attachment_declarations_not_bit_proof",
            "sha256": chip["sha256"], "source_path": chip["source_path"],
            "values": selected_attachment_states(chip["document"])}
    result = {**body, "snapshot_sha256": _semantic_snapshot_digest(body)}
    return validate_elaborated_snapshot(result, receipt)


def replay(path, receipt, *, include_semantics=False, source_root=None, project="xezim_soc_dv"):
    from signal_paths import read_port_inventory_v4

    with path.open("rb") as src:
        if digest(src) != receipt["archive_sha256"]:
            raise ValueError(f"original ZIP digest mismatch: {path}")
    graph = receipt["graph_member"]
    with ZipFile(path) as archive, tempfile.TemporaryDirectory() as tmp:
        meta = json.loads(archive.read(graph + ".meta.json"))
        for observed, recorded in (
            ("output_sha256", "graph_sha256"),
            ("profile", "profile"),
            ("elaborated_top", "elaborated_top"),
            ("selected_simulation_top", "simulation_top"),
            ("filelist_sha256", "filelist_sha256"),
        ):
            if meta[observed] != receipt[recorded]:
                raise ValueError(f"archive metadata mismatch: {observed}")
        inputs = receipt["inputs_prefix"]
        with archive.open(inputs + "sources.f") as source:
            if digest(source) != receipt["filelist_sha256"]:
                raise ValueError("archived filelist digest mismatch")
        with archive.open(inputs + "selected-rtl-manifest.json") as source:
            if digest(source) != receipt["selected_rtl_manifest_sha256"]:
                raise ValueError("archived selected RTL manifest digest mismatch")
        identity = json.loads(archive.read(inputs + "identity.json"))
        if (identity["identity_sha256"] != receipt["input_identity_sha256"]
                or not identity["run_id"].startswith(f'ci-{receipt["run_id"]}-a{receipt["attempt"]}-')):
            raise ValueError("archived invocation identity mismatch")
        graph_path = Path(tmp) / "graph.json"
        # Only the explicitly named member of a digest-checked archive is read.
        with archive.open(graph) as src, graph_path.open("wb") as dst:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(block)
        with graph_path.open("rb") as src:
            if digest(src) != receipt["graph_sha256"]:
                raise ValueError("original graph digest mismatch")
        ports = projection(read_port_inventory_v4(graph_path)["ports"], receipt["elaborated_top"])
        if not include_semantics:
            return ports
        from real_netlist_contract import _prove_link
        from signal_paths import read_direct_port_evidence_v4
        from soc_netlist_ports import _strict_links
        contract_raw = archive.read(receipt["contract_member"])
        contract = json.loads(contract_raw)
        witness = json.loads(archive.read(receipt["witness_member"]))
        if (witness.get("contract_sha256") != hashlib.sha256(contract_raw).hexdigest()
                or witness.get("selected_plan_sha256") != meta["plan_sha256"]
                or contract.get("filelist_sha256") != receipt["filelist_sha256"]
                or contract.get("profile") != receipt["profile"]
                or contract.get("compiled_top") != receipt["simulation_top"]
                or contract.get("elaborated_top") != receipt["elaborated_top"]):
            raise ValueError("archived direct witness/contract identity mismatch")
        if contract.get("schema_version") == 3:
            from soc_netlist_ports import prove_contract
            proof = prove_contract(graph_path, contract, run_negatives=bool(witness.get("negative_controls")))
            if any(value != witness.get(key) for key, value in proof.items()):
                raise ValueError("archived packed/clock witness differs from original graph edges")
        else:
            links = _strict_links(contract)
            endpoints = {name for link in links for name in (link.source, link.destination)}
            selected_ports, adjacency, _ = read_direct_port_evidence_v4(graph_path, endpoints)
            if ([_prove_link(link, selected_ports, adjacency) for link in links] != witness["checks"]
                    or witness.get("clock_reset_checks")):
                raise ValueError("archived direct witness differs from original graph edges")
        manifest = json.loads(archive.read(inputs + "selected-rtl-manifest.json"))
        if (manifest["source_sha256"] != meta["selected_source_sha256"]
                or manifest["filelist_sha256"] != receipt["filelist_sha256"]
                or manifest["identity_sha256"] != identity["identity_sha256"]):
            raise ValueError("archived compiler inputs disagree with graph metadata")
        plan_raw = archive.read(inputs + "plan.json")
        if hashlib.sha256(plan_raw).hexdigest() != meta["plan_sha256"]:
            raise ValueError("archived selected plan digest mismatch")
        documents = selected_review_documents(archive, receipt, meta, identity, json.loads(plan_raw),
                                              contract=contract, manifest=manifest)
        if contract.get("schema_version") == 3:
            from soc_ir import compile_source_ir
            base = documents.get("base_soc")
            if base is None or contract.get("source_config_sha256") != identity["selection"]["soc_sha256"]:
                raise ValueError("archived contract lacks its selected source configuration")
            source_ir = compile_source_ir(base["document"])
            for key in ("source_ir_sha256", "canonical_config_sha256"):
                if contract.get(key) != source_ir[key] or witness.get(key) != source_ir[key]:
                    raise ValueError("archived contract differs from its source IR")
            if contract.get("selected_cpu_type_sha256") != manifest["source_sha256"].get("rtl/adapters/chip_types_pkg.sv"):
                raise ValueError("archived CPU type contract differs from selected sources")
            if any(witness.get(key) != contract.get(key) for key in
                   ("protocol_boundaries", "unverified_boundaries", "limitations")):
                raise ValueError("archived witness changed the declared contract scope")
        verify_parameter_queries(archive, graph, meta, plan_raw=plan_raw, source_root=source_root)
        dfi = None
        if receipt.get("dfi_inventory_member") is not None:
            from soc_dfi_inventory import replay_archive
            dfi = replay_archive(archive, receipt["dfi_inventory_member"], netlist=graph_path,
                                 metadata_raw=archive.read(graph + ".meta.json"),
                                 witness_raw=archive.read(receipt["witness_member"]))
        return {"ports": ports, "semantic_snapshot": semantic_snapshot(
            ports, witness, manifest, identity, receipt, source_root=source_root, metadata=meta,
            review_documents=documents, project=project, dfi_inventory=dfi)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("default_zip", type=Path)
    parser.add_argument("opt_in_zip", type=Path)
    parser.add_argument("--record", type=Path, help="explicit source receipt record (default: retained Design A exports)")
    parser.add_argument("--write", action="store_true", help="rewrite the evidence-derived comparison projections")
    parser.add_argument("--markdown", type=Path, help="write the source-bound semantic comparison for PR review")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    path = args.record or root / RECORD
    record = json.loads(path.read_text())
    for key, archive in (("default", args.default_zip), ("opt_in", args.opt_in_zip)):
        evidence = replay(archive, record[key], include_semantics=True, source_root=root, project=record["project"])
        if args.write:
            record[key].update(evidence)
        elif any(record[key].get(field) != data for field, data in evidence.items()):
            raise SystemExit(f"{key} inventory differs from the checked-in projection")
    if args.write:
        path.write_text(json.dumps(record, indent=2) + "\n")
    from design_explorer import elaborated_variant_difference, elaborated_variant_markdown
    diff = elaborated_variant_difference(record["default"]["semantic_snapshot"], record["opt_in"]["semantic_snapshot"])
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(elaborated_variant_markdown(diff))
    print(json.dumps(counts(record), sort_keys=True))


if __name__ == "__main__":
    main()
