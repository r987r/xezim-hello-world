# GitHub Pages verification hub

The [verification hub](https://r987r.github.io/xezim-hello-world/) opens with a **project picker**. Each project has a separate source-defined architecture, address map and run identity. The original project's full legacy views and run-report deep links remain available. The original project's checked-in RTL, topology and source-qualified test evidence are published directly. Each selected project can publish its own CPU boot results. For projects running the [SuperNoC traffic test](project-traffic.md), Test Runs links the AXI capture, seed and source hashes. Fabric shows timing only for matching evidence. See [multi-project Pages routing](multi-project-pages.md). `.github/workflows/pages.yml` builds/collects and deploys using GitHub Actions Pages; PRs get offline previews, while trusted merge-to-main or manual `main` dispatches deploy. The GitHub Pages environment records the deployed source SHA.

## What is published

- **Architecture:** source-generated Data/Config FlooNoC links, address map, discovered RTL instance hierarchy and source provenance. A drawn/declared edge is **not** an elaborated port or accepted packet.
- **Test Runs:** selected regression catalog (including never-run tests), original tested source/attempt, result/negative acceptance, logs, original plan/filelists, scenario/step evidence, and actual AXI/TLP/GMII/DFI observations when available. Historical archives remain explicitly historical.
- **Fabric Explorer:** source-derived route/NI/XY path inventory, outstanding budgets, read/write comparisons and original captures. Actual latency requires complete, clean, source-compatible **serial one-beat** AXI observations at each stated boundary. A route without suitable evidence is **unmeasured**, not zero.
- **Address Map/CSR:** SoC physical apertures and source-owned register definitions, with selected real-DDR CSR layouts where qualified. DDR4 MR0–MR6 are labeled device-command definitions, not CPU-addressable registers. Executed register accesses and DDR MRS observations remain in test-specific reports.

Filtered protocol exports retain the report's CI run ID, attempt, tested SHA,
and archived canonical identity in each row. Captures without an archived
canonical identity instead include their original target. Exports from the cross-run view
remain bounded previews; the original raw capture is unchanged.

Each test has an original **tested SHA** distinct from the currently deployed site SHA. A green old workflow or copied JSON is not proof the same RTL ran on today's main. The site presents genuine expected-negative, failed, and missing evidence without changing PASS semantics.

## Published page responsibilities

The public site is an architecture and verification review surface, not an engineering decision log. Shared templates must remain project-neutral, with all project names, qualification badges, file catalogs and navigation supplied by the project registry. Pages follow a consistent content model:

| Page | Primary presentation | Detailed references |
| --- | --- | --- |
| Project picker | Catalog-driven project directory, separate source and build status | Project registry and onboarding |
| Project files | Selected SoC top, NoC wrapper, filelist, generated/source manifests | Tracked files or CI-generated source archive |
| Overview | Canonical architecture image, design facts, verification snapshot | README, implementation boundaries |
| Topology | Network structure, peripheral attachment inventory, FlooNoC source links | Architecture contracts, network manifests |
| Chip architecture | Interactive subsystem/IP/router hierarchy and connectivity | RTL bindings and signal inventory |
| Fabric routes | Reachability, router path, interface parameters, qualified latency | Timing methodology and per-run evidence |
| Address map | Memory/CSR windows, register definitions, DDR4 device MR field catalog | Source RDL, CSR generation and firmware ABI |
| Test runs | Test intent, actual acceptance, observed transactions, logs and DDR MRS command values | Per-test reports and original CI artifacts |
| Documentation | Searchable, subject-grouped engineering guides | Source-linked original Markdown |
| Source data | Downloadable architecture, generated RTL and regression configuration | Raw JSON, Bender and pinned source inputs |

Present **what exists and what is measured** directly in diagrams and tables. Move design decisions, unsupported-case explanations and procedure details to engineering docs. Keep brief, precise scope distinctions visible when a source/model view could otherwise be mistaken for verified hardware. Never copy historical measurements, simulation traffic or PASS/FAIL evidence into an architecture summary.

## Source-verified standalone protocol captures

Any test workflow uploading a versioned `protocol-transactions.json` is
auto-discovered alongside canonical regression archives. This applies to
PCIe configuration/enumeration, DDR/DFI mode-register commands, Ethernet
frames and future protocols with no new page-specific code. Real observations
appear in **Test runs → Observed protocol transactions**, including their
original monitor, operation, source SHA, CI attempt and native fields.

A standalone link or controller capture with no authentic `result.json`
is labeled **OBSERVED — isolated capture only**. It must not be displayed as
a passed full-chip integration test, fabricated memory completion or a
source-verified latency across independent clocks. Every accepted trace is
validated against its exact CI run/attempt, clean checkout and trusted
main/merged-PR source; mismatches are quarantined with a visible note.
Unmerged PR observations remain in the GitHub Actions artifacts until a
trusted `main` publication exists. New protocol support must include
producer, workflow-artifact, collector, unified-view and negative-evidence
tests; a parser-only implementation is not complete.

## Timing and evidence boundaries

The AXI baseline records 10,000 ps (10 ns) simulation reference clocks where captured, **not** a physical device clock frequency. Raw ps timestamps, source SHA and per-route sample counts accompany measured min/average/max cycles. Read/write remain separate and dynamic per-plane stage columns show observed local/global/target boundaries. Router-internal cycles, standalone-controller timing and unavailable packet paths remain **unmeasured**. Individually computed minima/maxima generally do **not** add up to path minima/maxima; paired sample arithmetic means may.

A temporary PR merge SHA need not equal final squash-merge SHA. The collector authenticates tested PR-head ancestry and Git tree, and where supported fingerprints relevant RTL/configuration, Bender and simulation execution inputs. A documentation-only update may retain verified **execution-input-identical** measurements while preserving the original capture SHA; any changed execution input invalidates reuse. Never transplant a measurement from merely similar variants or substitute expected route budget for observed latency. Clock-domain normalization will require actual per-domain periods if asynchronous fabrics are added.

## CI collection and safety

The collector reads the **existing** regression/workflow catalogs, not an artifact-maintained allowlist. It accepts completed main CI or authenticated merged-PR runs, verifies exact tested run/attempt, clean source checkout, selected original plans, captured source hashes and the PR temporary-merge parent when applicable. Unmerged/unverifiable branches and expired captures are **not** promoted to PASS. It validates ZIP paths/symlinks, selected member limits and file digests, and republishes only known report/trace/filelist types. It **re-renders** HTML from trusted templates, never executes artifact-supplied HTML or trusts a fabricated result.

A per-run report links the original compiler input manifest only when it
matches that CI attempt's immutable identity, archived filelist, and
selected-plan fingerprint. Missing or inconsistent manifests do not appear
as compiler evidence. This describes the build inputs, not elaborated
connectivity or a passing simulation; use the run result and captures for
those claims.

Source history is bounded by `config/publication.yaml` and provider artifact retention; Pages is **not archival storage**. A workflow with no target artifacts is workflow-only evidence. New public report URLs use
`runs/<simulator>/<config_target>/<testname>/<run_id>/report.html`; immutable old captures retain original historical URLs for comparison. [#139](https://github.com/r987r/xezim-hello-world/issues/139) owns the remaining producer, upload and reader migration. A canonical public URL alone does not establish which writer produced its archive.

The rolling discovery window is unchanged. The reviewed [legacy comparison
inventory](../config/publication-legacy.yaml) carries up to four already-published
DDR4 standalone reports beyond that window, only while their original GitHub
Actions artifacts remain available. The inventory records the prior production
run and exact source ZIP digests; the collector checks the original source,
CI attempt and merge provenance again before reproducing the old route.
Expired or removed originals are dropped. Transient provider errors and
invalid or over-budget comparisons fail the publication rather than replacing
the previous snapshot with partial results. This does not extend canonical
run retention or create permanent links.

GitHub Pages keeps stable report URLs, exact run identities and all retained
reports within its 1 GB site limit. Selected AXI/protocol capture files of
at least 1 MiB are stored losslessly as `*.json.gz` or `*.jsonl.gz` rather
than publishing a second copy inside the HTML. Compact assets, including
the original DDR4 comparison captures, keep their existing file URLs.
Browsers load the same-site compressed captures when opening a large
report. On the command line, use `gzip -dc <capture>.gz` to obtain the
original bytes. In the public index, `entries[].assets` lists logical
original names; when an entry has `compressed_assets`, resolve that
mapping for the delivered filename. Tools with old direct links to large
raw captures must use the `.gz` suffix and decompress, or read the mapping. The independent DDR
decoded view remains separate from the original capture. Local CI
producer reports remain self-contained. The complete Pages snapshot
fails closed if lossless packing is not enough to meet the size limit.

## Local preview and deployment

```sh
python3 -m pip install -r requirements.txt
python3 -m unittest tests.test_publication tests.test_axi_report tests.test_fabric_report -v
python3 tools/publish_site.py                     # source-only offline preview
GH_TOKEN=... python3 tools/publish_site.py --collect  # authenticated CI artifacts
python3 -m http.server --directory .tools/pages-site 8000
```

Only the `main` deployment job has `pages:write` and runs live public HTTP post-deploy tests. A successful build/upload without a successful deployment or public checks is **not** a release PASS. The site is ignored under `.tools/pages-site/`, and the publication job copies `gen/` without editing it. For protocol-specific interpretation see [AXI reports](axi-run-reports.md), [protocol reports](protocol-run-reports.md) and [test flow](test-flow.md).
