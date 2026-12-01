#!/usr/bin/env python3
"""On-demand bit-aware source-to-sink dependency path from slang-netlist JSON.

This traverses upstream's serialized graph, not regex-inferred connections.
A data-dependency path is NOT a proof of packet route, protocol legality,
timing, CDC safety, or causality across time.
"""
from __future__ import annotations

import argparse
from collections import deque
import json
from pathlib import Path


def _graph_data(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if (not isinstance(data, dict) or not isinstance(data.get("version"), int)
            or not isinstance(data.get("nodes"), list)
            or not isinstance(data.get("edges"), list)
            or not isinstance(data.get("fileTable"), list)):
        raise ValueError("unsupported slang-netlist JSON schema")
    return data


def _validated_nodes(data: dict, *, inventory_only: bool = False) -> tuple[dict, set[str]]:
    nodes = {}
    overlaps: set[str] = set()
    # slang-netlist v0.12 splits packed ports into distinct bit intervals
    # (e.g. awready[0] and awready[1]) and can emit multiple graph nodes
    # for the *same* bit/port where separate procedural edges exist. Keep
    # every node ID. Coalescing or using a dict keyed by path would silently
    # create false data dependencies between unrelated graph edges.
    port_paths: dict[str, list[dict]] = {}
    for node in data["nodes"]:
        if not isinstance(node, dict) or type(node.get("id")) is not int:
            raise ValueError("invalid netlist node")
        if node["id"] in nodes:
            raise ValueError(f"duplicate netlist node ID {node['id']}")
        if node.get("kind") == "Port":
            port_path = node.get("path")
            if not isinstance(port_path, str) or not port_path:
                raise ValueError("elaborated Port node requires a nonempty path")
            bounds = node.get("bounds")
            if (not isinstance(bounds, list) or len(bounds) != 2
                    or any(type(n) is not int or n < 0 for n in bounds)):
                raise ValueError(f"{port_path}: invalid elaborated port bounds")
            if node.get("direction") not in ("In", "Out"):
                raise ValueError(f"{port_path}: invalid elaborated port direction")
            for prior in port_paths.setdefault(port_path, []):
                if (prior.get("direction") != node.get("direction")
                        or prior.get("name") != node.get("name")
                        or prior.get("location") != node.get("location")):
                    raise ValueError(f"{port_path}: conflicting elaborated port identity")
                # Identical slice replicas are legal and remain separate
                # graph nodes; disjoint packed slices are also legal.
                # Partially overlapping but nonidentical slices are ambiguous.
                prev = prior["bounds"]
                same = sorted(prev) == sorted(bounds)
                overlap = max(min(prev), min(bounds)) <= min(max(prev), max(bounds))
                if overlap and not same:
                    if not inventory_only:
                        raise ValueError(f"{port_path}: overlapping elaborated port slices")
                    overlaps.add(port_path)
            port_paths[port_path].append(node)
        nodes[node["id"]] = node
    return nodes, overlaps


def _validated_edges(data: dict, nodes: dict[int, dict]):
    for edge in data["edges"]:
        if (not isinstance(edge, dict)
                or type(edge.get("source")) is not int or type(edge.get("target")) is not int
                or edge["source"] not in nodes or edge["target"] not in nodes):
            raise ValueError("dangling netlist dependency edge")
        yield edge


def read_graph(path: Path) -> tuple[dict, dict[int, dict], dict[int, list[dict]]]:
    data = _graph_data(path)
    nodes, _ = _validated_nodes(data)
    adjacency = {n: [] for n in nodes}
    for edge in _validated_edges(data, nodes):
        if not edge.get("disabled", False):
            adjacency[edge["source"]].append(edge)
    return data, nodes, adjacency


def read_direct_port_evidence_v4(path: Path, endpoints: set[str]) -> tuple[dict, dict, list[str]]:
    """Validate the original graph, then project only direct selected edges.

    Ambiguous slices anywhere on a declared endpoint prevent proof. Other
    paths are disclosed but are not used as transitive evidence. Legacy graph
    readers remain strict across the entire graph.
    """
    data = _graph_data(path)
    if data["version"] != 4:
        raise ValueError("direct port evidence requires native slang-netlist schema v4")
    if not endpoints:
        raise ValueError("direct port evidence needs declared endpoints")
    nodes, overlaps = _validated_nodes(data, inventory_only=True)
    if ambiguous := sorted(overlaps & endpoints):
        raise ValueError(f"overlapping elaborated port slices at contract endpoint: {ambiguous[0]}")
    ports: dict[str, list[dict]] = {}
    endpoint_ids = set()
    for node in nodes.values():
        if node.get("kind") == "Port" and node["path"] in endpoints:
            ports.setdefault(node["path"], []).append(node)
            endpoint_ids.add(node["id"])
    adjacency: dict[int, list[dict]] = {i: [] for i in endpoint_ids}
    for edge in _validated_edges(data, nodes):
        if edge["source"] in endpoint_ids and edge["target"] in endpoint_ids:
            if type(edge.get("disabled", False)) is not bool:
                raise ValueError("invalid direct edge disabled flag")
            if not edge.get("disabled", False):
                if nodes[edge["source"]]["direction"] == "Out" and nodes[edge["target"]]["direction"] == "In":
                    bounds = edge.get("bounds")
                    source = nodes[edge["source"]]["bounds"]
                    if (not isinstance(bounds, list) or len(bounds) != 2
                            or any(type(bit) is not int for bit in bounds)
                            or min(bounds) < min(source) or max(bounds) > max(source)):
                        raise ValueError("direct edge outside source port bit bounds")
                adjacency[edge["source"]].append(edge)
    return ports, adjacency, sorted(overlaps)


def read_port_inventory_v4(path: Path) -> dict:
    """Report raw v4 Port records, not validated bit partitions or connections.

    The full-chip producer can emit partially overlapping slices for one
    port. Keep their distinct node identities and disclose overlapping paths.
    The strict graph reader still refuses these slices for connectivity proof.
    """
    data = _graph_data(path)
    if data["version"] != 4:
        raise ValueError("port inventory requires native slang-netlist schema v4")
    nodes, overlaps = _validated_nodes(data, inventory_only=True)
    edge_count = sum(1 for _ in _validated_edges(data, nodes))
    return {
        "native_netlist_schema_version": 4,
        "graph_nodes": len(nodes),
        "graph_edges": edge_count,
        "overlapping_port_slice_paths": sorted(overlaps),
        "ports": enumerate_ports(nodes),
    }


def locate(node: dict, file_table: list[str]) -> dict | None:
    loc = node.get("location")
    if not isinstance(loc, dict):
        return None
    idx = loc.get("fileIndex")
    if not isinstance(idx, int) or idx < 0 or idx >= len(file_table):
        return None
    return {"file": file_table[idx], "line": loc.get("line"),
            "column": loc.get("column")}


def enumerate_ports(nodes: dict[int, dict], prefix: str = "") -> list[dict]:
    values = []
    for item in nodes.values():
        if item.get("kind") == "Port" and str(item.get("path", "")).startswith(prefix):
            values.append({"id": item["id"], "path": item.get("path", ""),
                           "direction": item.get("direction"),
                           "bounds": item.get("bounds", [])})
    return sorted(values, key=lambda x: x["path"])


def trace(path: Path, source: str, target: str,
          *, max_depth: int = 128, max_visited: int = 200000) -> dict:
    data, nodes, adjacency = read_graph(path)
    ports: dict[str, list[dict]] = {}
    for port in enumerate_ports(nodes):
        ports.setdefault(port["path"], []).append(port)
    if source not in ports or target not in ports:
        missing = [s for s in (source, target) if s not in ports]
        raise ValueError(f"unknown elaborated port(s): {missing}")
    # A path name is a group of original bit-slice nodes, not a single ID.
    # A path-level trace demonstrates *some* static reachability only.
    # Use real_netlist_contract's explicit lane/edge assertions for bit proof.
    sources = [p["id"] for p in ports[source]]
    targets = {p["id"] for p in ports[target]}
    seen = set(sources)
    q = deque((src, 0) for src in sources)
    parent: dict[int, tuple[int, dict]] = {}
    truncated_by_depth = False
    reached = None
    while q:
        cur, depth = q.popleft()
        if cur in targets:
            reached = cur
            break
        if depth >= max_depth:
            # A bounded miss is inconclusive only if traversal actually
            # discarded unexplored outgoing paths. A terminal leaf is exhaustive.
            if any(edge["target"] not in seen for edge in adjacency[cur]):
                truncated_by_depth = True
            continue
        for edge in adjacency[cur]:
            nxt = edge["target"]
            if nxt in seen:
                continue
            seen.add(nxt)
            parent[nxt] = (cur, edge)
            q.append((nxt, depth + 1))
            if len(seen) > max_visited:
                raise ValueError("netlist trace exceeded explicit node visit bound")
    connected = reached is not None
    steps = []
    source_node = None
    if connected:
        cur = reached
        while cur not in sources:
            before, edge = parent[cur]
            node = nodes[cur]
            steps.append({"from": before, "to": cur,
                          "kind": node.get("kind"), "name": node.get("name"),
                          "path": node.get("path"),
                          "edge_kind": edge.get("edgeKind"),
                          "bit_bounds": edge.get("bounds"),
                          "source_location": locate(node, data["fileTable"])})
            cur = before
        source_node = cur
        steps.reverse()
    return {"schema_version": 1,
            "tool": "slang-netlist", "evidence": "elaborated_static_data_dependency",
            "source_port": source, "target_port": target,
            "source_node_id": source_node, "target_node_id": reached,
            "candidate_source_nodes": len(sources), "candidate_target_nodes": len(targets),
            "found": connected, "hop_limit": max_depth,
            "complete_under_limits": connected or not truncated_by_depth,
            "steps": steps,
            "warning": "A path-name trace proves some static reachability, not full bit coverage, protocol legality, or RTL behavior."}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("netlist", type=Path)
    cli.add_argument("--from-port")
    cli.add_argument("--to-port")
    cli.add_argument("--list-ports", action="store_true")
    cli.add_argument("--prefix", default="")
    cli.add_argument("--max-depth", type=int, default=128)
    cli.add_argument("--output", type=Path)
    a = cli.parse_args()
    if a.list_ports:
        _, nodes, _ = read_graph(a.netlist)
        obj = enumerate_ports(nodes, a.prefix)
    else:
        if not a.from_port or not a.to_port:
            cli.error("--from-port and --to-port are both required unless --list-ports")
        if a.max_depth < 1:
            cli.error("--max-depth must be positive")
        obj = trace(a.netlist, a.from_port, a.to_port, max_depth=a.max_depth)
    value = json.dumps(obj, indent=2) + "\n"
    if a.output:
        a.output.parent.mkdir(parents=True, exist_ok=True)
        a.output.write_text(value)
    else:
        print(value, end="")


if __name__ == "__main__":
    main()
