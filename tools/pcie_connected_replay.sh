#!/usr/bin/env bash
# Run the original connected-memory workflow in a fresh checkout.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
revision="$(git rev-parse HEAD)"
test "${GITHUB_SHA:-$revision}" = "$revision"
test -z "$(git status --porcelain)"
CONNECTED_SIM=.tools/pcie-connected-fusesoc/fusesoc_pcie_phy_core_1.0.0/sim

python3 tools/ip_fetch.py pcie_endpoint_openpcie pcie_host_pcievhost pcie_host_vproc floonoc
python3 tools/pcie_link.py --check --check-upstream --apply-selected-overlays
python3 tools/pcie_cfg_overlay.py --checkout .tools/pcie_endpoint_openpcie
fusesoc --cores-root=.tools/pcie_endpoint_openpcie run --setup --target=sim --build-root=.tools/pcie-connected-fusesoc fusesoc:pcie:phy_core:1.0.0
python3 - <<'PY'
import json, pathlib, subprocess
lock=json.loads(pathlib.Path('dv/pcie0/upstream.lock.json').read_text())
url,sha=lock['git'],lock['commit']
assert url == 'https://github.com/alexforencich/verilog-pcie.git'
assert len(sha)==40 and all(c in '0123456789abcdef' for c in sha)
subprocess.run(['git','clone','--quiet','--no-checkout',url,'.tools/verilog_pcie'],check=True)
subprocess.run(['git','-C','.tools/verilog_pcie','checkout','--quiet','--detach',sha],check=True)
assert subprocess.check_output(['git','-C','.tools/verilog_pcie','rev-parse','HEAD'],text=True).strip()==sha
PY

# Keep diagnostics visible while taking the compiler's final workspace line.
reservation="$(python3 tools/pcie_connected_compile.py --sim-dir "$CONNECTED_SIM")"
printf '%s\n' "$reservation"
RUN_DIR="${reservation##*$'\n'}"
export RUN_DIR
test -d "$RUN_DIR"
test ! -e .tools/vproc
ln -s pcie_host_vproc .tools/vproc
host=.tools/pcie_host_pcievhost/verilog
cp -a "$host/testpipex1" "$host/testcross_x1"
cp dv/pcie_link/tb_pcie_cross_link.sv "$host/testcross_x1/test.v"
cp dv/pcie_link/host_link_vproc.cpp "$host/testcross_x1/usercode/VUserMain0.cpp"
python3 tools/scenario_plan.py \
  --scenario config/scenarios/pcie-gen1-mem-ingress.json \
  --soc config/soc.yaml \
  --out "$RUN_DIR/scenario-plan.json" \
  --source-revision "$revision"
python3 tools/scenario_c.py \
  --plan "$RUN_DIR/scenario-plan.json" \
  --out "$host/testcross_x1/usercode/soc_scenario_contract.h"
cp sw/common/soc_scn_action_adapter.h "$host/testcross_x1/usercode/soc_scn_action_adapter.h"
make -C "$host/testcross_x1" -f makefile.verilator ../headers/pcie_vhost_map.v
make -C "$host/testcross_x1" -f makefile.verilator \
  vproc_lib NUM_VPROC=1 USER_C=VUserMain0.cpp VPROC_TOP=../../../vproc

python3 tools/pcie_connected_compile.py --sim-dir "$CONNECTED_SIM" --workspace "$RUN_DIR" \
  2>&1 | tee "$RUN_DIR/build.log"
test -s ".tools/pcie-connected-obj/${RUN_DIR##*/}/Vtop"

export PCIE_HOST_SCRAMBLING=1
export PCIE_HOST_MEMORY_READBACK=1
export SOC_SELECTED_PLAN_SHA
SOC_SELECTED_PLAN_SHA="$(sha256sum "$RUN_DIR/scenario-plan.json" | cut -d' ' -f1)"
binary=".tools/pcie-connected-obj/${RUN_DIR##*/}/Vtop"
"$binary" "+connected_fst=$RUN_DIR/link.fst" 2>&1 | tee "$RUN_DIR/simulation.log"
grep -Fq "PCIE_SCN_DRIVER: plan=$SOC_SELECTED_PLAN_SHA action=write_bar0 stage=driver_done" "$RUN_DIR/simulation.log"
grep -Fq 'PCIE_RC_BAR_MRD_CPLD_PASS: addr=80001100 data=a5c36e91 same_real_host=1' "$RUN_DIR/simulation.log"
python3 tools/pcie_connected_roundtrip_evidence.py --require-fst "$RUN_DIR/simulation.log" \
  --out "$RUN_DIR"
test -s "$RUN_DIR/pcie-connected-memory-evidence.json"
python3 - <<'PY'
import json, os, pathlib
run=pathlib.Path(os.environ['RUN_DIR'])
result=json.loads((run/'pcie-connected-memory-evidence.json').read_text())
assert result['qualified_connected_memory_roundtrip'] is True
assert result['over_link_bar0_qualified'] is True
assert not result['issues']
print('PASS: original host real connected PCIe memory readback and byte-provenance')
PY
# Negative mutations of this very run must fail the same checker.
python3 - <<'PY'
import os,pathlib,sys
sys.path.insert(0,'tools')
import pcie_connected_roundtrip_evidence as ev
actual=(pathlib.Path(os.environ['RUN_DIR'])/'simulation.log').read_text()
for old,new in (
    ('PCIE_CONNECTED_SRAM_DATA_OK:', 'PCIE_CONNECTED_SRAM_DATA_MISSING:'),
    ('PCIE_CONNECTED_EP_TX_CPLD:', 'PCIE_CONNECTED_EP_TX_CPLD_MISSING:'),
    ('PCIE_RC_BAR_MRD_CPLD_PASS:', 'PCIE_RC_BAR_MRD_CPLD_MISSING:'),
    ('PCIE_CONNECTED_SRAM_READ:', 'PCIE_CONNECTED_SRAM_READ_MISSING:'),
):
    assert old in actual
    assert not ev.check(actual.replace(old,new))['qualified_connected_memory_roundtrip'],old
print('PASS: real observed evidence fail-closed negative mutations')
PY
# Same binary, host scenario and byte oracle, with bounded bridge backpressure.
stalled="$RUN_DIR/stalled-cpl"
mkdir "$stalled"
"$binary" +stall_bridge_cpl "+connected_fst=$stalled/link.fst" 2>&1 | tee "$stalled/simulation.log"
grep -Fq "PCIE_SCN_DRIVER: plan=$SOC_SELECTED_PLAN_SHA action=write_bar0 stage=driver_done" "$stalled/simulation.log"
python3 tools/pcie_connected_roundtrip_evidence.py --require-fst "$stalled/simulation.log" \
  --require-stall --out "$stalled"

# Draw two different bounded delays unless replaying recorded values.
random="$RUN_DIR/stalled-requests"
mkdir "$random"
delays="${PCIE_REQUEST_DELAYS:-$(python3 -c 'import random; print(*random.SystemRandom().sample(range(1,16),2))')}"
[[ "$delays" =~ ^([1-9]|1[0-5])" "([1-9]|1[0-5])$ ]] || exit 2
read -r wr rd <<< "$delays"
test "$wr" != "$rd"
echo "$delays" | tee "$random/delays.txt"
"$binary" "+write_delay=$wr" "+read_delay=$rd" +stall_bridge_cpl \
  "+connected_fst=$random/link.fst" 2>&1 | tee "$random/simulation.log"
grep -Fq "PCIE_SCN_DRIVER: plan=$SOC_SELECTED_PLAN_SHA action=write_bar0 stage=driver_done" "$random/simulation.log"
python3 tools/pcie_connected_roundtrip_evidence.py --require-fst "$random/simulation.log" \
  --require-stall --request-delays "$wr" "$rd" --out "$random"
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$revision"
