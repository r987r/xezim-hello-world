"""Exact structural bit identity from original slang-netlist v4 records.

Port bindings and continuous-assignment certificates come from the compiler.
They never substitute for original enabled ingress/egress edges. Every driver
of every selected destination bit is checked; arbitrary dependency reachability
cannot establish equality. Legacy unannotated artifacts use their old reader.
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
from pathlib import Path
import re

from real_netlist_contract import ConnectivityEvidenceError, _port_group
from signal_paths import _graph_data, _validated_nodes, _validated_edges


def _range(value, label):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(bit) is not int or bit < 0 for bit in value)
            or value[1] < value[0] or value[1] - value[0] > 65535):
        raise ConnectivityEvidenceError(label + ": invalid ascending bit bounds")
    return value[0], value[1]


def _symbol(value, label):
    if not isinstance(value, dict) or not isinstance(value.get("path"), str) or not value["path"]:
        raise ConnectivityEvidenceError(label + ": missing compiler symbol identity")
    return value["path"]


def _identity_parts(node):
    """The common native certificate validation for port and symbol cuts."""
    if (node.get("kind") != "Assignment" or not isinstance(node.get("bitIdentity"), dict)
            or "bitDependencies" in node):
        raise ConnectivityEvidenceError("missing/conflicting compiler Assignment.bitIdentity")
    certificate = node["bitIdentity"]
    source = _symbol(certificate.get("sourceSymbol"), "Assignment.bitIdentity")
    destination = _symbol(certificate.get("destinationSymbol"), "Assignment.bitIdentity")
    source_bounds = _range(certificate.get("sourceBounds"), "Assignment.bitIdentity")
    destination_bounds = _range(certificate.get("destinationBounds"), "Assignment.bitIdentity")
    if source_bounds[1] - source_bounds[0] != destination_bounds[1] - destination_bounds[0]:
        raise ConnectivityEvidenceError("non-identity compiler Assignment.bitIdentity widths")
    return source, destination, source_bounds, destination_bounds


@dataclass(frozen=True)
class BitLink:
    name: str
    source: str
    destination: str
    protocol: str
    source_width: int
    destination_width: int
    source_slice: tuple[int, int]
    destination_slice: tuple[int, int]
    source_direction: str
    destination_direction: str
    channel: str
    field: str
    relationship: str = "identity"
    condition: dict | None = None

    @property
    def width(self):
        return self.source_slice[1] - self.source_slice[0] + 1


def strict_links(spec):
    declarations = spec.get("links")
    if not isinstance(declarations, list) or not declarations or len(declarations) > 20000:
        raise ConnectivityEvidenceError("missing/oversized SoC bit contract")
    keys = set(BitLink.__dataclass_fields__) - {"condition"}
    names, mappings, result = set(), set(), []
    roots = {key: {domain[key] for domain in spec.get("clock_domains", {}).values() if key in domain}
             for key in ("clock", "reset")}
    for row in declarations:
        if not isinstance(row, dict) or set(row) - {"condition"} != keys:
            raise ConnectivityEvidenceError("malformed exact SoC bit declaration")
        strings = ("name", "source", "destination", "protocol", "channel", "field")
        if any(not isinstance(row[key], str) or not row[key] or len(row[key]) > 512 for key in strings):
            raise ConnectivityEvidenceError("invalid exact SoC bit identity")
        start, end = row["source"], row["destination"]
        source, destination = _range(row["source_slice"], row["name"]), _range(row["destination_slice"], row["name"])
        for width, bounds in ((row["source_width"], source), (row["destination_width"], destination)):
            if type(width) is not int or not 1 <= width <= 65536 or bounds[1] >= width:
                raise ConnectivityEvidenceError(row["name"] + ": slice outside declared full port width")
        identity = start, end, source, destination
        if (row["name"] in names or identity in mappings or start == end
                or source[1] - source[0] != destination[1] - destination[0]
                or row["source_direction"] not in ("In", "Out")
                or row["destination_direction"] not in ("In", "Out")
                or row["relationship"] not in ("identity", "reset_dependency", "guarded_identity")):
            raise ConnectivityEvidenceError(row["name"] + ": ambiguous exact SoC geometry")
        source_parent, destination_parent = start.rsplit(".", 1)[0], end.rsplit(".", 1)[0]
        if row["source_direction"] == "In" and not destination_parent.startswith(source_parent + "."):
            raise ConnectivityEvidenceError(row["name"] + ": input source must be an enclosing boundary")
        if row["destination_direction"] == "Out" and not source_parent.startswith(destination_parent + "."):
            raise ConnectivityEvidenceError(row["name"] + ": output sink must be an enclosing boundary")
        if row["protocol"] in ("clock", "reset"):
            if (start not in roots[row["protocol"]] or row["source_direction"] != "In"
                    or source != (0, 0) or destination != (0, 0)
                    or row["source_width"] != 1 or row["destination_width"] != 1):
                raise ConnectivityEvidenceError(row["name"] + ": undeclared root clock/reset policy")
        if row["relationship"] == "reset_dependency" and row["protocol"] != "reset":
            raise ConnectivityEvidenceError(row["name"] + ": dependency evidence is restricted to scalar reset")
        condition = row.get("condition")
        if row["relationship"] == "guarded_identity":
            if (not isinstance(condition, dict) or set(condition) != {"symbol", "bounds", "value"}
                    or not isinstance(condition["symbol"], str) or not condition["symbol"]
                    or _range(condition["bounds"], row["name"]) != (0, 0)
                    or type(condition["value"]) is not int or condition["value"] not in (0, 1)
                    or row["protocol"] in ("clock", "reset")):
                raise ConnectivityEvidenceError(row["name"] + ": invalid explicit structural guard")
        elif condition is not None:
            raise ConnectivityEvidenceError(row["name"] + ": unconditional contract cannot assume a guard")
        names.add(row["name"])
        mappings.add(identity)
        result.append(BitLink(**{**row, "source_slice": source, "destination_slice": destination}))
    return result


class Evidence:
    """Original nodes and all incoming drivers relevant to structural paths."""

    def __init__(self, data, endpoints):
        if data.get("version") != 4:
            raise ConnectivityEvidenceError("exact port evidence requires native schema v4")
        nodes, overlaps = _validated_nodes(data, inventory_only=True)
        if ambiguous := sorted(overlaps & endpoints):
            raise ConnectivityEvidenceError("overlapping elaborated endpoint slices: " + ambiguous[0])
        self.ports = {}
        for node in nodes.values():
            if node.get("kind") == "Port":
                self.ports.setdefault(node["path"], []).append(node)
        self.nodes = nodes
        self.incoming = {}
        self.edges = {}
        for index, edge in enumerate(_validated_edges(data, nodes)):
            if type(edge.get("disabled", False)) is not bool:
                raise ConnectivityEvidenceError("invalid native edge disabled flag")
            if edge.get("disabled", False):
                continue
            target = nodes[edge["target"]]
            if target.get("kind") == "Port" or "bitIdentity" in target or "bitDependencies" in target:
                self.incoming.setdefault(edge["target"], []).append(index)
                self.edges[index] = edge
        self.overlaps = sorted(overlaps)
        self.overlap_paths = overlaps

    @classmethod
    def read(cls, path, endpoints):
        return cls(_graph_data(Path(path)), endpoints)

    def altered(self, *, nodes=None, edges=None, removed=()):
        result = copy.copy(self)
        result.nodes = {**self.nodes, **(nodes or {})}
        result.edges = {**self.edges, **(edges or {})}
        for index in removed:
            result.edges.pop(index, None)
        result.ports = {path: [result.nodes[n["id"]] for n in group] for path, group in self.ports.items()}
        result.incoming = {}
        for index, edge in result.edges.items():
            result.incoming.setdefault(edge["target"], []).append(index)
        return result

    def _port_bit(self, node, symbol, symbol_bit):
        """Translate one actual symbol bit to this original formal-port node."""
        low, high = _range(node["bounds"], "port " + str(node["id"]))
        matches = set()
        certificates = []
        if node["path"] == symbol and low <= symbol_bit <= high:
            matches.add(symbol_bit)
        bindings = node.get("bindings", [])
        if not isinstance(bindings, list):
            raise ConnectivityEvidenceError("invalid compiler Port.bindings")
        for binding in bindings:
            if not isinstance(binding, dict):
                raise ConnectivityEvidenceError("invalid compiler Port binding")
            a, b = _range(binding.get("portBounds"), "Port.bindings")
            c, d = _range(binding.get("symbolBounds"), "Port.bindings")
            if b - a != d - c or a < low or b > high:
                raise ConnectivityEvidenceError("non-identity/out-of-node compiler Port binding")
            if _symbol(binding.get("symbol"), "Port.bindings") == symbol and c <= symbol_bit <= d:
                matches.add(a + symbol_bit - c)
                certificates.append((node["id"], a, b, symbol, c, d))
        if len(matches) > 1:
            raise ConnectivityEvidenceError("ambiguous compiler formal-port bit mapping")
        return (next(iter(matches)) if matches else None), certificates

    def _target_symbol_bit(self, node, bit, edge, reset_dependency=False):
        symbol = _symbol(edge.get("symbol"), "enabled edge")
        low, high = _range(edge.get("bounds"), "enabled edge")
        if edge.get("edgeKind", "None") != "None":
            raise ConnectivityEvidenceError("conditional/control dependency is not bit identity")
        candidates = []
        if not isinstance(node.get("bindings", []), list):
            raise ConnectivityEvidenceError("invalid compiler Port.bindings")
        # Port metadata, rather than overlap of unrelated numeric coordinates,
        # determines which actual bit supplies this formal bit.
        if symbol == node["path"] and low <= bit <= high:
            candidates.append((bit, []))
        for binding in node.get("bindings", []):
            a, b = _range(binding.get("portBounds"), "Port.bindings")
            c, d = _range(binding.get("symbolBounds"), "Port.bindings")
            if b - a != d - c:
                raise ConnectivityEvidenceError("non-identity compiler Port binding")
            if _symbol(binding.get("symbol"), "Port.bindings") == symbol and a <= bit <= b:
                actual = c + bit - a
                if low <= actual <= high:
                    translated, certificates = self._port_bit(node, symbol, actual)
                    if translated != bit:
                        raise ConnectivityEvidenceError("inconsistent compiler Port mapping")
                    candidates.append((actual, certificates))
        if not candidates and reset_dependency and bit == 0 and (low, high) == (0, 0):
            candidates.append((0, []))
        if not candidates:
            # An edge matching a known binding but covering another field is
            # unrelated to this bit. An unknown mapping cannot be discarded.
            known = symbol == node["path"] or any(
                _symbol(b.get("symbol"), "Port.bindings") == symbol for b in node.get("bindings", []))
            if not known:
                raise ConnectivityEvidenceError("enabled driver has no exact destination Port binding")
            return None
        if len({value for value, _ in candidates}) != 1:
            raise ConnectivityEvidenceError("ambiguous destination Port bit mapping")
        return candidates[0]

    def prove(self, link):
        source_nodes = _port_group(self.ports, link.source, link.source_width, link.name)
        target_nodes = _port_group(self.ports, link.destination, link.destination_width, link.name)
        for group, direction in ((source_nodes, link.source_direction), (target_nodes, link.destination_direction)):
            if any(node["direction"] != direction for node in group):
                raise ConnectivityEvidenceError(link.name + ": declared port direction mismatch")
        source_ids = {node["id"] for node in source_nodes}
        used_edges, used_bindings, used_aliases, used_conditionals = set(), set(), set(), set()
        reached = {node["id"]: set() for node in source_nodes}
        cache = {}

        def guarded_assignment(node, bit, symbol, trail, key):
            """Prove a declared arm only, after checking both original arms and guard."""
            clauses = node["bitDependencies"]
            if link.relationship != "guarded_identity" or not isinstance(clauses, list) or len(clauses) != 2:
                raise ConnectivityEvidenceError("conditional dependency requires one explicit declared guard")
            arms, expected = {}, link.condition
            destination = None
            for clause in clauses:
                if not isinstance(clause, dict):
                    raise ConnectivityEvidenceError("invalid conditional assignment certificate")
                condition = clause.get("condition", {})
                value = condition.get("value")
                if (type(value) is not int or value not in (0, 1) or value in arms
                        or _symbol(condition.get("symbol"), "conditional predicate") != expected["symbol"]
                        or _range(condition.get("bounds"), "conditional predicate") != tuple(expected["bounds"])):
                    raise ConnectivityEvidenceError("compiler condition differs from declared structural guard")
                bounds = _range(clause.get("destinationBounds"), "conditional destination")
                actual_destination = _symbol(clause.get("destinationSymbol"), "conditional destination"), bounds
                if destination is not None and destination != actual_destination:
                    raise ConnectivityEvidenceError("conditional arms have different destination coordinates")
                destination = actual_destination
                constant = clause.get("constantBits")
                if constant is None:
                    source = _symbol(clause.get("sourceSymbol"), "conditional source")
                    source_bounds = _range(clause.get("sourceBounds"), "conditional source")
                    if source_bounds[1] - source_bounds[0] != bounds[1] - bounds[0]:
                        raise ConnectivityEvidenceError("conditional source/destination widths differ")
                    arms[value] = {"clause": clause, "symbol": source, "bounds": source_bounds, "covered": set()}
                else:
                    if (not isinstance(constant, str) or not re.fullmatch("[01]+", constant)
                            or len(constant) != bounds[1] - bounds[0] + 1
                            or "sourceSymbol" in clause or "sourceBounds" in clause):
                        raise ConnectivityEvidenceError("invalid conditional constant certificate")
                    arms[value] = {"clause": clause, "constant": constant, "drivers": []}
            destination_symbol, (start, stop) = destination
            if symbol != destination_symbol or not start <= bit <= stop:
                raise ConnectivityEvidenceError("edge does not match conditional assignment destination")
            selected_arm = arms[expected["value"]]
            if "constant" in selected_arm:
                raise ConnectivityEvidenceError("declared conditional arm is constant, not the expected source")
            relevant, origins, predicate = 0, set(), []
            wanted = selected_arm["bounds"][0] + bit - start
            for edge_id in self.incoming.get(node["id"], []):
                edge = self.edges.get(edge_id)
                if edge is None:
                    continue
                low, high = _range(edge.get("bounds"), "conditional ingress")
                edge_symbol = edge.get("symbol", {}).get("path")
                source_node = self.nodes[edge["source"]]
                if edge.get("edgeKind", "None") != "None":
                    raise ConnectivityEvidenceError("unaccounted conditional control edge")
                matched = False
                if edge_symbol == expected["symbol"] and (low, high) == tuple(expected["bounds"]):
                    if (source_node.get("kind") != "Port" or source_node.get("path") != expected["symbol"]
                            or source_node.get("direction") != "In" or source_node.get("bounds") != expected["bounds"]
                            or source_node["path"] in self.overlap_paths):
                        raise ConnectivityEvidenceError("guard is not the exact original scalar input Port")
                    predicate.append(edge_id)
                    matched = True
                for value, arm in arms.items():
                    if "constant" in arm:
                        if source_node.get("kind") != "Constant" or edge_symbol:
                            continue
                        constant = re.fullmatch(r"(\d+)'([sS]?)([bBoOdDhH])([0-9a-fA-F_]+)", str(source_node.get("value")))
                        if constant is None or source_node.get("width") != len(arm["constant"]):
                            continue
                        radix = {"b": 2, "o": 8, "d": 10, "h": 16}[constant[3].lower()]
                        try:
                            number = int(constant[4].replace("_", ""), radix)
                        except ValueError:
                            continue
                        if (int(constant[1]) != source_node["width"] or number >= 1 << source_node["width"]
                                or format(number, f"0{source_node['width']}b") != arm["constant"]):
                            continue
                        arm["drivers"].append(edge_id)
                        matched = True
                    elif edge_symbol == arm["symbol"] and arm["bounds"][0] <= low <= high <= arm["bounds"][1]:
                        arm["covered"].update(range(low, high + 1))
                        matched = True
                        if value == expected["value"] and low <= wanted <= high:
                            relevant += 1
                            origins.update(visit(edge["source"], wanted, edge_symbol, trail | {key}))
                if not matched:
                    raise ConnectivityEvidenceError("unaccounted/competing driver on conditional assignment")
                used_edges.add(edge_id)
            if len(predicate) != 1:
                raise ConnectivityEvidenceError("missing/ambiguous original predicate edge")
            for arm in arms.values():
                if "constant" in arm:
                    if len(arm["drivers"]) != 1:
                        raise ConnectivityEvidenceError("missing/ambiguous original conditional constant driver")
                elif arm["covered"] != set(range(arm["bounds"][0], arm["bounds"][1] + 1)):
                    raise ConnectivityEvidenceError("missing original conditional data-arm bit(s)")
            if not relevant:
                raise ConnectivityEvidenceError("missing original selected conditional arm")
            used_conditionals.add(node["id"])
            return origins

        def visit(node_id, bit, symbol=None, trail=frozenset()):
            key = node_id, bit, symbol
            if key in trail or len(trail) > 64:
                raise ConnectivityEvidenceError("cyclic/oversized structural identity path")
            if key in cache:
                return cache[key]
            node = self.nodes[node_id]
            if "bitIdentity" in node and "bitDependencies" in node:
                raise ConnectivityEvidenceError("conflicting unconditional and conditional assignment certificates")
            if node.get("kind") == "Port":
                if node["path"] in self.overlap_paths:
                    raise ConnectivityEvidenceError("ambiguous overlapping intermediate Port slices")
                if symbol is not None:
                    bit, certificates = self._port_bit(node, symbol, bit)
                    if bit is None:
                        raise ConnectivityEvidenceError("enabled driver has no exact source Port binding")
                    used_bindings.update(certificates)
                if node_id in source_ids:
                    result = {(node_id, bit)}
                    cache[key] = result
                    return result
                origins = set()
                relevant = 0
                for edge_id in self.incoming.get(node_id, []):
                    edge = self.edges.get(edge_id)
                    if edge is None:
                        continue
                    if (not edge.get("symbol", {}).get("path")
                            and self.nodes[edge["source"]].get("kind") == "Constant"):
                        raise ConnectivityEvidenceError(
                            "missing/uncertified driver: Constant at destination bit " + str(bit))
                    mapped = self._target_symbol_bit(node, bit, edge, link.relationship == "reset_dependency")
                    if mapped is None:
                        continue
                    actual, certificates = mapped
                    relevant += 1
                    used_edges.add(edge_id)
                    used_bindings.update(certificates)
                    origins.update(visit(edge["source"], actual, _symbol(edge["symbol"], "edge"), trail | {key}))
                if not relevant:
                    raise ConnectivityEvidenceError("missing enabled driver for original destination bit")
            elif node.get("kind") == "Assignment" and isinstance(node.get("bitIdentity"), dict):
                source_symbol, destination_symbol, (a, b), (c, d) = _identity_parts(node)
                if symbol != destination_symbol or not c <= bit <= d:
                    raise ConnectivityEvidenceError("edge does not match compiler Assignment.bitIdentity")
                wanted = a + bit - c
                origins, relevant = set(), 0
                for edge_id in self.incoming.get(node_id, []):
                    edge = self.edges.get(edge_id)
                    if edge is None:
                        continue
                    low, high = _range(edge.get("bounds"), "assignment ingress")
                    if (_symbol(edge.get("symbol"), "assignment ingress") != source_symbol
                            or edge.get("edgeKind", "None") != "None" or low < a or high > b):
                        raise ConnectivityEvidenceError("competing/control driver on certified assignment")
                    if low <= wanted <= high:
                        relevant += 1
                        used_edges.add(edge_id)
                        origins.update(visit(edge["source"], wanted, source_symbol, trail | {key}))
                if not relevant:
                    raise ConnectivityEvidenceError("missing enabled ingress of certified assignment")
                used_aliases.add(node_id)
            elif node.get("kind") == "Assignment" and "bitDependencies" in node:
                origins = guarded_assignment(node, bit, symbol, trail, key)
            else:
                raise ConnectivityEvidenceError("missing/uncertified driver: " + str(node.get("kind")))
            cache[key] = origins
            return origins

        try:
            for target in target_nodes:
                low = max(target["bounds"][0], link.destination_slice[0])
                high = min(target["bounds"][1], link.destination_slice[1])
                for bit in range(low, high + 1):
                    wanted = link.source_slice[0] + bit - link.destination_slice[0]
                    origins = visit(target["id"], bit)
                    if not origins or any(node not in source_ids or source_bit != wanted for node, source_bit in origins):
                        raise ConnectivityEvidenceError(
                            f"bit identity mismatch or competing driver at destination bit {bit}; expected source bit {wanted}")
                    for node, source_bit in origins:
                        reached[node].add(source_bit)
            for node in source_nodes:
                required = set(range(max(node["bounds"][0], link.source_slice[0]),
                                     min(node["bounds"][1], link.source_slice[1]) + 1))
                if missing := required - reached[node["id"]]:
                    raise ConnectivityEvidenceError("missing original source replica bit(s) " + str(sorted(missing)[:8]))
            if link.relationship == "guarded_identity" and not used_conditionals:
                raise ConnectivityEvidenceError("declared guard has no original conditional certificate")
        except ConnectivityEvidenceError as error:
            raise ConnectivityEvidenceError(link.name + ": " + str(error)) from error
        target_ids = {node["id"] for node in target_nodes}
        structural = used_aliases or any(self.edges[i]["source"] not in source_ids
                                        or self.edges[i]["target"] not in target_ids for i in used_edges)
        scope = ("root_reset_dependency_not_polarity_or_timing" if link.relationship == "reset_dependency"
                 else "conditional_structural_bit_identity_under_declared_guard" if used_conditionals
                 else "exact_structural_port_binding_via_compiler_bit_identity" if structural
                 else "exact_direct_port_binding_with_compiler_coordinates")
        return {"name": link.name, "protocol": link.protocol, "channel": link.channel, "field": link.field,
                "source": link.source, "destination": link.destination,
                "source_slice": list(link.source_slice), "destination_slice": list(link.destination_slice),
                "packed_slice": list(link.source_slice if link.source_width >= link.destination_width else link.destination_slice),
                "connected_bit_count": link.width, "source_port_width": link.source_width,
                "destination_port_width": link.destination_width,
                "source_nodes": [n["id"] for n in source_nodes], "destination_nodes": [n["id"] for n in target_nodes],
                "directed_enabled_edge_witnesses": [{"edge_index": i, **self.edges[i]} for i in sorted(used_edges)],
                "port_binding_witnesses": [{"node": n, "port_bounds": [a, b], "symbol": p,
                                            "symbol_bounds": [c, d]} for n, a, b, p, c, d in sorted(used_bindings)],
                "assignment_identity_witnesses": [{"node": n, **self.nodes[n]["bitIdentity"]} for n in sorted(used_aliases)],
                "conditional_assignment_witnesses": [{"node": n, "bitDependencies": self.nodes[n]["bitDependencies"]}
                                                      for n in sorted(used_conditionals)],
                "condition": link.condition,
                "scope": scope}


class SymbolEvidence:
    """Single continuous aliases between compiler-reported internal symbols.

    Internal symbols are cuts in the native dependency graph, not fabricated
    Port or Variable nodes. Upstream production and downstream use may be
    procedural. Equality is proved only across each certified continuous
    assignment, including every original ingress and destination driver.
    """

    def __init__(self, data, symbols):
        if data.get("version") != 4 or not isinstance(symbols, dict) or not symbols:
            raise ConnectivityEvidenceError("internal symbol evidence requires native schema v4 and geometry")
        self.nodes, _ = _validated_nodes(data, inventory_only=True)
        self.file_table = data["fileTable"]
        self.symbols = symbols
        self.aliases = {}
        for node in self.nodes.values():
            certificate = node.get("bitIdentity")
            if isinstance(certificate, dict):
                destination = certificate.get("destinationSymbol", {}).get("path")
                if destination in symbols:
                    self.aliases.setdefault(destination, []).append(node)
        alias_ids = {node["id"] for group in self.aliases.values() for node in group}
        self.edges, self.incoming, self.outgoing, self.symbol_edges = {}, {}, {}, {}
        for index, edge in enumerate(_validated_edges(data, self.nodes)):
            if type(edge.get("disabled", False)) is not bool:
                raise ConnectivityEvidenceError("invalid native edge disabled flag")
            if edge.get("disabled", False):
                continue
            symbol = edge.get("symbol", {}).get("path")
            if symbol in symbols or edge["target"] in alias_ids or edge["source"] in alias_ids:
                self.edges[index] = edge
                self.incoming.setdefault(edge["target"], []).append(index)
                self.outgoing.setdefault(edge["source"], []).append(index)
                if symbol in symbols:
                    self.symbol_edges.setdefault(symbol, []).append(index)

    @classmethod
    def read(cls, path, symbols):
        return cls(_graph_data(Path(path)), symbols)

    def altered(self, *, nodes=None, edges=None, removed=()):
        """Revalidate mutations of the original retained native records."""
        native_edges = {**self.edges, **(edges or {})}
        for index in removed:
            native_edges.pop(index, None)
        ids = {node["id"] for group in self.aliases.values() for node in group}
        ids.update(edge[key] for edge in native_edges.values() for key in ("source", "target"))
        native_nodes = {identifier: self.nodes[identifier] for identifier in ids}
        native_nodes.update(nodes or {})
        return SymbolEvidence({"version": 4, "fileTable": self.file_table,
                               "nodes": list(native_nodes.values()),
                               "edges": list(native_edges.values())}, self.symbols)

    def _location(self, location):
        if (not isinstance(location, dict) or type(location.get("fileIndex")) is not int
                or not 0 <= location["fileIndex"] < len(self.file_table)
                or type(location.get("line")) is not int or location["line"] < 1
                or type(location.get("column")) is not int or location["column"] < 1):
            raise ConnectivityEvidenceError("internal symbol certificate lacks original source location")
        return f"{self.file_table[location['fileIndex']]}:{location['line']}:{location['column']}"

    def prove(self, link):
        try:
            source, destination, width = link["source"], link["destination"], link["width"]
            if type(width) is not int or not 1 <= width <= 65536 or source == destination:
                raise ConnectivityEvidenceError("invalid internal symbol geometry")
            for path in (source, destination):
                row = self.symbols.get(path, {})
                if row.get("width") != width or row.get("driver_count", 0) < 1:
                    raise ConnectivityEvidenceError("missing/mismatched frontend internal symbol geometry")
            if self.symbols[destination]["driver_count"] != 1:
                raise ConnectivityEvidenceError("competing frontend driver on internal destination symbol")
            candidates = self.aliases.get(destination, [])
            if len(candidates) != 1:
                raise ConnectivityEvidenceError("missing/competing certified internal symbol assignment")
            node = candidates[0]
            actual_source, actual_destination, source_bounds, destination_bounds = _identity_parts(node)
            bounds = (0, width - 1)
            if (actual_source != source or actual_destination != destination
                    or source_bounds != bounds or destination_bounds != bounds):
                raise ConnectivityEvidenceError("internal symbol bit identity differs from declared field mapping")
            certificate = node["bitIdentity"]
            for side, path in (("sourceSymbol", source), ("destinationSymbol", destination)):
                if self._location(certificate[side].get("location")) != self.symbols[path]["location"]:
                    raise ConnectivityEvidenceError("internal symbol certificate differs from original frontend location")
            location = self._location(node.get("location"))
            if location.rsplit(":", 2)[0] != self.symbols[destination]["location"].rsplit(":", 2)[0]:
                raise ConnectivityEvidenceError("internal symbol assignment is outside the selected source")
            incoming = self.incoming.get(node["id"], [])
            source_driver_bits, ingress_bits = {}, {}
            for index in self.symbol_edges.get(source, []):
                edge = self.edges[index]
                low, high = _range(edge.get("bounds"), "internal source symbol edge")
                if high >= width:
                    raise ConnectivityEvidenceError("original internal source edge exceeds frontend width")
                source_driver_bits.setdefault(edge["source"], set()).update(range(low, high + 1))
            for index in incoming:
                edge = self.edges[index]
                low, high = _range(edge.get("bounds"), "internal alias ingress")
                if (_symbol(edge.get("symbol"), "internal alias ingress") != source
                        or edge.get("edgeKind", "None") != "None" or high >= width
                        or edge["source"] == node["id"]
                        or self.nodes[edge["source"]].get("kind") == "Constant"):
                    raise ConnectivityEvidenceError("competing/control driver on certified internal alias")
                ingress_bits.setdefault(edge["source"], set()).update(range(low, high + 1))
            if (not ingress_bits or set().union(*ingress_bits.values()) != set(range(width))
                    or ingress_bits != source_driver_bits):
                raise ConnectivityEvidenceError("missing original internal alias ingress or source driver bits")
            outgoing = self.outgoing.get(node["id"], [])
            consumed_bits, model_bits = set(), set()
            model_edges, outside_edges = [], []
            model_file = self.symbols[destination]["location"].rsplit(":", 2)[0]
            for index in self.symbol_edges.get(destination, []):
                edge = self.edges[index]
                if edge["source"] != node["id"]:
                    raise ConnectivityEvidenceError("competing original driver on internal destination symbol")
            for index in outgoing:
                edge = self.edges[index]
                low, high = _range(edge.get("bounds"), "internal alias egress")
                if (_symbol(edge.get("symbol"), "internal alias egress") != destination
                        or edge.get("edgeKind", "None") != "None" or high >= width
                        or edge["target"] == node["id"]):
                    raise ConnectivityEvidenceError("uncertified internal destination consumer coordinates")
                consumed_bits.update(range(low, high + 1))
                target_file = self._location(self.nodes[edge["target"]].get("location")).rsplit(":", 2)[0]
                if target_file == model_file:
                    model_bits.update(range(low, high + 1))
                    model_edges.append(index)
                else:
                    outside_edges.append(index)
            if link["consumer_required"] and model_bits != set(range(width)):
                raise ConnectivityEvidenceError("missing original internal model consumer bits")
            if not link["consumer_required"] and model_bits:
                raise ConnectivityEvidenceError("declared unconsumed model field gained a model consumer; review the contract")
        except ConnectivityEvidenceError as error:
            raise ConnectivityEvidenceError(link["name"] + ": " + str(error)) from error
        return {"name": link["name"], "protocol": "dfi", "phase": link["phase"], "field": link["field"],
                "source": source, "destination": destination, "source_slice": list(bounds),
                "destination_slice": list(bounds), "declared_bit_count": width,
                "consumed_bit_count": len(consumed_bits), "consumer_observed": bool(consumed_bits),
                "internal_model_consumed_bit_count": len(model_bits),
                "internal_model_consumer_observed": bool(model_bits),
                "outside_controller_only": bool(consumed_bits) and not model_bits,
                "consumer_class": ("model" if model_bits else "observation_only" if consumed_bits else "unconsumed"),
                "source_frontend_symbol": self.symbols[source],
                "destination_frontend_symbol": self.symbols[destination],
                "assignment_identity_witness": {"node": node["id"], "location": location, **certificate},
                "original_ingress_edges": [{"edge_index": i, **self.edges[i]} for i in incoming],
                "original_egress_edges": [{"edge_index": i, **self.edges[i]} for i in outgoing],
                "internal_model_consumer_edge_indices": model_edges,
                "outside_controller_consumer_edge_indices": outside_edges,
                "scope": ("exact_internal_symbol_alias_with_original_ingress_and_egress" if consumed_bits
                          else "compiler_declared_unconsumed_internal_symbol_alias")}


def negative_controls(evidence, declarations, proofs):
    """Adversarial graph copies are distinct from separately re-exported RTL."""
    pairs = list(zip(declarations, proofs))
    data = [(link, proof) for link, proof in pairs if link.protocol not in ("clock", "reset")]
    choices = {
        "disconnected_data": next(iter(data), None),
        "truncated_data": next(((link, proof) for link, proof in data if link.width > 1), None),
        "missing_ready": next(((link, proof) for link, proof in data if link.field == "ready"), None),
        "swapped_target": next(((link, proof) for link, proof in data if link.field == "id"), None),
        "invalid_id_width": next(((link, proof) for link, proof in data if link.field == "id"), None),
        "same_width_bit_swap": next(((link, proof) for link, proof in data if link.width > 1), None),
        "wrong_direction": next(iter(data), None),
        "mismatched_reset": next(((link, proof) for link, proof in pairs if link.protocol == "reset"), None),
        "foreign_clock": next(((link, proof) for link, proof in pairs if link.protocol == "clock"), None),
        "competing_driver": next(iter(data), None),
    }
    result = []
    for name, candidate in choices.items():
        if candidate is None:
            raise ConnectivityEvidenceError("negative control has no declared candidate: " + name)
        link, proof = candidate
        targets = set(proof["destination_nodes"])
        terminal = [item for item in proof["directed_enabled_edge_witnesses"] if item["target"] in targets]
        if not terminal:
            raise ConnectivityEvidenceError("positive witness missing before negative control")
        item = terminal[0]
        edge_id = item["edge_index"]
        node = copy.deepcopy(evidence.nodes[item["target"]])
        if name == "wrong_direction":
            node["direction"] = "Out" if node["direction"] == "In" else "In"
            bad = evidence.altered(nodes={node["id"]: node})
        elif name == "invalid_id_width":
            node["bounds"][1] -= 1
            bad = evidence.altered(nodes={node["id"]: node})
        elif name == "same_width_bit_swap":
            binding = next((row for row in node.get("bindings", [])
                            if row["portBounds"][0] <= link.destination_slice[0]
                            and row["portBounds"][1] >= link.destination_slice[0] + 1), None)
            if binding is None:
                raise ConnectivityEvidenceError("bit-swap control needs original explicit Port binding")
            low, high = binding["portBounds"]
            actual = binding["symbolBounds"][0]
            first = link.destination_slice[0]
            replacements = []
            for a, b, c in ((low, first - 1, actual),
                            (first, first, actual + first - low + 1),
                            (first + 1, first + 1, actual + first - low),
                            (first + 2, high, actual + first + 2 - low)):
                if a <= b:
                    replacements.append({**binding, "portBounds": [a, b], "symbolBounds": [c, c + b - a]})
            node["bindings"] = [row for row in node["bindings"] if row is not binding] + replacements
            bad = evidence.altered(nodes={node["id"]: node})
        elif name == "truncated_data":
            edge = copy.deepcopy(evidence.edges[edge_id])
            if edge["bounds"][0] == edge["bounds"][1]:
                bad = evidence.altered(removed=[edge_id])
            else:
                edge["bounds"][1] -= 1
                bad = evidence.altered(edges={edge_id: edge})
        elif name in ("mismatched_reset", "foreign_clock", "competing_driver"):
            foreign_path = "soc_top.clk_i" if name == "mismatched_reset" else "soc_top.rst_ni"
            foreign = evidence.ports[foreign_path][0]
            edge = {**evidence.edges[edge_id], "source": foreign["id"],
                    "symbol": {"path": foreign_path}, "bounds": [0, 0]}
            key = max(evidence.edges) + 1 if name == "competing_driver" else edge_id
            bad = evidence.altered(edges={key: edge})
        elif name == "swapped_target":
            foreign = next(n for path, group in evidence.ports.items()
                           if path != link.destination for n in group if n["direction"] == "In")
            bad = evidence.altered(edges={edge_id: {**evidence.edges[edge_id], "target": foreign["id"]}})
        else:
            bad = evidence.altered(removed=[edge["edge_index"] for edge in terminal])
        try:
            bad.prove(link)
        except ConnectivityEvidenceError as error:
            result.append({"name": name, "contract": link.name, "rejected": True,
                           "diagnostic": str(error),
                           "scope": "mutation_of_original_selected_edge_projection_not_RTL_reexport"})
        else:
            raise ConnectivityEvidenceError("negative control incorrectly accepted: " + name)
    return result
