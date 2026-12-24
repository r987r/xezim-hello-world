"""Exercise selected project RTL with the common SuperNoC benchmark and monitors."""
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

import yaml
import axi_report
import fabric_benchmark
import project_catalog
import project_compile
import sim_cocotb
from regress import Resolver, load_config, filelist_text

ROOT = Path(__file__).resolve().parents[1]


def ordering(soc, manifest):
    endpoints = {m["endpoint"]: m["name"] for m in manifest["masters"]
                 if m["plane"] == "data"}
    if not {"packet_dma", "host"} <= endpoints.keys():
        return None
    regions = {r["name"]: int(str(r["base"]), 0) for r in soc["address_map"]["data"]}
    windows = []
    for name in ("memory0.ddr0", "compute0.sram"):
        base = regions[name]
        target, = [s["name"] for s in manifest["slaves"] if s["plane"] == "data"
                   and any(r["base"] == base for r in s["regions"])]
        windows.append([base, target])
    return {"masters": [endpoints["packet_dma"], endpoints["host"]], "windows": windows}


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
    fabric_benchmark.validate(data, expected)
    if summary["issues"]:
        raise ValueError(summary)
    print(pid, summary, plan["ordering"], flush=True)
    smoke = ROOT/".tools/project-smoke"/pid
    receipt = json.loads((smoke/"boot-result.json").read_text())
    if receipt["tested_sha"] != data["run"]["commit"]:
        raise ValueError("capture source mismatch")
    data["run"]["project_id"] = pid
    (smoke/capture.name).write_text(json.dumps(data, separators=(",", ":")))
    shutil.copyfile(folder/"fabric-benchmark-plan.json", smoke/"fabric-benchmark-plan.json")


if __name__ == "__main__":
    main(sys.argv[1])
