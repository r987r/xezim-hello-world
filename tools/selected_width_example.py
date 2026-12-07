"""A genuine, small compiler width-diff example, separate from selected SoCs.

Both elaborations use the same retained source and the locked official Slang
release. Offline replay checks the original archive, source, ASTs and complete
commands before reusing the existing Explorer port-signature/diff functions.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

from design_explorer import _compare_maps, elaborated_port_signatures
from rtl_instance_parser import walk

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = "actual_slang_compiler_fixture_port_width_diff_not_selected_soc"
TOP = "width_diff_fixture"
SOURCE_FILE = "width_fixture.sv"
SOURCE = ("// Compiler fixture only: no selected SoC or runtime qualification.\n"
          "module width_diff_fixture #(parameter int unsigned Width = 16)\n"
          "  (input logic [Width-1:0] data_i);\n"
          "endmodule\n")
WIDTHS = {"before": 16, "after": 32}


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _pins(raw):
    result = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"(SLANG_[A-Z0-9_]+)=(\S+)", line)
        if match is None or match[1] in result:
            raise ValueError("invalid original Slang release lock")
        result[match[1]] = match[2]
    if (set(result) != {"SLANG_VERSION", "SLANG_ARCHIVE", "SLANG_SHA256", "SLANG_URL"}
            or not re.fullmatch(r"[0-9a-f]{64}", result["SLANG_SHA256"])):
        raise ValueError("incomplete Slang release lock")
    return result


def _release_member(raw):
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        matches = [row for row in archive.getmembers() if row.isfile() and Path(row.name).name == "slang"]
        if len(matches) != 1 or not 0 < matches[0].size <= 64 * 1024 * 1024:
            raise ValueError("official release has no unique bounded Slang binary")
        return matches[0].name, archive.extractfile(matches[0]).read()


def _read(read_bytes, name):
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        raise ValueError("width example requires an adjacent original artifact basename")
    raw = read_bytes(name)
    if not isinstance(raw, bytes) or len(raw) > 16 * 1024 * 1024:
        raise ValueError("missing/oversized original compiler fixture artifact")
    return raw


def _command(binary, label, width):
    return [binary, "--top", TOP, f"-GWidth={width}", "--ast-json", f"{label}.ast.json",
            "--ast-json-detailed-types", "--ast-json-source-info", SOURCE_FILE]


def port_signatures_from_ast(payload, width):
    """Read evaluated native AST ranges; never infer a width from source text."""
    if not isinstance(payload, dict) or payload.get("design", {}).get("kind") != "Root":
        raise ValueError("compiler width example has no original elaborated AST root")
    instances = [node for node in walk(payload["design"]) if node.get("kind") == "Instance"]
    if len(instances) != 1 or instances[0].get("name") != TOP:
        raise ValueError("compiler width example elaborated another top or hierarchy")
    instance = instances[0]
    body = instance.get("body", {})
    if (body.get("kind") != "InstanceBody" or body.get("name") != TOP
            or instance.get("source_file") != SOURCE_FILE or instance.get("source_line") != 2):
        raise ValueError("compiler fixture instance does not bind its retained source")
    members = body.get("members")
    if not isinstance(members, list):
        raise ValueError("compiler fixture has no evaluated members")
    parameters = [row for row in members if row.get("kind") == "Parameter"]
    ports = [row for row in members if row.get("kind") == "Port"]
    nets = [row for row in members if row.get("kind") == "Net"]
    if (len(parameters) != 1 or parameters[0].get("name") != "Width"
            or parameters[0].get("value") != f"32'd{width}"
            or parameters[0].get("isPort") is not True or parameters[0].get("isLocal") is not False
            or len(ports) != 1 or len(nets) != 1):
        raise ValueError("compiler fixture parameter/port inventory differs from the request")
    port, net = ports[0], nets[0]
    datatype = port.get("type", {})
    element = datatype.get("elementType", {})
    bound = re.fullmatch(r"\[(\d+):0\]", str(datatype.get("range")))
    if (port.get("name") != "data_i" or port.get("direction") != "In"
            or port.get("source_file") != SOURCE_FILE or port.get("source_line") != 3
            or datatype.get("kind") != "PackedArrayType" or element.get("kind") != "ScalarType"
            or element.get("name") != "logic" or bound is None or int(bound[1]) + 1 != width
            or net.get("name") != "data_i" or net.get("type") != datatype
            or net.get("source_file") != SOURCE_FILE or net.get("source_line") != 3
            or type(net.get("addr")) is not int or net["addr"] <= 0
            or port.get("internalSymbol") != f"{net['addr']} data_i"):
        raise ValueError("compiler fixture port lacks matching evaluated native bit geometry")
    return elaborated_port_signatures({TOP + ".data_i": [["In", 0, int(bound[1])]]})


def verify_width_example(document, read_bytes_callback):
    """Recompute the fixture-only delta from original bytes without executing."""
    keys = {"schema_version", "evidence", "top", "working_directory", "source", "tool", "variants", "diff",
            "selected_soc_qualification", "runtime_traffic_observed", "cdc_qualified"}
    if (not isinstance(document, dict) or set(document) != keys or document.get("schema_version") != 1
            or document.get("evidence") != EVIDENCE or document.get("top") != TOP
            or document.get("selected_soc_qualification") is not False
            or document.get("runtime_traffic_observed") is not False
            or document.get("cdc_qualified") is not False
            or document.get("working_directory") != "."):
        raise ValueError("invalid compiler-fixture evidence tier")
    source = document.get("source", {})
    if not isinstance(source, dict) or set(source) != {"path", "sha256", "same_source_for_both_compilations"}:
        raise ValueError("invalid compiler fixture source receipt")
    source_raw = _read(read_bytes_callback, source.get("path"))
    if (source.get("path") != SOURCE_FILE or source_raw != SOURCE.encode()
            or source.get("sha256") != _sha(source_raw)
            or source.get("same_source_for_both_compilations") is not True):
        raise ValueError("compiler width example does not retain its exact common source")
    tool = document.get("tool", {})
    tool_keys = {"binary", "binary_sha256", "lock_path", "lock_sha256", "archive_path", "archive_sha256",
                 "archive_member", "release_version", "release_url", "version_command", "version_returncode",
                 "version_stdout_path", "version_stdout_sha256", "version_stderr_path", "version_stderr_sha256"}
    if not isinstance(tool, dict) or set(tool) != tool_keys:
        raise ValueError("invalid compiler fixture tool receipt")
    lock = _read(read_bytes_callback, tool.get("lock_path"))
    if lock != (ROOT / "toolchains/slang.env").read_bytes() or tool.get("lock_sha256") != _sha(lock):
        raise ValueError("compiler fixture uses another Slang release lock")
    pin = _pins(lock)
    archive = _read(read_bytes_callback, tool.get("archive_path"))
    if tool.get("archive_sha256") != pin["SLANG_SHA256"] or _sha(archive) != pin["SLANG_SHA256"]:
        raise ValueError("compiler fixture official release checksum differs")
    member, binary = _release_member(archive)
    if (tool.get("archive_member") != member or tool.get("binary_sha256") != _sha(binary)
            or tool.get("release_version") != pin["SLANG_VERSION"]
            or tool.get("release_url") != pin["SLANG_URL"]
            or not isinstance(tool.get("binary"), str) or not tool["binary"]):
        raise ValueError("compiler fixture binary is not the locked release member")
    version = _read(read_bytes_callback, tool.get("version_stdout_path"))
    errors = _read(read_bytes_callback, tool.get("version_stderr_path"))
    if (tool.get("version_command") != [tool["binary"], "--version"]
            or tool.get("version_returncode") != 0 or tool.get("version_stdout_sha256") != _sha(version)
            or tool.get("version_stderr_sha256") != _sha(errors)
            or re.match(r"slang version " + re.escape(pin["SLANG_VERSION"].removeprefix("v")) + r"(?:\.|\+|\s)", version.decode()) is None):
        raise ValueError("compiler fixture version receipt differs from the locked release")
    variants = document.get("variants", {})
    if not isinstance(variants, dict) or set(variants) != set(WIDTHS):
        raise ValueError("compiler width example needs both original elaborations")
    normalized = {}
    for label, width in WIDTHS.items():
        record = variants[label]
        variant_keys = {"parameter_overrides", "command", "compiler_returncode", "ast_path", "ast_sha256",
                        "stdout_path", "stdout_sha256", "stderr_path", "stderr_sha256", "ports"}
        if (not isinstance(record, dict) or set(record) != variant_keys
                or record.get("parameter_overrides") != {"Width": width} or record.get("compiler_returncode") != 0
                or record.get("command") != _command(tool["binary"], label, width)
                or record.get("ast_path") != f"{label}.ast.json"):
            raise ValueError("compiler fixture command differs from the declared width elaboration")
        for field in ("ast", "stdout", "stderr"):
            raw = _read(read_bytes_callback, record.get(field + "_path"))
            if record.get(field + "_sha256") != _sha(raw):
                raise ValueError("original compiler fixture " + field + " bytes changed")
        ast_raw = _read(read_bytes_callback, record["ast_path"])
        ports = port_signatures_from_ast(json.loads(ast_raw), width)
        if record.get("ports") != ports:
            raise ValueError("claimed compiler fixture widths differ from original AST")
        normalized[label] = ports
    difference = _compare_maps(normalized["before"], normalized["after"])
    difference["unchanged"] = sum(normalized["before"][name] == normalized["after"].get(name)
                                   for name in normalized["before"])
    if (difference["added"] or difference["removed"] or set(difference["changed"]) != {TOP + ".data_i"}
            or document.get("diff") != difference):
        raise ValueError("compiler width example delta differs from original AST geometry")
    return {**document, "diff": difference}


def generate_width_example(root: Path, slang: str, output_dir: Path):
    root, output = Path(root).resolve(), Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    receipt_path = output / "compiler-width-example.json"
    receipt_path.unlink(missing_ok=True)
    candidate = Path(slang)
    executable = str((root / candidate).resolve()) if (root / candidate).is_file() else shutil.which(str(slang))
    if not executable:
        raise ValueError("official Slang is required for the actual compiler width example")
    lock = (root / "toolchains/slang.env").read_bytes()
    pin = _pins(lock)
    archive = (root / ".tools/slang" / pin["SLANG_ARCHIVE"]).read_bytes()
    if _sha(archive) != pin["SLANG_SHA256"]:
        raise ValueError("width example requires the original checksum-verified official archive")
    member, expected_binary = _release_member(archive)
    if Path(executable).read_bytes() != expected_binary:
        raise ValueError("selected Slang binary differs from the official release archive")
    (output / SOURCE_FILE).write_text(SOURCE)
    (output / "slang.env").write_bytes(lock)
    (output / "slang-release.tar.gz").write_bytes(archive)
    version_command = [executable, "--version"]
    version = subprocess.run(version_command, cwd=output, capture_output=True, timeout=60, check=False)
    (output / "version.stdout.log").write_bytes(version.stdout)
    (output / "version.stderr.log").write_bytes(version.stderr)
    tool = {"binary": executable, "binary_sha256": _sha(expected_binary),
            "lock_path": "slang.env", "lock_sha256": _sha(lock),
            "archive_path": "slang-release.tar.gz", "archive_sha256": _sha(archive), "archive_member": member,
            "release_version": pin["SLANG_VERSION"], "release_url": pin["SLANG_URL"],
            "version_command": version_command, "version_returncode": version.returncode,
            "version_stdout_path": "version.stdout.log", "version_stdout_sha256": _sha(version.stdout),
            "version_stderr_path": "version.stderr.log", "version_stderr_sha256": _sha(version.stderr)}
    variants = {}
    for label, width in WIDTHS.items():
        destination = output / f"{label}.ast.json"
        destination.unlink(missing_ok=True)
        command = _command(executable, label, width)
        run = subprocess.run(command, cwd=output, capture_output=True, timeout=60, check=False)
        (output / f"{label}.stdout.log").write_bytes(run.stdout)
        (output / f"{label}.stderr.log").write_bytes(run.stderr)
        if run.returncode or not destination.is_file():
            raise ValueError("actual Slang compiler fixture failed; original logs retained: " + label)
        ast_raw = destination.read_bytes()
        variants[label] = {"parameter_overrides": {"Width": width}, "command": command,
            "compiler_returncode": run.returncode, "ast_path": destination.name, "ast_sha256": _sha(ast_raw),
            "stdout_path": f"{label}.stdout.log", "stdout_sha256": _sha(run.stdout),
            "stderr_path": f"{label}.stderr.log", "stderr_sha256": _sha(run.stderr),
            "ports": port_signatures_from_ast(json.loads(ast_raw), width)}
    difference = _compare_maps(variants["before"]["ports"], variants["after"]["ports"])
    difference["unchanged"] = sum(variants["before"]["ports"][key] == variants["after"]["ports"].get(key)
                                   for key in variants["before"]["ports"])
    document = {"schema_version": 1, "evidence": EVIDENCE, "top": TOP, "working_directory": ".",
                "source": {"path": SOURCE_FILE, "sha256": _sha(SOURCE.encode()), "same_source_for_both_compilations": True},
                "tool": tool, "variants": variants, "diff": difference,
                "selected_soc_qualification": False, "runtime_traffic_observed": False, "cdc_qualified": False}
    verified = verify_width_example(document, lambda name: (output / name).read_bytes())
    receipt_path.write_text(json.dumps(verified, indent=2, sort_keys=True) + "\n")
    return verified
