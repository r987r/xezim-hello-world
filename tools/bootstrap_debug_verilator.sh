#!/usr/bin/env bash
# Run with bash from the checkout. Keep the archive outside tracked sources.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(uname -sm) == "Linux x86_64" ]] || { echo "Requires Linux x86_64" >&2; exit 1; }
dest=.tools/oss-cad-20261223
mkdir -p .tools
[[ ! -e "$dest" && ! -L "$dest" ]] || { echo "$dest already exists" >&2; exit 1; }
tmp=$(mktemp -d .tools/oss-install.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
curl --retry 3 -fsSL https://github.com/YosysHQ/oss-cad-suite-build/releases/download/2026-12-23/oss-cad-suite-linux-x64-20261223.tgz -o "$tmp/suite.tgz"
echo "61ba759820e44f4d9abe73251e4625e977bcba0f0541a8f0b4e77c05ee4ab4db  $tmp/suite.tgz" | sha256sum -c -
tar -xzf "$tmp/suite.tgz" -C "$tmp"
mv -T "$tmp/oss-cad-suite" "$dest"
"$dest/bin/verilator" --version
echo 'export PATH="$PWD/.tools/oss-cad-20261223/bin:$PATH"'
