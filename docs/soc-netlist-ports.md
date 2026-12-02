# Source-selected full-chip direct port verification (#46)

The [full-chip CI workflow](../.github/workflows/soc-netlist-ports.yml) archives
two kinds of evidence for the default Design A `chip-boot` profile:

- **Raw export and inventory:** [#222](https://github.com/r987r/xezim-hello-world/pull/222)
  archives the native Slang graph, Port records and exact ordered compiler inputs.
  The hardware elaboration top is `soc_top`; the selected simulation top is
  `full_chip_tb`. Inventory is not a wiring verdict.
- **Direct bit evidence:** [#322](https://github.com/r987r/xezim-hello-world/pull/322)
  checks the existing compute1 CPU mux/NoC adapter request and response
  bindings (111 and 41 bits). Its [CI artifact](https://github.com/r987r/xezim-hello-world/actions/runs/46696675434/artifacts/15515210415)
  includes the bound contract and the original enabled directed Port-edge witnesses.

Resolve inputs with `tools/regress.py <profile> --stage files`. For
`chip-ethernet-ddr-pcie`, use the exact canonical workspace emitted by the
source-only invocation and pass it to both tools as `--files-workspace`.
The [existing combined CI workflow](../.github/workflows/dv-combined34.yml)
shows this preparation. Export with `tools/design_netlist.py --profile
<profile> --mode netlist --hardware-top soc_top`, an explicit output path,
and the source-pinned Slang executable used by CI.

The hardware-only **contract schema v2** adds `elaborated_top` to the exact
profile, `compiled_top` (simulation top), and `filelist_sha256` identity.
The [default declaration](../config/chip-boot-direct-port-contract.json)
is a template; CI inserts the SHA of that invocation's exact archived
`sources.f`. Each link specifies source Port, destination Port, width,
and protocol. The checker verifies the output digest, source set and plan,
top identities, endpoint directions and bit coverage on original enabled
edges. It rejects overlapping slices at declared endpoints; overlaps
elsewhere are disclosed but cannot be used as evidence. The existing
schema-v1 path and strict whole-graph reader remain available. The real-memory checker and synthetic
negative tests remain
separate from the default full-chip result.

The default witness does not qualify the opt-in Design A variant, independent
Design B, internal NoC routes, clock/CDC, accepted transactions, or byte
integrity. Keep #46 open until its remaining original acceptance passes.
