#!/usr/bin/env python3
"""Profile-aware, protocol-neutral design graph for the SoC 2D explorer.

The generator's topology is declared connectivity, NOT an elaborated proof.
Actor overlays describe each test scope, not necessarily current simulation
activity. Optional external reports have their own evidence level.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

import yaml

try:
    from .ddr_split_workspace import DDR_MONITOR_CATALOG
    from .run_workspace import (uses_canonical_ddr_split,
                                uses_canonical_generated_firmware_workspace)
except ImportError:
    from ddr_split_workspace import DDR_MONITOR_CATALOG
    from run_workspace import (uses_canonical_ddr_split,
                               uses_canonical_generated_firmware_workspace)

ROOT = Path(__file__).resolve().parents[1]


def read_json(path: Path):
    return json.loads(path.read_text())


def safe_source(root: Path, value: str) -> Path:
    """Resolve paths controlled by the repository's own regression YAML."""
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"source path escapes repository: {value}")
    if not path.is_file():
        raise ValueError(f"missing source: {path}")
    return path


def link_id(link: dict) -> str:
    """Stable across additions and ordering changes; never use noc_link_0001."""
    key = [link["from"]["instance"], link["from"].get("port", ""),
           link["to"]["instance"], link["to"].get("port", ""), link.get("name", "")]
    return "link:" + hashlib.sha256(
        json.dumps(key, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()[:20]


def catalog(root: Path = ROOT, *, verification_reports: dict[str, Path] | None = None) -> dict:
    """Convert arbitrary topology instances and regression profiles, without IP-type logic."""
    topology = read_json(root / "gen/diagrams/noc-topology.json")
    if topology.get("schema_version") != 1:
        raise ValueError("unsupported topology schema")
    instances = topology["instances"]
    connections = topology["connections"]
    groups = topology["groups"]
    names = [item["name"] for item in instances]
    if len(set(names)) != len(names):
        raise ValueError("duplicate topology instance")
    name_set = set(names)
    memberships: dict[str, list[str]] = {name: [] for name in names}
    for group in groups:
        for member in group["instances"]:
            if member not in name_set:
                raise ValueError(f"{group['name']}: group contains unknown instance {member}")
            memberships[member].append(group["name"])

    # Enrich generated topology with *current* SoC target backend contracts.
    # Do not mutate tracked generated JSON; next page build reflects new
    # config/backend integration automatically. Controller names in config
    # identify intended IP, not proof a physical controller was instantiated.
    soc_path = root / "config/soc.yaml"
    soc = yaml.safe_load(soc_path.read_text()) if soc_path.is_file() else {"memory_targets": []}
    target_specs = {t["name"]: t for t in soc.get("memory_targets", [])}
    if len(target_specs) != len(soc.get("memory_targets", [])):
        raise ValueError("duplicate configured memory target")
    if set(target_specs) - name_set:
        raise ValueError(f"configured memory target absent from generated topology: {sorted(set(target_specs) - name_set)}")
    nodes = []
    for item in sorted(instances, key=lambda node: node["name"]):
        info = dict(item.get("info") or {})
        target = target_specs.get(item["name"])
        if target is not None:
            backend = (target.get("simulation") or {}).get("backend")
            info["memory_integration"] = {
                "kind": target["kind"],
                "controller_profile": target.get("controller"),
                "soc_backend": backend,
                "integration": ("behavioral_axi_ram" if backend == "axi_ram"
                                else "configured_other_backend"),
                "evidence": "soc_yaml_and_generated_rtl_contract",
            }
        # Never carry legacy 3D x/y/z positions into the new view.
        nodes.append({"id": item["name"], "module": item["module"],
                      "kind": info.get("kind", "rtl_or_boundary"),
                      "groups": memberships[item["name"]],
                      "info": info})

    edges = []
    seen = set()
    for link in connections:
        source = link["from"]["instance"]
        target = link["to"]["instance"]
        if source not in name_set or target not in name_set:
            raise ValueError(f"unknown connectivity endpoint {source} -> {target}")
        key = link_id(link)
        if key in seen:
            raise ValueError(f"duplicate connectivity link {source} -> {target}")
        seen.add(key)
        edges.append({"id": key, "from": link["from"], "to": link["to"],
                      "name": link.get("name", ""), "type": link.get("type", ""),
                      "status": link.get("status", "unspecified"),
                      "signals": link.get("signals", [])})
    edges.sort(key=lambda edge: edge["id"])

    regression = yaml.safe_load((root / "config/regression.yaml").read_text())
    if regression.get("schema_version") != 1:
        raise ValueError("unsupported regression schema")
    tests = regression["tests"]
    verification_reports = verification_reports or {}
    if set(verification_reports) - set(tests):
        raise ValueError("external verification report references an unknown test profile")

    profiles = {}
    for name, test in sorted(tests.items()):
        report = test.get("report", {})
        axi = report.get("axi", {})
        actors_file = axi.get("actors")
        actors = {}
        actor_catalog_status = "not_declared"
        if (actors_file == "variant/manifest.json"
                and uses_canonical_generated_firmware_workspace(name, test)):
            # A declaration-only explorer has no selected run. Only the
            # original run report binds this variant's generated actors.
            actor_catalog_status = "runtime_generated_not_available"
        elif actors_file:
            # Some positive regression variants (e.g. chip-cpu-dma) generate
            # their actor manifest only when that particular test executes.
            # Keep the profile visible without falsely claiming its runtime
            # actor roles; missing checked-in manifests remain an error.
            candidate = (root / actors_file).resolve()
            generated_runtime = (
                candidate.is_relative_to((root / ".tools/regression").resolve())
                and candidate.is_relative_to(root.resolve())
            )
            if not candidate.is_file() and generated_runtime:
                actor_catalog_status = "runtime_generated_not_available"
            else:
                data = read_json(safe_source(root, actors_file))
                if not isinstance(data.get("axi_actors"), dict):
                    raise ValueError(f"{name}: actor manifest lacks axi_actors")
                actors = data["axi_actors"]
                missing = set(actors) - name_set
                if missing:
                    raise ValueError(f"{name}: actors are not in generated topology: {sorted(missing)}")
                actor_catalog_status = "loaded_checked_in" if not generated_runtime else "loaded_runtime_generated"
        monitors = []
        monitor_catalog_status = "not_declared"
        if (uses_canonical_ddr_split(name, test)
                and axi.get("catalog") == DDR_MONITOR_CATALOG):
            # Report from the selected DDR simulation, not this source-only
            # explorer, owns the generated LiteDRAM monitor catalog.
            monitor_catalog_status = "opt_in_runtime_generated_not_available"
        elif axi.get("catalog"):
            candidate = (root / axi["catalog"]).resolve()
            generated_runtime = (candidate.is_relative_to((root / ".tools/regression").resolve())
                                 and candidate.is_relative_to(root.resolve()))
            if not candidate.is_file() and generated_runtime and test.get("opt_in") is True:
                # The DDR real-controller variant regenerates this catalog only
                # while its selected simulation runs. Main Pages must not
                # pretend it exists or require a slow DDR4 build.
                monitor_catalog_status = "opt_in_runtime_generated_not_available"
            else:
                data = read_json(safe_source(root, axi["catalog"]))
                if not isinstance(data.get("monitors"), list):
                    raise ValueError(f"{name}: monitor catalog lacks monitors")
                monitor_catalog_status = ("loaded_runtime_generated"
                                          if generated_runtime else "loaded_checked_in")
                for monitor in data["monitors"]:
                    if any(endpoint in actors for endpoint in monitor.get("endpoints", [])):
                        monitors.append({"id": monitor["id"], "role": monitor.get("role"),
                                         "endpoints": monitor.get("endpoints", []),
                                         "plane": monitor.get("plane"),
                                         "data_width": monitor.get("data_width")})
        item = {"top": test.get("top"), "engine": test["engine"],
                "test_module": test.get("module"), "test_dir": test.get("test_dir"),
                "context": report.get("context", ""),
                "actors": actors, "monitors": monitors,
                "actor_catalog_path": actors_file,
                "actor_catalog_status": actor_catalog_status,
                "monitor_catalog_status": monitor_catalog_status,
                "evidence": "declared_test_profile",
                "verification_observability": ("declared_axi_monitors" if monitors else
                                               "no_axi_monitor_catalog")}
        if name in verification_reports:
            payload = read_json(verification_reports[name])
            if not isinstance(payload, (dict, list)):
                raise ValueError(f"{name}: external parser report must be JSON object or list")
            item["static_verification"] = {
                "producer": "hdl-kgraph", "evidence": "syntactic_inference_not_runtime",
                "report": payload}
        profiles[name] = item

    return {"schema_version": 1, "configuration": normalized_configuration(soc), "source": {
                "topology": "gen/diagrams/noc-topology.json",
                "regression": "config/regression.yaml",
                "structural_evidence": "generated_declared_not_slang_verified",
                "verification_evidence": "profile_declarations_and_optional_static_parser"},
            "nodes": nodes, "edges": edges,
            "groups": [{"name": g["name"], "instances": sorted(g["instances"]),
                        "info": g.get("info", {})} for g in groups],
            "profiles": profiles}


def normalized_configuration(value: dict) -> dict:
    """Normalize named SoC objects without silently dropping future keys."""
    if not isinstance(value, dict):
        raise ValueError("invalid declared SoC configuration")
    value = json.loads(json.dumps(value, sort_keys=True))
    for field in ("subsystems", "memory_targets"):
        items = value.get(field)
        if isinstance(items, list):
            names = [v["name"] for v in items]
            if len(set(names)) != len(names):
                raise ValueError("duplicate declared " + field)
            value[field] = sorted(items, key=lambda v: v["name"])
    for plane, items in value.get("address_map", {}).items():
        if not isinstance(items, list):
            raise ValueError("invalid address map plane " + plane)
        names = [v["name"] for v in items]
        if len(set(names)) != len(names):
            raise ValueError("duplicate address map name")
        value["address_map"][plane] = sorted(items, key=lambda v: v["name"])
    for item in value.get("networks", {}).values():
        if isinstance(item, dict):
            if isinstance(item.get("outputs"), list):
                item["outputs"] = sorted(item["outputs"], key=lambda v: v["name"])
            if isinstance(item.get("reachable_subsystems"), list):
                item["reachable_subsystems"] = sorted(item["reachable_subsystems"])
    return value


def _index_unique(items: list, field: str) -> dict:
    result = {}
    for item in items:
        name = item[field]
        if name in result:
            raise ValueError("duplicate semantic identity " + str(name))
        result[name] = item
    return result


def _route_key(item: dict) -> str:
    return json.dumps([item["from"]["instance"], item["from"].get("port", ""),
                       item["to"]["instance"], item["to"].get("port", ""),
                       item.get("type", "")], separators=(",", ":"))


def _delta(old: dict, new: dict) -> dict:
    return {key: {"before": old.get(key), "after": new.get(key)}
            for key in sorted(set(old) | set(new)) if old.get(key) != new.get(key)}


def _compare_maps(old: dict, new: dict) -> dict:
    common = sorted(set(old) & set(new))
    return {"added": sorted(set(new) - set(old)),
            "removed": sorted(set(old) - set(new)),
            "changed": {key: _delta(old[key], new[key]) for key in common
                        if old[key] != new[key]}}


def semantic_difference(before: dict, after: dict) -> dict:
    """Review source-declared nodes, physical links and buses, not RTL proof."""
    if before.get("schema_version") != 1 or after.get("schema_version") != 1:
        raise ValueError("unsupported semantic graph schema")
    old_edges = _index_unique([
        {"semantic_id": _route_key(item), **item} for item in before["edges"]
    ], "semantic_id")
    new_edges = _index_unique([
        {"semantic_id": _route_key(item), **item} for item in after["edges"]
    ], "semantic_id")
    old_config, new_config = (before.get("configuration") or {},
                              after.get("configuration") or {})
    if not isinstance(old_config, dict) or not isinstance(new_config, dict):
        raise ValueError("invalid declared configuration")
    return {
        "schema_version": 1,
        "evidence": "source_declared_only_not_elaborated_or_observed",
        "instances": _compare_maps(_index_unique(before["nodes"], "id"),
                                   _index_unique(after["nodes"], "id")),
        "routes": _compare_maps(old_edges, new_edges),
        "groups": _compare_maps(_index_unique(before["groups"], "name"),
                                _index_unique(after["groups"], "name")),
        "test_profiles": _compare_maps(before["profiles"], after["profiles"]),
        "soc_configuration": _delta(old_config, new_config),
    }


def markdown_diff(diff: dict) -> str:
    """Readable compact view of the same source-only JSON semantic changes."""
    view = diff["semantic"]
    lines = ["# SoC architecture diff (source declared)", "",
             "No elaborated connectivity, simulator traffic or checker PASS implied.", ""]
    for category in ("instances", "routes", "groups", "test_profiles"):
        entry = view[category]
        lines.append("## " + category.replace("_", " ").title())
        for status in ("added", "removed"):
            for name in entry[status]:
                lines.append("- " + status + ": " + str(name))
        for name, fields in entry["changed"].items():
            lines.append("- changed: " + str(name))
            for field, delta in fields.items():
                lines.append("  - " + field + ": " + json.dumps(delta, sort_keys=True))
        if not any((entry["added"], entry["removed"], entry["changed"])):
            lines.append("- No changes")
        lines.append("")
    lines.append("## SoC configuration")
    for field, change in view["soc_configuration"].items():
        lines.append("- " + field + ": " + json.dumps(change, sort_keys=True))
    if not view["soc_configuration"]:
        lines.append("- No changes")
    return "\n".join(lines) + "\n"


def changed_items(before: dict, after: dict) -> dict:
    b, a = set(before), set(after)
    return {"added": sorted(a - b), "removed": sorted(b - a),
            "changed": sorted(key for key in a & b if before[key] != after[key])}


def difference(before: dict, after: dict) -> dict:
    """Compare stable identities; preserve real protocol and role changes."""
    if before.get("schema_version") != 1 or after.get("schema_version") != 1:
        raise ValueError("incompatible graph schemas")
    result = {}
    for label, field in (("nodes", "id"), ("edges", "id")):
        a = {item[field]: item for item in before[label]}
        b = {item[field]: item for item in after[label]}
        result[label] = changed_items(a, b)
    result["profiles"] = changed_items(before["profiles"], after["profiles"])
    result["actor_changes"] = {}
    for profile in sorted(set(before["profiles"]) & set(after["profiles"])):
        a = before["profiles"][profile]["actors"]
        b = after["profiles"][profile]["actors"]
        change = changed_items(a, b)
        if any(change.values()):
            result["actor_changes"][profile] = change
    result["semantic"] = semantic_difference(before, after)
    return result



def source_text_diff(before: Path, after: Path, fromfile: str, tofile: str) -> dict:
    """Bounded text comparison shared by the offline and published explorers."""
    from difflib import unified_diff

    if max(before.stat().st_size, after.stat().st_size) > 2000000:
        raise ValueError("RTL top too large for bounded text review")
    lines = list(unified_diff(
        before.read_text().splitlines(), after.read_text().splitlines(),
        fromfile=fromfile, tofile=tofile, lineterm=""))
    return {"changed": bool(lines), "diff_lines": lines[:500],
            "truncated": len(lines) > 500, "total": len(lines)}


def selected_variant_diff(root_before: Path, profile_before: str,
                          root_after: Path, profile_after: str, *,
                          before_workspace: Path | None = None,
                          after_workspace: Path | None = None) -> dict:
    """Source-only comparison of two independently verified selected runs."""
    from selected_rtl_provenance import explicit_files_review, verify_selected_archive

    def read(root, profile, workspace):
        root = Path(root).resolve()
        tests = yaml.safe_load((root / "config/regression.yaml").read_text())["tests"]
        if profile not in tests:
            raise ValueError("unknown selected RTL profile")
        explicit = explicit_files_review(root, profile, tests[profile], workspace)
        verified = explicit[1] if explicit is not None else verify_selected_archive(root, profile, tests[profile])
        return root, verified

    root_a, a = read(root_before, profile_before, before_workspace)
    root_b, b = read(root_after, profile_after, after_workspace)

    def hashes(field):
        before, after = a.get(field, {}), b.get(field, {})
        return {"added": sorted(set(after) - set(before)),
                "removed": sorted(set(before) - set(after)),
                "changed": sorted(k for k in before.keys() & after.keys()
                                  if before[k] != after[k])}

    top_before, top_after = a.get("selected_soc_top"), b.get("selected_soc_top")
    rtl = None
    if top_before or top_after:
        if not top_before or not top_after:
            raise ValueError("selected SoC top absent in one run")
        path_a = root_a / a["archive"] / top_before
        path_b = root_b / b["archive"] / top_after
        if not path_a.is_file() or not path_b.is_file():
            raise ValueError("missing verified generated SoC top")
        rtl = source_text_diff(path_a, path_b, profile_before + "/" + top_before,
                               profile_after + "/" + top_after)
    # Compare source-selected compiler/variant semantics rather than
    # per-invocation identity or review-stage manifest self hashes. This
    # captures selected RTL topology/backend changes that a text diff alone
    # cannot distinguish; each archive has already been verified above.
    source_fields = (
        "compiled_top", "selected_soc_top", "definition_sha256",
        "config_sha256", "filelist_sha256", "includes", "defines", "args",
        "network_filelists",
    )
    selected_contract_changes = {
        name: {"before": a.get(name), "after": b.get(name)}
        for name in source_fields if a.get(name) != b.get(name)
    }
    return {
        "schema_version": 1,
        "evidence": "selected_source_sha_verified_not_elaborated_or_observed",
        "selected_compiler_contract": {
            "evidence": "compiler_source_selected_not_elaborated",
            "changed": selected_contract_changes,
        },
        "before": {"profile": profile_before, "sha": a["compiler_input_sha256"]},
        "after": {"profile": profile_after, "sha": b["compiler_input_sha256"]},
        "rtl_sources": hashes("source_sha256"),
        "include_headers": hashes("include_headers_sha256"),
        "generated_files": hashes("generated_sha256"),
        "selected_soc_top_text": rtl,
    }


def selected_variant_markdown(result: dict) -> str:
    if result.get("evidence") != "selected_source_sha_verified_not_elaborated_or_observed":
        raise ValueError("invalid source-diff evidence tier")
    lines = ["# Exact selected RTL comparison", "",
             "SHA-verified compiler input source, not elaboration or observed traffic.", ""]
    for stage in ("before", "after"):
        lines.append(stage + ": " + result[stage]["profile"] + " (" +
                     result[stage]["sha"] + ")")
    contract = result["selected_compiler_contract"]
    if contract.get("evidence") != "compiler_source_selected_not_elaborated":
        raise ValueError("invalid selected compiler contract evidence tier")
    lines.extend(["", "## Selected compiler and hardware selection",
                  "Source-attested compiler contract only; not physical pin proof."])
    for name, delta in sorted(contract["changed"].items()):
        lines.append("- changed " + name + ": " + json.dumps(delta, sort_keys=True))
    if not contract["changed"]:
        lines.append("- No compiler-selection changes")
    for group in ("rtl_sources", "include_headers", "generated_files"):
        lines.extend(["", "## " + group])
        for kind in ("added", "removed", "changed"):
            for path in result[group][kind]:
                lines.append(kind + ": " + path)
    if result["selected_soc_top_text"] is not None:
        top = result["selected_soc_top_text"]
        lines.extend(["", "## Generated SoC top SystemVerilog diff",
                      "Total diff lines: " + str(top["total"]),
                      *top["diff_lines"]])
        if top["truncated"]:
            lines.append("TRUNCATED: see original archived generated RTL.")
    return "\n".join(lines) + "\n"


def elaborated_port_signatures(ports: dict) -> dict:
    """Compare actual bit coverage, independently of graph replica/slice order.

    A raw inventory can contain repeated identical Port records. Preserve its
    direction and full bit set, but refuse partial overlaps and gaps instead
    of treating a largest bound as a port-width proof.
    """
    if not isinstance(ports, dict) or not ports:
        raise ValueError("missing elaborated port inventory")
    result = {}
    for path, signatures in sorted(ports.items()):
        if not isinstance(path, str) or not path or not isinstance(signatures, list) or not signatures:
            raise ValueError("malformed elaborated port signature")
        ranges, directions = set(), set()
        for row in signatures:
            if (not isinstance(row, list) or len(row) != 3
                    or row[0] not in ("In", "Out")
                    or any(type(bit) is not int or bit < 0 for bit in row[1:])):
                raise ValueError("invalid elaborated direction or bit bounds: " + path)
            directions.add(row[0])
            ranges.add(tuple(sorted(row[1:])))
        if len(directions) != 1:
            raise ValueError("conflicting elaborated port directions: " + path)
        ordered = sorted(ranges)
        for previous, current in zip(ordered, ordered[1:]):
            if current[0] <= previous[1]:
                raise ValueError("ambiguous overlapping elaborated port slices: " + path)
            if current[0] != previous[1] + 1:
                raise ValueError("incomplete elaborated port bit coverage: " + path)
        result[path] = {"direction": next(iter(directions)),
                        "bounds": [ordered[0][0], ordered[-1][1]],
                        "width": ordered[-1][1] - ordered[0][0] + 1}
    return result


def _semantic_snapshot_digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def elaborated_binding_key(binding: dict) -> str:
    """Keep each protocol field distinct when endpoints share packed ports."""
    key = binding["source"] + " -> " + binding["destination"]
    if "field" in binding:
        identity = [binding.get("protocol", ""), binding.get("channel", ""), binding["field"]]
        if any(not isinstance(value, str) or not value for value in identity):
            raise ValueError("missing semantic binding protocol field identity")
        key += " [" + "/".join(identity) + "]"
    return key


def selected_csr_windows(configuration: dict) -> dict | None:
    """Normalize only apertures explicitly declared in selected source bytes."""
    planes = configuration.get("address_map", {})
    if not isinstance(planes, dict) or "config" not in planes:
        return None
    rows = planes["config"]
    if not isinstance(rows, list):
        raise ValueError("invalid selected CSR aperture declarations")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]:
            raise ValueError("missing selected CSR aperture identity")
        if row["name"] in result:
            raise ValueError("duplicate selected CSR aperture")
        normalized = dict(row)
        for field in ("base", "size"):
            value = row.get(field)
            if type(value) is not int and not isinstance(value, str):
                raise ValueError("invalid selected CSR aperture " + field)
            value = int(value, 0) if isinstance(value, str) else value
            if value < 0 or (field == "size" and value == 0):
                raise ValueError("invalid selected CSR aperture " + field)
            normalized[field] = hex(value)
        result[row["name"]] = normalized
    return dict(sorted(result.items()))


def selected_attachment_states(manifest: dict) -> dict:
    """Project selected generator declarations; never infer active hardware."""
    if (not isinstance(manifest, dict) or manifest.get("top") != "soc_top"
            or not isinstance(manifest.get("peripheral_subsystems"), list)):
        raise ValueError("missing selected peripheral attachment declarations")
    values = {}
    for row in manifest["peripheral_subsystems"]:
        required = ("name", "ip", "local_data_noc", "local_config_noc", "rtl_attachment", "csr_attachment")
        if (not isinstance(row, dict)
                or any(not isinstance(row.get(key), str) or not row[key] for key in required)
                or row["name"] in values):
            raise ValueError("invalid or duplicate selected peripheral attachment")
        for field, inactive, instance, module in (
                ("rtl_attachment", "reserved_idle", "rtl_instance", "rtl_module"),
                ("csr_attachment", "explicit_axi_error", "csr_instance", "csr_module")):
            active = row[field].startswith("live_")
            if (not active and row[field] != inactive
                    or active and any(not isinstance(row.get(key), str) or not row[key] for key in (instance, module))
                    or not active and any(key in row for key in (instance, module))):
                raise ValueError("invalid selected peripheral attachment state")
        values[row["name"]] = {key: value for key, value in sorted(row.items()) if key != "name"}
    return dict(sorted(values.items()))


def validate_elaborated_snapshot(snapshot: dict, receipt: dict | None = None) -> dict:
    """Validate a retained comparison projection without relabeling its source.

    The digest makes projection changes reviewable. Only replay against the
    original digest-checked ZIP re-establishes the original graph evidence.
    A projection never attests the current checkout or an unrecorded variant.
    """
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        raise ValueError("invalid elaborated semantic snapshot")
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    if snapshot.get("snapshot_sha256") != _semantic_snapshot_digest(body):
        raise ValueError("elaborated semantic snapshot digest mismatch")
    source = snapshot.get("source", {})
    required = ("profile", "tested_head", "run_id", "attempt", "graph_sha256",
                "filelist_sha256", "selected_rtl_manifest_sha256", "elaborated_top", "simulation_top")
    if (not isinstance(source, dict) or any(key not in source for key in required)
            or not re.fullmatch(r"[0-9a-f]{40}", str(source["tested_head"]))
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(source[key])) for key in
                   ("graph_sha256", "filelist_sha256", "selected_rtl_manifest_sha256"))
            or type(source["run_id"]) is not int or source["run_id"] <= 0
            or type(source["attempt"]) is not int or source["attempt"] <= 0):
        raise ValueError("missing selected elaboration source identity")
    if receipt is not None and any(source[key] != receipt.get(key) for key in required):
        raise ValueError("semantic snapshot belongs to another graph or selected run")
    if (snapshot.get("evidence") not in ("selected_elaborated_ports_and_direct_bindings",
                                         "selected_elaborated_ports_and_static_bindings")
            or snapshot.get("runtime_traffic_observed") is not False
            or snapshot.get("cdc_qualified") is not False):
        raise ValueError("invalid elaborated comparison evidence tier")
    parameters = snapshot.get("parameter_selection")
    if not isinstance(parameters, dict):
        raise ValueError("unrecognized or unverified elaboration parameter selection")
    if parameters.get("scope") == "standalone_hardware_top_defaults":
        if parameters.get("simulation_parameters_attested") is not False:
            raise ValueError("unrecognized or unverified elaboration parameter selection")
    elif parameters.get("scope") == "selected_simulation_instance":
        origin, overrides = parameters.get("source", {}), parameters.get("overrides")
        queries = parameters.get("queries")
        if (parameters.get("simulation_parameters_attested") is not True
                or not isinstance(origin, dict) or not isinstance(overrides, dict)
                or not isinstance(queries, list) or any(not isinstance(q, dict) for q in queries)
                or origin.get("evidence") != "elaborated_simulation_instance_parameters"
                or origin.get("instance") != source["simulation_top"] + ".dut"
                or origin.get("filelist_sha256") != source["filelist_sha256"]
                or origin.get("parameters_sha256") != _semantic_snapshot_digest(overrides)
                or any(value not in ("1'b0", "1'b1") for value in overrides.values())
                or not all(re.fullmatch(r"[0-9a-f]{64}", str(origin.get(key)))
                           for key in ("plan_sha256", "top_source_sha256", "effective_compiler_context_sha256"))
                or len(queries) != len(overrides)
                or {q.get("name") for q in queries} != set(overrides)
                or any(not re.fullmatch(r"[0-9a-f]{64}", str(q.get("output_sha256"))) for q in queries)):
            raise ValueError("unrecognized or unverified elaboration parameter selection")
        from selected_preprocessor import validate_context_summary
        validate_context_summary(parameters.get("effective_preprocessor_context"),
                                 expected_sha256=origin["effective_compiler_context_sha256"])
    else:
        raise ValueError("unrecognized or unverified elaboration parameter selection")
    if not isinstance(snapshot.get("ports"), dict) or not snapshot["ports"]:
        raise ValueError("missing semantic port geometry")
    for path, port in snapshot["ports"].items():
        normalized = elaborated_port_signatures({path: [[port.get("direction"), *port.get("bounds", [])]]})
        if normalized[path] != port or not path.startswith(source["elaborated_top"] + "."):
            raise ValueError("invalid semantic port geometry or top")
    for key in ("direct_bindings", "source_files", "source_locks"):
        if not isinstance(snapshot.get(key), dict):
            raise ValueError("missing elaborated semantic category: " + key)
    for name, binding in snapshot["direct_bindings"].items():
        if (not isinstance(binding, dict) or not isinstance(binding.get("source"), str)
                or not isinstance(binding.get("destination"), str)
                or name != elaborated_binding_key(binding)
                or not all(type(binding.get(key)) is int and binding[key] > 0 for key in
                           ("connected_bit_count", "source_port_width", "destination_port_width"))
                or binding["connected_bit_count"] > min(binding["source_port_width"], binding["destination_port_width"])):
            raise ValueError("invalid direct-binding geometry")
        coordinates = ("source_slice", "destination_slice") if any(
            key in binding for key in ("source_slice", "destination_slice")) else ("packed_slice",)
        for key in coordinates:
            bounds = binding.get(key)
            if (not isinstance(bounds, list) or len(bounds) != 2
                    or any(type(bit) is not int or bit < 0 for bit in bounds)
                    or bounds[1] - bounds[0] + 1 != binding["connected_bit_count"]
                    or (key != "packed_slice" and bounds[1] >= binding[key.replace("slice", "port_width")])):
                raise ValueError("invalid direct-binding bit coordinates")
        condition = binding.get("condition")
        if binding.get("scope") == "conditional_structural_bit_identity_under_declared_guard":
            if (not isinstance(condition, dict) or set(condition) != {"symbol", "bounds", "value"}
                    or not isinstance(condition["symbol"], str)
                    or not condition["symbol"].startswith(source["elaborated_top"] + ".")
                    or not isinstance(condition["bounds"], list) or condition["bounds"] != [0, 0]
                    or any(type(bit) is not int for bit in condition["bounds"])
                    or type(condition["value"]) is not int or condition["value"] not in (0, 1)):
                raise ValueError("invalid conditional-binding guard")
        elif condition is not None:
            raise ValueError("unconditional binding cannot assume a guard")
    declarations = snapshot.get("declarations")
    if not isinstance(declarations, dict) or declarations.get("status") not in ("available", "unavailable"):
        raise ValueError("missing declared-config availability")
    if declarations["status"] == "available":
        if (declarations.get("evidence") not in ("hash_verified_base_configuration_not_selected_wiring",
                                                "hash_verified_selected_configuration_not_wiring")
                or not isinstance(declarations.get("configuration"), dict)
                or not re.fullmatch(r"[0-9a-f]{64}", str(declarations.get("sha256")))):
            raise ValueError("invalid source-declared configuration evidence")
    for key in ("clock_reset_bindings", "csr_map", "csr_windows", "source_attachments"):
        value = snapshot.get(key)
        if key in ("csr_windows", "source_attachments") and value is None:
            continue  # Older snapshots did not retain these selected source bytes.
        if not isinstance(value, dict) or value.get("status") not in ("available", "unavailable"):
            raise ValueError("missing comparison availability: " + key)
        expected = {"clock_reset_bindings": "selected_clock_reset_dependencies_not_polarity_or_cdc_safety",
                    "csr_map": "hash_verified_selected_csr_map_not_runtime_access",
                    "csr_windows": "hash_verified_selected_csr_apertures_not_register_behavior",
                    "source_attachments": "hash_verified_selected_attachment_declarations_not_bit_proof"}[key]
        if value["status"] == "available" and (value.get("evidence") != expected
                or not isinstance(value.get("values"), dict)
                or (key not in ("csr_windows", "source_attachments") and not value["values"])
                or any(not isinstance(row, dict) for row in value["values"].values())):
            raise ValueError("invalid comparison evidence tier: " + key)
        if (key in ("csr_map", "csr_windows", "source_attachments") and value["status"] == "available"
                and not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256")))):
            raise ValueError("missing selected source declaration digest")
        if key == "csr_windows" and value["status"] == "available":
            if (declarations.get("evidence") != "hash_verified_selected_configuration_not_wiring"
                    or value["sha256"] != declarations["sha256"]
                    or value["values"] != selected_csr_windows(declarations["configuration"])):
                raise ValueError("CSR apertures differ from selected configuration evidence")
        if key == "source_attachments" and value["status"] == "available":
            if not isinstance(value.get("source_path"), str) or not value["source_path"]:
                raise ValueError("missing selected attachment source path")
            original = {"top": source["elaborated_top"], "peripheral_subsystems": [
                {"name": name, **row} for name, row in value["values"].items()]}
            if selected_attachment_states(original) != value["values"]:
                raise ValueError("invalid selected attachment projection")
    if "contract_scope" in snapshot:
        scope = snapshot["contract_scope"]
        if not isinstance(scope, dict) or any(not isinstance(scope.get(key), list) for key in
                                              ("protocol_boundaries", "unverified_boundaries", "limitations")):
            raise ValueError("invalid selected contract scope")
    if "dfi_boundary" in snapshot:
        dfi = snapshot["dfi_boundary"]
        if (not isinstance(dfi, dict) or dfi.get("status") != "available"
                or dfi.get("evidence") != "selected_internal_dfi_alias_identity_not_phy_behavior"
                or dfi.get("graph_sha256") != source["graph_sha256"]
                or parameters.get("simulation_parameters_attested") is not True
                or not re.fullmatch(r"[0-9a-f]{64}", str(dfi.get("effective_compiler_context_sha256")))
                or dfi["effective_compiler_context_sha256"] !=
                   parameters.get("source", {}).get("effective_compiler_context_sha256")
                or not re.fullmatch(r"[0-9a-f]{64}", str(dfi.get("source_sha256")))
                or snapshot["source_files"].get(dfi.get("source_file"), {}).get("sha256") != dfi.get("source_sha256")
                or not re.fullmatch(r"[0-9a-f]{64}", str(dfi.get("frontend_report_sha256")))
                or any(dfi.get(key) is not False for key in
                       ("runtime_traffic_observed", "cdc_qualified", "physical_ddr_proven"))
                or not isinstance(dfi.get("values"), dict) or not dfi["values"]):
            raise ValueError("invalid selected DFI boundary evidence")
        for name, value in dfi["values"].items():
            if (not isinstance(value, dict) or type(value.get("phase")) is not int or value["phase"] < 0
                    or not isinstance(value.get("field"), str)
                    or name != f"dfi_p{value['phase']}_{value['field']}"
                    or not all(isinstance(value.get(key), str) and value[key].startswith(source["elaborated_top"] + ".")
                               for key in ("source", "destination"))
                    or value.get("scope") not in (
                        "exact_internal_symbol_alias_with_original_ingress_and_egress",
                        "compiler_declared_unconsumed_internal_symbol_alias")
                    or any(type(value.get(key)) is not int for key in
                           ("declared_bit_count", "consumed_bit_count", "internal_model_consumed_bit_count"))
                    or not 0 <= value["internal_model_consumed_bit_count"] <= value["consumed_bit_count"] <= value["declared_bit_count"]
                    or value["declared_bit_count"] <= 0
                    or value.get("consumer_class") != ("model" if value["internal_model_consumed_bit_count"] else
                                                       "observation_only" if value["consumed_bit_count"] else "unconsumed")):
                raise ValueError("invalid selected DFI alias or consumer scope")
            expected_scope = ("exact_internal_symbol_alias_with_original_ingress_and_egress"
                              if value["consumed_bit_count"] else "compiler_declared_unconsumed_internal_symbol_alias")
            if value["scope"] != expected_scope:
                raise ValueError("selected DFI alias scope differs from native consumers")
            for key in ("source_slice", "destination_slice"):
                bounds = value.get(key)
                if (not isinstance(bounds, list) or len(bounds) != 2
                        or any(type(bit) is not int or bit < 0 for bit in bounds)
                        or bounds != [0, value["declared_bit_count"] - 1]):
                    raise ValueError("invalid selected DFI bit coordinates")
    if "negative_controls" in snapshot:
        negatives = snapshot["negative_controls"]
        if (not isinstance(negatives, list) or not negatives
                or any(not isinstance(row, dict) or row.get("rejected") is not True
                       or row.get("scope") != "mutation_of_original_selected_edge_projection_not_RTL_reexport"
                       or not all(isinstance(row.get(key), str) and row[key] for key in
                                  ("name", "contract", "diagnostic")) for row in negatives)
                or len({row["name"] for row in negatives}) != len(negatives)):
            raise ValueError("invalid selected negative controls")
    return snapshot


def elaborated_variant_difference(before: dict, after: dict) -> dict:
    """Semantic changes from two independently source-bound graph projections.

    Graph node IDs, repeated Port replicas, check names and source order do
    not identify hardware. Source-only declarations retain a separate tier.
    """
    before, after = validate_elaborated_snapshot(before), validate_elaborated_snapshot(after)
    if before.get("project") != after.get("project") or before["source"]["elaborated_top"] != after["source"]["elaborated_top"]:
        raise ValueError("comparison requires one project and elaborated top")
    result = {"schema_version": 1, "project": before["project"],
              "evidence": "historical_selected_elaboration_comparison_not_current_source_signoff",
              "before": before["source"], "after": after["source"],
              "runtime_traffic_observed": False, "cdc_qualified": False}
    result["parameter_selection"] = {"before": before["parameter_selection"],
                                      "after": after["parameter_selection"],
                                      "matches_simulation_parameters": all(
                                          item["parameter_selection"]["simulation_parameters_attested"]
                                          for item in (before, after))}
    if result["parameter_selection"]["matches_simulation_parameters"]:
        result["parameter_selection"]["changes"] = _delta(
            before["parameter_selection"]["overrides"], after["parameter_selection"]["overrides"])
    for category in ("ports", "direct_bindings", "source_files", "source_locks"):
        old, new = before[category], after[category]
        delta = _compare_maps(old, new)
        delta.update(before=old, after=new,
                     unchanged=len(old.keys() & new.keys()) - len(delta["changed"]))
        result[category] = delta
    old, new = before["declarations"], after["declarations"]
    result["declarations"] = ({"status": "available", "evidence": old["evidence"],
        "changed": _delta(normalized_configuration(old["configuration"]),
                          normalized_configuration(new["configuration"]))}
        if old["status"] == new["status"] == "available" and old["evidence"] == new["evidence"] else
        {"status": "unavailable", "before": old, "after": new})
    for category in ("clock_reset_bindings", "csr_windows", "csr_map", "dfi_boundary", "source_attachments"):
        unavailable = {"status": "unavailable", "reason": "selected evidence was not retained for this category"}
        old, new = before.get(category, unavailable), after.get(category, unavailable)
        result[category] = ({"status": "available", "evidence": old["evidence"],
                             **_compare_maps(old["values"], new["values"]),
                             "before": old["values"], "after": new["values"],
                             "unchanged": sum(old["values"][key] == new["values"][key]
                                              for key in old["values"].keys() & new["values"].keys())}
                            if old["status"] == new["status"] == "available" and old["evidence"] == new["evidence"]
                            else {"status": "unavailable", "before": old, "after": new})
    for category in ("contract_scope", "negative_controls"):
        result[category] = {stage: snapshot.get(category) for stage, snapshot in
                            (("before", before), ("after", after))}
    return result


def elaborated_variant_markdown(result: dict) -> str:
    """The PR-readable companion to the same Explorer JSON comparison."""
    if result.get("evidence") != "historical_selected_elaboration_comparison_not_current_source_signoff":
        raise ValueError("invalid elaborated difference evidence tier")
    lines = ["# Selected elaboration semantic comparison", "",
             "Each side belongs to its recorded CI run and source inputs. "
             "This is static evidence; current-source signoff, CDC safety and runtime traffic are not implied.", ""]
    if not result["parameter_selection"]["matches_simulation_parameters"]:
        lines += ["**Parameter scope:** standalone hardware-top defaults. The historical exports "
                  "did not retain the selected simulation instance overrides, so this comparison "
                  "does not qualify that simulation's parameterized DUT.", ""]
    else:
        lines += ["**Parameter scope:** compiler-evaluated selected simulation instances.", "",
                  "Parameter changes: " + json.dumps(result["parameter_selection"]["changes"], sort_keys=True), ""]
        for side, label in (("before", "Default"), ("after", "Opt-in")):
            context = result["parameter_selection"][side]["effective_preprocessor_context"]
            lines += [label + " preprocessing: " + context["engine"] + "; Cocotb " +
                      context["cocotb_version"] + "; " + context["native_version"] + "; context `" +
                      context["context_sha256"] + "`.", "",
                      "Effective defines: " + json.dumps(context["defines"], sort_keys=True), ""]
    for stage in ("before", "after"):
        source = result[stage]
        lines.append(f"- {stage}: {source['profile']} at `{source['tested_head']}`; "
                     f"run {source['run_id']}, attempt {source['attempt']}; graph `{source['graph_sha256']}`")
    for category in ("ports", "direct_bindings", "source_files", "source_locks"):
        delta = result[category]
        lines += ["", "## " + category.replace("_", " ").title(), "",
                  f"{len(delta['added'])} added; {len(delta['removed'])} removed; "
                  f"{len(delta['changed'])} changed; {delta['unchanged']} unchanged."]
        for status in ("added", "removed"):
            for key in delta[status]:
                side = "after" if status == "added" else "before"
                lines.append(f"- {status}: `{key}` — " + json.dumps(delta[side][key], sort_keys=True))
        for key, changes in delta["changed"].items():
            lines.append(f"- changed: `{key}` — " + json.dumps(changes, sort_keys=True))
    for category in ("declarations", "clock_reset_bindings", "csr_windows", "csr_map", "dfi_boundary", "source_attachments"):
        data = result[category]
        lines += ["", "## " + category.replace("_", " ").title(), ""]
        if data["status"] == "unavailable":
            lines.append("UNAVAILABLE: the required source-bound evidence is absent from at least one selected artifact.")
            for stage in ("before", "after"):
                side = data.get(stage, {})
                if side.get("status") == "available":
                    lines += [stage + " has its own selected evidence: " + side["evidence"],
                              json.dumps(side, sort_keys=True)]
        else:
            lines += ["Evidence: " + data["evidence"], json.dumps(data, sort_keys=True)]
    for category in ("contract_scope", "negative_controls"):
        lines += ["", "## " + category.replace("_", " ").title(), ""]
        for stage, value in result[category].items():
            lines += [stage + ": " + (json.dumps(value, sort_keys=True) if value is not None else
                                      "UNAVAILABLE in the original selected artifact.")]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--diff", type=Path, help="existing prior graph to compare")
    parser.add_argument("--selected-before", metavar="PROFILE")
    parser.add_argument("--selected-after", metavar="PROFILE")
    parser.add_argument("--before-root", type=Path)
    parser.add_argument("--after-root", type=Path)
    parser.add_argument("--before-files-workspace", type=Path)
    parser.add_argument("--after-files-workspace", type=Path)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--verification-report", action="append", default=[], metavar="PROFILE=JSON",
                        help="import hdl-kgraph query uvm --json output; do not treat as runtime truth")
    args = parser.parse_args()
    if any((args.selected_before, args.selected_after, args.before_files_workspace, args.after_files_workspace)):
        if not args.selected_before or not args.selected_after or args.diff:
            parser.error("selected comparison needs two profiles without --diff")
        result = selected_variant_diff(
            args.before_root or args.root, args.selected_before,
            args.after_root or args.root, args.selected_after,
            before_workspace=args.before_files_workspace, after_workspace=args.after_files_workspace)
        output = (selected_variant_markdown(result) if args.format == "markdown"
                  else json.dumps(result, indent=2) + "\n")
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(output)
        else:
            print(output, end="")
        return
    reports = {}
    for pair in args.verification_report:
        if "=" not in pair:
            parser.error("--verification-report expects PROFILE=JSON")
        name, path = pair.split("=", 1)
        if not name or name in reports:
            parser.error("verification report profile must be unique and nonempty")
        reports[name] = Path(path)
    graph = catalog(args.root.resolve(), verification_reports=reports)
    data = difference(read_json(args.diff), graph) if args.diff else graph
    if args.format == "markdown" and not args.diff:
        parser.error("--format markdown requires --diff")
    result = markdown_diff(data) if args.format == "markdown" else json.dumps(data, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result)
    else:
        print(result, end="")


if __name__ == "__main__":
    main()
