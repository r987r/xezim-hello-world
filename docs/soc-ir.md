# Canonical SoC source inputs and generated graph

`config/soc.yaml` and each project's cataloged SoC configuration remain the
architecture inputs. `tools/soc_ir.py` supplies shared normalization for
the full-chip emitter and the source-declared graph built from generated
`gen/diagrams/noc-topology.json`. These are source contracts; elaborated
port bindings and observed traffic have separate evidence.

## Full-chip emitter input

`full_chip_gen.emit()` passes its selected configuration through
`compile_source_ir()` and `emitter_config()` before generating RTL, testbench
and firmware. The source IR contains the canonical configuration, project
identity, configuration digest and a separate `emission_order` record.
Both catalog configurations and existing opt-in callers use this boundary.

Canonical named lists are sorted for stable semantic comparison. The
emission-order record preserves the selected configuration's subsystem,
memory, address-region, network-output and reachable-subsystem traversal
order. Those orders can affect packed port indices, firmware addresses and
generated text, so emission restores them explicitly. The resolved values
are copied from the canonical configuration; modifying a caller's returned
configuration does not mutate the IR. Stale digests, foreign identities and
incomplete traversal orders fail before emission.

The existing RTL emitter still owns module instantiation and wiring. This
compatibility boundary does not resolve arbitrary IP combinations or accept
an independently elaborated netlist. Full configuration validation remains
with the existing SoC and project validators; normalization is not a second
validator. Opt-in hardware selection still uses the existing regression
modes.

Run the focused source and output-parity checks with:

```bash
python3 -m unittest tests.test_soc_ir tests.test_full_chip_gen -v
make check-generated
```

The unit checks cover both catalog configurations, traversal order,
identity rejection and byte parity with tracked default RTL, testbench and
firmware. Actual selected RTL compilation and CPU/combined protocol
regressions remain independent acceptance gates.

## Generated topology and source closure

```bash
python3 tools/soc_ir.py --out .tools/soc-ir/default.json
python3 tools/soc_ir.py --out .tools/soc-ir/default.json --check
```

The topology-backed IR contains normalized subsystems, address apertures,
buses, fabric declarations, network outputs and generated router/NI
instances. Links use stable endpoint-derived identities. Its evidence
labels describe source-generated topology and disclose missing elaboration.
Repeated generation must be byte-identical. Foreign endpoints, duplicate
physical routes, missing subsystems and invalid address apertures fail.

The atomic `make gen` pipeline validates the generated topology against this
IR and typed IP/subsystem contracts before publishing the staged `gen/`
tree. Unknown endpoints, missing instances, unsupported clock declarations
and mismatched IP declarations leave the previous generated tree intact.
The default review emitter also obtains its project and variant identity
from the validated topology-backed IR. RTL wiring does not yet consume that
graph's link records; the source normalization described above is the first
full-chip emitter input migration.

## Selected variants and remaining boundaries

The default and combined Ethernet/DDR/PCIe review trees are generated under
`gen/projects/xezim_soc_dv/variants/`. The combined tree has a portable
compiler filelist and a separate `make check-generated-combined` replay
against exact selected source bytes. It must not be confused with the
separately cataloged `xezim_ethernet_cpu_ddr_pcie` project.

Independent hardware build inputs, generic module/port wiring and migration
of the remaining NoC/address/CSR/monitor emitters are tracked in
[#165](https://github.com/r987r/xezim-hello-world/issues/165) and
[#166](https://github.com/r987r/xezim-hello-world/issues/166). Source graphs
and reproducible generated text do not establish the selected bit-level
connectivity in [#46](https://github.com/r987r/xezim-hello-world/issues/46)
or passive protocol evidence in
[#152](https://github.com/r987r/xezim-hello-world/issues/152).
