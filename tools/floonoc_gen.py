#!/usr/bin/env python3
"""Generate *actual upstream FlooGen RTL* for all SoC NoC instances.

Source of truth: config/soc.yaml + config/interface_contracts.yaml.
Do not duplicate hand-authored FlooGen YAML; it is materialized alongside
each generated NoC's SystemVerilog. Third-party FlooNoC/AXI/common_cells
implementation RTL stays in immutable, pinned upstream checkouts.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import subprocess
import sys

import yaml
from noc_plan import NoCGenerationError, profiles
from soc_ir import compile_build_ir, load_source_locks, validate_build_ir

ROOT = Path(__file__).resolve().parents[1]
FLOO_COMMIT = yaml.safe_load((ROOT / "config/ip.lock.yaml").read_text())["third_party"]["floonoc"]["commit"]


def native_bindings(top, params):
    """Only replace the upstream *chimney parameter expression*.

    No router, routing algorithm or AXI module is rewritten. Drift in the
    upstream FlooGen generated template fails closed, avoiding silent knobs.
    """
    search = ".ChimneyCfg(set_ports(ChimneyDefaultCfg,"
    count = top.count(search)
    if count == 0 or "floo_axi_chimney" not in top:
        raise NoCGenerationError("FlooGen output changed: chimney override anchor missing")
    fields = [
        f"    c.MaxTxns = {params['MaxTxns']};",
        f"    c.MaxUniqueIds = {params['MaxUniqueIds']};",
        f"    c.MaxTxnsPerId = {params['MaxTxnsPerId']};",
        f"    c.BRoBType = {params['BRoBType']};",
        f"    c.BRoBSize = {params['BRoBSize']};",
        f"    c.RRoBType = {params['RRoBType']};",
        f"    c.RRoBSize = {params['RRoBSize']};",
    ]
    body = ("\n  // Derived from config/interface_contracts.yaml. Upstream chimney RTL unchanged.\n"
            "  function automatic chimney_cfg_t xezim_chimney_cfg();\n"
            "    chimney_cfg_t c;\n"
            "    c = ChimneyDefaultCfg;\n" + "\n".join(fields) +
            "\n    return c;\n  endfunction\n")
    at = top.index(");") + 2
    # In FlooGen's structural top, this is the first module-port close.
    result = top[:at] + body + top[at:]
    replacement = (
        f".AtopSupport(1'b{1 if params['AtopSupport'] else 0}),\n"
        f"    .MaxAtomicTxns({params['MaxAtomicTxns']}),\n"
        "    .ChimneyCfg(set_ports(xezim_chimney_cfg(),"
    )
    result = result.replace(search, replacement)
    # Upstream floo_pkg::set_ports(cfg, en_sbr, en_mgr) declares
    # manager_port=0 for target-only NIs. floo_axi_chimney asserts
    # NoMgrPortRobType if either RoB is enabled on such a port.
    # Keep the configured RoBs on initiator NIs, but use NoRoB on
    # target-only NIs. No custom router, AXI BFM, or upstream patch.
    role_target = ".ChimneyCfg(set_ports(xezim_chimney_cfg(), 1'b1, 1'b0))"
    role_source = ".ChimneyCfg(set_ports(xezim_chimney_cfg(), 1'b0, 1'b1))"
    target_count = result.count(role_target)
    source_count = result.count(role_source)
    if source_count + target_count != count:
        raise NoCGenerationError(
            "FlooGen NI port roles changed: expected sbr-only or mgr-only chimney")
    if target_count:
        role_body = (
            "\n  // EnMgrPort=0: upstream NoMgrPortRobType requires NoRoB.\n"
            "  function automatic chimney_cfg_t xezim_chimney_cfg_no_mgr();\n"
            "    chimney_cfg_t c;\n"
            "    c = xezim_chimney_cfg();\n"
            "    c.BRoBType = NoRoB;\n"
            "    c.RRoBType = NoRoB;\n"
            "    return c;\n"
            "  endfunction\n"
        )
        # Append the target-only cfg function after the shared function.
        tail = "    return c;\n  endfunction\n"
        if result.count(tail) != 1:
            raise NoCGenerationError("generated native config function anchor changed")
        result = result.replace(tail, tail + role_body, 1)
        result = result.replace(
            role_target,
            ".ChimneyCfg(set_ports(xezim_chimney_cfg_no_mgr(), 1'b1, 1'b0))"
        )
    if (result.count(".ChimneyCfg(set_ports(xezim_chimney_cfg(),") != source_count or
            result.count(".ChimneyCfg(set_ports(xezim_chimney_cfg_no_mgr(),") != target_count or
            result.count(".AtopSupport(1'b0)") != count or
            result.count(".MaxAtomicTxns(0)") != count):
        raise NoCGenerationError("not every chimney received role-correct native knobs")
    return result, count


def generate_all(soc, knobs, out, floogen_bin="floogen", *, build_ir=None):
    plan = (compile_build_ir(soc, knobs) if build_ir is None else
            validate_build_ir(build_ir, soc=soc, knobs=knobs))
    if plan["source_locks"] != load_source_locks():
        raise NoCGenerationError("hardware build source locks differ from current checkout")
    designs = plan["noc_profiles"]
    index = {"generator": "upstream FlooGen", "generator_commit": FLOO_COMMIT,
             "verification": {"generation_is_not_verification": True,
                              "routed_axi_command": "make dv-supernoc",
                              "xezim_compile_command": "python3 tools/regress.py compatibility"},
             "networks": {}}
    for name, item in sorted(designs.items()):
        root = out / item["path"]
        root.mkdir(parents=True, exist_ok=True)
        cfg_path = root / "floogen.yaml"
        cfg_path.write_text(yaml.safe_dump(item["config"], sort_keys=False))
        cmd = [floogen_bin, "rtl", "-c", str(cfg_path), "-o", str(root), "--no-format"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode:
            raise NoCGenerationError(f"upstream FlooGen failed for {name}: {proc.stderr[-4000:]}")
        base = "floo_xezim_" + name + "_noc"
        pkg = root / (base + "_pkg.sv")
        top = root / (base + ".sv")
        if not pkg.is_file() or not top.is_file():
            raise NoCGenerationError(f"upstream FlooGen missing actual RTL files for {name}")
        rtl = top.read_text()
        if "floo_axi_router" not in rtl or "floo_axi_chimney" not in rtl:
            raise NoCGenerationError(f"missing actual routers/network interfaces: {name}")
        rtl, num_nis = native_bindings(rtl, item["native_parameters"])
        # Annotate only our generated copies: upstream FlooGen is pinned and immutable.
        # A new upstream timescale policy must be reviewed rather than doubled.
        for artifact, body in ((top, rtl), (pkg, pkg.read_text())):
            if re.search(r"(?m)^\s*`timescale\b", body):
                raise NoCGenerationError(f"upstream FlooGen time scale changed: {artifact.name}")
            artifact.write_text("`timescale 1ns/1ps\n" + body)
        index["networks"][name] = {
            "subdirectory": item["path"], "plane": item["plane"],
            "top_module": base, "top": top.relative_to(out).as_posix(),
            "package": pkg.relative_to(out).as_posix(),
            "config": cfg_path.relative_to(out).as_posix(),
            "routers": math.prod(item["config"]["routers"][0]["array"]),
            "endpoint_count": len(item["config"]["endpoints"]),
            "network_interfaces_with_native_knobs": num_nis,
            "native_parameters": item["native_parameters"],
            "status": "real_upstream_structural_RTL",
        }
    (out / "manifest.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
    return index


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config/soc.yaml")
    parser.add_argument("--knobs", type=Path, default=ROOT / "config/interface_contracts.yaml")
    parser.add_argument("--out", type=Path, default=ROOT / "gen/noc/floonoc")
    parser.add_argument("--floogen-bin", default="floogen")
    args = parser.parse_args()
    try:
        soc = yaml.safe_load(args.config.read_text())
        knobs = yaml.safe_load(args.knobs.read_text())
        index = generate_all(soc, knobs, args.out, args.floogen_bin)
        print(f"PASS upstream FlooGen: {len(index['networks'])} networks, "
              f"{sum(n['routers'] for n in index['networks'].values())} router instances")
    except (NoCGenerationError, FileNotFoundError, KeyError, ValueError) as exc:
        print(f"FlooGen integration error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
