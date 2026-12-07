#!/usr/bin/env python3
"""Generate selected CPU/NoC port expectations from the existing source IR.

These are declarations to check against the original compiler graph, never
wiring evidence by themselves. PULP packed AXI layout follows axi/typedef.svh;
the flat field inventory is reused from the existing NoC emitter.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re

import yaml

from soc_ir import compile_source_ir, emitter_config
from selected_rtl_provenance import selected
from supernoc_gen import AW_FIELDS, W_FIELDS, B_FIELDS, AR_FIELDS, R_FIELDS
from pcie_chip import TLP_PORTS

ROOT = Path(__file__).resolve().parents[1]


def _layout(fields):
    """Packed SystemVerilog members are declared most-significant first."""
    total = sum(width for _, width in fields)
    position = total
    result = {}
    for name, width in fields:
        position -= width
        result[name] = (position, position + width - 1)
    return total, result


def axi_layout(addr: int, data: int, ident: int, user: int = 1):
    """The pinned PULP AXI typedef ABI, including unexposed USER/ATOP bits."""
    if (any(type(x) is not int or not 1 <= x <= 1024
            for x in (addr, data, ident, user)) or data % 8):
        raise ValueError("invalid selected AXI geometry")
    ax = [("id", ident), ("addr", addr), ("len", 8), ("size", 3),
          ("burst", 2), ("lock", 1), ("cache", 4), ("prot", 3),
          ("qos", 4), ("region", 4)]
    req = [("aw" + f, w) for f, w in ax + [("atop", 6), ("user", user)]]
    req += [("awvalid", 1), ("wdata", data), ("wstrb", data // 8),
            ("wlast", 1), ("wuser", user), ("wvalid", 1), ("bready", 1)]
    req += [("ar" + f, w) for f, w in ax + [("user", user)]]
    req += [("arvalid", 1), ("rready", 1)]
    rsp = [("awready", 1), ("arready", 1), ("wready", 1),
           ("bvalid", 1), ("bid", ident), ("bresp", 2), ("buser", user),
           ("rvalid", 1), ("rid", ident), ("rdata", data), ("rresp", 2),
           ("rlast", 1), ("ruser", user)]
    return _layout(req), _layout(rsp)


def lite_layout(addr, data):
    return (_layout([("awaddr", addr), ("awprot", 3), ("awvalid", 1),
                     ("wdata", data), ("wstrb", data // 8), ("wvalid", 1), ("bready", 1),
                     ("araddr", addr), ("arprot", 3), ("arvalid", 1), ("rready", 1)]),
            _layout([("awready", 1), ("wready", 1), ("bresp", 2), ("bvalid", 1),
                     ("arready", 1), ("rdata", data), ("rresp", 2), ("rvalid", 1)]))


def _link(name, source, destination, *, protocol, source_width,
          destination_width=None, source_is_local=False, start=0, width=None,
          source_direction="Out", destination_direction="In", channel="full", field="full"):
    destination_width = source_width if destination_width is None else destination_width
    width = min(source_width, destination_width) if width is None else width
    return dict(name=name, source=source, destination=destination, protocol=protocol,
                source_width=source_width, destination_width=destination_width,
                source_slice=([0, width - 1] if source_is_local else [start, start + width - 1]),
                destination_slice=([start, start + width - 1] if source_is_local else [0, width - 1]),
                source_direction=source_direction, destination_direction=destination_direction,
                channel=channel, field=field,
                relationship="reset_dependency" if protocol == "reset" else "identity")


def _axi_fields():
    for channel, fields in (("aw", AW_FIELDS), ("w", W_FIELDS),
                            ("b", B_FIELDS), ("ar", AR_FIELDS), ("r", R_FIELDS)):
        for field in [*fields.values(), "valid", "ready"]:
            yield channel, field, channel + field


def _packed_boundary(links, covered, label, port, instance, req_port, rsp_port, *, master):
    """Declared NoC flat fields against one existing packed IP boundary."""
    (req_total, req), (rsp_total, rsp) = axi_layout(
        port["addr_width"], port["data_width"], port["id_width"])
    for channel, field, full in _axi_fields():
        request = full in req
        low, high = (req if request else rsp)[full]
        flat = "soc_top.u_noc." + port["name"] + "_" + full
        packed = instance + "." + (req_port if request else rsp_port)
        width, total = high - low + 1, req_total if request else rsp_total
        packed_source = request == master
        links.append(_link(label + "_" + full,
                           packed if packed_source else flat, flat if packed_source else packed,
                           protocol="axi4", source_width=total if packed_source else width,
                           destination_width=width if packed_source else total,
                           source_is_local=not packed_source, start=low,
                           channel=channel, field=field))
    covered.append({"instance": instance, "plane": port["plane"], "endpoint": port["name"],
                    "address_bits": port["addr_width"], "data_bits": port["data_width"],
                    "id_bits": port["id_width"], "channels": ["aw", "w", "b", "ar", "r"],
                    "unexposed_fields": ["awuser", "awatop", "wuser", "buser", "aruser", "ruser"]})


def _flat_boundary(links, covered, label, port, instance, prefix, *, master, skip=()):
    """Existing same-width flat IP ports, using the NoC field catalog."""
    (_, req), (_, rsp) = axi_layout(port["addr_width"], port["data_width"], port["id_width"])
    omitted = []
    for channel, field, full in _axi_fields():
        if field in skip:
            omitted.append(full)
            continue
        request = full in req
        low, high = (req if request else rsp)[full]
        noc = "soc_top.u_noc." + port["name"] + "_" + full
        ip = instance + "." + prefix + full
        source, destination = (ip, noc) if request == master else (noc, ip)
        row = _link(label + "_" + full, source, destination,
                           protocol="axi4", source_width=high - low + 1,
                           start=low, channel=channel, field=field)
        row["source_slice"] = row["destination_slice"] = [0, high - low]
        links.append(row)
    covered.append({"instance": instance, "plane": port["plane"], "endpoint": port["name"],
                    "address_bits": port["addr_width"], "data_bits": port["data_width"],
                    "id_bits": port["id_width"], "channels": ["aw", "w", "b", "ar", "r"],
                    "unexposed_fields": omitted + ["awuser", "awatop", "wuser", "buser", "aruser", "ruser"]})


def _clock_reset(links, label, instance, *, clock="clk_i", reset="rst_ni"):
    for protocol, pin, root in (("clock", clock, "clk_i"), ("reset", reset, "rst_ni")):
        if any(row["source"] == "soc_top." + root and row["destination"] == instance + "." + pin
               and row["protocol"] == protocol for row in links):
            continue
        links.append(_link(label + "_" + protocol, "soc_top." + root, instance + "." + pin,
                           protocol=protocol, source_width=1, source_direction="In"))


def _external_pin(links, label, instance, root_pin, pin, width, incoming, protocol):
    root, ip = "soc_top." + root_pin, instance + "." + pin
    links.append(_link(label, root if incoming else ip, ip if incoming else root,
                       protocol=protocol, source_width=width,
                       source_direction="In" if incoming else "Out",
                       destination_direction="In" if incoming else "Out"))


def _ddr_port_catalog():
    path = ROOT / "rtl/memory/ddr4/port_contract.py"
    module_spec = importlib.util.spec_from_file_location("selected_ddr_port_contract", path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def _ddr_boundaries(links, covered, widths):
    catalog = _ddr_port_catalog()
    instance = "soc_top.u_ddr_real"
    controller = instance + ".u_controller"
    fields = [*catalog.AXI_SIGNALS, "awaddr", "araddr"]
    for plane, address, data, ident, child in (("data", 64, 64, 4, "u_ddr_axi_bridge"),
                                              ("cfg", 32, 32, 1, "u_config_bridge")):
        bridge = instance + "." + child
        (req_width, req), (rsp_width, rsp) = axi_layout(address, data, ident)
        for full in fields + (["awatop"] if plane == "data" else []):
            request = full in req
            low, high = (req if request else rsp)[full]
            packed = instance + "." + plane + ("_req_i" if request else "_rsp_o")
            flat = bridge + ".s_" + full
            links.append(_link("ddr_" + plane + "_" + full,
                               packed if request else flat, flat if request else packed,
                               protocol="axi4", source_width=req_width if request else high - low + 1,
                               destination_width=high - low + 1 if request else rsp_width,
                               source_is_local=not request, start=low,
                               source_direction="In" if request else "Out",
                               destination_direction="In" if request else "Out",
                               channel=full[:2] if full.startswith(("aw", "ar")) else full[0], field=full))
        _clock_reset(links, "ddr_" + plane + "_bridge", bridge)
    for full in fields:
        pin = "user_port_axi_0_" + full
        output = full in catalog.AXI_OUTPUT_SIGNALS
        bridge = instance + ".u_ddr_axi_bridge.m_" + full
        target = controller + "." + pin
        links.append(_link("ddr_controller_" + full, target if output else bridge, bridge if output else target,
                           protocol="axi4", source_width=widths[pin],
                           channel=full[:2] if full.startswith(("aw", "ar")) else full[0], field=full))
    for name, (direction, _) in catalog.CONTROL_SIGNALS.items():
        if not name.startswith("wb_ctrl_"):
            continue
        bridge, target = instance + ".u_config_bridge." + name, controller + "." + name
        incoming = direction == "input"
        links.append(_link("ddr_" + name, bridge if incoming else target, target if incoming else bridge,
                           protocol="wishbone", source_width=widths[name], field=name.removeprefix("wb_ctrl_")))
    links.append(_link("ddr_controller_clock", "soc_top.clk_i", controller + ".clk",
                       protocol="clock", source_width=1, source_direction="In"))
    for short in ("done", "error"):
        links.append(_link("ddr_init_" + short, controller + ".init_" + short, instance + ".ddr_init_" + short + "_o",
                           protocol="ddr-init", source_width=1, destination_direction="Out"))
    covered.append({"instance": controller, "endpoint": "memory0.ddr0", "plane": "data",
                    "channels": ["aw", "w", "b", "ar", "r", "wishbone"],
                    "address_bits": widths["user_port_axi_0_awaddr"], "data_bits": 64, "id_bits": 4,
                    "boundary": "bounded_axi_bridge_and_wishbone_ports",
                    "separate_evidence": "DFI internal aliases require separate selected DFI proof; PHY timing and behavior remain unqualified"})


def _memory_outputs(links, covered, cfg, port, real_ddr):
    """Formal crossbar array lanes to the existing packed target interfaces."""
    targets = cfg["memory_targets"]
    (req_width, req), (rsp_width, rsp) = axi_layout(port["addr_width"], port["data_width"], port["id_width"])
    for index, target in enumerate(targets):
        ddr = real_ddr and target["name"] == "memory0.ddr0"
        instance = "soc_top.u_ddr_real" if ddr else f"soc_top.u_memory_model_{index}"
        for channel, field, full in _axi_fields():
            request = full in req
            low, high = (req if request else rsp)[full]
            width = high - low + 1
            crossbar = "soc_top.u_memory_crossbar.m_axi_" + full
            packed = instance + (".data_req_i" if ddr else ".req_i") if request else instance + (".data_rsp_o" if ddr else ".rsp_o")
            row = _link(f"memory{index}_{full}", crossbar if request else packed,
                        packed if request else crossbar, protocol="axi4",
                        source_width=width * len(targets) if request else rsp_width,
                        destination_width=req_width if request else width * len(targets),
                        width=width, channel=channel, field=field)
            row["source_slice"] = [index * width, (index + 1) * width - 1] if request else [low, high]
            row["destination_slice"] = [low, high] if request else [index * width, (index + 1) * width - 1]
            links.append(row)
        _clock_reset(links, f"memory{index}", instance)
        covered.append({"instance": instance, "endpoint": target["name"], "plane": "data",
                        "array_lane": index, "address_bits": port["addr_width"],
                        "data_bits": port["data_width"], "id_bits": port["id_width"],
                        "channels": ["aw", "w", "b", "ar", "r"],
                        "unexposed_fields": ["awuser", "awatop", "wuser", "buser", "aruser", "ruser"]})


def _noc_boundaries(links, covered, noc, catalog):
    """Use the selected FlooGen endpoint/protocol declarations, not graph names."""
    endpoints = {}
    for network, config in sorted(catalog.items()):
        protocols = {item["name"]: item for item in config["protocols"]}
        instance = "soc_top.u_noc.u_" + network
        _clock_reset(links, "noc_" + network, instance)
        for endpoint in config["endpoints"]:
            manager = bool(endpoint.get("mgr_port_protocol"))
            names = endpoint.get("mgr_port_protocol") or endpoint.get("sbr_port_protocol")
            if not isinstance(names, list) or len(names) != 1 or names[0] not in protocols:
                raise ValueError("unsupported selected NoC endpoint protocol")
            name, protocol = endpoint["name"], protocols[names[0]]
            if protocol.get("protocol") != "AXI4":
                raise ValueError("unsupported selected NoC NI protocol")
            (request_width, _), (response_width, _) = axi_layout(
                protocol["addr_width"], protocol["data_width"], protocol["id_width"], protocol["user_width"])
            interface = names[0]
            request = instance + f".{name}_{interface}_req_" + ("i" if manager else "o")
            response = instance + f".{name}_{interface}_rsp_" + ("o" if manager else "i")
            chimney = instance + "." + name + "_ni"
            endpoints[network + "." + name] = (request, response, protocol, manager)
            ni_request = chimney + ".axi_" + ("in_req_i" if manager else "out_req_o")
            ni_response = chimney + ".axi_" + ("in_rsp_o" if manager else "out_rsp_i")
            for kind, width, source, destination, source_direction, destination_direction in (
                    ("request", request_width, request if manager else ni_request,
                     ni_request if manager else request, "In" if manager else "Out", "In" if manager else "Out"),
                    ("response", response_width, ni_response if manager else response,
                     response if manager else ni_response, "Out" if manager else "In", "Out" if manager else "In")):
                links.append(_link("ni_" + network + "_" + name + "_" + kind,
                                   source, destination, protocol="axi4", source_width=width,
                                   source_direction=source_direction, destination_direction=destination_direction))
            _clock_reset(links, "ni_" + network + "_" + name, chimney)
            covered.append({"instance": chimney, "endpoint": network + "." + name,
                            "plane": config["plane"], "address_bits": protocol["addr_width"],
                            "data_bits": protocol["data_width"], "id_bits": protocol["id_width"],
                            "channels": ["aw", "w", "b", "ar", "r"], "boundary": "generated_network_to_axi_chimney"})
    for connection in noc["connections"]:
        source_request, source_response, source_protocol, source_manager = endpoints[connection["from"]]
        destination_request, destination_response, destination_protocol, destination_manager = endpoints[connection["to"]]
        dimensions = ("addr_width", "data_width", "id_width", "user_width")
        if (source_manager or not destination_manager
                or any(source_protocol[key] != destination_protocol[key] for key in dimensions)):
            raise ValueError("selected inter-network AXI geometry mismatch")
        request, response = axi_layout(*(source_protocol[key] for key in dimensions))
        label = "noc_link_" + connection["from"].replace(".", "_") + "_to_" + connection["to"].replace(".", "_")
        links += [_link(label + "_request", source_request, destination_request,
                        protocol="axi4", source_width=request[0]),
                  _link(label + "_response", destination_response, source_response,
                        protocol="axi4", source_width=response[0])]
    for port in noc["masters"] + noc["slaves"]:
        request, response, protocol, manager = endpoints[port["network"] + "." + port["endpoint"]]
        (request_width, req), (response_width, rsp) = axi_layout(
            protocol["addr_width"], protocol["data_width"], protocol["id_width"], protocol["user_width"])
        for channel, field, full in _axi_fields():
            is_request = full in req
            low, high = (req if is_request else rsp)[full]
            packed = request if is_request else response
            flat = "soc_top.u_noc." + port["name"] + "_" + full
            from_flat = is_request == manager
            row = _link("noc_wrapper_" + port["name"] + "_" + full,
                        flat if from_flat else packed, packed if from_flat else flat,
                        protocol="axi4", source_width=high - low + 1 if from_flat else request_width if is_request else response_width,
                        destination_width=request_width if from_flat and is_request else response_width if from_flat else high - low + 1,
                        source_is_local=from_flat, start=low,
                        source_direction="In" if from_flat else "Out",
                        destination_direction="In" if from_flat else "Out", channel=channel, field=field)
            links.append(row)


def build_contract(source_ir: dict, noc: dict, *, profile: str,
                   compiled_top: str, filelist_sha256: str,
                   lite_geometry: tuple[int, int] = (32, 32),
                   chip_manifest: dict | None = None,
                   noc_network_catalog: dict | None = None,
                   ddr_port_widths: dict | None = None) -> dict:
    """Same source-IR validation and ordered inputs as the full-chip emitter."""
    cfg = emitter_config(source_ir)
    primary = cfg["boot"]["primary"]
    cores = sorted((row for row in cfg["subsystems"] if row["type"] == "compute"),
                   key=lambda row: (row["name"] != primary, row["name"]))
    if (not cores or cores[0]["cpu"]["ip"] != "picorv32"
            or any(row["cpu"]["ip"] != "serv" for row in cores[1:])):
        raise ValueError("unsupported full-chip CPU boundary contract")
    if noc.get("top") != "supernoc_tb":
        raise ValueError("expected selected generated soc_noc manifest")
    ports = {row["name"]: row for row in noc["masters"]}
    if len(ports) != len(noc["masters"]):
        raise ValueError("duplicate selected NoC port identity")
    links = []
    covered = []
    unsupported = []
    domains = {"soc": {"clock": "soc_top.clk_i", "reset": "soc_top.rst_ni"}}
    chip_manifest = chip_manifest or {}
    actors = chip_manifest.get("axi_actors", {})
    peripherals = {row["name"]: row for row in chip_manifest.get("peripheral_subsystems", [])}
    real_ddr = chip_manifest.get("real_ddr_controller", False)
    # CPU widths come from the selected chip_types_pkg declaration; the
    # default values permit standalone generation against the existing ABI.
    lite_addr, lite_data = lite_geometry
    if (any(type(x) is not int or not 1 <= x <= 1024 for x in lite_geometry)
            or lite_data % 8):
        raise ValueError("invalid selected AXI-Lite geometry")
    req_width = 2 * lite_addr + lite_data + lite_data // 8 + 11
    rsp_width = lite_data + 9
    for i, core in enumerate(cores):
        name = core["name"]
        edge = f"soc_top.u_edge_{name}"
        components = [(f"soc_top.u_cpu_{name}", "clk"), (edge, "clk_i")]
        if i:
            mux = f"soc_top.u_id_mux_{name}"
            links += [
                _link(name + "_mux_to_cpu_noc_request", mux + ".mst_req_o", edge + ".cpu_req_i",
                      protocol="axi-lite", source_width=req_width),
                _link(name + "_cpu_noc_to_mux_response", edge + ".cpu_rsp_o", mux + ".mst_resp_i",
                      protocol="axi-lite", source_width=rsp_width),
            ]
            components.append((mux, "clk_i"))
            for lane in range(2):
                bridge = f"soc_top.u_wb_{name}_{lane}"
                components.append((bridge, "clk_i"))
                links += [
                    _link(f"{name}_wb{lane}_to_mux_request", bridge + ".req_o", mux + ".slv_reqs_i",
                          protocol="axi-lite", source_width=req_width, destination_width=2 * req_width,
                          source_is_local=True, start=lane * req_width),
                    _link(f"{name}_mux_to_wb{lane}_response", mux + ".slv_resps_o", bridge + ".rsp_i",
                          protocol="axi-lite", source_width=2 * rsp_width, destination_width=rsp_width,
                          start=lane * rsp_width),
                ]
                pins = [("addr", "addr_i", 32, True), ("cyc", "cyc_i", 1, True),
                        ("rdata", "rdata_o", 32, False), ("ack", "ack_o", 1, False)]
                if lane:
                    pins += [("data", "wdata_i", 32, True), ("select", "strb_i", 4, True), ("write", "we_i", 1, True)]
                for field, pin, width, outgoing in pins:
                    cpu = f"soc_top.u_cpu_{name}." + ("dbus_" if lane else "ibus_") + field
                    target = bridge + "." + pin
                    links.append(_link(f"{name}_wb{lane}_" + field, cpu if outgoing else target,
                                       target if outgoing else cpu, protocol="wishbone", source_width=width, field=field))
            # The primary uses test-mode conditional assignment, which cannot
            # be asserted as a direct binding for arbitrary top parameters.
            for plane, stem in (("data", "data"), ("config", "cfg")):
                port_name = f"m_{name}_local_{plane}_cpu"
                port = ports.get(port_name)
                if (port is None or port.get("endpoint") != "cpu"
                        or port.get("network") != name + "_local_" + plane):
                    raise ValueError("missing selected CPU NoC endpoint: " + port_name)
                (req_total, req), (rsp_total, rsp) = axi_layout(
                    port["addr_width"], port["data_width"], port["id_width"])
                for channel, fields in (("aw", AW_FIELDS), ("w", W_FIELDS),
                                        ("b", B_FIELDS), ("ar", AR_FIELDS), ("r", R_FIELDS)):
                    for field in [*fields.values(), "valid", "ready"]:
                        full = channel + field
                        request = full in req
                        low, high = (req if request else rsp)[full]
                        flat = "soc_top.u_noc." + port_name + "_" + full
                        packed = edge + "." + stem + ("_req_o" if request else "_rsp_i")
                        width, total = high - low + 1, req_total if request else rsp_total
                        links.append(_link(f"{name}_{plane}_{full}",
                                           packed if request else flat,
                                           flat if request else packed,
                                           protocol="axi4", source_width=total if request else width,
                                           destination_width=width if request else total,
                                           source_is_local=not request, start=low,
                                           channel=channel, field=field))
                covered.append({"instance": name, "plane": plane,
                                "endpoint": port_name, "address_bits": port["addr_width"],
                                "data_bits": port["data_width"], "id_bits": port["id_width"],
                                "channels": ["aw", "w", "b", "ar", "r"],
                                "unexposed_fields": ["awuser", "awatop", "wuser", "buser", "aruser", "ruser"]})
            for instance in (mux, edge):
                links.append(_link(name + "_reset_" + instance.rsplit(".", 1)[1],
                                   "soc_top.rst_ni", instance + ".rst_ni", protocol="reset",
                                   source_width=1, source_direction="In"))
        else:
            (lite_req_width, lite_req), (lite_rsp_width, lite_rsp) = lite_layout(lite_addr, lite_data)
            cpu_fields = ("awvalid", "awready", "awaddr", "awprot", "wvalid", "wready", "wdata", "wstrb",
                          "bvalid", "bready", "arvalid", "arready", "araddr", "arprot", "rvalid", "rready", "rdata")
            for full in cpu_fields:
                request = full in lite_req
                low, high = (lite_req if request else lite_rsp)[full]
                cpu = f"soc_top.u_cpu_{name}." + full
                packed = edge + (".cpu_req_i" if request else ".cpu_rsp_o")
                links.append(_link(name + "_cpu_lite_" + full, cpu if request else packed,
                                   packed if request else cpu, protocol="axi-lite",
                                   source_width=high - low + 1 if request else lite_rsp_width,
                                   destination_width=lite_req_width if request else high - low + 1,
                                   source_is_local=request, start=low, field=full))
            for plane, stem in (("data", "data"), ("config", "cfg")):
                port_name = f"m_{name}_local_{plane}_cpu"
                if port_name not in ports:
                    raise ValueError("missing selected CPU NoC endpoint: " + port_name)
                _packed_boundary(links, covered, name + "_" + plane, ports[port_name],
                                 edge, stem + "_req_o", stem + "_rsp_i", master=True)
                if real_ddr and plane == "config":
                    for row in links[-39:]:
                        row["relationship"] = "guarded_identity"
                        row["condition"] = {"symbol": "soc_top.ddr_init_mode_i", "bounds": [0, 0], "value": 0}
        for instance, port in components:
            links.append(_link(name + "_clock_" + instance.rsplit(".", 1)[1],
                               "soc_top.clk_i", instance + "." + port, protocol="clock",
                               source_width=1, source_direction="In"))
        dma_name = f"m_{name}_local_data_dma"
        dma_live = actors.get(name + "_local_data.dma", {}).get("kind") == "rtl_dma"
        if dma_live:
            instance = f"soc_top.gen_dma_{name}.u_dma_{name}"
            _flat_boundary(links, covered, name + "_dma", ports[dma_name], instance, "dma_", master=True)
            if real_ddr and not i:
                for row in links[-39:]:
                    row["relationship"] = "guarded_identity"
                    row["condition"] = {"symbol": "soc_top.ddr_negative_mode_i", "bounds": [0, 0], "value": 0}
            _clock_reset(links, name + "_dma", instance)
            csr = f"soc_top.gen_dma_csr_{name}.u_dma_csr_{name}"
            for field, width, outgoing in (("addr", 64, True), ("data", 64, True), ("write", 1, True),
                                           ("select", 1, True), ("enable", 1, True), ("ready", 1, False), ("error", 1, False)):
                control, engine = csr + ".apb_" + field + ("_o" if outgoing else "_i"), instance + ".apb_" + field + ("_i" if outgoing else "_o")
                links.append(_link(name + "_dma_apb_" + field, control if outgoing else engine,
                                   engine if outgoing else control, protocol="apb", source_width=width, field=field))
            links.append(_link(name + "_dma_irq", instance + ".irq_o", csr + ".irq_raw_i", protocol="interrupt", source_width=1))
    for port in noc["slaves"]:
        name, endpoint, network = port["name"], port["endpoint"], port["network"]
        instance = None
        request, response = "slv_req_i", "slv_resp_o"
        if endpoint in ("sram", "boot_rom", "boot_flash"):
            instance, request, response = "soc_top.u_" + name, "req_i", "rsp_o"
        elif endpoint == "dma_regs":
            core = next((row["name"] for row in cores if network == row["name"] + "_local_config"), None)
            if core is None:
                raise ValueError("DMA CSR endpoint has no configured CPU")
            live = actors.get(core + "_local_data.dma", {}).get("kind") == "rtl_dma"
            if live:
                instance = f"soc_top.gen_dma_csr_{core}.u_dma_csr_{core}"
                request, response = "cfg_req_i", "cfg_rsp_o"
            else:
                instance = f"soc_top.gen_dma_csr_disabled_{core}.u_unused_{name}"
        elif endpoint == "reset_ctrl":
            instance = "soc_top.u_reset_convert"
            links += [_link("reset_convert_to_regs", instance + ".mst_req_o", "soc_top.u_reset_regs.axi_req_i",
                            protocol="axi-lite", source_width=req_width),
                      _link("reset_regs_to_convert", "soc_top.u_reset_regs.axi_resp_o", instance + ".mst_resp_i",
                            protocol="axi-lite", source_width=rsp_width)]
            _clock_reset(links, "reset_registers", "soc_top.u_reset_regs")
        elif endpoint == "controller_regs":
            peripheral = next((row for row in peripherals.values()
                               if network == row["name"] + "_local_config"), None)
            if peripheral and peripheral.get("csr_instance"):
                instance = "soc_top." + peripheral["csr_instance"]
                request, response = "cfg_req_i", "cfg_rsp_o"
            elif real_ddr and network == "memory0_local_config":
                instance, request, response = "soc_top.u_ddr_real", "cfg_req_i", "cfg_rsp_o"
            elif any(network == row["name"] + "_local_config" for row in cfg["subsystems"] if row["type"] == "peripheral"):
                instance = "soc_top.u_reserved_" + name
            else:
                instance = "soc_top.u_unused_" + name
        elif endpoint == "target_crossbar":
            _flat_boundary(links, covered, name, port, "soc_top.u_memory_crossbar", "s_axi_", master=False, skip=("region",))
            _clock_reset(links, name, "soc_top.u_memory_crossbar", clock="clk", reset="rst")
            _memory_outputs(links, covered, cfg, port, real_ddr)
        else:
            raise ValueError("unsupported selected NoC target boundary: " + endpoint)
        if instance:
            _packed_boundary(links, covered, name, port, instance, request, response, master=False)
            _clock_reset(links, name, instance)
    for sub in cfg["subsystems"]:
        if sub["type"] != "peripheral":
            continue
        declared = peripherals.get(sub["name"], {})
        instance = declared.get("rtl_instance")
        if not instance:
            continue  # Explicit reserved initiator, not an invented active IP.
        port = ports[f'm_{sub["name"]}_local_data_{sub["data_initiator"]}']
        if declared.get("rtl_module") == "pcie_axi_master":
            _flat_boundary(links, covered, sub["name"] + "_host", port,
                           "soc_top." + instance, "m_axi_", master=True, skip=("qos", "region"))
            _clock_reset(links, sub["name"] + "_host", "soc_top." + instance, clock="clk", reset="rst")
            for declaration in TLP_PORTS:
                match = re.fullmatch(r"(input|output) logic(?: \[(\d+)(-1)?:0\])? ([a-z][a-z0-9_]*)", declaration)
                if match is None:
                    raise ValueError("unsupported selected PCIe TLP declaration")
                direction, upper, decrement, pin = match.groups()
                width = int(upper) + (0 if decrement else 1) if upper else 1
                _external_pin(links, sub["name"] + "_" + pin, "soc_top." + instance,
                              pin, pin, width, direction == "input", "pcie-tlp")
        elif declared.get("rtl_module") == "ethernet0_axi_mvp":
            _flat_boundary(links, covered, sub["name"] + "_packet_dma", port,
                           "soc_top." + instance, "axi_", master=True, skip=("qos", "region"))
            _clock_reset(links, sub["name"] + "_packet_dma", "soc_top." + instance, clock="logic_clk", reset="logic_rst")
            for side in ("rx", "tx"):
                domains["gmii_" + side] = {"clock": "soc_top.gmii_" + side + "_clk", "reset": "soc_top.gmii_" + side + "_rst"}
                for protocol, suffix in (("clock", "clk"), ("reset", "rst")):
                    pin = "gmii_" + side + "_" + suffix
                    _external_pin(links, sub["name"] + "_" + pin, "soc_top." + instance,
                                  pin, pin, 1, True, protocol)
            for pin, width, incoming in (("gmii_rxd", 8, True), ("gmii_rx_dv", 1, True), ("gmii_rx_er", 1, True),
                                         ("gmii_txd", 8, False), ("gmii_tx_en", 1, False), ("gmii_tx_er", 1, False)):
                _external_pin(links, sub["name"] + "_" + pin, "soc_top." + instance, pin, pin, width, incoming, "ethernet-gmii")
            for root_pin, pin in (("eth_irq_o", "irq_o"), ("eth_drop_o", "frame_drop_o"),
                                  ("eth_bad_fcs_o", "rx_error_bad_fcs_o"), ("eth_tx_failed_o", "tx_failed_o")):
                _external_pin(links, sub["name"] + "_" + root_pin, "soc_top." + instance,
                              root_pin, pin, 1, False, "ethernet-status")
            csr = "soc_top." + declared["csr_instance"]
            for field, width, outgoing in (("valid", 1, True), ("write", 1, True), ("addr", 8, True),
                                           ("wdata", 32, True), ("wstrb", 4, True), ("ready", 1, False),
                                           ("rdata", 32, False), ("error", 1, False)):
                source, target = csr + ".queue_" + field + ("_o" if outgoing else "_i"), "soc_top." + instance + ".cfg_" + field
                links.append(_link(sub["name"] + "_csr_" + field, source if outgoing else target,
                                   target if outgoing else source, protocol="ethernet-csr", source_width=width, field=field))
        else:
            raise ValueError("unsupported active peripheral boundary: " + str(declared.get("rtl_module")))
    links += [_link("noc_clock", "soc_top.clk_i", "soc_top.u_noc.clk_i",
                    protocol="clock", source_width=1, source_direction="In"),
              _link("noc_reset", "soc_top.rst_ni", "soc_top.u_noc.rst_ni",
                    protocol="reset", source_width=1, source_direction="In")]
    if noc_network_catalog is not None:
        _noc_boundaries(links, covered, noc, noc_network_catalog)
    if real_ddr:
        if not isinstance(ddr_port_widths, dict):
            raise ValueError("selected real DDR controller requires its generated port contract")
        _ddr_boundaries(links, covered, ddr_port_widths)
    return {"schema_version": 3, "profile": profile, "compiled_top": compiled_top,
            "elaborated_top": "soc_top", "filelist_sha256": filelist_sha256,
            "source_ir_sha256": source_ir["source_ir_sha256"],
            "canonical_config_sha256": source_ir["canonical_config_sha256"],
            "cpu_lite_geometry": {"address_bits": lite_addr, "data_bits": lite_data},
            "clock_domains": domains,
            "links": links, "protocol_boundaries": covered,
            "unverified_boundaries": unsupported,
            "limitations": [
                "Exact structural Port bindings and compiler-certified transparent assignments only; no temporal protocol proof",
                "Root clock/reset dependencies do not prove reset polarity, timing or CDC safety",
                "CPU gated reset logic and unrelated subsystem boundaries remain unverified",
                "USER and ATOP fields absent from existing flat NoC ports are not counted",
            ]}


def for_selection(root: Path, profile: str, *, files_workspace: Path | None = None) -> dict:
    attestation = selected(root, profile, files_workspace=files_workspace)
    if attestation["top"] not in ("full_chip_tb", "full_chip_dma_tb"):
        raise ValueError("CPU port contract requires a full-chip selection")
    noc_sources = [name for name in attestation["selected_source_sha256"] if name.endswith("/soc_noc.sv")]
    if len(noc_sources) != 1:
        raise ValueError("selection must contain one real generated NoC wrapper")
    noc_path = root / noc_sources[0]
    noc = json.loads(noc_path.with_name("manifest.json").read_text())
    noc_root = noc_path.parent.parent / "noc/floonoc"
    noc_manifest = json.loads((noc_root / "manifest.json").read_text())
    noc_catalog, noc_config_hashes = {}, {}
    for name, record in noc_manifest["networks"].items():
        config_path = noc_root / record["config"]
        source_path = (noc_root / record["top"]).relative_to(root).as_posix()
        if source_path not in attestation["selected_source_sha256"]:
            raise ValueError("selected NoC network implementation missing: " + name)
        value = yaml.safe_load(config_path.read_text())
        noc_catalog[name] = {"protocols": value["protocols"], "endpoints": value["endpoints"], "plane": record["plane"]}
        noc_config_hashes[name] = hashlib.sha256(config_path.read_bytes()).hexdigest()
    soc_path = root / "config/soc.yaml"
    identity_path = attestation["source_list"].with_name("identity.json")
    if not identity_path.is_file():
        raise ValueError("selected canonical identity missing for source IR")
    identity = json.loads(identity_path.read_text())
    raw_soc_sha = hashlib.sha256(soc_path.read_bytes()).hexdigest()
    if identity.get("selection", {}).get("soc_sha256") != raw_soc_sha:
        raise ValueError("selected source configuration changed")
    package = "rtl/adapters/chip_types_pkg.sv"
    if package not in attestation["selected_source_sha256"]:
        raise ValueError("selected CPU packed-type package missing")
    package_text = (root / package).read_text()
    macro = re.findall(r"`AXI_LITE_TYPEDEF_ALL\(lite,\s*(\w+),\s*(\w+),\s*(\w+)\)", package_text)
    if len(macro) != 1:
        raise ValueError("unsupported CPU AXI-Lite type declaration")
    widths = []
    for name in macro[0]:
        declarations = re.findall(r"typedef\s+logic\s*\[(\d+):0\]\s+" + re.escape(name) + r"\s*;", package_text)
        if len(declarations) != 1:
            raise ValueError("unsupported selected CPU scalar type: " + name)
        widths.append(int(declarations[0]) + 1)
    if widths[2] * 8 != widths[1]:
        raise ValueError("CPU strobe/data geometry differs")
    plan = json.loads(attestation["source_list"].with_name("plan.json").read_text())
    chip_path = root / plan["report"]["axi"]["actors"]
    chip = json.loads(chip_path.read_text())
    if chip.get("top") != "soc_top":
        raise ValueError("selected full-chip actor manifest does not describe soc_top")
    ddr_widths, ddr_source = None, None
    if chip.get("real_ddr_controller"):
        candidates = [name for name in attestation["selected_source_sha256"] if name.endswith("/soc_ddr4_sim.v")]
        if len(candidates) != 1:
            raise ValueError("selected DDR controller source missing or ambiguous")
        ddr_source = candidates[0]
        ddr_widths = _ddr_port_catalog().emitted_port_widths((root / ddr_source).read_text(), expected_address_bits=25)
    spec = build_contract(compile_source_ir(yaml.safe_load(soc_path.read_text())), noc,
                          profile=profile, compiled_top=attestation["top"],
                          filelist_sha256=attestation["filelist_sha256"],
                          lite_geometry=tuple(widths[:2]), chip_manifest=chip,
                          noc_network_catalog=noc_catalog, ddr_port_widths=ddr_widths)
    spec["selected_cpu_type_sha256"] = attestation["selected_source_sha256"][package]
    spec["source_config_sha256"] = raw_soc_sha
    spec["selected_noc_manifest_sha256"] = hashlib.sha256(noc_path.with_name("manifest.json").read_bytes()).hexdigest()
    spec["selected_chip_manifest_sha256"] = hashlib.sha256(chip_path.read_bytes()).hexdigest()
    spec["selected_noc_config_sha256"] = noc_config_hashes
    if ddr_source:
        spec["selected_ddr_source"] = ddr_source
        spec["selected_ddr_source_sha256"] = attestation["selected_source_sha256"][ddr_source]
        spec["selected_ddr_port_widths"] = ddr_widths
    return spec


def archive_source_review(root: Path, profile: str, output: Path, *,
                          files_workspace: Path | None = None) -> dict:
    """Archive declared configuration/CSR values beside their exact input plan."""
    attestation = selected(root, profile, files_workspace=files_workspace)
    plan = json.loads(attestation["source_list"].with_name("plan.json").read_text())
    address_map = plan.get("report", {}).get("address_map", {})
    paths = {"base_soc": ("config/soc.yaml", "base-soc.yaml"),
             "selected_soc": (address_map.get("config"), "selected-soc.yaml"),
             "csr_map": (address_map.get("csr_map"), "csr-map.json"),
             "chip_manifest": (plan.get("report", {}).get("axi", {}).get("actors"), "chip-manifest.json")}
    documents, unavailable = {}, {}
    directory = output / "source-review"
    directory.mkdir(parents=True, exist_ok=True)
    for name, (raw, filename) in paths.items():
        if raw is None:
            unavailable[name] = "not declared by the selected input plan"
            continue
        if not isinstance(raw, str) or not raw:
            raise ValueError("invalid selected source review path")
        source = Path(raw)
        source = (source if source.is_absolute() else root / source).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError("selected source review document missing or outside checkout")
        data = source.read_bytes()
        (directory / filename).write_bytes(data)
        documents[name] = {"source_path": raw, "archive_path": "source-review/" + filename,
                           "sha256": hashlib.sha256(data).hexdigest()}
    value = {"schema_version": 1, "profile": profile,
             "plan_sha256": attestation["plan_sha256"],
             "filelist_sha256": attestation["filelist_sha256"],
             "documents": documents, "unavailable_documents": unavailable,
             "evidence": "selected_source_declarations_not_elaborated_register_state"}
    (output / "source-review.json").write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--files-workspace", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--archive-source-review", type=Path)
    args = parser.parse_args()
    spec = for_selection(args.root.resolve(), args.profile, files_workspace=args.files_workspace)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n")
    if args.archive_source_review:
        archive_source_review(args.root.resolve(), args.profile, args.archive_source_review,
                              files_workspace=args.files_workspace)
    print(f"Declared {len(spec['links'])} selected port-bit requirements; no wiring proof yet")


if __name__ == "__main__":
    main()
