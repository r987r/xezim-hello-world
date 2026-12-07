#!/usr/bin/env python3
"""Focused diff capability examples, separate from selected SoC qualification.

Historical Git originals demonstrate source-pin changes. A separately compiled
small RTL fixture demonstrates parameterized port widths. Neither example is
inserted into the actual default/opt-in comparison or its bit proof.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

import yaml

from design_explorer import _compare_maps

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path("tests/fixtures/selected-diff-examples")
PIN_TIER = "historical_git_source_pin_change_not_selected_elaboration_or_runtime"
WIDTH_TIER = "actual_slang_compiler_fixture_port_width_diff_not_selected_soc"
EXAMPLE_TIER = "focused_diff_capability_examples_not_selected_soc_qualification"
PIN_PREFIX = "focused-review-examples/source-pins/"
WIDTH_PREFIX = "focused-review-examples/compiler-width/"
PIN_RECEIPT = "source-pin-history.json"
JSON_NAME = "focused-review-examples.json"
MARKDOWN_NAME = "focused-review-examples.md"


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical_sha(value):
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _member(read_bytes, member):
    if not isinstance(member, str):
        raise ValueError("unsafe focused review example member")
    path = PurePosixPath(member)
    if (path.is_absolute() or str(path) != member
            or any(part in ("", ".", "..") for part in path.parts)):
        raise ValueError("unsafe focused review example member")
    raw = read_bytes(member)
    if not isinstance(raw, bytes) or len(raw) > 16 * 1024 * 1024:
        raise ValueError("invalid focused review example original bytes")
    return raw


def _pin_example(receipt_raw, read_bytes):
    if receipt_raw != (ROOT / FIXTURES / PIN_RECEIPT).read_bytes():
        raise ValueError("historical source-pin receipt differs from reviewed source")
    original = json.loads(receipt_raw)
    repository, source_path = original.get("repository"), original.get("source_path")
    if (original.get("schema_version") != 1 or original.get("evidence") != PIN_TIER
            or repository != "r987r/xezim-hello-world" or source_path != "config/ip.lock.yaml"
            or original.get("source_pr") != 232 or original.get("historical_source_review_pr") != 262
            or original.get("historical_actions_archives_replayed") is not False):
        raise ValueError("unrecognized historical source-pin receipt")
    documents, sides = {}, {}
    for side in ("before", "after"):
        item = original.get(side, {})
        filename, commit = item.get("source_file"), item.get("commit")
        if (not isinstance(filename, str) or PurePosixPath(filename).name != filename
                or filename in ("", ".", "..") or not re.fullmatch(r"[0-9a-f]{40}", str(commit))
                or item.get("source_url") != f"https://github.com/{repository}/blob/{commit}/{source_path}"):
            raise ValueError("invalid historical source-pin identity")
        raw = _member(read_bytes, filename)
        blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if (len(raw) != item.get("byte_count") or _sha(raw) != item.get("sha256")
                or blob != item.get("git_blob_sha")):
            raise ValueError("historical source-pin original digest mismatch")
        document = yaml.safe_load(raw)
        if (not isinstance(document, dict) or document.get("schema_version") != 1
                or not isinstance(document.get("third_party"), dict)
                or any(not isinstance(name, str) or not isinstance(pin, dict)
                       or not re.fullmatch(r"[0-9a-f]{40}", str(pin.get("commit")))
                       for name, pin in document["third_party"].items())):
            raise ValueError("invalid historical source-pin declarations")
        documents[side] = document["third_party"]
        sides[side] = dict(item, archive_path=PIN_PREFIX + filename)
    old, new = documents["before"], documents["after"]
    return {"schema_version": 1, "evidence": PIN_TIER,
            "repository": repository, "source_path": source_path,
            "source_pr": f"https://github.com/{repository}/pull/232",
            "historical_source_review_pr": f"https://github.com/{repository}/pull/262",
            "original_receipt": PIN_PREFIX + PIN_RECEIPT, "original_receipt_sha256": _sha(receipt_raw),
            **sides, "pins": {**_compare_maps(old, new), "before": old, "after": new,
                "unchanged": sum(old[key] == new[key] for key in old.keys() & new.keys())},
            "historical_actions_archives_replayed": False,
            "selected_soc_qualification": False, "runtime_traffic_observed": False}


def generate_pin_example(root: Path, output_dir: Path):
    source = root / FIXTURES
    receipt_raw = (source / PIN_RECEIPT).read_bytes()
    result = _pin_example(receipt_raw, lambda member: (source / member).read_bytes())
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / PIN_RECEIPT).write_bytes(receipt_raw)
    for side in ("before", "after"):
        filename = result[side]["source_file"]
        (output_dir / filename).write_bytes((source / filename).read_bytes())
    return result


def _envelope(source_head, pins, width):
    if (not re.fullmatch(r"[0-9a-f]{40}", str(source_head))
            or not isinstance(width, dict) or width.get("evidence") != WIDTH_TIER
            or width.get("selected_soc_qualification") is not False
            or width.get("runtime_traffic_observed") is not False):
        raise ValueError("unqualified focused review example")
    body = {"schema_version": 1, "source_head": source_head, "evidence": EXAMPLE_TIER,
            "source_pin_history": pins, "compiler_width_example": width,
            "compiler_width_prefix": WIDTH_PREFIX,
            "selected_soc_qualification": False, "runtime_traffic_observed": False,
            "cdc_qualified": False}
    return {**body, "examples_sha256": _canonical_sha(body)}


def verify_examples(document, read_bytes_callback, *, expected_head):
    """Recompute both examples from archived originals without executing code.

    Member names are relative to the comparison artifact root. The caller binds
    that original artifact to its trusted CI run and tested repository head.
    """
    if (not isinstance(document, dict) or document.get("source_head") != expected_head
            or document.get("examples_sha256") != _canonical_sha(
                {key: value for key, value in document.items() if key != "examples_sha256"})):
        raise ValueError("focused review examples differ from selected CI source")
    receipt = _member(read_bytes_callback, PIN_PREFIX + PIN_RECEIPT)
    pins = _pin_example(receipt, lambda member: _member(read_bytes_callback, PIN_PREFIX + member))
    width_receipt = json.loads(_member(read_bytes_callback, WIDTH_PREFIX + "compiler-width-example.json"))
    if width_receipt != document.get("compiler_width_example"):
        raise ValueError("standalone compiler width receipt differs from focused review example")
    from selected_width_example import verify_width_example
    width = verify_width_example(width_receipt,
        lambda member: _member(read_bytes_callback, WIDTH_PREFIX + member))
    canonical = _envelope(expected_head, pins, width)
    if document != canonical:
        raise ValueError("focused review example delta differs from original source or AST")
    return canonical


def examples_markdown(document):
    pins, width = document["source_pin_history"], document["compiler_width_example"]
    lines = ["# Focused semantic diff examples", "",
             "These examples demonstrate the existing diff capabilities. They are separate from "
             "the actual default-versus-opt-in SoC comparison and do not qualify its wiring, "
             "runtime traffic or CDC safety.", "",
             "Source head: `" + document["source_head"] + "`.", "",
             "## Historical source-pin additions", "",
             "Evidence: original Git source bytes and parsed pin declarations only. The historical "
             "Actions archives are not replayed by this example. The earlier selected-source "
             "comparison remains recorded in [PR #262](" + pins["historical_source_review_pr"] + ").", "",
             "| Source | Commit | Original SHA-256 |", "| --- | --- | --- |"]
    for side in ("before", "after"):
        item = pins[side]
        lines.append(f"| [{side}]({item['source_url']}) | `{item['commit']}` | `{item['sha256']}` |")
    delta = pins["pins"]
    lines += ["", f"{len(delta['added'])} added pins; {len(delta['removed'])} removed; "
              f"{len(delta['changed'])} changed; {delta['unchanged']} unchanged.", "",
              "| Pin | Change | Before commit | After commit |", "| --- | --- | --- | --- |"]
    for status in ("added", "removed", "changed"):
        for name in delta[status]:
            old = delta["before"].get(name, {}).get("commit", "absent")
            new = delta["after"].get(name, {}).get("commit", "absent")
            lines.append(f"| `{name}` | {status} | `{old}` | `{new}` |")
    lines += ["", "Retained original receipt: `" + pins["original_receipt"] + "`.", "",
              "## Actual compiler width fixture", "",
              "Evidence: the original Slang ASTs from a small parameterized RTL fixture. "
              "This is a compiler capability example, not a selected SoC variant or runtime test.", "",
              "| Port | Before width | After width |", "| --- | --- | --- |"]
    for name in width["diff"]["changed"]:
        before = width["variants"]["before"]["ports"][name]["width"]
        after = width["variants"]["after"]["ports"][name]["width"]
        lines.append(f"| `{name}` | {before} | {after} |")
    lines += ["", "Retained original compiler receipt: `" + WIDTH_PREFIX + "compiler-width-example.json`.",
              "", "The original comparison CI artifact contains these raw source, AST and tool receipts. "
              "Both examples are replayed from those bytes before publication.", ""]
    return "\n".join(lines)


def generate_examples(root: Path, slang: str, output_dir: Path, *, expected_head=None):
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in (JSON_NAME, MARKDOWN_NAME):
        (output_dir / name).unlink(missing_ok=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if expected_head is not None and expected_head != head:
        raise ValueError("focused review example checkout differs from expected head")
    pins = generate_pin_example(root, output_dir / PIN_PREFIX)
    from selected_width_example import generate_width_example
    width = generate_width_example(root, slang, output_dir / WIDTH_PREFIX)
    document = _envelope(head, pins, width)
    verify_examples(document, lambda member: (output_dir / member).read_bytes(), expected_head=head)
    markdown = examples_markdown(document)
    (output_dir / JSON_NAME).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    (output_dir / MARKDOWN_NAME).write_text(markdown)
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--slang", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expected-head")
    args = parser.parse_args()
    result = generate_examples(args.root.resolve(), args.slang, args.output.resolve(), expected_head=args.expected_head)
    print(json.dumps({"evidence": result["evidence"], "source_head": result["source_head"],
                      "source_pin_additions": len(result["source_pin_history"]["pins"]["added"]),
                      "compiler_width_changes": len(result["compiler_width_example"]["diff"]["changed"])}))


if __name__ == "__main__":
    main()
