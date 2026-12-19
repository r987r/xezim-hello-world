#!/usr/bin/env python3
"""Resolve current subsystem implementations, source contributions and bindings.

The full-chip generator consumes these bindings before writing its existing RTL
templates. Compiled-port and runtime qualification remain independent evidence.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import re

import yaml

from soc_ir import compile_ir, encoded, digest
from subsystem_plugin_contract import Implementation, Port, Registry, SubsystemContract

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1
KNOWN = frozenset(("compute", "memory", "peripheral"))
IDENT = re.compile(r"^[a-z][a-z0-9_]*$")

IMPLEMENTATIONS = (
    Implementation("picorv32", "compute", "picorv32_cpu", "picorv32_cpu_adapter",
                   ("rtl/adapters/picorv32_cpu_adapter.sv",), ("picorv32",),
                   native_bus="axi4_lite", native_adapter="picorv32_axi"),
    Implementation("serv", "compute", "serv_cpu", "serv_cpu_adapter",
                   ("rtl/adapters/serv_cpu_adapter.sv",
                    "rtl/adapters/serv_axi_lite_adapter.sv"), ("serv", "wb2axip"),
                   native_bus="wishbone", native_adapter="serv_wishbone"),
    Implementation("pulp_idma", "compute", "pulp_idma", "soc_idma_engine",
                   ("rtl/adapters/soc_idma_engine.sv",), ("pulp_idma", "pulp_apb")),
    Implementation("verilog_pcie", "peripheral", "pcie_host", "pcie_axi_master",
                   (), ("verilog_pcie",)),
    Implementation("ethernet_queue_mac", "peripheral", "ethernet_queue", "ethernet0_axi_mvp",
                   tuple("rtl/io/ethernet0/" + name for name in (
                       "ethernet0_axi_mvp.sv", "ethernet0_mvp.v", "ethernet0_rx_mvp.v",
                       "ethernet0_tx_mvp.v", "ethernet0_rx_gmii_stager.v",
                       "ethernet0_mac_gmii.v", "ethernet_rx_frame_stager.v",
                       "ethernet_rx_queue_engine.v", "ethernet_queue_ctrl.sv",
                       "ethernet_rx_desc_fetch.v", "ethernet_rx_dma.v",
                       "ethernet_tx_dma.v", "ethernet_cq_axi_writer.v",
                       "ethernet_queue_axi_regs.sv")),
                   ("verilog_ethernet", "verilog_axi_dma")),
    Implementation("axi_ram", "memory", "axi_sram", "axi_sram_target",
                   ("rtl/adapters/axi_sram_target.sv",), ("pulp_axi", "tech_cells_generic")),
    Implementation("litedram_sim", "memory", "litedram", "ddr_litedram_fullchip_target",
                   ("rtl/memory/ddr4/soc_fullchip_target.sv",), ("litedram",)),
)


class CompositionError(ValueError):
    pass


def registry(data_bits: int, config_bits: int) -> Registry:
    """One reusable contract per *type*, not per instance name."""
    for name, width in (("data", data_bits), ("config", config_bits)):
        if type(width) is not int or not 1 <= width <= 1024:
            raise CompositionError("invalid typed " + name + " bus width")

    def port(name: str, protocol: str, direction: str, role: str, width: int) -> Port:
        return Port(name, protocol, direction, role, width, "soc")

    fabric = Registry()
    fabric.register(SubsystemContract(
        "compute", ("soc",), (
            port("data_master", "axi4", "output", "initiator", data_bits),
            port("data_target", "axi4", "input", "target", data_bits),
            port("config_master", "axi4_lite", "output", "initiator", config_bits),
            port("config_target", "axi4_lite", "input", "target", config_bits),
        ), "full_chip_gen"))
    fabric.register(SubsystemContract(
        "memory", ("soc",), (
            port("data_target", "axi4", "input", "target", data_bits),
            port("config_target", "axi4_lite", "input", "target", config_bits),
        ), "full_chip_gen"))
    fabric.register(SubsystemContract(
        "peripheral", ("soc",), (
            port("data_master", "axi4", "output", "initiator", data_bits),
            port("data_target", "axi4", "input", "target", data_bits),
            port("config_master", "axi4_lite", "output", "initiator", config_bits),
            port("config_target", "axi4_lite", "input", "target", config_bits),
        ), "full_chip_gen"))
    for contract in IMPLEMENTATIONS:
        fabric.register_implementation(contract)
    return fabric


def implementation(name: str) -> Implementation:
    """Return the same source/emitter descriptor used by chip composition."""
    return registry(64, 32).implementation(name)


def resolve_components(soc: dict, noc_manifest: dict, *, build_ir=None,
                       pcie_host_mode=False, ethernet_mode=False,
                       real_ddr_mode=False, pcie_outbound_mode=False) -> dict:
    """Bind the currently supported component implementations to one NoC plan.

    Mode arguments are the existing compatibility boundary, not a new catalog.
    One active PCIe and Ethernet attachment retain their existing top-pin ABI.
    Every returned endpoint is derived from the resolved plan and checked against
    the generated NoC manifest before any full-chip output is written.
    """
    from soc_ir import compile_build_ir, emitter_config, validate_build_ir

    if build_ir is None:
        knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())
        build_ir = compile_build_ir(soc, knobs)
    plan = validate_build_ir(build_ir)
    expected = emitter_config(plan["source_ir"])
    if pcie_host_mode and expected["boot"]["flash_slot_stride"] == 256:
        expected["boot"]["flash_slot_stride"] = 512
    if soc != expected:
        raise CompositionError("component configuration differs from resolved NoC plan")
    if soc["buses"]["data"] != {
            "protocol": "axi4", "addr_bits": 64, "data_bits": 64, "id_bits": 4}:
        raise CompositionError("full-chip CPU adapters require the selected 64-bit AXI4 / 4-bit input-ID contract")
    if soc["buses"]["config"] != {
            "protocol": "axi4_lite", "addr_bits": 32, "data_bits": 32}:
        raise CompositionError("full-chip config adapters require 32-bit AXI4-Lite")
    fabric = registry(64, 32)
    declared = {}
    for row in plan["noc_ports"]:
        if not row["exposed"]:
            continue
        if (row["protocol"] != "axi4" or row["clock"] != "soc"
                or row["reset"] != "soc"):
            raise CompositionError("unsupported NoC port protocol/clock/reset binding")
        incoming = row["direction"] == "input"
        if row["role"] != ("target" if incoming else "initiator"):
            raise CompositionError("NoC request role/direction mismatch")
        name = ("m_" if incoming else "s_") + row["network"] + "_" + row["endpoint"]
        if name in declared:
            raise CompositionError("duplicate NoC endpoint owner")
        declared[name] = (row, {
            "name": name, "network": row["network"], "endpoint": row["endpoint"],
            "plane": row["plane"], "addr_width": row["addr_width"],
            "data_width": row["data_width"], "id_width": row["id_width"],
            "regions": copy.deepcopy(plan["noc_routes"][row["id"]] if incoming else row["regions"]),
        })
    resolved = {"masters": [], "slaves": []}
    seen = set()
    for group in resolved:
        for old in noc_manifest[group]:
            name = old["name"]
            if name in seen or name not in declared:
                raise CompositionError("duplicate or foreign generated NoC endpoint")
            row, bound = declared[name]
            if ((group == "masters") != (row["direction"] == "input") or old != bound):
                raise CompositionError(f"{name}: generated NoC port/route differs from resolved plan")
            resolved[group].append(bound)
            seen.add(name)
    if seen != set(declared):
        raise CompositionError("generated NoC manifest is missing required ports")

    owners, bindings = {}, []
    def bind(owner, network, endpoint, direction):
        name = ("m_" if direction == "output" else "s_") + network + "_" + endpoint
        if name not in declared:
            raise CompositionError(f"{owner}: missing required NoC endpoint {name}")
        if name in owners:
            raise CompositionError(f"{name}: multiple component drivers/owners")
        row, port = declared[name]
        geometry = dict(addr_width=row["addr_width"], id_width=row["id_width"],
                        user_width=row["user_width"], reset="soc")
        component = Port("component", row["logical_protocol"], direction,
                         "initiator" if direction == "output" else "target",
                         row["data_width"], "soc", **geometry)
        noc = Port("noc", row["logical_protocol"], row["direction"], row["role"],
                   row["data_width"], row["clock"], **geometry)
        fabric.check_ports(component, noc) if direction == "output" else fabric.check_ports(noc, component)
        owners[name] = owner
        bindings.append({"owner": owner, "endpoint": row["id"], "port": name})
        return port

    addresses = {plane: {r["name"]: r for r in rows}
                 for plane, rows in soc["address_map"].items()}
    def aperture(plane, name):
        if name not in addresses[plane]:
            raise CompositionError(f"missing {plane} aperture {name}")
        return addresses[plane][name]

    computes, peripherals, memories = [], [], []
    for spec in soc["subsystems"]:
        name, kind = spec["name"], spec["type"]
        fabric.resolve(kind)
        if spec.get("clock_domain", "soc") != "soc":
            raise CompositionError(f"{name}: unsupported clock domain without CDC adapter")
        if kind == "compute":
            cpu = fabric.implementation(spec["cpu"]["ip"])
            dma = fabric.implementation(soc["subsystem_types"][kind]["dma"])
            if cpu.emitter not in ("picorv32_cpu", "serv_cpu") or dma.emitter != "pulp_idma":
                raise CompositionError("unsupported compute implementation")
            if (spec["cpu"].get("bus"), spec["cpu"].get("adapter")) != (cpu.native_bus, cpu.native_adapter):
                raise CompositionError(f"{name}: CPU native bus/adapter differs from registered implementation")
            computes.append({"name": name, "cpu": cpu.name, "dma": dma.name, "ports": {
                "data": bind(name, name + "_local_data", "cpu", "output"),
                "config": bind(name, name + "_local_config", "cpu", "output"),
                "dma": bind(name, name + "_local_data", "dma", "output"),
                "dma_regs": bind(name, name + "_local_config", "dma_regs", "input"),
                "sram": bind(name, name + "_local_data", "sram", "input"),
            }})
        elif kind == "peripheral":
            ip = fabric.implementation(spec["ip"])
            if ip.kind != kind:
                raise CompositionError(f"{name}: implementation/subsystem kind mismatch")
            active = (pcie_host_mode if ip.emitter == "pcie_host" else ethernet_mode)
            pcie = active and ip.emitter == "pcie_host"
            eth = active and ip.emitter == "ethernet_queue"
            metadata = {
                "name": name, "ip": ip.name,
                "local_data_noc": name + "_local_data", "local_config_noc": name + "_local_config",
                "rtl_attachment": "live_pcie_tlp_axi_bridge" if pcie else
                                  "live_ethernet_gmii_queue_axi_mvp" if eth else "reserved_idle",
                **({"rtl_module": ip.rtl_module, "rtl_instance": "u_bridge",
                    **({"csr_module": "pcie_requester_axi_regs", "csr_instance": "u_pcie_requester_csrs"}
                       if pcie_outbound_mode else {})} if pcie else
                   {"rtl_module": ip.rtl_module, "rtl_instance": "u_ethernet_mvp",
                    "csr_module": "ethernet_queue_axi_regs", "csr_instance": "u_ethernet_queue_regs"}
                   if eth else {}),
                "csr_attachment": "live_pcie_requester_axi4_lite" if pcie and pcie_outbound_mode else
                                  "live_ethernet_queue_axi4_lite" if eth else "explicit_axi_error",
            }
            peripherals.append({"name": name, "implementation": ip.name, "active": active,
                "metadata": metadata, "config": copy.deepcopy(spec), "ports": {
                    "data": bind(name, name + "_local_data", spec["data_initiator"], "output"),
                    "management": bind(name, name + "_local_config", spec["config_initiator"], "output"),
                    "sram": bind(name, name + "_local_data", "sram", "input"),
                    "config": bind(name, name + "_local_config", "controller_regs", "input"),
                }, "sram_aperture": aperture("data", name + ".sram"),
                "csr_aperture": aperture("config", name + ".ctrl")})
        else:
            memories.append({"name": name, "ports": {
                "data": bind(name, name + "_local_data", "target_crossbar", "input"),
                "config": bind(name, name + "_local_config", "controller_regs", "input"),
            }})
            if soc["networks"].get("direct_data"):
                memories[-1]["ports"]["reserved_dma"] = bind(
                    name, name + "_local_data", "memory_dma", "output")
    for key, enabled, message in (
            ("verilog_pcie", pcie_host_mode, "PCIe host mode requires exactly one PCIe subsystem"),
            ("ethernet_queue_mac", ethernet_mode, "Ethernet mode requires one configured Ethernet queue MAC")):
        if enabled and len([p for p in peripherals if p["implementation"] == key]) != 1:
            raise CompositionError(message)
    if len(memories) != 1:
        raise CompositionError("current full-chip memory crossbar requires one memory subsystem")
    targets = []
    for target in soc["memory_targets"]:
        backend = fabric.implementation(target["simulation"]["backend"])
        if backend.kind != "memory":
            raise CompositionError("memory target requires a memory implementation")
        if (backend.emitter == "litedram") != (real_ddr_mode and target["name"] == "memory0.ddr0"):
            raise CompositionError("memory simulation backend differs from selected full-chip implementation")
        targets.append({"name": target["name"], "implementation": backend.name,
                        "config": copy.deepcopy(target),
                        "aperture": aperture("data", target["name"]),
                        "ports": memories[0]["ports"]})
    if real_ddr_mode:
        live_ddr = [target for target in targets if target["implementation"] == "litedram_sim"]
        if (len(live_ddr) != 1 or live_ddr[0]["name"] != "memory0.ddr0"
                or live_ddr[0]["config"]["kind"] != "ddr"
                or live_ddr[0]["config"]["controller"] != "litedram"):
            raise CompositionError("real DDR requires exactly one supported memory0.ddr0 LiteDRAM target")
    if ethernet_mode:
        eth = next(p for p in peripherals if p["implementation"] == "ethernet_queue_mac")
        if soc["boot"]["simulation_sram_bytes"] < 0x4000:
            raise CompositionError("Ethernet needs at least 16 KiB of modeled SRAM")
        ddr = aperture("data", "memory0.ddr0")
        if 1 << soc["verification"]["memory"]["model_address_bits"] > int(ddr["size"], 0):
            raise CompositionError("modeled DDR backing exceeds configured DDR window")
        eth["alternate_aperture"] = ddr
    primary = soc["boot"]["primary"]
    for plane, endpoint in (("data", "boot_rom"), ("data", "boot_flash"), ("config", "reset_ctrl")):
        if not (endpoint == "reset_ctrl" and len(computes) == 1):
            bind("boot", primary + "_local_" + plane, endpoint, "input")
    if set(owners) != set(declared):
        raise CompositionError("NoC endpoint has no registered component owner")
    config_base = min(int(r["base"], 0) for r in addresses["config"].values())
    config_end = max(int(r["base"], 0) + int(r["size"], 0) for r in addresses["config"].values())
    for row in addresses["data"].values():
        if int(row["base"], 0) < config_end and int(row["base"], 0) + int(row["size"], 0) > config_base:
            raise CompositionError("CPU config address classification overlaps a data aperture")
    return {"schema_version": 1, "project": soc["name"],
            "build_ir_sha256": plan["build_ir_sha256"], **resolved,
            "computes": computes, "peripherals": peripherals, "memory_targets": targets,
            "bindings": bindings, "evidence": "resolved_source_bindings_not_compiled_pin_proof"}


def compose(soc: dict, ir: dict, *, locks: dict[str, str] | None = None) -> dict:
    """Validate instance contracts against the current normalized SoC graph."""
    if (not isinstance(soc, dict) or not isinstance(ir, dict)
            or ir.get("schema_version") != 1
            or ir.get("project") != soc.get("name")):
        raise CompositionError("foreign SoC IR / source project")
    if not isinstance(ir.get("subsystems"), list) or not ir.get("ir_sha256"):
        raise CompositionError("invalid source IR")
    subsystems = ir["subsystems"]
    if subsystems != sorted(soc["subsystems"], key=lambda v: v["name"]):
        raise CompositionError("IR instance inventory does not match source SoC")
    if any(row.get("type") not in KNOWN for row in subsystems):
        raise CompositionError("unsupported subsystem type requires registered emitter")
    data_width = ir["buses"]["data"]["data_bits"]
    config_width = ir["buses"]["config"]["data_bits"]
    contracts = registry(data_width, config_width)
    topology_ids = {inst["id"] for inst in ir["instances"]}
    addresses = {row["plane"] + ":" + row["name"]: row for row in ir["address_map"]}
    all_ports = {}
    instance_metadata = []
    for spec in subsystems:
        name, kind = spec["name"], spec["type"]
        if not IDENT.fullmatch(name):
            raise CompositionError("unsupported instance name syntax")
        if (not any(inst == name or inst.startswith(name + "_")
                    or inst.startswith(name + ".") for inst in topology_ids)):
            raise CompositionError(f"{name}: no corresponding generated source topology")
        domain = spec.get("clock_domain", "soc")
        if domain != "soc":
            # No implicit CDC: a clock-changing capability requires explicit
            # adapter/physical proof before the generator can accept it.
            raise CompositionError(f"{name}: unsupported clock domain without CDC adapter")
        template = contracts.resolve(kind)
        if kind == "compute":
            cpu = spec.get("cpu")
            if not isinstance(cpu, dict) or not cpu.get("ip"):
                raise CompositionError("compute instance requires real CPU IP declaration")
            contracts.implementation(cpu["ip"])
            contracts.implementation(soc["subsystem_types"]["compute"]["dma"])
            implementation = {"cpu": cpu["ip"],
                              "dma": soc["subsystem_types"]["compute"]["dma"]}
        elif kind == "memory":
            targets = [row for row in ir["memory_targets"]
                       if row["name"].startswith(name + ".")]
            if not targets:
                raise CompositionError("memory instance requires registered memory targets")
            for target in targets:
                contracts.implementation(target["simulation"]["backend"])
            implementation = {"targets": [
                {"name": row["name"], "controller_profile": row["controller"],
                 "simulation_backend": row["simulation"]["backend"]}
                for row in targets]}
        else:
            ip = spec.get("ip")
            if not isinstance(ip, str) or not ip:
                raise CompositionError("peripheral instance requires registered IP")
            contracts.implementation(ip)
            implementation = {"ip": ip}
        ports = [{
            "name": p.name, "protocol": p.protocol, "direction": p.direction,
            "role": p.role, "data_bits": p.width, "clock": p.clock,
            "port_evidence": "logical_contract_not_rtl_pin_elaboration",
        } for p in template.ports]
        all_ports[name] = ports
        apertures = sorted(item for item in addresses
                           if addresses[item]["name"].startswith(name + "."))
        instance_metadata.append({
            "name": name, "kind": kind,
            "emitter": template.emitter, "clock_domain": domain,
            "implementation": implementation,
            "address_apertures": apertures,
            "ports": ports,
            "attachment_evidence": "source_config_and_generated_topology_not_rtl_elaboration",
        })
    graph_links = sorted([{
        "id": edge["id"], "from": edge["from"], "to": edge["to"],
        "evidence": edge["evidence"],
    } for edge in ir["links"]], key=lambda x: x["id"])
    body = {
        "schema_version": SCHEMA,
        "project": ir["project"],
        "variant": ir["variant"],
        "soc_ir_sha256": ir["ir_sha256"],
        "source_locks_sha256": locks or {},
        "instances": instance_metadata,
        "source_topology_links": graph_links,
        "evidence": "typed_subsystem_contract_not_compiled_pin_binding",
        "unimplemented_gates": [
            "per-instance source-closure loader and generic SV emitter",
            "generated RTL old/new equivalence and NoC/CSR parity",
            "multi-instance emission and supported IP variant composition",
            "real byte/port elaboration and independent protocol traffic proof",
        ],
    }
    return {**body, "composition_sha256": digest(body)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    soc = yaml.safe_load((root / "config/soc.yaml").read_text())
    graph = json.loads((root / "gen/diagrams/noc-topology.json").read_text())
    ir = compile_ir(soc, graph)
    lock_files = ("config/ip.lock.yaml", "Bender.lock", "Bender.yml")
    locks = {path: hashlib.sha256((root / path).read_bytes()).hexdigest()
             for path in lock_files}
    result = compose(soc, ir, locks=locks)
    if args.check:
        if args.out.is_symlink() or not args.out.is_file():
            raise CompositionError("missing typed composition manifest")
        if json.loads(args.out.read_text()) != result:
            raise CompositionError("stale or foreign typed composition manifest")
        print("PASS typed composition source parity: " + result["composition_sha256"])
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(encoded(result))
        print("IP-COMPOSE: " + result["composition_sha256"] +
              " (type contracts only; no RTL emitted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
