"""Versioned contracts for the existing subsystem implementations and adapters.

Contracts select source/emitter contributions and validate declared connections.
They do not replace the independent compiled-port or runtime evidence checkers.
"""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re

IDENT = re.compile(r"^[a-z][a-z0-9_]*$")
PROTOCOLS = frozenset(("axi4", "axi4_lite", "axis", "gmii", "pcie_tlp", "dfi", "clock", "reset"))
DIRECTIONS = frozenset(("input", "output"))
ROLES = frozenset(("initiator", "target", "signal"))


@dataclass(frozen=True)
class Port:
    name: str
    protocol: str
    direction: str
    role: str
    width: int
    clock: str
    addr_width: int | None = None
    id_width: int | None = None
    user_width: int | None = None
    reset: str | None = None

    def __post_init__(self):
        if not IDENT.fullmatch(self.name):
            raise ValueError("bad subsystem port name")
        if self.protocol not in PROTOCOLS or self.direction not in DIRECTIONS or self.role not in ROLES:
            raise ValueError("bad protocol/direction/role")
        if type(self.width) is not int or self.width < 1 or self.width > 1024:
            raise ValueError("bad port width")
        if not IDENT.fullmatch(self.clock):
            raise ValueError("bad clock reference")
        if self.protocol in ("clock", "reset") and (self.width != 1 or self.role != "signal"):
            raise ValueError("clock/reset must be a one-bit signal")
        for value in (self.addr_width, self.id_width, self.user_width):
            if value is not None and (type(value) is not int or not 1 <= value <= 1024):
                raise ValueError("invalid bus geometry")
        if self.reset is not None and not IDENT.fullmatch(self.reset):
            raise ValueError("bad reset reference")


@dataclass(frozen=True)
class Implementation:
    """An existing implementation's ordered, repository-relative contributions."""

    name: str
    kind: str
    emitter: str
    rtl_module: str
    local_sources: tuple[str, ...] = ()
    source_providers: tuple[str, ...] = ()
    schema_version: int = 1
    native_bus: str | None = None
    native_adapter: str | None = None

    def __post_init__(self):
        if self.schema_version != 1 or any(not IDENT.fullmatch(value) for value in
                (self.name, self.kind, self.emitter, self.rtl_module)):
            raise ValueError("invalid implementation contract")
        if (len(set(self.local_sources)) != len(self.local_sources)
                or len(set(self.source_providers)) != len(self.source_providers)):
            raise ValueError("duplicate source contribution")
        for value in self.local_sources:
            path = PurePosixPath(value)
            if (not value or path.is_absolute() or '..' in path.parts
                    or path.as_posix() != value or '\\' in value):
                raise ValueError("source contribution must be repository-relative")
        if any(not IDENT.fullmatch(value) for value in self.source_providers):
            raise ValueError("invalid source provider")
        if ((self.native_bus is None) != (self.native_adapter is None)
                or any(value is not None and not IDENT.fullmatch(value)
                       for value in (self.native_bus, self.native_adapter))):
            raise ValueError("invalid native bus/adapter contract")


@dataclass(frozen=True)
class SubsystemContract:
    kind: str
    clock_domains: tuple[str, ...]
    ports: tuple[Port, ...]
    emitter: str

    def __post_init__(self):
        if not IDENT.fullmatch(self.kind) or not IDENT.fullmatch(self.emitter):
            raise ValueError("bad kind/emitter")
        if not self.clock_domains or len(set(self.clock_domains)) != len(self.clock_domains):
            raise ValueError("invalid clocks")
        if any(not IDENT.fullmatch(x) for x in self.clock_domains):
            raise ValueError("bad clock domain")
        if not self.ports or len({p.name for p in self.ports}) != len(self.ports):
            raise ValueError("missing/duplicate ports")
        if any(p.clock not in self.clock_domains for p in self.ports):
            raise ValueError("port clock not declared")


class Registry:
    def __init__(self):
        self._kinds = {}
        self._implementations = {}

    def register(self, contract: SubsystemContract):
        if contract.kind in self._kinds:
            raise ValueError("duplicate subsystem type registration")
        self._kinds[contract.kind] = contract

    def resolve(self, kind: str) -> SubsystemContract:
        try:
            return self._kinds[kind]
        except KeyError as exc:
            raise ValueError(f"subsystem type {kind!r} has no emitter") from exc

    def register_implementation(self, contract: Implementation):
        self.resolve(contract.kind)
        if contract.name in self._implementations:
            raise ValueError("duplicate implementation registration")
        self._implementations[contract.name] = contract

    def implementation(self, name: str) -> Implementation:
        try:
            return self._implementations[name]
        except KeyError as exc:
            raise ValueError(f"implementation {name!r} has no registered emitter/source provider") from exc

    def check_link(self, source_kind: str, source_port: str,
                   dest_kind: str, dest_port: str, *, cdc: bool = False):
        src = next((p for p in self.resolve(source_kind).ports if p.name == source_port), None)
        dst = next((p for p in self.resolve(dest_kind).ports if p.name == dest_port), None)
        if src is None or dst is None:
            raise ValueError("unknown required port")
        return self.check_ports(src, dst, cdc=cdc)

    @staticmethod
    def check_ports(src: Port, dst: Port, *, cdc: bool = False):
        """Check an actual instance binding with its resolved bus geometry."""
        if src.direction != "output" or dst.direction != "input" or src.protocol != dst.protocol:
            raise ValueError("protocol or direction mismatch")
        if src.width != dst.width:
            raise ValueError("bus width mismatch")
        for key in ("addr_width", "id_width", "user_width"):
            if getattr(src, key) != getattr(dst, key):
                raise ValueError(f"{key} mismatch")
        if src.clock != dst.clock and not cdc:
            raise ValueError("unresolved clock-domain crossing")
        if src.reset != dst.reset:
            raise ValueError("reset ownership mismatch")
        if src.protocol in ("axi4", "axi4_lite") and src.role != "initiator":
            raise ValueError("AXI source must be initiator")
        if src.protocol in ("axi4", "axi4_lite") and dst.role != "target":
            raise ValueError("AXI sink must be target")
        return {"protocol": src.protocol, "bits": src.width,
                "cdc_required": src.clock != dst.clock, "evidence": "declarative_only"}
