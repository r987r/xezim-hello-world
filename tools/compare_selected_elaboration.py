#!/usr/bin/env python3
"""Reprove one exact-head default/opt-in pair from original CI archives."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import time
from zipfile import ZipFile

import historical_ports

ROOT = Path(__file__).resolve().parents[1]
MAX_ZIP = 512 * 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024 * 1024
PRODUCERS = {
    "default": {"profile": "chip-boot", "workflow": "soc-netlist-ports.yml",
                "job": "actual-chip-netlist-export", "artifact": "connect46-real-chip",
                "graph": "chip-boot-netlist.json", "contract": "chip-boot-direct-contract.json",
                "witness": "chip-boot-direct-witness.json"},
    "opt_in": {"profile": "chip-ethernet-ddr-pcie", "workflow": "soc-netlist-optin.yml",
               "job": "optin-source-and-ports", "artifact": "connect46-optin",
               "graph": "optin-graph.json", "contract": "optin-direct-contract.json",
               "witness": "optin-direct-witness.json"},
}


class ProducerPending(ValueError):
    """The required producer has not finished; no earlier run may substitute."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def page(client, path, key):
    value = client.request(f"/repos/{client.repository}/{path}")
    rows = value.get(key)
    if not isinstance(rows, list) or value.get("total_count", len(rows)) > len(rows):
        raise ValueError("incomplete or ambiguous GitHub API listing: " + key)
    return rows


def validate_run(client, run, kind, head, *, attempt=None, allow_running=False):
    producer = PRODUCERS[kind]
    if (run.get("head_sha") != head
            or run.get("path") != ".github/workflows/" + producer["workflow"]
            or run.get("repository", {}).get("full_name") != client.repository
            or type(run.get("id")) is not int or run["id"] <= 0
            or type(run.get("run_attempt")) is not int or run["run_attempt"] <= 0
            or (attempt is not None and run["run_attempt"] != attempt)):
        raise ValueError("foreign head, producer, repository, or stale run attempt")
    if run.get("status") != "completed":
        if not allow_running:
            raise ProducerPending("waiting for latest " + producer["workflow"])
        if run.get("status") not in ("queued", "in_progress") or run.get("conclusion") is not None:
            raise ValueError("invalid in-progress producer workflow")
    elif run.get("conclusion") != "success":
        raise ValueError("latest producer workflow did not succeed; refusing older evidence")
    jobs = page(client, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100", "jobs")
    matches = [job for job in jobs if job.get("name") == producer["job"]]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous selected producer job")
    job = matches[0]
    if job.get("status") != "completed":
        raise ProducerPending("waiting for selected producer job")
    if (job.get("conclusion") != "success" or not job.get("steps")
            or any(step.get("status") != "completed" or
                   step.get("conclusion") not in ("success", "skipped") for step in job["steps"])):
        raise ValueError("selected producer job or one of its steps did not succeed")
    return run


def latest_default(client, head):
    runs = page(client, "actions/workflows/soc-netlist-ports.yml/runs?head_sha=" + head + "&per_page=100",
                "workflow_runs")
    if any(run.get("head_sha") != head for run in runs):
        raise ValueError("GitHub returned a different head for the selected workflow")
    if not runs:
        raise ProducerPending("no default producer exists for the requested head")
    # A later unsuccessful/running attempt must never fall back to earlier green.
    chosen = max(runs, key=lambda run: (run["created_at"], run["id"]))
    run = client.request(f"/repos/{client.repository}/actions/runs/{chosen['id']}")
    return validate_run(client, run, "default", head)


def artifact_for(client, run, kind, *, artifact_prefix=None):
    expected = f"{artifact_prefix or PRODUCERS[kind]['artifact']}-{run['id']}-{run['run_attempt']}"
    artifacts = page(client, f"actions/runs/{run['id']}/artifacts?per_page=100", "artifacts")
    found = [artifact for artifact in artifacts if artifact.get("name") == expected]
    if len(found) != 1:
        raise ValueError("missing or ambiguous artifact for the exact producer attempt")
    artifact = found[0]
    origin = artifact.get("workflow_run", {})
    if (type(artifact.get("id")) is not int or artifact["id"] <= 0
            or artifact.get("expired") is not False
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(artifact.get("digest")))
            or type(artifact.get("size_in_bytes")) is not int
            or not 0 < artifact["size_in_bytes"] <= MAX_ZIP
            or origin.get("id") != run["id"] or origin.get("head_sha") != run["head_sha"]
            or origin.get("head_repository_id") != run.get("head_repository", {}).get("id")):
        raise ValueError("expired, oversized, undigested, or foreign producer artifact")
    expiry = datetime.fromisoformat(artifact["expires_at"].replace("Z", "+00:00"))
    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
        raise ValueError("producer artifact retention has expired")
    return artifact


def check_archive(archive):
    seen, expanded = set(), 0
    if len(archive.infolist()) > 4096:
        raise ValueError("too many original archive members")
    for entry in archive.infolist():
        name = entry.filename
        path = PurePosixPath(name)
        if (name in seen or path.is_absolute() or ".." in path.parts or "\\" in name
                or path.as_posix() != name.rstrip("/") or not path.parts
                or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1):
            raise ValueError("unsafe or duplicate original archive member")
        seen.add(name)
        expanded += entry.file_size
        graph = path.name in ("netlist.json", "chip-boot-netlist.json", "optin-graph.json")
        limit = 1536 * 1024 * 1024 if graph else 32 * 1024 * 1024
        if entry.file_size > limit or expanded > MAX_EXPANDED:
            raise ValueError("original graph archive exceeds replay budget")


def unique_member(archive, basename):
    names = [name for name in archive.namelist() if PurePosixPath(name).name == basename]
    if len(names) != 1:
        raise ValueError("missing or ambiguous original archive member: " + basename)
    return names[0]


def receipt_from_archive(archive, run, artifact, kind, root=ROOT):
    producer = PRODUCERS[kind]
    graph = unique_member(archive, producer["graph"])
    parent = PurePosixPath(graph).parent
    def member(name):
        return str(parent / name)
    if archive.read(member("checkout-commit.txt")).decode().strip() != run["head_sha"]:
        raise ValueError("producer checkout differs from requested head")
    meta = json.loads(archive.read(graph + ".meta.json"))
    if (meta.get("profile") != producer["profile"] or meta.get("elaborated_top") != "soc_top"
            or meta.get("selected_simulation_top") != "full_chip_tb"
            or meta.get("hardware_only_elaboration") is not True
            or meta.get("parameter_scope") != "selected_simulation_instance"):
        raise ValueError("wrong profile, top, or unqualified simulation parameter scope")
    inputs = member("inputs") + "/"
    identity = json.loads(archive.read(inputs + "identity.json"))
    from test_identity import validate as validate_identity
    validate_identity(identity, target=producer["profile"], plan=json.loads(archive.read(inputs + "plan.json")))
    manifest_raw = archive.read(inputs + "selected-rtl-manifest.json")
    manifest = json.loads(manifest_raw)
    contract_raw = archive.read(member(producer["contract"]))
    contract = json.loads(contract_raw)
    if contract.get("schema_version") != 3:
        raise ValueError("current-head replay requires generated schema-3 bit contracts")
    patch = archive.read(member("exporter.patch"))
    patch_hash = sha(patch)
    if (patch != (root / "toolchains/patches/slang-netlist-port-coordinates.patch").read_bytes()
            or archive.read(member("exporter-patch.sha256")).decode().split()[0] != patch_hash):
        raise ValueError("archive exporter patch differs from selected checkout")
    exporter = archive.read(member("exporter-commit.txt")).decode().strip()
    if exporter != "6122956f4a6ace9986c69550d8e0ad3b7c1ead9d":
        raise ValueError("unrecognized source-built exporter revision")
    binaries = {}
    for line in archive.read(member("exporter-binaries.sha256")).decode().splitlines():
        digest, filename = line.split()
        name = {"slang-netlist": "netlist", "slang-report": "report"}.get(PurePosixPath(filename).name)
        if name is None or name in binaries or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("ambiguous exporter binary hash record")
        binaries[name] = digest
    if set(binaries) != {"netlist", "report"}:
        raise ValueError("missing source-built compiler binaries")
    result = {"profile": producer["profile"], "tested_head": run["head_sha"],
              "run_id": run["id"], "attempt": run["run_attempt"], "artifact_id": artifact["id"],
              "expires_at": artifact["expires_at"], "archive_sha256": artifact["digest"].split(":")[1],
              "graph_member": graph, "graph_sha256": meta["output_sha256"],
              "elaborated_top": meta["elaborated_top"], "simulation_top": meta["selected_simulation_top"],
              "filelist_sha256": meta["filelist_sha256"], "inputs_prefix": inputs,
              "input_identity_sha256": identity["identity_sha256"],
              "selected_rtl_manifest_sha256": sha(manifest_raw),
              "contract_member": member(producer["contract"]), "contract_sha256": sha(contract_raw),
              "witness_member": member(producer["witness"]),
              "source_review_member": member("source-review.json"),
              "exporter_commit": exporter, "exporter_patch_sha256": patch_hash,
              "exporter_binaries": binaries,
              "producer_job": producer["job"],
              "artifact_url": f"https://github.com/{run['repository']['full_name']}/actions/runs/{run['id']}/artifacts/{artifact['id']}"}
    if kind == "opt_in":
        result["dfi_inventory_member"] = member("dfi-inventory.json")
    return result, meta, manifest, contract, member("rtl-negatives") + "/"


def replay_producer(client, run, kind, workspace, root=ROOT):
    from publish_site import download_current_artifact
    from selected_negative_replay import replay_negative_archive
    artifact = artifact_for(client, run, kind)
    raw = download_current_artifact(client, artifact["id"])
    if len(raw) > MAX_ZIP or sha(raw) != artifact["digest"].split(":")[1]:
        raise ValueError("downloaded original archive digest or size mismatch")
    path = workspace / (kind + ".zip")
    path.write_bytes(raw)
    del raw
    with ZipFile(path) as archive:
        check_archive(archive)
        receipt, metadata, manifest, contract, prefix = receipt_from_archive(archive, run, artifact, kind, root)
    print("Replaying original " + kind + " graph and source identity", flush=True)
    receipt.update(historical_ports.replay(path, receipt, include_semantics=True, source_root=root))
    if not receipt["semantic_snapshot"]["parameter_selection"]["simulation_parameters_attested"]:
        raise ValueError("comparison cannot qualify standalone parameter defaults")
    print("Replaying actual " + kind + " RTL negatives", flush=True)
    with ZipFile(path) as archive:
        receipt["rtl_negative_replay"] = replay_negative_archive(
            archive, prefix, receipt, metadata, manifest, contract)
    path.unlink()
    return receipt


def collect_pair(client, head, own_run_id, own_attempt, output, *, root=ROOT, wait_seconds=1800):
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("comparison needs an exact Git commit")
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if checkout != head:
        raise ValueError("comparison checkout must equal requested producer head")
    if (output / "comparison-record.json").exists():
        raise ValueError("comparison output already contains a receipt; use a fresh directory")
    own = client.request(f"/repos/{client.repository}/actions/runs/{own_run_id}")
    validate_run(client, own, "opt_in", head, attempt=own_attempt, allow_running=True)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            default = latest_default(client, head)
            break
        except ProducerPending as exc:
            if time.monotonic() >= deadline:
                raise ValueError("same-head default producer was not ready before deadline") from exc
            print(str(exc), flush=True)
            time.sleep(min(30, max(0, deadline - time.monotonic())))
    with tempfile.TemporaryDirectory(prefix="selected-elaboration-") as tmp:
        record = {"schema_version": 1, "project": "xezim_soc_dv",
                  "qualification": {"evidence": "verified_same_head_ci_pair", "tested_head": head,
                                    "comparison_run_id": own_run_id, "comparison_attempt": own_attempt,
                                    "runtime_traffic_observed": False, "cdc_qualified": False}}
        for kind, run in (("default", default), ("opt_in", own)):
            record[kind] = replay_producer(client, run, kind, Path(tmp), root)
    # Do not publish an attempt that was superseded during a long graph replay.
    latest = latest_default(client, head)
    if (latest["id"], latest["run_attempt"]) != (default["id"], default["run_attempt"]):
        raise ValueError("default producer was superseded during replay")
    current = client.request(f"/repos/{client.repository}/actions/runs/{own_run_id}")
    validate_run(client, current, "opt_in", head, attempt=own_attempt, allow_running=True)
    validate_pair_record(record, head)
    from design_explorer import elaborated_variant_difference, elaborated_variant_markdown
    diff = elaborated_variant_difference(record["default"]["semantic_snapshot"], record["opt_in"]["semantic_snapshot"])
    output.mkdir(parents=True, exist_ok=True)
    for name, value in (("comparison-record.json", record), ("semantic-diff.json", diff)):
        (output / name).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    (output / "semantic-diff.md").write_text(elaborated_variant_markdown(diff))
    return record


def validate_pair_record(record, head=None):
    """Validate a compact replay receipt; archive authenticity is checked on collection."""
    from design_explorer import validate_elaborated_snapshot
    qualification = record.get("qualification", {})
    tested = qualification.get("tested_head")
    if (record.get("schema_version") != 1 or record.get("project") != "xezim_soc_dv"
            or qualification.get("evidence") != "verified_same_head_ci_pair"
            or not re.fullmatch(r"[0-9a-f]{40}", str(tested)) or (head is not None and tested != head)
            or qualification.get("runtime_traffic_observed") is not False
            or qualification.get("cdc_qualified") is not False):
        raise ValueError("invalid current comparison qualification or head")
    for kind, producer in PRODUCERS.items():
        receipt = record.get(kind, {})
        if (receipt.get("tested_head") != tested or receipt.get("profile") != producer["profile"]
                or receipt.get("producer_job") != producer["job"]
                or type(receipt.get("artifact_id")) is not int or receipt["artifact_id"] <= 0):
            raise ValueError("comparison mixes producer heads or selected variants")
        snapshot = validate_elaborated_snapshot(receipt.get("semantic_snapshot"), receipt)
        if (snapshot["parameter_selection"].get("scope") != "selected_simulation_instance"
                or snapshot["parameter_selection"].get("simulation_parameters_attested") is not True):
            raise ValueError("comparison mixes selected and standalone parameter scopes")
        if kind == "opt_in" and snapshot.get("dfi_boundary", {}).get("status") != "available":
            raise ValueError("combined comparison is missing selected DFI alias evidence")
        if snapshot.get("source_attachments", {}).get("status") != "available":
            raise ValueError("comparison is missing selected source attachment declarations")
        negative = receipt.get("rtl_negative_replay", {})
        compiler_context = snapshot["parameter_selection"]["source"].get("effective_compiler_context_sha256")
        expected_cases = ({"awready_disconnect", "rdata_bit_swap", "awid_truncation", "wrong_root_clock"}
                          if kind == "default" else {"cross_domain_clock"})
        cases = negative.get("cases", [])
        if (negative.get("evidence") != "replayed_actual_RTL_negative_exports"
                or not re.fullmatch(r"[0-9a-f]{64}", str(compiler_context))
                or negative.get("effective_compiler_context_sha256") != compiler_context
                or negative.get("profile") != producer["profile"]
                or negative.get("original_netlist_sha256") != receipt["graph_sha256"]
                or negative.get("original_contract_sha256") != receipt["contract_sha256"]
                or negative.get("cdc_qualified") is not False
                or negative.get("noc_routed_traffic_observed") is not False
                or negative.get("reverified_case_count") != len(expected_cases)
                or not isinstance(cases, list) or len(cases) != len(expected_cases)
                or any(not isinstance(case, dict) for case in cases)
                or {case.get("name") for case in cases} != expected_cases
                or set(negative.get("requested_cases", [])) != expected_cases):
            raise ValueError("missing original RTL negative replay for selected graph")
    if (qualification.get("comparison_run_id") != record["opt_in"]["run_id"]
            or qualification.get("comparison_attempt") != record["opt_in"]["attempt"]):
        raise ValueError("comparison receipt belongs to a different workflow attempt")
    return record


def publication_tree_binding(client, run, site_sha, merged_heads, cache):
    """A merged PR can supply this page only when its entire Git tree matches."""
    from publish_site import verified_merged_pr
    head = run.get("head_sha")
    if head != site_sha and verified_merged_pr(run, merged_heads) is None:
        return None
    for commit in (head, site_sha):
        if not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            raise ValueError("invalid published comparison commit")
        if commit not in cache:
            value = client.request(f"/repos/{client.repository}/commits/{commit}")
            if value.get("sha") != commit:
                raise ValueError("GitHub returned another published comparison commit")
            tree = value.get("commit", {}).get("tree", {}).get("sha")
            if not re.fullmatch(r"[0-9a-f]{40}", str(tree)):
                raise ValueError("missing authenticated Git tree")
            cache[commit] = tree
    if cache[head] != cache[site_sha]:
        return None
    return {"evidence": "same_complete_git_tree_as_published_commit", "tested_head": head,
            "published_commit": site_sha, "git_tree": cache[head]}


def validate_published_pair(record, site_sha):
    validate_pair_record(record)
    binding = record.get("publication", {})
    if (binding.get("evidence") != "same_complete_git_tree_as_published_commit"
            or binding.get("tested_head") != record["qualification"]["tested_head"]
            or binding.get("published_commit") != site_sha
            or not re.fullmatch(r"[0-9a-f]{40}", str(binding.get("git_tree")))):
        raise ValueError("comparison lacks authenticated published Git tree binding")
    return record


def collect_published_pair(client, site_sha):
    """Collect a compact successful replay; never execute PR artifact contents."""
    import io
    from publish_site import download_current_artifact, merged_main_pr_heads
    merged_heads = merged_main_pr_heads(client)
    tree_cache, candidates = {}, []
    # This small producer history is separate from simulation/traffic caches.
    # Truncated history may make the comparison unavailable, never current.
    for number in range(1, 4):
        listing = client.request(f"/repos/{client.repository}/actions/workflows/soc-netlist-optin.yml/runs?per_page=100&page={number}")
        runs = listing.get("workflow_runs", [])
        for run in runs:
            binding = publication_tree_binding(client, run, site_sha, merged_heads, tree_cache)
            if binding is not None:
                candidates.append((run, binding))
        if candidates or len(runs) < 100:
            break
    if not candidates:
        return None
    run, binding = max(candidates, key=lambda entry: (entry[0]["created_at"], entry[0]["id"]))
    run = client.request(f"/repos/{client.repository}/actions/runs/{run['id']}")
    validate_run(client, run, "opt_in", binding["tested_head"])
    artifact = artifact_for(client, run, "opt_in", artifact_prefix="selected-elaboration-comparison")
    if artifact["size_in_bytes"] > 64 * 1024 * 1024:
        raise ValueError("compact comparison artifact is oversized")
    raw = download_current_artifact(client, artifact["id"])
    if len(raw) > 64 * 1024 * 1024 or sha(raw) != artifact["digest"].split(":")[1]:
        raise ValueError("compact comparison archive digest mismatch")
    with ZipFile(io.BytesIO(raw)) as archive:
        check_archive(archive)
        record_member = unique_member(archive, "comparison-record.json")
        record = json.loads(archive.read(record_member))
        # These small capability samples retain their own evidence tiers and
        # never alter the selected hardware pair's values or deltas.
        from selected_diff_examples import verify_examples
        prefix = PurePosixPath(record_member).parent
        examples = json.loads(archive.read(str(prefix / "focused-review-examples.json")))
        record["focused_review_examples"] = verify_examples(
            examples, lambda member: archive.read(str(prefix / member)), expected_head=run["head_sha"])
    validate_pair_record(record, run["head_sha"])
    if (record["opt_in"]["run_id"], record["opt_in"]["attempt"]) != (run["id"], run["run_attempt"]):
        raise ValueError("compact comparison belongs to an older producer attempt")
    default = latest_default(client, run["head_sha"])
    if (record["default"]["run_id"], record["default"]["attempt"]) != (default["id"], default["run_attempt"]):
        raise ValueError("compact comparison default producer has been superseded")
    # This binding is freshly computed from authenticated GitHub commit trees,
    # not taken from the archived PR JSON or its generated HTML.
    record["publication"] = binding
    return validate_published_pair(record, site_sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--head", required=True)
    parser.add_argument("--run-id", type=int, default=os.environ.get("GITHUB_RUN_ID"))
    parser.add_argument("--attempt", type=int, default=os.environ.get("GITHUB_RUN_ATTEMPT"))
    parser.add_argument("--output", type=Path, default=ROOT / ".tools/selected-comparison")
    parser.add_argument("--wait-seconds", type=int, default=1800)
    args = parser.parse_args()
    if not args.repository or not args.run_id or not args.attempt or not 0 <= args.wait_seconds <= 3600:
        parser.error("repository, run and attempt are required; wait must be within 0..3600 seconds")
    from publish_site import GitHub
    client = GitHub(args.repository, os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    record = collect_pair(client, args.head, args.run_id, args.attempt, args.output, wait_seconds=args.wait_seconds)
    print(json.dumps(historical_ports.counts(record), sort_keys=True))


if __name__ == "__main__":
    main()
