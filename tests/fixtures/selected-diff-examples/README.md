# Focused semantic diff originals

The two `source-pin-history-*.yaml` files are exact Git blob bytes from the
base and merge commits of [PR #232](https://github.com/r987r/xezim-hello-world/pull/232).
The receipt retains their immutable source URLs, Git blob identifiers, byte
counts and SHA-256 digests. Their historical comments and integration states
are preserved as source data.

The example reports three added dependency pins and nine unchanged entries.
It is source history, separate from the current default-versus-opt-in design
comparison. [PR #262](https://github.com/r987r/xezim-hello-world/pull/262) records
an earlier comparison of selected compiler inputs across that lock change;
this example does not replay those historical Actions archives or establish
their RTL/runtime results.

`tools/selected_diff_examples.py` verifies these originals and combines their
source-only result with a separately compiled small port-width fixture. It
writes JSON and Markdown beside the current comparison artifact. Its offline
reader rechecks source bytes and compiler ASTs before the existing Explorer
publishes the examples. Neither example is inserted into the selected SoC
semantic snapshots or promoted to SoC connectivity, runtime or CDC proof.
