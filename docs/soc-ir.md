# Resolved NoC build plan and generated SoC graph

`config/soc.yaml` and each project's cataloged configuration remain the
architecture inputs. The shared compiler in `tools/soc_ir.py` resolves the
supported NoC hardware before invoking the RTL emitters. The existing
topology-backed SoC graph remains a separate check of generated structure.
Both describe source contracts; selected elaborated ports and observed
protocol transfers retain their independent evidence.

## Resolve once before generation

`compile_build_ir(soc, knobs, variant="default", locks=None)` produces a
versioned `resolved_noc_build` plan containing:

- The selected project, variant, canonical configuration and emission order.
- Native FlooNoC profiles, including transaction budgets and address windows.
- Typed endpoint roles, physical AXI4 geometry, logical protocol, clock and
  reset references, ordered links and exposed-initiator routes.
- Hashes of `config/ip.lock.yaml`, `Bender.yml` and `Bender.lock`, plus the
  selected interface-contract values and their digest.
- A deterministic `build_ir_sha256` and an explicit source-evidence scope.

The plan accepts no test name, simulator, scenario seed or run directory.
Those remain part of the existing regression identity and selected compiler
context. Scenario firmware and probe ownership must still be recorded:
sharing a NoC plan does not establish equality of complete compiled builds.

`tools/noc_plan.py` owns the existing pure topology/profile resolution. It
validates address ranges, supported fabric backends, endpoint identities,
link direction and width/ID compatibility, and supported clock/reset
domains. It uses the existing global-data and direct-data topology rules;
it does not implement a new router or an implicit protocol/CDC adapter.

The ordinary generator and full-chip project builder pass the same resolved
object through their consumers:

| Consumer | Input it consumes |
| --- | --- |
| `floonoc_gen.generate_all()` | Resolved native profiles, rendered by pinned upstream FlooGen |
| `supernoc_gen.emit()` | Resolved links and routes, after checking the actual generated profiles |
| `full_chip_gen.emit()` | Selected configuration and registry-resolved component endpoint bindings |
| `hardware_build.noc_contracts()` | The same resolved profiles, checked against generated sources before source selection |

The selected LiteDRAM and combined paths also resolve the enlarged control
aperture before generating and stitching their NoCs. They retain that same
plan through CPU firmware preparation and chip assembly. The existing
PCIe flash-slot adjustment is applied after the original input is validated;
it does not redefine NoC wiring. Legacy emitter callers can omit `build_ir`;
their selected configuration is resolved at the boundary. The existing
opt-in selection arguments remain supported.
For the named Ethernet+DDR+PCIe regression, the runner reads the authored
hardware selection once, checks the regression against it, and hands that
same selection to source composition. Standalone hardware generation
selects from the same catalog without reading regression YAML. CI still
compares the two ordered source closures, and Test Runs still publishes
observed results under the project that produced them; the selected plan
alone is not simulation evidence.

`validate_build_ir()` verifies the digest and replays the self-contained
resolution. It can bind the plan to a caller's configuration and interface
contracts. Live consumers additionally compare source-lock hashes with the
current checkout. `validate_generated_nocs()` rejects generated profile or
manifest drift before the shared wrapper or source resolver uses it.
Dependency checkout and the complete ordered compiler closure remain owned
by the existing pinned IP providers and Bender.

## Inspect the generated plan

`make gen` writes `gen/verification/hardware-plan.json` in the existing
atomic generation transaction. A full-chip project build writes its own
`hardware-plan.json` beside its project manifest. These files are generated
source evidence and contain no simulation verdict.

```bash
make gen
make check-generated
python3 -m unittest tests.test_soc_ir tests.test_floonoc_gen \
  tests.test_supernoc_gen tests.test_soc_ip_compose \
  tests.test_subsystem_plugin_contract tests.test_full_chip_gen -v
```

Canonical named lists are sorted for semantic comparison. A separate
`emission_order` record preserves subsystem, memory, address-region,
network-output and reachable-subsystem traversal order. Those orders can
affect packed indices and generated text. Emitters restore them explicitly
from `compile_source_ir()`; returned values are detached copies. Stale
identities and incomplete orders fail before emission.

## Registered component bindings and sources

`soc_ip_compose.resolve_components()` binds supported CPU, DMA, peripheral
and memory selections to the resolved NoC endpoints before chip firmware or
RTL is written. The existing module templates still emit the hardware.
The registry owns implementation descriptors and local source contributions;
the existing pinned providers expand upstream source lists. Ethernet-only
and combined builds use that same registered source contribution instead
of maintaining separate local RTL lists.

Default reserved peripheral initiators and explicit CSR error responders
remain distinct from selected live Ethernet/PCIe attachments. Simulation
memory backends remain distinct from controller implementations. A registry
entry or a present NoC port does not prove that an IP is live or that a
transaction completed.

## Check generated structure and preserve evidence boundaries

The existing topology-backed CLI checks the generated SoC graph:

```bash
python3 tools/soc_ir.py --out .tools/soc-ir/default.json
python3 tools/soc_ir.py --out .tools/soc-ir/default.json --check
```

That graph contains generated router/NI instances and stable link
identities. Its source-declared instance records are not an elaborated pin
inventory. The atomic generator checks it against the typed subsystem
contracts before publishing the generated tree. The default review tree
still obtains its identity from this checked output.

The default and combined review trees remain under
`gen/projects/xezim_soc_dv/variants/`. The combined tree retains its exact
selected-source archive, portable compiler order and
`make check-generated-combined` replay. It is distinct from the separately
cataloged `xezim_ethernet_cpu_ddr_pcie` project.

This migration covers supported NoC resolution, component bindings and
registered source reuse. Generic active multi-instance peripheral emission,
complete named-build migration of every legacy mode, unified firmware/CSR
consumption and the full variant/simulator/scenario acceptance matrix remain
under [#165](https://github.com/r987r/xezim-hello-world/issues/165) and
[#166](https://github.com/r987r/xezim-hello-world/issues/166). Reproducible
source bytes do not replace selected Port-bit elaboration or original
passive AXI/TLP/GMII/DFI and independently checked data evidence.
