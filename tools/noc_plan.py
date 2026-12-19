"""Pure supported NoC resolution shared by the build IR and existing emitters.

The profile construction below is the existing FlooGen input policy. It makes
no files and invokes no tool. Physical elaboration and traffic remain separate
checks of the generated upstream RTL.
"""
from __future__ import annotations

import copy
import math
import re

from socgen import check_region_map
from subsystem_fabric import peripherals

NATIVE = {"MaxTxns", "MaxTxnsPerId", "MaxUniqueIds", "AtopSupport", "MaxAtomicTxns", "RRoBType", "BRoBType",
          "RRoBSize", "BRoBSize"}
ROBS = {"NoRoB", "SimpleRoB", "NormalRoB"}


class NoCGenerationError(ValueError):
    pass


def integer(value, label):
    if type(value) is not int or not 1 <= value <= 256:
        raise NoCGenerationError(f"{label}: positive integer <=256 required")
    return value


def mapped_regions(soc, plane):
    regions = {}
    for item in soc["address_map"][plane]:
        addr = int(item["base"], 0)
        size = int(item["size"], 0)
        if addr < 0 or size <= 0:
            raise NoCGenerationError(f"invalid range for {item['name']}")
        regions[item["name"]] = {"base": addr, "size": size}
    return regions


def profile(name, plane, mgrs, targets, soc, knobs, *, link_managers=()):
    """FlooGen upstream network schema with named endpoints and XY links."""
    if plane not in ("data", "config"):
        raise NoCGenerationError("invalid NoC plane")
    bus = soc["buses"][plane]
    if plane == "data":
        in_id = bus["id_bits"]
        out_id = bus["id_bits"]
        if name == "global_data":
            in_id += (2 - 1).bit_length()  # CPU and DMA behind local compute NoC
        elif soc["networks"].get("direct_data"):
            # Link NoCs carry the same ID width at ingress and egress. The
            # local NoC has native initiators with 4-bit IDs and remote links
            # with 5-bit IDs; preserve the distinction in separate protocols.
            if name.startswith("direct_"):
                in_id += 1
            out_id += 1
        elif name.endswith("_local_data") and name not in {
                s["name"] + "_local_data" for s in soc["subsystems"] if s["type"] == "memory"}:
            out_id += (2 - 1).bit_length()
    else:
        # AXI-Lite signals are converted at the boundary to AXI4, one beat.
        # The wire transport is 32-bit AXI4, NOT native AXI4-Lite.
        in_id, out_id = 1, 1
    protocols = [
        {"name": "axi_in", "type": "narrow", "protocol": "AXI4",
         "data_width": bus["data_bits"], "addr_width": bus["addr_bits"],
         "id_width": in_id, "user_width": 1, "type_prefix": None},
        {"name": "axi_out", "type": "narrow", "protocol": "AXI4",
         "data_width": bus["data_bits"], "addr_width": bus["addr_bits"],
         "id_width": out_id, "user_width": 1, "type_prefix": None}
    ]
    link_managers = set(link_managers)
    if plane != "data" and link_managers:
        raise NoCGenerationError("link managers are data-plane only")
    if link_managers - set(mgrs):
        raise NoCGenerationError("unknown link manager in NoC profile")
    if link_managers:
        protocols.append({
            "name": "axi_link_in", "type": "narrow", "protocol": "AXI4",
            "data_width": bus["data_bits"], "addr_width": bus["addr_bits"],
            "id_width": soc["buses"]["data"]["id_bits"] + 1,
            "user_width": 1, "type_prefix": None,
        })
    endpoints = [
        {"name": x, "mgr_port_protocol": [
            "axi_link_in" if x in link_managers else "axi_in"]}
        for x in mgrs
    ]
    for target, windows in targets:
        if not windows:
            raise NoCGenerationError(f"{name}.{target} has no address ranges")
        endpoints.append({
            "name": target, "sbr_port_protocol": ["axi_out"],
            "addr_range": copy.deepcopy(windows[0] if len(windows) == 1 else windows)
        })
    if len({e["name"] for e in endpoints}) != len(endpoints):
        raise NoCGenerationError(f"{name} duplicates endpoint names")
    if len(endpoints) < 2:
        raise NoCGenerationError(f"{name} must have at least two endpoints")
    # One NI per router/ejection position avoids unsupported multiple
    # endpoint-to-Eject assignments. This scales with new subsystems.
    xdim = max(2, math.ceil(math.sqrt(len(endpoints))))
    ydim = math.ceil(len(endpoints) / xdim)
    connections = [
        {"src": e["name"], "dst": "router",
         "dst_idx": [i % xdim, i // xdim], "dst_dir": "Eject"}
        for i, e in enumerate(endpoints)
    ]
    return {
        "name": "xezim_" + name,
        "description": f"Xezim {name}: independent {plane} FlooNoC from SoC config",
        "network_type": "axi",
        "routing": {"route_algo": "XY", "use_id_table": True},
        "protocols": protocols,
        "endpoints": endpoints,
        "routers": [{"name": "router", "array": [xdim, ydim],
                     "degree": 5}],
        "connections": connections
    }


def profiles(soc, knobs):
    """Config-derived network profiles; do not add TB per bridge."""
    validate_inputs(soc)
    regions_data = mapped_regions(soc, "data")
    regions_config = mapped_regions(soc, "config")
    computes = [x["name"] for x in soc["subsystems"] if x["type"] == "compute"]
    memories = [x["name"] for x in soc["subsystems"] if x["type"] == "memory"]
    peripheral_specs = peripherals(soc)
    io = [x["name"] for x in peripheral_specs]
    compute_like = computes + io
    if len(memories) != 1 or not computes:
        raise NoCGenerationError("memory model currently supports exactly one memory subsystem")
    memory = memories[0]
    direct_mode = "direct_data" in soc["networks"]
    required_fabrics = ["global_config", "local_data", "local_config",
                        "memory_local_data"]
    if not direct_mode:
        required_fabrics.append("global_data")
    for k in required_fabrics:
        if soc["fabrics"][k]["backend"] != "floonoc":
            raise NoCGenerationError(f"FlooNoC selected architecture expects {k}.backend=floonoc")
    if soc["fabrics"]["memory_data"]["backend"] != "verilog_axi":
        raise NoCGenerationError("tested internal memory crossbar must remain Verilog AXI")
    if set(soc["networks"]["global_config"]["reachable_subsystems"]) != set(compute_like + memories):
        raise NoCGenerationError("global config must reach all named subsystems")
    memory_outputs = (soc["networks"]["direct_data"]["memory_outputs"]
                      if direct_mode else soc["networks"]["global_data"]["outputs"])
    for m in memory_outputs:
        if m["target"] not in regions_data:
            raise NoCGenerationError(f"memory NoC output {m['name']} has unknown destination")
    cfg_owned = {c: [] for c in compute_like + memories}
    for name, addr in regions_config.items():
        owner = soc["boot"]["primary"] if name.startswith("boot.") else name.split(".")[0]
        if owner not in cfg_owned:
            raise NoCGenerationError(f"config window {name} has no subsystem owner")
        cfg_owned[owner].append(addr)
    if not cfg_owned[memory]:
        raise NoCGenerationError("memory subsystem needs a config register aperture")
    result = {}

    def add(name, plane, initiators, sinks, family, path, *, link_managers=()):
        if name in result:
            raise NoCGenerationError(f"duplicate NoC {name}")
        if family not in knobs["fabric_parameters"]:
            raise NoCGenerationError(f"missing native FlooNoC knobs for {family}")
        params = knobs["fabric_parameters"][family]
        if set(params) != NATIVE:
            raise NoCGenerationError(f"{family} native FlooNoC keys must be {sorted(NATIVE)}")
        for k, v in params.items():
            if k.endswith("Type"):
                if v not in ROBS:
                    raise NoCGenerationError(f"unsupported FlooNoC reorder type {v}")
            elif k == "AtopSupport":
                if type(v) is not bool:
                    raise NoCGenerationError(f"{family}.AtopSupport must be bool")
            elif k == "MaxAtomicTxns":
                if type(v) is not int or not 0 <= v <= 256:
                    raise NoCGenerationError(f"{family}.MaxAtomicTxns must be 0..256")
            else:
                integer(v, f"{family}.{k}")
        # The selected interfaces do not issue AXI ATOPs. The pinned
        # upstream floo_meta_buffer requires MaxAtomicTxns=0 whenever
        # AtopSupport is disabled (NoAtomicTxns assertion). Keep a full
        # non-atomic ID namespace instead of silently reducing MaxUniqueIds.
        if params["AtopSupport"] or params["MaxAtomicTxns"] != 0:
            raise NoCGenerationError(
                f"{name}: ATOPs unsupported; use AtopSupport=false, MaxAtomicTxns=0")
        max_ids = 1 << (1 if plane == "config" else soc["buses"]["data"]["id_bits"])
        if params["MaxUniqueIds"] > max_ids:
            raise NoCGenerationError(f"{name}: MaxUniqueIds exceeds AXI destination ID width")
        # The pinned upstream floo_rob_status_table declares the usage
        # counter as clog2(MaxTxnsPerId), while cc_fifo exports
        # clog2(Depth+1). Power-of-two depths break its instance-array
        # connection. Reject this upstream corner until explicitly fixed.
        depth = params["MaxTxnsPerId"]
        if (params["BRoBType"] != "NoRoB" or params["RRoBType"] != "NoRoB"):
            if depth < params["MaxTxns"]:
                raise NoCGenerationError(f"{name}: per-ID FIFO depth below MaxTxns")
            if depth & (depth - 1) == 0:
                raise NoCGenerationError(
                    f"{name}: upstream RoB FIFO usage width mismatch at power-of-two MaxTxnsPerId")
        result[name] = {
            "path": path, "plane": plane, "family": family,
            "native_parameters": copy.deepcopy(params),
            "config": profile(name, plane, initiators, sinks, soc, knobs,
                              link_managers=link_managers)
        }

    if direct_mode:
        # No global_data mesh. Each source-selected neighboring pair has two
        # independent 1:1 FlooNoC data networks, one per AXI initiator direction.
        # Local routers remain the shared upstream FlooGen IP.
        direct_links = soc["networks"]["direct_data"]["links"]
        adjacency = {name: [] for name in compute_like + memories}
        for link in direct_links:
            a, b = link["endpoints"]
            adjacency[a].append(b)
            adjacency[b].append(a)
        for peers in adjacency.values():
            peers.sort()
        hbm_ddr = [regions_data[x["target"]] for x in memory_outputs]
        all_srams = {n: regions_data[n + ".sram"] for n in compute_like}
        # Every local FlooNoC owns one address-decoded egress for EACH
        # physically connected neighbor. Route by target owner, not by a
        # project-specific CPU/memory shortcut. All egress windows must be
        # disjoint: a DMA DDR request must never match both the compute and
        # memory ports of Ethernet's local NoC.
        destinations = {name: [window] for name, window in all_srams.items()}
        for output in memory_outputs:
            owner = output["target"].split(".", 1)[0]
            if owner not in adjacency:
                raise NoCGenerationError("unknown direct-data target owner " + owner)
            destinations.setdefault(owner, []).append(regions_data[output["target"]])

        def first_hop(source, target):
            # Breadth-first graph routing: direct neighbor wins; equal-hop
            # alternatives are resolved by stable subsystem names. No fixed
            # assumption about Ethernet, DDR, PCIe or the central CPU.
            queue = [(source, None)]
            seen = {source}
            while queue:
                current, first = queue.pop(0)
                for peer in sorted(adjacency[current]):
                    if peer in seen:
                        continue
                    hop = first or peer
                    if peer == target:
                        return hop
                    seen.add(peer)
                    queue.append((peer, hop))
            raise NoCGenerationError(
                f"direct data target {target} unreachable from {source}")

        routes = {}
        for source, peers in sorted(adjacency.items()):
            directed = {peer: [] for peer in peers}
            for owner, windows in sorted(destinations.items()):
                if owner != source:
                    directed[first_hop(source, owner)].extend(windows)
            all_windows = [int(window["base"]) for group in directed.values()
                           for window in group]
            if len(all_windows) != len(set(all_windows)):
                raise NoCGenerationError(
                    "ambiguous direct data destination decode at " + source)
            for peer, windows in sorted(directed.items()):
                if not windows:
                    raise NoCGenerationError(
                        f"unused direct data port {source} -> {peer}")
                routes[(source, peer)] = windows
        add("global_config", "config", compute_like,
            [(name + "_regs", cfg_owned[name])
             for name in compute_like + memories],
            "global_config", "global_config")
        for src in computes:
            own = all_srams[src]
            initiators = ["cpu", "dma"] + ["from_" + n for n in adjacency[src]]
            targets = [("sram", [own])]
            targets += [("to_" + n, routes[(src, n)]) for n in adjacency[src]]
            if src == soc["boot"]["primary"]:
                targets += [
                    ("boot_rom", [regions_data["boot.rom"]]),
                    ("boot_flash", [regions_data["boot.flash"]]),
                ]
            add(src + "_local_data", "data", initiators, targets,
                "local_data", src + "/local_data",
                link_managers=["from_" + n for n in adjacency[src]])
            cfg_targets = [("dma_regs", [regions_config[src + ".dma"]])]
            if src == soc["boot"]["primary"] and "boot.reset_ctrl" in regions_config:
                cfg_targets.append(("reset_ctrl", [regions_config["boot.reset_ctrl"]]))
            remote_cfg = [addr for owner in compute_like + memories
                          if owner != src for addr in cfg_owned[owner]]
            cfg_targets.append(("global_out", remote_cfg))
            add(src + "_local_config", "config", ["cpu", "global_in"],
                cfg_targets, "local_config", src + "/local_config")
        for sub in peripheral_specs:
            src = sub["name"]
            initiators = [sub["data_initiator"]] + [
                "from_" + n for n in adjacency[src]]
            targets = [("sram", [all_srams[src]])]
            targets += [("to_" + n, routes[(src, n)])
                        for n in adjacency[src]]
            add(src + "_local_data", "data", initiators, targets,
                "local_data", src + "/local_data",
                link_managers=["from_" + n for n in adjacency[src]])
            remote_cfg = [addr for owner in compute_like + memories
                          if owner != src for addr in cfg_owned[owner]]
            add(src + "_local_config", "config",
                [sub["config_initiator"], "global_in"],
                [("controller_regs", cfg_owned[src]), ("global_out", remote_cfg)],
                "local_config", src + "/local_config")
        src = memory
        # Reserved memory-side DMA requester is tied off in the chip until
        # a real memory-side initiator IP is selected. No traffic proof.
        add(src + "_local_data", "data",
            ["memory_dma"] + ["from_" + n for n in adjacency[src]],
            [("target_crossbar", hbm_ddr)] + [
                ("to_" + n, routes[(src, n)]) for n in adjacency[src]],
            "memory_local_data", src + "/local_data",
            link_managers=["from_" + n for n in adjacency[src]])
        add(src + "_local_config", "config", ["global_in"],
            [("controller_regs", cfg_owned[src])],
            "local_config", src + "/local_config")
        for link in direct_links:
            a, b = link["endpoints"]
            for source, target in ((a, b), (b, a)):
                name = "direct_" + link["name"] + "_" + source + "_to_" + target
                add(name, "data", ["ingress"],
                    [("egress", routes[(source, target)])],
                    "local_data", "direct_data/" + link["name"]
                    + "/" + source + "_to_" + target)
        expected = 1 + 2 * len(compute_like) + 2 * len(memories) + 2 * len(direct_links)
        if len(result) != expected:
            raise NoCGenerationError("direct FlooNoC instance count mismatch")
        return result

    remote_data = [regions_data[n + ".sram"] for n in compute_like]
    hbm_ddr = [regions_data[x["target"]] for x in memory_outputs]
    # Main global data NoC terminates on both compute SRAM apertures too:
    # CPU0's bus-based cold boot must be able to copy code into CPU1 SRAM.
    global_data_sinks = [(c + "_sram", [regions_data[c + ".sram"]])
                         for c in compute_like]
    global_data_sinks.extend((x["name"], [regions_data[x["target"]]])
                             for x in memory_outputs)
    add("global_data", "data", compute_like, global_data_sinks,
        "global_data", "global_data")

    # AXI4 transport for AXI-Lite register accesses. Each remote
    # subsystem exposes its own (possibly disjoint) config windows.
    add("global_config", "config", compute_like,
        [(c + "_regs", cfg_owned[c]) for c in compute_like + memories],
        "global_config", "global_config")

    for comp in computes:
        # All reachable remote peripheral SRAMs belong on the local-global
        # egress. Restricting this list to compute SRAMs made CPU0->PCIe0
        # traffic raise FlooNoC DecodeError even though global_data knew it.
        other = [regions_data[c + ".sram"] for c in compute_like if c != comp]
        own_sram = regions_data[comp + ".sram"]
        cpu_sinks = [("sram", [own_sram]),
                     ("global_out", other + hbm_ddr)]
        if comp == soc["boot"]["primary"]:
            cpu_sinks += [
                ("boot_rom", [regions_data["boot.rom"]]),
                ("boot_flash", [regions_data["boot.flash"]])
            ]
        add(comp + "_local_data", "data",
            ["cpu", "dma", "global_in"], cpu_sinks,
            "local_data", comp + "/local_data")
        targets = [("dma_regs", [regions_config[comp + ".dma"]])]
        if comp == soc["boot"]["primary"]:
            targets.append(("reset_ctrl", [regions_config["boot.reset_ctrl"]]))
        distant_cfg = [value for name in compute_like + memories if name != comp
                       for value in cfg_owned[name]]
        targets.append(("global_out", distant_cfg))
        add(comp + "_local_config", "config", ["cpu", "global_in"],
            targets, "local_config", comp + "/local_config")

    # Generic peripheral topology: local data + independent config NoC.
    for sub in peripheral_specs:
        name = sub["name"]
        own = regions_data[name + ".sram"]
        others = [regions_data[c + ".sram"] for c in compute_like if c != name]
        add(name + "_local_data", "data",
            [sub["data_initiator"], "global_in"],
            [("sram", [own]), ("global_out", others + hbm_ddr)],
            "local_data", name + "/local_data")
        distant_cfg = [v for owner in compute_like + memories if owner != name
                       for v in cfg_owned[owner]]
        add(name + "_local_config", "config",
            [sub["config_initiator"], "global_in"],
            [("controller_regs", cfg_owned[name]), ("global_out", distant_cfg)],
            "local_config", name + "/local_config")

    # Memory-local NoC has TWO separate upstream ingress managers feeding
    # the existing, already-tested crossbar. FlooNoC does not replace that
    # internal crossbar or pretend the HBM/DDR models are physical controllers.
    add(memory + "_local_data", "data",
        [x["name"] for x in memory_outputs],
        [("target_crossbar", hbm_ddr)], "memory_local_data",
        memory + "/local_data")
    add(memory + "_local_config", "config", ["global_in"],
        [("controller_regs", cfg_owned[memory])], "local_config",
        memory + "/local_config")

    if len(result) != 2 + 2 * len(compute_like) + 2 * len(memories):
        raise NoCGenerationError("NoC count mismatch")
    return result


def validate_inputs(soc):
    """Validate routing geometry without assuming a standalone RAM backend.

    The selected LiteDRAM configuration deliberately cannot pass socgen's
    standalone memory-model validator. Its addresses, endpoints and same-domain
    NoC wiring have the same structural requirements as the baseline.
    """
    if not isinstance(soc, dict) or soc.get("schema_version") != 2:
        raise NoCGenerationError("NoC plan requires SoC schema_version 2")
    for plane, protocol in (("data", "axi4"), ("config", "axi4_lite")):
        bus = soc["buses"][plane]
        if bus.get("protocol") != protocol:
            raise NoCGenerationError(f"{plane}: expected {protocol} protocol")
        for field in ("addr_bits", "data_bits"):
            if type(bus.get(field)) is not int or bus[field] not in (32, 64, 128, 256):
                raise NoCGenerationError(f"{plane}: unsupported {field}")
        if bus["addr_bits"] not in (32, 64):
            raise NoCGenerationError(f"{plane}: unsupported address width")
        if plane == "data" and (type(bus.get("id_bits")) is not int
                                 or not 1 <= bus["id_bits"] <= 16):
            raise NoCGenerationError("unsupported AXI ID width")
        check_region_map(soc["address_map"][plane], bus["addr_bits"], plane)
    names = [sub["name"] for sub in soc["subsystems"]]
    if (len(set(names)) != len(names)
            or any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name)
                   for name in names)):
        raise NoCGenerationError("duplicate or invalid subsystem name")
    for sub in soc["subsystems"]:
        if sub["type"] not in ("compute", "memory", "peripheral"):
            raise NoCGenerationError("unregistered NoC subsystem type")
        defaults = soc["subsystem_types"][sub["type"]]
        if sub.get("clock_domain", defaults.get("clock_domain", "soc")) != "soc":
            raise NoCGenerationError(f"{sub['name']}: unresolved clock-domain crossing")
        if sub.get("reset_domain", defaults.get("reset_domain", "soc")) != "soc":
            raise NoCGenerationError(f"{sub['name']}: unresolved reset-domain crossing")
    for section in ("fabrics", "networks"):
        for name, declaration in soc[section].items():
            if (declaration.get("clock_domain", "soc") != "soc"
                    or declaration.get("reset_domain", "soc") != "soc"):
                raise NoCGenerationError(f"{name}: unsupported NoC clock/reset domain")
    networks = soc["networks"]
    direct, global_data = networks.get("direct_data"), networks.get("global_data")
    if (direct is None) == (global_data is None):
        raise NoCGenerationError("exactly one global_data or direct_data topology required")
    if networks["global_config"].get("protocol") != "axi4_lite":
        raise NoCGenerationError("global_config requires AXI4-Lite logical protocol")
    reachable = networks["global_config"]["reachable_subsystems"]
    if len(reachable) != len(set(reachable)) or set(reachable) != set(names):
        raise NoCGenerationError("global config must reach each subsystem exactly once")
    if direct is None:
        if global_data.get("protocol") != "axi4":
            raise NoCGenerationError("global_data requires AXI4 protocol")
        outputs = global_data["outputs"]
    else:
        if direct.get("protocol") != "axi4" or direct.get("link_backend") != "floonoc":
            raise NoCGenerationError("direct_data requires AXI4 FlooNoC links")
        links = direct.get("links")
        if not isinstance(links, list) or not links:
            raise NoCGenerationError("direct data links must be nonempty")
        pairs, link_names = set(), set()
        for link in links:
            endpoints = link.get("endpoints")
            name = link.get("name")
            if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name)
                    or not isinstance(endpoints, list) or len(endpoints) != 2
                    or any(endpoint not in names for endpoint in endpoints)
                    or endpoints[0] == endpoints[1] or link.get("duplex") is not True):
                raise NoCGenerationError("invalid direct data link endpoint or duplex contract")
            pair = tuple(sorted(endpoints))
            if pair in pairs or name in link_names:
                raise NoCGenerationError("duplicate direct data link")
            pairs.add(pair)
            link_names.add(name)
        outputs = direct["memory_outputs"]
    output_names = [row["name"] for row in outputs]
    targets = {row["name"] for row in soc["memory_targets"]}
    if (len(output_names) != len(set(output_names))
            or any(row["target"] not in targets for row in outputs)):
        raise NoCGenerationError("duplicate or unresolved memory output")


def links(soc):
    """Existing inter-mesh assignments in their original emission order."""
    computes = [s["name"] for s in soc["subsystems"] if s["type"] == "compute"]
    peripheral = [s["name"] for s in soc["subsystems"] if s["type"] == "peripheral"]
    memory = next(s["name"] for s in soc["subsystems"] if s["type"] == "memory")
    result = []
    direct = soc["networks"].get("direct_data")
    for name in computes + peripheral:
        if direct is None:
            result.extend([
                ((name + "_local_data", "global_out"), ("global_data", name)),
                (("global_data", name + "_sram"), (name + "_local_data", "global_in")),
            ])
        result.extend([
            ((name + "_local_config", "global_out"), ("global_config", name)),
            (("global_config", name + "_regs"), (name + "_local_config", "global_in")),
        ])
    if direct is None:
        for output in soc["networks"]["global_data"]["outputs"]:
            result.append((("global_data", output["name"]),
                           (memory + "_local_data", output["name"])))
    else:
        for link in direct["links"]:
            a, b = link["endpoints"]
            for source, target in ((a, b), (b, a)):
                network = "direct_" + link["name"] + "_" + source + "_to_" + target
                result.extend([
                    ((source + "_local_data", "to_" + target), (network, "ingress")),
                    ((network, "egress"), (target + "_local_data", "from_" + source)),
                ])
    result.append((("global_config", memory + "_regs"),
                   (memory + "_local_config", "global_in")))
    return result


def resolved(soc, knobs):
    """Resolve typed endpoints, exact inter-mesh links and leaf routes once."""
    designs = profiles(soc, knobs)
    endpoints = {}
    ports = {}
    for network, design in sorted(designs.items()):
        conf = design["config"]
        protocols = {p["name"]: p for p in conf["protocols"]}
        endpoints[network] = {e["name"]: e for e in conf["endpoints"]}
        for name, endpoint in sorted(endpoints[network].items()):
            inputs, outputs = endpoint.get("mgr_port_protocol"), endpoint.get("sbr_port_protocol")
            if bool(inputs) == bool(outputs) or len(inputs or outputs) != 1:
                raise NoCGenerationError(f"ambiguous NoC endpoint direction {network}.{name}")
            protocol = protocols[(inputs or outputs)[0]]
            key = (network, name)
            ranges = endpoint.get("addr_range", [])
            if isinstance(ranges, dict):
                ranges = [ranges]
            ports[key] = {
                "id": ".".join(key), "network": network, "endpoint": name,
                "protocol": "axi4", "logical_protocol": soc["buses"][design["plane"]]["protocol"],
                "plane": design["plane"], "direction": "input" if inputs else "output",
                "role": "target" if inputs else "initiator",
                "interface": protocol["name"],
                "addr_width": protocol["addr_width"], "data_width": protocol["data_width"],
                "id_width": protocol["id_width"], "user_width": protocol["user_width"],
                "clock": "soc", "reset": "soc",
                "regions": [{"base": int(row["base"]), "size": int(row["size"])}
                            for row in ranges],
            }
    wiring = links(soc)
    paired = set()
    resolved_links = []
    for source, destination in wiring:
        if source not in ports or destination not in ports:
            raise NoCGenerationError("missing NoC link endpoint " + str((source, destination)))
        src, dst = ports[source], ports[destination]
        if (src["direction"] != "output" or dst["direction"] != "input"
                or source in paired or destination in paired):
            raise NoCGenerationError("invalid or duplicated NoC link " + str((source, destination)))
        for field in ("protocol", "addr_width", "data_width", "id_width", "user_width", "clock", "reset"):
            if src[field] != dst[field]:
                raise NoCGenerationError(f"AXI {field} mismatch {source}={src[field]} vs {destination}={dst[field]}")
        paired.update((source, destination))
        resolved_links.append({
            "id": src["id"] + "->" + dst["id"],
            "from": {"network": source[0], "endpoint": source[1]},
            "to": {"network": destination[0], "endpoint": destination[1]},
            **{field: src[field] for field in (
                "protocol", "addr_width", "data_width", "id_width", "user_width", "clock", "reset")},
        })
    for network, network_endpoints in endpoints.items():
        if network in ("global_data", "global_config") or network.startswith("direct_"):
            if any((network, name) not in paired for name in network_endpoints):
                raise NoCGenerationError("NoC dangling port " + network)
    for key, port in ports.items():
        port["exposed"] = key not in paired
    onward = dict(wiring)

    def trace(start, address):
        current, path, seen = start, [], set()
        while current not in seen:
            seen.add(current)
            network = current[0]
            path.append(network)
            matches = []
            for endpoint, config in endpoints[network].items():
                ranges = config.get("addr_range", [])
                if isinstance(ranges, dict):
                    ranges = [ranges]
                if any(int(r["base"]) <= address < int(r["base"]) + int(r["size"]) for r in ranges):
                    matches.append((network, endpoint))
            if len(matches) != 1:
                raise NoCGenerationError(f"missing/ambiguous NoC decode {network} @ {address:x}")
            target = matches[0]
            if target not in onward:
                return "s_" + target[0] + "_" + target[1], path
            current = onward[target]
        raise NoCGenerationError(f"cyclic NoC route from {start} @ {address:x}")

    routes = {}
    for key, port in ports.items():
        if not port["exposed"] or port["direction"] != "input":
            continue
        regions = []
        for endpoint in endpoints[key[0]].values():
            ranges = endpoint.get("addr_range", [])
            if isinstance(ranges, dict):
                ranges = [ranges]
            for region in ranges:
                base, size = int(region["base"]), int(region["size"])
                boot = soc["address_map"]["data"] if port["plane"] == "data" else []
                readonly = any(row["name"] in ("boot.rom", "boot.flash")
                               and int(row["base"], 0) == base for row in boot)
                target, path = trace(key, base)
                if trace(key, base + size - 1) != (target, path):
                    raise NoCGenerationError(f"destination changes within window {key} @ {base:x}")
                regions.append({"base": base, "size": size,
                                "access": "read" if readonly else "read_write",
                                "destination": target, "networks": path})
        if not regions:
            raise NoCGenerationError(f"No testable destination for {key}")
        routes[port["id"]] = sorted(regions, key=lambda row: row["base"])
    return {"noc_profiles": designs, "noc_ports": list(ports.values()),
            "noc_links": resolved_links, "noc_routes": routes,
            "clock_domains": {"soc": {"source_port": "clk_i"}},
            "reset_domains": {"soc": {"source_port": "rst_ni", "polarity": "active_low", "clock": "soc"}}}

