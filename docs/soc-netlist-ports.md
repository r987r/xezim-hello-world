# Selected full-chip Port and semantic evidence (#46, #164)

The [default workflow](../.github/workflows/soc-netlist-ports.yml) and
[opt-in workflow](../.github/workflows/soc-netlist-optin.yml) export the original
selected Design A `chip-boot` and `chip-ethernet-ddr-pcie` inputs. They retain the
native Slang graph, generated bit contracts, original enabled-edge witnesses,
exact compiler filelist, selected source hashes and compiler-evaluated DUT
parameters. The elaborated hardware top is `soc_top`; the simulation selection
comes from `full_chip_tb.dut`. Each variant has independent input custody.
Neither supplies evidence for the separate Design B project.

Raw Port or internal-symbol inventory remains distinct from a checked wiring
contract. A positive contract proves only its named bits, structural assignment
mapping and explicitly declared guards. Runtime transfers, CDC safety and
physical PHY behavior need their own evidence.

## Review the same evidence in Explorer and a PR

The opt-in workflow's comparison job waits for a successful default producer on
the same exact commit. It checks the latest attempt, original artifact API digest
and archived checkout SHA, then replays both positive graphs and every required
actual RTL negative. It refuses earlier green or foreign-head substitutes.
`comparison-record.json`, `semantic-diff.json`, `semantic-diff.md`, the existing
Explorer preview and desktop/mobile screenshots are retained in the compact
`selected-elaboration-comparison-<run>-<attempt>` artifact. Original large graphs
stay in their producer archives and are linked directly.

The Explorer panel shows changed port rows, exact and guarded static bindings,
source-file changes, selected configuration declarations, compiler parameter
scope, clock/reset contracts and CSR evidence. Guard changes remain semantic
changes. Node IDs, identical Port replicas and run-local path prefixes do not
create hardware changes. CSR windows are selected configuration values;
unavailable register maps stay unavailable rather than appearing empty.

Build a preview from a completed same-head replay record:

```sh
python tools/publish_site.py --comparison-record .tools/selected-comparison/comparison-record.json
```

The trusted main Pages collector accepts the compact result only from a
successful current or merged-PR workflow whose complete Git tree equals the
published commit. It rechecks producer identities and attempts and renders the
JSON with trusted publisher code. It does not execute archived PR HTML or Python.
Without a qualified current pair, the retained historical panel keeps its
explicit historical scope.

The [retained historical record](../config/design-a-historical-ports.json)
binds the earlier two-link projections to their own tested commits, attempts,
ZIPs, graphs and input digests. Those earlier exports used standalone `soc_top`
defaults and did not retain the simulation's DUT overrides; they cannot qualify
the selected parameterized simulation. Their two request/response bindings and
missing clock/CSR evidence are preserved at their original scope.

Replay the two original ZIPs in default/opt-in order and produce the PR-readable
companion to the Explorer JSON:

```sh
python tools/historical_ports.py DEFAULT.zip OPT_IN.zip \
  --markdown .tools/selected-elaboration-diff.md
```

Replay checks archive and input digests, re-reads the native graph, and re-proves
the recorded bindings against original enabled edges. A retained projection's
self digest detects an inconsistent edit; it does not replace that replay.
`--record PATH` selects an explicit receipt record for another pair of exports;
`--write` updates its projections only after replay succeeds. Each receipt must
name the graph, input prefix, contract, witness and their original identities.

Pages publishes `data/design-a-semantic-diff.json` and its Markdown companion.
Tables scroll inside the existing Explorer panel on narrow screens; links retain
the exact CI run and attempt for each side. Original ZIPs have retention deadlines.
Every comparison retains its actual tested sources and evidence scope.

The original two archives contain no verified clock/reset contracts or selected
CSR map bytes, so those categories remain **unavailable**, even when a plan
contains a map filename. A separately hash-verified base configuration is
source-declared evidence. It cannot establish an opt-in resolved CSR map.

## Export the selected simulation's hardware parameters

Resolve inputs with `tools/regress.py <profile> --stage files`. For
`chip-ethernet-ddr-pcie`, use the exact canonical workspace emitted by the
source-only invocation and pass it to both tools as `--files-workspace`.
The [existing combined CI workflow](../.github/workflows/dv-combined34.yml)
shows this preparation. Export with `tools/design_netlist.py --profile
<profile> --mode netlist --hardware-top soc_top`, an explicit output path,
and the source-pinned Slang executable used by CI.

Build both `slang-netlist` and `slang-report` from the same pinned source and
exporter patch described in [the toolchain guide](slang-netlist-toolchain.md).
The selected Cocotb/Verilator build has preprocessing inputs beyond Bender's
filelist: the pinned runner supplies `COCOTB_SIM=1`, and Verilator supplies native
defines. Capture that effective compiler context from the selected plan, actual
runner implementation and native preprocessing command. Apply the same verified
defines to the parameter queries, positive graph, DFI frontend and every RTL
negative. The metadata retains the original context bytes and their digests for
offline replay; an old context-free parameter claim cannot qualify a current
selected-simulation comparison.

This matters for the default testbench: its Cocotb branch selects
`ProbeEnable=1`, while the standalone filelist-only branch selects zero.
The combined testbench explicitly selects zero. Filelist identity alone does
not establish which parameterized DUT the simulator elaborates.

Before hardware-only elaboration, the exporter asks `slang-report` for each
parameter using the selected simulation top and exact filelist, for example
`--scope full_chip_tb.dut.DmaEnable`. It applies the compiler-evaluated values to
the standalone hardware top and records `parameter_scope`, `parameter_overrides`
and `selected_parameter_source` in the graph metadata. The current emitter's
scalar `bit` header parameters are supported. A new unsupported declaration or
an invalid parameter AST fails explicitly rather than dropping an override.

Archive the raw per-parameter AST JSON beside the graph. Replay verifies its
digest and value against the override, then checks the selected top-source,
filelist and plan identity. A mode or profile name alone is insufficient to
promote an export to selected-instance parameter evidence.

## Direct and packed boundary contracts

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
negative tests remain separate from the default full-chip result.

Schema v3 is generated by `tools/soc_port_contract.py` from the canonical source
IR and selected NoC/type geometry. It declares source and destination widths,
directions and packed offsets explicitly, including named AXI channels. Root
clock/reset inputs have explicit dependency contracts. The checker uses the
same original Port-edge algorithm and rejects missing, truncated, swapped or
wrong-direction evidence. Its negative controls mutate copies of original
selected edge projections; they are not fabricated positive netlists or claims
of an RTL re-export. The report retains covered and unverified boundaries.

The source-built exporter supplies exact parent/formal coordinates and structural
assignment certificates. Intermediate signals and every incoming driver remain
subject to the original-edge check. Runtime muxes have a separate conditional
tier: the contract must name the exact scalar guard and binary value, while both
data arms and the original guard edge remain accounted for. See the
[toolchain guide](slang-netlist-toolchain.md) for supported expressions and
exclusions.

## Actual RTL negatives

`tools/soc_netlist_negatives.py` first requires the original selected positive
proof. It copies the selected `soc_top.sv` into a fresh directory and changes
exactly one compiler-source token. Default cases disconnect AWREADY, swap two
RDATA bits without changing width, truncate AWID, and misconnect the CPU root
clock. The combined case connects that clock to the existing GMII RX clock
without an approved crossing. Each altered design must elaborate successfully
and fail its named original semantic contract. A generic compiler failure or
unrelated missing symbol is not an accepted negative.

The final `rtl-negatives/report.json` is written only when all requested cases
reject and all original inputs remain unchanged. The artifact retains exact
source diffs, mutated sources and filelists, original parameter ASTs, compiler
commands and binary hashes, raw graphs and rejection diagnostics. The comparison
collector independently reproduces the source mutations, checks these bytes and
re-proves each negative graph. These deliberately faulty designs do not become
positive selected-source attestations.

## DFI internal-symbol boundary

The generated LiteDRAM simulation core has internal DFI/BankModel variables
inside one module. `tools/soc_dfi_inventory.py` retains the passive probe inventory
separately from the controller-master ↔ simulated-PHY alias boundary. The paired
frontend checks both sides' actual widths and driver counts; native Assignment
certificates and original edges then prove each continuous alias. The selected
controller source, raw frontend report, graph metadata, parameters and controller
clock witness accompany the result and are independently replayed from the ZIP.

The boundary has 16 fields in each of four phases. All 64 alias identities cover
1,208 bits, with request/write fields flowing toward the PHY and read data/valid
flowing back. Consumer classes stay distinct: 40 aliases covering 1,184 bits have
internal model consumers; 12 scalar aliases feed only existing passive probes;
12 scalar `cke`, `odt` and `reset_n` aliases have no consumer in this simulation
model. Unconsumed aliases retain their original compiler assignment and ingress
evidence without inventing an egress. The checker rejects disconnected ingress,
swapped coordinates, wrong destination symbols and competing original drivers.

These are internal variable assignments, not fabricated module Ports. Their
identity does not qualify the controller's procedural mux behavior, runtime DFI
timing or physical DDR operation. The Explorer presents the exact aliases and
their consumer classes separately from source declarations and runtime captures.

For fresh selected configuration and CSR comparison, retain `source-review.json`
next to the graph, plus the exact document bytes it names. Its schema-v1 identity
contains `profile`, `plan_sha256`, `filelist_sha256` and `documents`, with
`base_soc`, `selected_soc`, `csr_map` and `chip_manifest` entries. An available entry supplies
`source_path`, a relative `archive_path`, and `sha256`; a missing document stays
explicitly unavailable. Set the receipt's `source_review_member` to the review
JSON. Replay binds document paths to the selected plan, the base configuration
to the selected input identity, and a CSR map's `config_sha256` to the selected
configuration bytes. The selected chip manifest also binds to the contract and
generated source identity, exposing reserved/live attachment declarations. These
are source values, not evidence of runtime access.

A witness qualifies only its listed static bindings in its own export.
Root clock/reset dependencies do not establish reset polarity, timing or CDC
safety. They also do not qualify a different Design A variant, independent
Design B, internal NoC routes, accepted transactions or byte integrity. Keep
#46 and #164 open until their remaining original acceptance passes on the
relevant selected sources; unavailable or source-only categories cannot close
an elaborated-evidence requirement.

## Separate comparison capability examples

The nominated default and opt-in pair can legitimately share all source pins and
shared-port widths. `tools/selected_diff_examples.py` provides two separate
examples of the existing diff functions: original Git source bytes for a
historical pin addition, and a small RTL fixture compiled twice with the locked
official Slang release to evaluate a 16-to-32-bit port-width change. The fixture
does not alter the selected chip or its stimulus.

Run it after installing the checksum-verified release from `toolchains/slang.env`:

```sh
python3 tools/selected_diff_examples.py --slang .tools/bin/slang \
  --output .tools/selected-comparison
```

The JSON and Markdown retain separate source-history and compiler-fixture tiers.
Original pin files, Git blob identities, common RTL source, release archive,
commands and both ASTs accompany them. Trusted publication replays those bytes
without executing artifact code. The existing Explorer links the examples and
their original CI run; they never change the actual pair's semantic deltas or
qualify selected wiring, runtime traffic or CDC safety.
