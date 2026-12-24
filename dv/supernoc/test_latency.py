"""Unloaded one-beat performance run using the EXISTING upstream SuperNoC BFM.

This is a separate regression target, not another traffic framework. Hardware
owns all FlooNoC interfaces between the AXI agents; no direct RTL bus driving.
"""
import json
import os
from pathlib import Path

import cocotb
from dv.common.fabric_latency import execute
from dv.supernoc.test_supernoc import setup, bounded
from tools.fabric_benchmark import config, plan, intent

ROOT = Path(__file__).resolve().parents[2]


@cocotb.test(timeout_time=3000, timeout_unit="us")
async def unloaded_fabric_latency(dut):
    plan_file = Path(os.environ["SOC_RUN_PLAN"])
    run = json.loads(plan_file.read_text())
    manifest = json.loads((ROOT/run["report"]["axi"]["actors"]).read_text())
    profile = config(ROOT)
    cases = plan(manifest, profile)
    declaration = intent(cases, profile, "supernoc-latency")
    (plan_file.parent/"fabric-benchmark-plan.json").write_text(
        json.dumps(declaration,indent=2,sort_keys=True)+"\n")

    masters, sinks, memory = await setup(dut, manifest)
    if run.get("ordering"):
        await check_ordering(dut, run["ordering"], masters, sinks, memory)
    warmup_count, measured_count = await execute(
        cases, profile, masters, bounded, backing=memory)
    assert measured_count == declaration["measured_cases"]
    dut._log.info("PASS fabric-latency: %d warmup / %d measured source-route cases; "
                  "%d expected accepted read/write transactions",
                  warmup_count,measured_count,
                  declaration["expected_measured_transactions"])


async def check_ordering(dut, spec, masters, sinks, memory):
    """Two independent AXI managers reuse ID 1 while DDR responses stall."""
    import itertools
    from cocotb.triggers import RisingEdge
    from dv.common.axi_trace import trace_phase

    trace_phase("Project direct links: same ID across destinations")
    writer, reader = (masters[name] for name in spec["masters"])
    windows = spec["windows"]
    for i, (address, target) in enumerate(windows):
        data = bytes([0x71 + i]) * 8
        result = await bounded(writer.write(address, data, awid=1), target)
        assert int(result.resp) == 0 and await memory[target].read(address, 8) == data
    channel = sinks[windows[0][1]].read_if.r_channel
    channel.set_pause_generator(itertools.chain(itertools.repeat(1, 120), itertools.repeat(0)))
    completed = [[], []]

    async def read(index, agent, slot):
        address, target = windows[slot]
        response = await bounded(agent.read(address, 8, arid=1), target)
        assert int(response.resp) == 0 and bytes(response.data) == bytes([0x71 + slot]) * 8
        completed[index].append(slot)

    tasks = []
    for slot in (0, 1):
        for index, agent in enumerate((writer, reader)):
            tasks.append(cocotb.start_soon(read(index, agent, slot)))
        for _ in range(6):
            await RisingEdge(dut.clk_i)
    assert completed == [[], []]
    for task in tasks:
        await task
    assert completed == [[0, 1], [0, 1]]
    channel.clear_pause_generator()
    channel.pause = False
