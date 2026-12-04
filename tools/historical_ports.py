#!/usr/bin/env python3
"""Replay the frozen Design A comparison, or summarize it without the ZIPs."""
import argparse
import hashlib
import json
from pathlib import Path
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


def replay(path, receipt):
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
        return projection(read_port_inventory_v4(graph_path)["ports"], receipt["elaborated_top"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("default_zip", type=Path)
    parser.add_argument("opt_in_zip", type=Path)
    parser.add_argument("--write", action="store_true", help="rewrite only the Port projections")
    args = parser.parse_args()
    path = Path(__file__).resolve().parents[1] / RECORD
    record = json.loads(path.read_text())
    for key, archive in (("default", args.default_zip), ("opt_in", args.opt_in_zip)):
        ports = replay(archive, record[key])
        if args.write:
            record[key]["ports"] = ports
        elif record[key]["ports"] != ports:
            raise SystemExit(f"{key} inventory differs from the checked-in projection")
    if args.write:
        path.write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps(counts(record), sort_keys=True))


if __name__ == "__main__":
    main()
