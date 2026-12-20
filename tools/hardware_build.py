"""Shared pinned source selection and the authored combined hardware build.

The regression runner and independent generator use these same Bender inputs
and existing RTL/firmware emitters. This module never dispatches a test.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
INPUT = "config/hardware-builds.yaml"
COMBINED = "ethernet-ddr-pcie"
PROFILE = "chip-ethernet-ddr-pcie"


def load_catalog(root: Path = ROOT) -> dict:
    path = root / INPUT
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing authored hardware build input")
    value = yaml.safe_load(path.read_text())
    if (not isinstance(value, dict)
            or set(value) != {"schema_version", "upstream_noc", "builds"}
            or value["schema_version"] != 1
            or set(value["builds"]) != {COMBINED}):
        raise ValueError("unsupported hardware build input")
    noc = value["upstream_noc"]
    if (not isinstance(noc, dict) or set(noc) != {"targets", "exclude_paths"}
            or any(not isinstance(noc[key], list) or not noc[key]
                   or any(not isinstance(item, str) or not item for item in noc[key])
                   for key in noc)):
        raise ValueError("invalid shared NoC source policy")
    for pattern in noc["exclude_paths"]:
        re.compile(pattern)
    build = value["builds"][COMBINED]
    fields = {"soc_config", "sources", "ip", "bender_targets", "top", "args", "firmware_options"}
    flags = {"pcie_host_mode", "ethernet_cpu_mode", "real_ddr_mode", "combined_mode"}
    if (not isinstance(build, dict) or set(build) != fields
            or build["soc_config"] != "config/soc.yaml"
            or build["sources"] != "noc" or build["top"] != "full_chip_tb"
            or build["args"] != []
            or not isinstance(build["firmware_options"], dict)
            or set(build["firmware_options"]) != flags
            or any(build["firmware_options"][key] is not True for key in flags)
            or any(not isinstance(build[key], list) or not build[key]
                   or len(set(build[key])) != len(build[key])
                   or any(not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", item)
                          for item in build[key]) for key in ("ip", "bender_targets"))):
        raise ValueError("unsupported combined hardware selection; source review required")
    return value


def load_build(name: str = COMBINED, *, root: Path = ROOT) -> dict:
    catalog = load_catalog(root)
    if name not in catalog["builds"]:
        raise ValueError("unknown hardware build: " + name)
    return copy.deepcopy(catalog["builds"][name])


def regression_noc_policy(value: dict, *, root: Path = ROOT) -> dict:
    policy = load_catalog(root)["upstream_noc"]
    # A loaded config can be passed back by validation/tests; it must still
    # agree exactly with the one authored hardware source policy.
    if value not in ({"hardware_input": INPUT}, policy):
        raise ValueError("regression NoC sources disagree with the hardware input")
    return copy.deepcopy(policy)


def require_compatible_regression(definition: dict, *, root: Path = ROOT) -> dict:
    build = load_build(root=root)
    if (definition.get("firmware_mode") != "ethernet_ddr_pcie"
            or any(definition.get(key, [] if key == "args" else None) != build[key]
                   for key in ("sources", "ip", "bender_targets", "top", "args"))):
        raise ValueError("combined regression disagrees with the authored hardware build")
    return build


def executable(env_name, cached, fallback):
    value = os.environ.get(env_name) or (str(cached) if cached.is_file() else shutil.which(fallback))
    if not value or not Path(value).is_file() or not os.access(value, os.X_OK):
        raise ValueError(f'missing {fallback}: set {env_name} or install {cached}')
    return str(Path(value).resolve())


def capture(command, cwd=ROOT):
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise ValueError(f'{shlex.join(command)} failed: {result.stderr[-4000:]}')
    return result.stdout


def parse_filelist(text):
    """Bender flist-plus: ordered sources, +incdir+ and +define+ only."""
    sources, includes, defines = [], [], []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('//'):
            continue
        for token in shlex.split(line):
            if token.startswith('+incdir+'):
                includes.extend(token[len('+incdir+'):].split('+'))
            elif token.startswith('+define+'):
                defines.extend(token[len('+define+'):].split('+'))
            elif token.startswith(('+', '-')):
                raise ValueError(f'unsupported Bender filelist token: {token}')
            else:
                sources.append(str((ROOT / token).resolve()))
    if not sources:
        raise ValueError('empty Bender source set')
    for filename in sources:
        if not Path(filename).is_file():
            raise ValueError(f'missing RTL: {filename}')
    return sources, list(dict.fromkeys(includes)), list(dict.fromkeys(defines))


def noc_contracts():
    import soc_ir
    cfg = yaml.safe_load((ROOT/'config/soc.yaml').read_text())
    knobs = yaml.safe_load((ROOT/'config/interface_contracts.yaml').read_text())
    root = ROOT/'gen/noc/floonoc'
    build_ir = soc_ir.compile_build_ir(
        cfg, knobs, locks=soc_ir.load_source_locks(ROOT))
    generated = soc_ir.validate_generated_nocs(build_ir, root)
    networks = generated['manifest']['networks']
    for name, entry in networks.items():
        top = (root/entry['top']).read_text()
        pkg = (root/entry['package']).read_text()
        profile = generated['configs'][name]
        count = entry['network_interfaces_with_native_knobs']
        dest = sum(bool(e.get('sbr_port_protocol')) for e in profile['endpoints'])
        src = sum(bool(e.get('mgr_port_protocol')) for e in profile['endpoints'])
        checks = [src + dest == count, 'floo_axi_router' in top, 'floo_axi_chimney' in top,
                  'package ' in pkg, top.count(".AtopSupport(1'b0)") == count,
                  top.count('.MaxAtomicTxns(0)') == count,
                  top.count('set_ports(xezim_chimney_cfg_no_mgr(),') == dest,
                  top.count('set_ports(xezim_chimney_cfg(),') == src]
        if not all(checks):
            raise ValueError(f'{name}: generated router/chimney/native role contract failed')
    return networks


class Resolver:
    def __init__(self, config=None):
        self.config = config or {"upstream_noc": load_catalog()["upstream_noc"]}
        self.cache = {}
        self.fetched = set()
        self.bender = executable('BENDER_BIN', ROOT/'.tools/bin/bender', 'bender')

    def sources(self, test):
        import ip_fetch
        for ip in test.get('ip', []) + (['floonoc'] if test['sources'] == 'noc' else []):
            if ip not in self.fetched:
                ip_fetch.fetch(ip)
                self.fetched.add(ip)
        target = test['sources']
        if target not in self.cache:
            if target == 'noc':
                vendor = ROOT/'.tools/floonoc'
                lock = (vendor/'Bender.lock').read_bytes()
                capture([self.bender, '-d', str(vendor), 'checkout'])
                text = capture([self.bender, '-d', str(vendor), 'script', 'flist-plus',
                                *[x for t in self.config['upstream_noc']['targets'] for x in ('-t', t)]])
                if (vendor/'Bender.lock').read_bytes() != lock:
                    raise ValueError('Bender modified the pinned upstream lock')
                patterns = self.config['upstream_noc']['exclude_paths']
                text = '\n'.join(line for line in text.splitlines()
                                 if not any(re.search(p, line) for p in patterns))
            else:
                text = capture([self.bender, 'script', 'flist-plus', '-t', target])
            self.cache[target] = parse_filelist(text)
        return copy.deepcopy(self.cache[target])


def filelist_text(sources, includes, defines):
    return '\n'.join(shlex.quote(t) for t in [*['+incdir+' + p for p in includes],
                                             *['+define+' + d for d in defines], *sources]) + '\n'


def append_pinned_dma_and_bender_sources(test, resolver, sources, includes, defines):
    """Extend the actual Bender selected compile closure exactly once.

    Shared by the standard runner and the first canonical Cocotb producer.
    The latter must know the FINAL real compiler filelist before atomically
    reserving its immutable run directory; no provisional legacy output or
    second filelist source of truth is permitted.
    """
    if 'dma' in test.get('bender_targets', []):
        import idma_rtl
        # Pinned source is already fetched; generate backend + PeakRDL RTL
        # before Bender expands the dma source set. This shares the existing
        # FlooNoC AXI dependency graph; no second AXI checkout is introduced.
        idma_rtl.generate()
        # FlooNoC's Bender.lock also pins PULP APB, but our standard NoC
        # source exclusion removes its unused files and include directories.
        # Bring back ONLY the genuine upstream APB pkg/typedef for desc64.
        # Never fetch a second APB/AXI revision or copy these definitions.
        apb_root = Path(capture([resolver.bender, '-d',
                                 str(ROOT/'.tools/floonoc'), 'path', 'apb']).strip())
        if not (apb_root/'src/apb_pkg.sv').is_file():
            raise ValueError('pinned FlooNoC APB package missing')
        sources.insert(0, str(apb_root/'src/apb_pkg.sv'))
        includes += [str(apb_root/'include'),
                     str(ROOT/'.tools/pulp_idma/src/include'),
                     str(ROOT/'.tools/pulp_idma/target/rtl/include')]
    for target in test.get('bender_targets', []):
        extra, inc, defs = resolver.sources({'sources': target})
        sources += extra
        includes += inc
        defines += defs


def include_runtime_noc(sources, networks, root):
    # All packages must precede the network tops in the compiler filelist.
    sources += [str(root/entry['package']) for _, entry in sorted(networks.items())]
    sources += [str(root/entry['top']) for _, entry in sorted(networks.items())]


def peripheral_sources(kind: str) -> list[str]:
    """Expand a registered implementation through existing pinned providers.

    The implementation owns local glue and provider order. The existing
    provider owns its upstream pin and module list; Bender still owns the
    surrounding compiler order and dependency closure.
    """
    from soc_ip_compose import implementation
    contract = implementation(kind)
    sources = [str(ROOT / name) for name in contract.local_sources]
    for provider in contract.source_providers:
        if provider == 'verilog_ethernet':
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from dv.ethernet0.run_mac_gmii import fetch_pinned
            for directory, metadata in fetch_pinned().values():
                sources += [str(directory / name) for name in metadata['modules']]
        elif provider == 'verilog_axi_dma':
            sources += [str(ROOT / '.tools/verilog_axi/rtl' / name)
                        for name in ('axi_dma_rd.v', 'axi_dma_wr.v')]
        else:
            raise ValueError(f'{kind}: unregistered source provider {provider}')
    for source in sources:
        if not Path(source).is_file():
            raise ValueError(f'{kind}: missing registered implementation source: {source}')
    return sources


def compose_combined(out, sources, *, build):
    """Compose the already-selected hardware build, without rereading the catalog."""
    # Compose the three real opt-in source closures in one variant. In
    # particular use the re-generated DDR NoCs, NOT default reserved
    # attachments. No second firmware image or fabricated PHY/host RAM.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import ddr_chip
    from cpu_dma_firmware import prepare as prepare_cpu_firmware
    from dv.pcie0.run_rtl_smoke import source_contract
    from dv.pcie0.prepare_rtl import assert_iverilog_clean
    cfg = yaml.safe_load((ROOT/build['soc_config']).read_text())
    info = ddr_chip.prepare(cfg, out, variant_name=COMBINED)
    variant = out / 'variant'
    prepare_cpu_firmware(info['variant_cfg'], info['noc_manifest'],
                         info['noc_root'], variant,
                         **build['firmware_options'],
                         build_ir=info['build_ir'],
                         ddr_wb_base=info['wb_base'],
                         ddr_wb_adr_bits=info['wb_bits'])
    generated_root = ROOT/'gen/chip'
    replacements = {'soc_top.sv', 'full_chip_tb.sv'}
    sources = [str(variant/Path(filename).name)
               if Path(filename).parent == generated_root
               and Path(filename).name in replacements else filename
               for filename in sources]
    sources = ddr_chip.source_closure(sources, info)
    sources += peripheral_sources('ethernet_queue_mac')
    vendor_pin = source_contract()
    try:
        from .combined_runtime_provenance import BRIDGE
    except ImportError:
        from combined_runtime_provenance import BRIDGE
    # Only generated RTL remains in the archive, never Icarus's object.
    with tempfile.TemporaryDirectory(prefix='combined-pcie-lint-') as probe:
        bridge = assert_iverilog_clean(output=out/BRIDGE,
                                       probe=Path(probe)/'pcie_bridge_check.vvp')
    sources += [str(bridge)] + [
        str(ROOT/'.tools/verilog_pcie'/item)
        for item in vendor_pin['rtl_modules'] if item != 'rtl/pcie_axi_master.v']
    return sources


def resolve_combined_sources(out: Path, *, name: str = COMBINED):
    """Generate one named hardware selection without any regression config."""
    build = load_build(name)
    resolver = Resolver()
    sources, includes, defines = resolver.sources(build)
    include_runtime_noc(sources, noc_contracts(), ROOT / "gen/noc/floonoc")
    append_pinned_dma_and_bender_sources(build, resolver, sources, includes, defines)
    sources, includes, defines = [list(dict.fromkeys(items))
                                  for items in (sources, includes, defines)]
    sources = list(dict.fromkeys(compose_combined(out, sources, build=build)))
    return build, sources, includes, defines
