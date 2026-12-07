#!/usr/bin/env python3
"""Generate the named combined hardware inputs without dispatching a test.

The optional comparison verifies one explicit regression files workspace.
Neither path runs a simulator or produces a test result.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import yaml

try:
    from . import hardware_build
    from .combined_source_projection import project_sources, verified_inputs
    from .selected_rtl_provenance import (
        _canonical_sha, _relative_checked, generated_source_inventory,
        include_header_inventory)
    from .test_identity import OPTIONAL_SOURCE_LOCKS, SOURCE_LOCKS
except ImportError:
    import hardware_build
    from combined_source_projection import project_sources, verified_inputs
    from selected_rtl_provenance import (
        _canonical_sha, _relative_checked, generated_source_inventory,
        include_header_inventory)
    from test_identity import OPTIONAL_SOURCE_LOCKS, SOURCE_LOCKS

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "hardware-inputs.json"
EVIDENCE = "generated_hardware_sources_not_elaborated_or_simulated"
COMPARISON_FIELDS = (
    "compiled_top", "source_count", "selected_soc_top", "source_sha256",
    "include_headers_sha256", "generated_sha256", "filelist_sha256",
    "includes", "defines", "args")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def owned_directory(root: Path, directory: Path) -> Path:
    directory = directory if directory.is_absolute() else root / directory
    parent = root / ".tools/hardware-builds" / hardware_build.COMBINED
    if (".." in directory.parts or directory == parent
            or not directory.is_relative_to(parent)
            or directory.resolve() != directory
            or any(path.is_symlink() for path in (directory, *directory.parents))):
        raise ValueError("hardware generation requires its own checkout-local build directory")
    return directory


def snapshot(root: Path, directory: Path, build: dict, sources: list[str],
             includes: list[str], defines: list[str]) -> dict:
    """Attest actual files and flags without a regression plan or run identity."""
    directory = owned_directory(root, directory)
    selected = {}
    for name in sources:
        path, relative = _relative_checked(root, name)
        if relative in selected:
            raise ValueError("duplicate hardware compiler source: " + relative)
        selected[relative] = digest(path.read_bytes())
    if len(selected) != 312:
        raise ValueError("combined hardware source closure must contain 312 inputs")
    top = (directory / "variant/soc_top.sv").relative_to(root).as_posix()
    if top not in selected:
        raise ValueError("hardware build lacks its generated SoC top")
    filelist = directory / "sources.f"
    expected = hardware_build.filelist_text(sources, includes, defines).encode()
    if filelist.is_symlink() or filelist.read_bytes() != expected:
        raise ValueError("hardware compiler filelist differs from selected inputs")
    headers = include_header_inventory(root, includes)
    generated = generated_source_inventory(root, directory, selected, headers)
    locks = {}
    for name in SOURCE_LOCKS:
        locks[name] = digest(_relative_checked(root, name)[0].read_bytes())
    for name in OPTIONAL_SOURCE_LOCKS:
        locks[name] = (digest(_relative_checked(root, name)[0].read_bytes())
                       if (root / name).is_file() else None)
    result = {
        "schema_version": 1, "build": hardware_build.COMBINED,
        "hardware_input": hardware_build.INPUT,
        "hardware_input_sha256": digest((root / hardware_build.INPUT).read_bytes()),
        "build_definition_sha256": _canonical_sha(build),
        "soc_config_sha256": digest((root / build["soc_config"]).read_bytes()),
        "source_lock_sha256": locks,
        "compiled_top": build["top"], "source_target": build["sources"],
        "selected_soc_top": top, "source_count": len(selected),
        "sources": sources, "includes": includes, "defines": defines,
        "args": build["args"], "filelist_sha256": digest(expected),
        "source_sha256": dict(sorted(selected.items())),
        "include_headers_sha256": dict(sorted(headers.items())),
        "generated_sha256": dict(sorted(generated.items())),
        "evidence": EVIDENCE,
    }
    result["manifest_sha256"] = _canonical_sha(result)
    return result


def verify_generation(root: Path, directory: Path) -> dict:
    root = root.resolve()
    directory = owned_directory(root, directory)
    path = directory / MANIFEST
    if path.is_symlink() or not path.is_file():
        raise ValueError("hardware generation manifest is missing or unsafe")
    actual = json.loads(path.read_text())
    build = hardware_build.load_build(root=root)
    if (not isinstance(actual, dict) or actual.get("build") != hardware_build.COMBINED
            or actual.get("evidence") != EVIDENCE
            or any(not isinstance(actual.get(key), list)
                   or any(not isinstance(item, str) for item in actual[key])
                   for key in ("sources", "includes", "defines"))):
        raise ValueError("invalid hardware generation manifest")
    if any((directory / name).exists() for name in (
            "identity.json", "plan.json", "result.json", "results.xml", "simulation.log")):
        raise ValueError("hardware generation directory contains regression evidence")
    expected = snapshot(root, directory, build, actual["sources"],
                        actual["includes"], actual["defines"])
    if actual != expected:
        different = [key for key in sorted(set(actual) | set(expected))
                     if actual.get(key) != expected.get(key)]
        raise ValueError("hardware inputs changed after generation: " + ", ".join(different))
    return actual


def generate(name: str, output: Path | None = None) -> tuple[Path, dict]:
    # The existing generators are checkout-owned. No alternate regression
    # config, environment-driven firmware mode or test runner is consulted.
    hardware_build.load_build(name)
    hardware_build.capture([sys.executable, str(ROOT / "tools/generate.py"), "--check"])
    parent = ROOT / ".tools/hardware-builds" / name
    owned_directory(ROOT, parent / "source-check")
    parent.mkdir(parents=True, exist_ok=True)
    if output is None:
        directory = Path(tempfile.mkdtemp(prefix="source-", dir=parent))
    else:
        directory = owned_directory(ROOT, output)
        directory.mkdir(parents=True, exist_ok=False)
    directory = owned_directory(ROOT, directory)
    build, sources, includes, defines = hardware_build.resolve_combined_sources(directory, name=name)
    (directory / "sources.f").write_text(hardware_build.filelist_text(sources, includes, defines))
    manifest = snapshot(ROOT, directory, build, sources, includes, defines)
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return directory, verify_generation(ROOT, directory)


def compare_regression(root: Path, directory: Path, files_workspace: Path) -> dict:
    """Require exact source/order/header/collateral equivalence for 312 inputs."""
    root = root.resolve()
    directory = owned_directory(root, directory)
    actual = verify_generation(root, directory)
    definition = yaml.safe_load((root / "config/regression.yaml").read_text())["tests"][
        hardware_build.PROFILE]
    hardware_build.require_compatible_regression(definition, root=root)
    regression = verified_inputs(root, files_workspace, definition)

    def read(name, expected):
        path, _ = _relative_checked(root, name)
        raw = path.read_bytes()
        if digest(raw) != expected:
            raise ValueError("hardware input changed during comparison: " + name)
        return raw

    hardware = project_sources(root, directory, actual, actual, read=read)
    before = {key: regression.reference[key] for key in COMPARISON_FIELDS}
    after = {key: hardware.reference[key] for key in COMPARISON_FIELDS}
    if before != after or regression.reference_filelist != hardware.reference_filelist:
        changed = [key for key in COMPARISON_FIELDS if before[key] != after[key]]
        paths = []
        for key in ("source_sha256", "include_headers_sha256", "generated_sha256"):
            paths.extend(path for path in sorted(set(before[key]) | set(after[key]))
                         if before[key].get(path) != after[key].get(path))
        raise ValueError("independent hardware/regression source mismatch: " +
                         ", ".join(changed + paths[:20]))
    return {
        "schema_version": 1, "build": hardware_build.COMBINED,
        "source_count": actual["source_count"],
        "generated_input_count": len(actual["generated_sha256"]),
        "generation_manifest": (directory / MANIFEST).relative_to(root).as_posix(),
        "generation_manifest_sha256": actual["manifest_sha256"],
        "regression_files_workspace": str(files_workspace),
        "regression_manifest_sha256": regression.actual_manifest_sha256,
        "comparison_sha256": _canonical_sha(after),
        "compared_fields": list(COMPARISON_FIELDS),
        "evidence": "independent_hardware_and_regression_source_equivalence_not_execution",
    }


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--build", required=True, choices=[hardware_build.COMBINED])
    cli.add_argument("--out", type=Path)
    cli.add_argument("--compare-files-workspace", type=Path)
    args = cli.parse_args()
    directory, manifest = generate(args.build, args.out)
    print(f"GENERATED {args.build}: {manifest['source_count']} source inputs; {directory / MANIFEST}")
    if args.compare_files_workspace is not None:
        comparison = compare_regression(ROOT, directory, args.compare_files_workspace)
        (directory / "regression-equivalence.json").write_text(
            json.dumps(comparison, indent=2, sort_keys=True) + "\n")
        print("MATCH: independent hardware and regression compiler inputs; source evidence only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
