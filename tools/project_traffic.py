"""Exercise selected project RTL with the common SuperNoC benchmark and monitors."""
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

import yaml
import axi_report
import fabric_benchmark
import fabric_report
import project_catalog
import project_compile
import sim_cocotb
from regress import Resolver, load_config, filelist_text

ROOT = Path(__file__).resolve().parents[1]


def ordering(soc, manifest):
    peripherals = {s["ip"]: s for s in soc["subsystems"] if s["type"] == "peripheral"}
    if not {"ethernet_queue_mac", "verilog_pcie"} <= peripherals.keys():
        return None
    sources = []
    for ip in ("ethernet_queue_mac", "verilog_pcie"):
        sub = peripherals[ip]
        master, = [m for m in manifest["masters"] if m["network"] == sub["name"] + "_local_data"
                   and m["endpoint"] == sub["data_initiator"] and m["plane"] == "data"]
        sources.append(master)
    regions = {r["name"]: int(str(r["base"]), 0) for r in soc["address_map"]["data"]}
    windows = []
    ddr = next(m["name"] for m in soc["memory_targets"] if m["kind"] == "ddr")
    for name in (ddr, soc["boot"]["primary"] + ".sram"):
        base = regions[name]
        target, = [s["name"] for s in manifest["slaves"] if s["plane"] == "data"
                   and any(r["base"] == base for r in s["regions"])]
        windows.append([base, target])
    return {"masters": [m["name"] for m in sources], "windows": windows,
            "monitors": [m["network"] + "." + m["endpoint"] for m in sources]}


def validate_ordering(spec, rows):
    if not spec:
        return
    for index, source in enumerate(spec["monitors"]):
        transactions = [r for r in rows if r["monitor"] == source and
                        r["phase"] == "Project direct links: same ID across destinations"]
        expected = [(op, address) for op in (["write", "read"] if index == 0 else ["read"])
                    for address, _ in spec["windows"]]
        if ([(r["operation"], int(r["address"], 0)) for r in transactions] != expected
                or any(r["status"] != "complete" or int(r["response"], 0) != 0
                       or int(r["axi_id"], 0) != 1 for r in transactions)
                or transactions[-2]["end_ps"] >= transactions[-1]["end_ps"]):
            raise ValueError("missing or misordered AXI ID 1 responses at " + source)


def structure(project, soc, out, manifest):
    noc = out/"noc/floonoc"
    inventory = json.loads((noc/"manifest.json").read_text())
    networks = fabric_report.prepare_networks(inventory, noc)
    knobs = yaml.safe_load((ROOT/"config/interface_contracts.yaml").read_text())
    ports = {}
    for target in soc["memory_targets"]:
        owner, endpoint = target["name"].split(".")
        slave, = [s for s in manifest["slaves"] if s["endpoint"] == "target_crossbar"
                  and s["network"].startswith(owner + "_")]
        ports[f"{owner}.memory_data.{endpoint}_out"] = dict(
            knobs["defaults"]["axi4"], data_bits=slave["data_width"],
            addr_bits=slave["addr_width"], id_bits=slave["id_width"])
    report = fabric_report.build(soc, knobs, inventory, networks, manifest, manifest, ports)
    report.update(project_id=project["id"], scope="connected_noc",
                  source_of_truth=[project["config"], "config/interface_contracts.yaml",
                                   "noc/floonoc/manifest.json", "supernoc/manifest.json"])
    return report


def main(pid):
    project, = [p for p in project_catalog.projects(ROOT) if p["id"] == pid]
    if project["qualification"] == "generated_default":
        print("Covered by the default SuperNoC regression")
        return
    chip, selected = project_compile.selected(pid)
    compiled = json.loads((chip/"compile-result.json").read_text())
    if (compiled["compile_status"] != "cpp_build_passed"
            or selected["filelist_sha256"] != compiled["filelist_sha256"]):
        raise ValueError("selected project compile mismatch")
    out = chip.parent
    tb = out/"supernoc"
    noc = out/"noc/floonoc"
    networks = json.loads((noc/"manifest.json").read_text())["networks"]
    sources, includes, defines = Resolver(load_config(ROOT/"config/regression.yaml")).sources(
        {"sources": "noc"})
    for key in ("package", "top"):
        sources.extend(str(noc/v[key]) for _, v in sorted(networks.items()))
    sources.extend(str(tb/name) for name in ("soc_noc.sv", "supernoc_tb.sv"))
    folder = out/"traffic"
    folder.mkdir()
    (folder/"sources.f").write_text(filelist_text(sources, includes, defines))
    manifest = json.loads((tb/"manifest.json").read_text())
    soc = yaml.safe_load((ROOT/project["config"]).read_text())
    report = structure(project, soc, out, manifest)
    plan = {
        "target": "supernoc-latency", "project_id": pid, "engine": "cocotb-verilator",
        "top": "supernoc_tb", "module": "test_latency", "test_dir": "dv/supernoc",
        "sources": sources, "includes": includes, "defines": defines,
        "build": str(ROOT/".tools/project-obj"/pid), "stage": "simulate",
        "seed": secrets.randbits(31) or 1, "args": [], "results_xml": str(folder/"results.xml"),
        "ordering": ordering(soc, manifest),
        "report": {"fabric_scope": "connected_noc",
                   "context": pid + " selected FlooNoC RTL with AXI agents and sparse targets. "
                              "No GMII, PCIe TLP or DDR controller qualification.",
                   "axi": {"scope": "u_noc", "clock": "clk_i", "reset": "rst_ni",
                           "catalog": str(tb/"axi_monitors.json"), "actors": str(tb/"manifest.json"),
                           "max_events": 500000, "required_complete": True}}}
    path = folder/"plan.json"
    path.write_text(json.dumps(plan, indent=2))
    os.environ["SOC_RUN_PLAN"] = str(path)
    sim_cocotb.main(str(path))
    summary = axi_report.write_report(folder, plan, {"passed": True})
    capture = folder/"axi-transactions.json"
    data = json.loads(capture.read_text())
    expected = json.loads((folder/"fabric-benchmark-plan.json").read_text())
    validate_ordering(plan["ordering"], data["sections"]["axi"]["transactions"])
    if summary["issues"]:
        raise ValueError(summary)
    print(pid, summary, plan["ordering"], flush=True)
    smoke = ROOT/".tools/project-smoke"/pid
    receipt = json.loads((smoke/"boot-result.json").read_text())
    if receipt["tested_sha"] != data["run"]["commit"]:
        raise ValueError("capture source mismatch")
    data["run"]["project_id"] = pid
    (smoke/capture.name).write_text(json.dumps(data, separators=(",", ":")))
    structure_json = json.dumps(report, separators=(",", ":"))
    proof = fabric_benchmark.validate_files(folder)
    entry = dict(axi=True, passed=True, target=plan["target"], simulator="verilator",
                 path="report.html", assets=[capture.name], fabric_scope="connected_noc",
                 source_sha=receipt["tested_sha"])
    fabric_report.attach_one_beat_observations(report, [entry], folder, entry["source_sha"])
    for route in report["routes"]:
        measured = {o["operation"] for o in route["one_beat_stage_observations"]}
        if measured != ({"read", "write"} if route["access"] == "RW" else {"read"}):
            raise ValueError("missing AXI stage evidence " + route["id"])
    print(report["latency_table"]["evidence_coverage"], proof)
    record = {key: receipt[key] for key in (
        "project_id", "tested_sha", "source_config_sha256", "filelist_sha256",
        "workflow_run_id", "workflow_attempt")}
    record.update(capture_sha256=hashlib.sha256((smoke/capture.name).read_bytes()).hexdigest(),
                  benchmark=expected, proof=proof, fabric=json.loads(structure_json), ordering=plan["ordering"])
    (smoke/"traffic-result.json").write_text(json.dumps(record, separators=(",", ":")))
    # Exercise the real publication boundary before the CI artifact leaves the job.
    import project_boot_evidence as evidence
    import publish_site
    workflow = dict(id=int(receipt["workflow_run_id"]), run_attempt=int(receipt["workflow_attempt"]),
                    status="completed", conclusion="success")
    artifact = f'project-boot-{pid}-{workflow["id"]}-{workflow["run_attempt"]}'
    evidence.validate(smoke, project, workflow, artifact)
    size = sum((smoke/name).stat().st_size for name in evidence.FILES)
    if size > 32 * 1024**2:
        raise ValueError("Pages evidence exceeds expanded archive limit")
    print("Validated Pages capture bytes", size)
    preview = ROOT/".tools/project-preview"/pid
    (preview/"data").mkdir(parents=True, exist_ok=True)
    import shutil
    for name in evidence.TRAFFIC:
        (preview/"boot").mkdir(exist_ok=True)
        shutil.copyfile(smoke/name, preview/"boot"/name)
    boot = dict(traffic="boot", tested_sha=receipt["tested_sha"], run_url="", run_id=workflow["id"],
                attempt=workflow["run_attempt"], recorded_at="", workflow_conclusion="success")
    _, fabric_html, runs_html = publish_site.project_traffic_views(
        preview, project, boot, os.environ["GITHUB_REPOSITORY"], receipt["tested_sha"])
    if 'id="fabric-data"' not in fabric_html or 'id="site-data"' not in runs_html:
        raise ValueError("missing selected project viewers")


if __name__ == "__main__":
    main(sys.argv[1])
