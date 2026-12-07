# Full-chip Slang exporter toolchain

The full-chip connectivity workflows build `slang-netlist` and `slang-report`
from upstream commit `6122956f4a6ace9986c69550d8e0ad3b7c1ead9d`. Its CMake
configuration pins the Slang frontend separately. The memory-crossbar workflow
has its own exporter pin and qualification; changing the full-chip toolchain
does not replace that evidence.

## Preserve port connection coordinates

Apply the reviewed
[port coordinate patch](../toolchains/patches/slang-netlist-port-coordinates.patch)
before building the full-chip exporter. The patch changes the exporter and
its upstream regression tests; it does not change project or upstream RTL.
The reviewed patch SHA-256 is
`60b3a0d249a775dddb938cda598ed520f23b3df272878721b8ee13af13de9e56`.

Native graph edges annotate ranges in the **driven symbol's coordinates**.
A child output port and the parent signal it drives can have different
coordinates. For example, a 64-bit output connected to a packed response's
`[67:4]` field has local bounds `[63:0]`, while the edge must retain all of
`[67:4]`. Intersecting those unrelated coordinate ranges incorrectly drops
four bits. A scalar output connected to packed bit 83 similarly retains
the parent coordinate 83.

The patch restricts the existing bounds intersection to nodes and edges
that name the same hierarchical symbol. Mapped port connections retain
the intervals already calculated by the upstream expression analysis.
Consumers must validate each edge against its declared coordinate mapping;
they must not invent missing bits or rewrite an archived graph.

## Preserve exact structural mappings

An edge range alone cannot identify which local lane of a whole packed
port is connected to a parent signal. The patch also records `bindings`
on the original Port nodes. Each entry names the actual parent symbol,
its `symbolBounds`, and the corresponding `portBounds` in formal-port
coordinates. These records come from the frontend's evaluated expression
paths and aligned segments. They are emitted only for fully static,
unambiguous structural connections that preserve bit values. Dynamic
selects, unresolved conditionals and four-state to two-state conversions
do not receive identity records.

For an undelayed continuous assignment, an optional `bitIdentity` record
on the original Assignment node similarly preserves the source and
destination symbols and exact ranges. A parameter-constant conditional
can select an arm only when the compiler evaluates a known integral
predicate. Unknown or dynamic predicates retain dependency edges and
cannot establish unconditional wire equality. Arithmetic, state, procedural control,
delays and value-changing casts are outside this identity annotation.

These annotations supplement the original enabled graph edges. A consumer
must verify every covered bit through the original nodes, check the
corresponding edge ranges, and reject competing drivers. An annotation
alone is not a connected path, and an ordinary dependency edge is not
an identity mapping. The checker must fail when any required mapping is
absent; it cannot reconstruct it from expected port names or widths.

## Preserve explicitly guarded data dependencies

The selected combined top also contains runtime muxes. CPU0 configuration
traffic uses the hardware path when `ddr_init_mode_i` is zero, and DMA0
data traffic uses the hardware path when `ddr_negative_mode_i` is zero.
The compiler cannot replace these runtime signals with assumed constants.

For an undelayed continuous assignment under one supported scalar
predicate, the original Assignment node may instead carry
`bitDependencies`. This is a complete pair of data arms. Each entry
records the exact destination symbol and range, either the source symbol
and range or fixed-width, most-significant-bit-first `constantBits`, and
`condition: {symbol, bounds, value}`. The two entries cover the same
destination under complementary binary values of the same predicate.
Such a node has no unconditional `bitIdentity` record.

Predicate normalization is limited to a fully static scalar expression
path, logical negation, and a compiler-evaluated neutral operand such as
`0 || p` or `1 && p`. This covers the selected top's known
`DmaTestMode = 0` alongside the real runtime mode input. Multiple dynamic
predicates, nested dynamic choices, unknown constant arms, arithmetic
data arms, dynamic selects, value-changing casts, procedural writes,
state and delays do not receive guarded certificates. An unsupported
arm suppresses the entire pair; it cannot be silently omitted.

The contract independently declares the required predicate path and its
binary value. The checker requires the exact original root input Port
edge for that predicate, accounts for both data arms and any original
Constant node, and verifies the selected arm's bit coordinates. It
rejects a flipped or unrelated guard, a missing predicate, a swapped
field, or an unaccounted ingress driver. Results are labeled
`conditional_structural_bit_identity_under_declared_guard`. They prove
the declared conditional mapping, not that the mode activated during a
simulation, unconditional equality, X/Z selection behavior, CDC safety,
or protocol progress.

## Reproduce the build

Run from the repository root with CMake and a C++20 compiler:

```bash
git clone --filter=blob:none https://github.com/jameshanlon/slang-netlist.git \
  .tools/slang-netlist-source
git -C .tools/slang-netlist-source checkout --detach \
  6122956f4a6ace9986c69550d8e0ad3b7c1ead9d
git -C .tools/slang-netlist-source apply --check \
  "$PWD/toolchains/patches/slang-netlist-port-coordinates.patch"
git -C .tools/slang-netlist-source apply \
  "$PWD/toolchains/patches/slang-netlist-port-coordinates.patch"
cmake -S .tools/slang-netlist-source -B .tools/slang-netlist-build \
  -DCMAKE_BUILD_TYPE=Release -DBUILD_DOCS=OFF -DENABLE_PY_BINDINGS=OFF
cmake --build .tools/slang-netlist-build -j 2 \
  --target slang-netlist slang-report netlist_unittests
.tools/slang-netlist-build/tests/unit/netlist_unittests
ctest --test-dir .tools/slang-netlist-build --output-on-failure
```

The `Output port edges retain mapped parent ranges` regression compiles
the packed response example through the real frontend and checks the
original graph edges. It fails with the unpatched exporter. The broader
upstream unit suite guards the other callers of the corrected operation.
Additional frontend tests preserve both coordinates of packed array
lanes through JSON round trips and reject dynamic selections and
value-changing casts. The assignment tests distinguish selected constant
arms from dynamic logic and registered or delayed behavior.

The final patch passed **486 C++ test cases / 2,465 assertions**, **51
Python driver tests**, and **34 Python report tests**; all three CTest
targets passed. The focused port-binding, assignment-identity and guarded
assignment group passed 249 assertions in nine cases. It includes the
actual CPU0 configuration and DMA0 mux expression forms, nonzero slice
offsets, constant opposite arms, JSON round trips, and unsupported
expression exclusions.

A real frontend before/after check on the same small source produced no
guarded certificates before the extension and five guarded destinations
afterward. The independent Python bit checker accepted the resulting
original graph; these checks are distinct from any later full-chip
qualification. The recorded local executable SHA-256 values are:

| Executable | Local validated build SHA-256 |
| --- | --- |
| `slang-netlist` | `5ec2c8f09a0d8dc6e6d443a335cda728a51cffe7201b7c235b1472eb8c0c69de` |
| `slang-report` | `eca9494bbe942d56cd587a153a088b968cd5baf41aa6801200328c9aec586879` |

These executable hashes identify that local build. CI records its own
executable hashes from its compiler and environment; the source commit
and patch digest are the reproducible toolchain inputs.

Record the upstream commit, patch SHA-256, and built executable SHA-256
with each graph artifact. A historical graph produced before this correction
remains historical evidence; it must be re-exported from selected source
inputs before it can support the affected packed bindings.

Use `slang-report --ast-json` with one selected parameter scope to obtain
evaluated DUT parameter values from the simulation hierarchy. Pass those
values as `-Gname=value` when elaborating the hardware top independently.
The [full-chip port verification guide](soc-netlist-ports.md) describes
source selection and the distinction between static connectivity and
runtime protocol evidence.
