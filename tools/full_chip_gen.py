"""Boot-configuration chip assembly from the same generated NoC endpoint graph.

Only instances/type/port wiring and CPU/reset hookup. Protocol conversion,
arbitration, crossbar, SRAM and AXI responders are immutable upstream IP.
Real pinned PULP iDMA engines are optionally instantiated for each compute
subsystem from the same endpoint graph; physical DRAM controllers remain pending.
"""
import json
from pathlib import Path
import chip_bootgen
from soc_ir import compile_source_ir, emitter_config
import pcie_chip
import pcie_outbound
from test_flow_codec import sv_event
from supernoc_gen import AW_FIELDS, W_FIELDS, B_FIELDS, AR_FIELDS, R_FIELDS

CHANNELS = {'aw': AW_FIELDS, 'w': W_FIELDS, 'b': B_FIELDS, 'ar': AR_FIELDS, 'r': R_FIELDS}


def probe_ports(prefix='probe', *, addr_bits=64, data_bits=64, id_bits=4):
    """Flat upstream AXI BFM boundary; used only in explicit verification modes."""
    widths = {'id':id_bits, 'addr':addr_bits, 'data':data_bits, 'strb':data_bits//8, 'len':8, 'size':3,
              'burst':2, 'lock':1, 'cache':4, 'prot':3, 'qos':4, 'region':4,
              'resp':2, 'last':1, 'valid':1, 'ready':1}
    result = []
    for ch, members in CHANNELS.items():
        for member in [*members.values(), 'valid', 'ready']:
            name = prefix+'_'+ch+member
            width = widths[member]
            dim = f' [{width-1}:0]' if width > 1 else ''
            direction = 'input' if request_field(ch,member) else 'output'
            result.append((name, f'  {direction} logic{dim} {name},', ch, member))
    return result


def field(record, channel, member):
    return f'{record}.{channel}_{member}' if member in ('valid', 'ready') else f'{record}.{channel}.{member}'


def request_field(channel, member):
    return ((channel in ('aw', 'w', 'ar')) == (member != 'ready')) if member in ('valid', 'ready') else channel in ('aw','w','ar')


def dma_params_for(cfg, core):
    """Per-compute iDMA concurrency from YAML; fail closed on bad settings."""
    allowed = {'num_ax_in_flight': (2, 16),
               'buffer_depth': (1, 32),
               'descriptor_prefetch': (0, 16)}
    defaults = {'num_ax_in_flight': 4, 'buffer_depth': 3,
                'descriptor_prefetch': 4}
    vals = dict(defaults)
    for scope in (cfg['subsystem_types']['compute'].get('dma_parameters', {}),
                  core.get('dma_parameters', {})):
        if not isinstance(scope, dict) or set(scope) - set(allowed):
            raise ValueError('unsupported iDMA parameter in SoC configuration')
        vals.update(scope)
    for key, (low, high) in allowed.items():
        value = vals[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"invalid iDMA parameter {key}={value}")
    return vals


def emit(cfg, noc_manifest, noc_root, out, *, cpu0_run_hook=None,
         image_prefix='gen/chip', cpu_dma_mode=False, pcie_host_mode=False,
         pcie_outbound_mode=False,
         ethernet_mode=False, ethernet_cpu_mode=False,
         real_ddr_mode=False, ddr_wb_base=0, ddr_wb_adr_bits=30,
         peakrdl_reset=False, scenario_action_count=0):
    """Emit normal or opt-in compiled CPU Ethernet/PCIe/DMA firmware."""
    if ethernet_cpu_mode and not (ethernet_mode and cpu_dma_mode):
        raise ValueError('real Ethernet CPU test requires active Ethernet and C-hook')
    if cpu_dma_mode != (cpu0_run_hook is not None):
        raise ValueError('CPU DMA mode requires a valid compiled C hook')
    if (type(scenario_action_count) is not int or
            not 0 <= scenario_action_count <= 4096 or
            (scenario_action_count and
             (not cpu_dma_mode or pcie_host_mode or real_ddr_mode))):
        raise ValueError('SCN-C action-count budget requires modeled DDR CPU scenario only')
    if real_ddr_mode and not cpu_dma_mode:
        raise ValueError('real DDR requires CPU/iDMA firmware mode')
    if real_ddr_mode and not (1 <= ddr_wb_adr_bits <= 30 and ddr_wb_base >= 0 and ddr_wb_base % 0x4000 == 0):
        raise ValueError('bad generated DDR Wishbone parameters')
    if pcie_outbound_mode and not (pcie_host_mode and cpu_dma_mode):
        raise ValueError('outbound PCIe requires real CPU/iDMA and host PCIe variant')
    if pcie_host_mode:
        cfg = pcie_chip.host_variant_config(cfg)
    # Consume canonical source values for every selected full-chip build.
    # Preserve legacy ABI/port ordering through the shared IR compatibility boundary.
    cfg = emitter_config(compile_source_ir(cfg))
    ethernet = [s for s in cfg['subsystems'] if s['type']=='peripheral' and
                s.get('ip')=='ethernet_queue_mac']
    if ethernet_mode and len(ethernet)!=1:
        raise ValueError('Ethernet mode requires one configured Ethernet queue MAC')
    if peakrdl_reset and len([i for i in cfg['subsystems'] if i['type']=='compute']) != 2:
        raise ValueError('CSR-2 PeakRDL reset is qualified only for the two-core full-chip variant')
    fw, firmware = chip_bootgen.emit(cfg, out, cpu0_run_hook=cpu0_run_hook,
                                     pcie_host_phase=pcie_host_mode)
    nets = json.loads((noc_root/'manifest.json').read_text())['networks']
    ports = noc_manifest['masters'] + noc_manifest['slaves']
    cores = fw['cores']
    count = len(cores)
    if cfg['buses']['data'] != {'protocol':'axi4','addr_bits':64,'data_bits':64,'id_bits':4}:
        raise ValueError('full-chip CPU adapters require the selected 64-bit AXI4 / 4-bit input-ID contract')
    all_ports = {p['name']:p for p in ports}
    def dtype(p, suffix):
        role = 'in' if p['name'].startswith('m_') else 'out'
        return f'{nets[p["network"]]["top_module"]}_pkg::axi_{role}_{suffix}_t'
    def req(p): return p['name']+'_req'
    def rsp(p): return p['name']+'_rsp'
    def module(name, instance, params, connections):
        args = (f' #(\n    '+',\n    '.join('.'+k+'('+str(v)+')' for k,v in params.items())+'\n  )') if params else ''
        return f'  {name}'+args+f' {instance} (\n    '+',\n    '.join('.'+k+'('+str(v)+')' for k,v in connections.items())+'\n  );'
    def monitor(i):
        return {f'mon_{name}_o':f'sram_{name}_o[{i}*{bits} +: {bits}]' for name,bits in [('valid',1),('write',1),('addr',64),('data',64),('strb',8)]}
    if cfg['subsystem_types']['compute']['dma'] != 'pulp_idma':
        raise ValueError('generated chip DMA requires pinned PULP iDMA')
    probe = probe_ports()
    cfgprobe = probe_ports('cfgprobe', addr_bits=32, data_bits=32, id_bits=1)
    lines = ['`timescale 1ns/1ps', '// Generated chip boot + DMA configuration: see gen/chip/manifest.json.',
             'module soc_top #(parameter bit ProbeEnable = 0, DmaEnable = 0, DmaTestMode = 0) (input logic clk_i, rst_ni,', f'  input logic [{count-1}:0] hold_mask_i,',
              *(['  input logic ddr_init_mode_i,', '  input logic ddr_negative_mode_i,'] if real_ddr_mode else []),
             f'  output logic [{count-1}:0] dma_irq_o, dma_irq_pending_o,',
             f'  output logic [{count-1}:0] released_o, fetch_valid_o,', f'  output logic [{32*count-1}:0] fetch_addr_o,',
             f'  output logic [{count-1}:0] sram_valid_o, sram_write_o,',
             f'  output logic [{64*count-1}:0] sram_addr_o, sram_data_o,',
             f'  output logic [{8*count-1}:0] sram_strb_o,',
             '  output logic [31:0] rom_reads_o, flash_reads_o,',
             *[p[1] for p in probe], *[p[1] for p in cfgprobe]]
    if pcie_host_mode:
        lines += pcie_chip.top_ports()
        if pcie_outbound_mode:
            lines += pcie_outbound.top_ports()
        lines += [
            '  output logic [31:0] pcie_sram_write_count, pcie_sram_read_count,',
            '  output logic [63:0] pcie_sram_last_write_addr, pcie_sram_last_read_addr,'
        ]
    if ethernet_mode:
        lines += [
            '  input logic gmii_rx_clk, gmii_rx_rst, gmii_tx_clk, gmii_tx_rst,',
            '  input logic [7:0] gmii_rxd,',
            '  input logic gmii_rx_dv, gmii_rx_er,',
            '  output logic [7:0] gmii_txd,',
            '  output logic gmii_tx_en, gmii_tx_er, eth_irq_o, eth_drop_o,',
            '  output logic eth_bad_fcs_o, eth_tx_failed_o,',
        ]
    lines[-1] = lines[-1].rstrip(',')
    lines += [');', '  import chip_types_pkg::*;']
    connections = ['.clk_i(clk_i)', '.rst_ni(rst_ni)']
    for p in ports:
        lines += [f'  {dtype(p,"req")} {req(p)};', f'  {dtype(p,"rsp")} {rsp(p)};']
        for ch, members in CHANNELS.items():
            for member in [*members.values(), 'valid', 'ready']:
                rec = req(p) if request_field(ch, member) else rsp(p)
                connections.append(f'.{p["name"]}_{ch}{member}({field(rec,ch,member)})')
        if p['name'].startswith('s_'):
            for ch in ('aw','w','ar'):
                lines += [f"  assign {req(p)}.{ch}.user = '0;"]
            lines += [f"  assign {req(p)}.aw.atop = '0;"]
        else:
            for ch in ('b','r'):
                lines += [f"  assign {rsp(p)}.{ch}.user = '0;"]
    lines += ['  soc_noc u_noc (\n    '+',\n    '.join(connections)+'\n  );']
    lines += ['  initial if (DmaTestMode && (!DmaEnable || !ProbeEnable))',
              '    $fatal(1, "DMA CPU0 AXI BFM mode requires active DMA and probe");']
    ctrl = {x['name']:int(x['base'],0) for x in cfg['address_map']['config']}
    cfg_base = min(ctrl.values())
    cfg_end = max(int(x['base'],0)+int(x['size'],0) for x in cfg['address_map']['config'])
    for r in cfg['address_map']['data']:
        base, end = int(r['base'],0), int(r['base'],0)+int(r['size'],0)
        if base < cfg_end and end > cfg_base:
            raise ValueError('CPU config address classification overlaps a data aperture')
    reg_bytes = 1 << max(2, (4*count-1).bit_length())
    lines += [f'  logic [{reg_bytes-1}:0][7:0] reset_regs;', f'  logic [{count-1}:0] cpu_reset_n;']
    if count == 1:
        # Single-CPU designs have no secondary-release CSR. Keep an explicit
        # constant rather than creating an undriven reset register bus.
        lines += ["  assign reset_regs = '0;"]
    if peakrdl_reset:
        lines += [
            '  soc_boot_reset_ctrl_regblock_pkg::boot_reset_ctrl__out_t reset_hwif_out;',
            "  assign reset_regs = {{%d{1'b0}}, reset_hwif_out.cpu_release.secondary_release.value};" % (reg_bytes*8-(count-1)),
        ]
    first = cores[0]['name']
    cfg_port = all_ports[f'm_{first}_local_config_cpu']
    lines += [f'  {dtype(cfg_port,"req")} cfgprobe_req;']
    for pin, _, ch, member in cfgprobe:
        if request_field(ch,member):
            lines += [f'  assign {field("cfgprobe_req",ch,member)} = {pin};']
        else:
            if real_ddr_mode:
                # CPU0 must NOT leak later B/R responses to the preboot
                # initialization AxiMaster. It stays alive after ownership
                # handoff; mirror response only while CPU is held in reset.
                lines += [f"  assign {pin} = ddr_init_mode_i ? {field(rsp(cfg_port),ch,member)} : '0;"]
            else:
                lines += [f'  assign {pin} = {field(rsp(cfg_port),ch,member)};']
    lines += ["  assign cfgprobe_req.aw.atop = '0;",
              "  assign cfgprobe_req.aw.user = '0;",
              "  assign cfgprobe_req.w.user = '0;",
              "  assign cfgprobe_req.ar.user = '0;"]
    for i, core in enumerate(cores):
        name = core['name']
        d = all_ports[f'm_{name}_local_data_cpu']
        c = all_ports[f'm_{name}_local_config_cpu']
        lines += [f'  lite_req_t cpu_{i}_req;', f'  lite_resp_t cpu_{i}_rsp;']
        release = 'rst_ni' if i == 0 else f'rst_ni && reset_regs[{(i-1)//8}][{(i-1)%8}] && !hold_mask_i[{i}]'
        if real_ddr_mode:
            release += ' && !ddr_init_mode_i'
        lines += [f'  assign cpu_reset_n[{i}] = ({release}) && !DmaTestMode;', f'  assign released_o[{i}] = cpu_reset_n[{i}];']
        if i == 0:
            con = {'clk':'clk_i','rst':f'!cpu_reset_n[{i}]','trap':f'cpu_{i}_trap'}
            lines += [f'  logic cpu_{i}_trap;']
            mapping = {'awvalid':'aw_valid','awready':'aw_ready','awaddr':'aw.addr','awprot':'aw.prot',
                       'wvalid':'w_valid','wready':'w_ready','wdata':'w.data','wstrb':'w.strb',
                       'bvalid':'b_valid','bready':'b_ready','arvalid':'ar_valid','arready':'ar_ready',
                       'araddr':'ar.addr','arprot':'ar.prot','rvalid':'r_valid','rready':'r_ready','rdata':'r.data'}
            from_cpu = {'awvalid','awaddr','awprot','wvalid','wdata','wstrb','bready','arvalid','araddr','arprot','rready'}
            for port, path in mapping.items():
                con[port] = f'cpu_{i}_{"req" if port in from_cpu else "rsp"}.{path}'
            lines += ['  picorv32_cpu_adapter u_cpu_'+name+' (\n    '+',\n    '.join(f'.{k}({v})' for k,v in con.items())+'\n  );',
                      f'  always @(posedge clk_i) if (cpu_reset_n[{i}] && cpu_{i}_trap) $fatal(1, "CPU0 trap");',
                      f'  assign fetch_valid_o[{i}] = cpu_{i}_req.ar_valid && cpu_{i}_rsp.ar_ready && cpu_{i}_req.ar.prot[2];',
                      f'  assign fetch_addr_o[{i}*32 +: 32] = cpu_{i}_req.ar.addr;']
        else:
            lines += [f'  logic [31:0] c{i}_ia, c{i}_da, c{i}_wd, c{i}_ir, c{i}_dr;',
                      f'  logic [3:0] c{i}_sel;', f'  logic c{i}_ic, c{i}_dc, c{i}_we, c{i}_iack, c{i}_dack;',
                      f'  lite_req_t [1:0] c{i}_req;', f'  lite_resp_t [1:0] c{i}_rsp;']
            lines += [module('serv_cpu_adapter', 'u_cpu_'+name, {'RESET_PC':f"32'h{fw['sram_bases'][i]:08x}"}, {
                'clk':'clk_i','rst':f'!cpu_reset_n[{i}]','ibus_addr':f'c{i}_ia','ibus_cyc':f'c{i}_ic',
                'ibus_rdata':f'c{i}_ir','ibus_ack':f'c{i}_iack','dbus_addr':f'c{i}_da','dbus_data':f'c{i}_wd',
                'dbus_select':f'c{i}_sel','dbus_write':f'c{i}_we','dbus_cyc':f'c{i}_dc','dbus_rdata':f'c{i}_dr','dbus_ack':f'c{i}_dack'})]
            for port in range(2):
                lines += ['  serv_axi_lite_adapter u_wb_'+name+f'_{port} (\n    '+',\n    '.join(f'.{k}({v})' for k,v in {
                    'clk_i':'clk_i','rst_ni':f'cpu_reset_n[{i}]','cyc_i':f'c{i}_{"ic" if port==0 else "dc"}',
                    'we_i':"1'b0" if port==0 else f'c{i}_we','addr_i':f'c{i}_{"ia" if port==0 else "da"}',
                    'wdata_i':"32'b0" if port==0 else f'c{i}_wd','strb_i':"4'hf" if port==0 else f'c{i}_sel',
                    'ack_o':f'c{i}_{"iack" if port==0 else "dack"}','rdata_o':f'c{i}_{"ir" if port==0 else "dr"}',
                    'req_o':f'c{i}_req[{port}]','rsp_i':f'c{i}_rsp[{port}]'}.items())+'\n  );']
            lines += [module('axi_lite_mux', 'u_id_mux_'+name, {
                'aw_chan_t':'lite_aw_chan_t','w_chan_t':'lite_w_chan_t','b_chan_t':'lite_b_chan_t',
                'ar_chan_t':'lite_ar_chan_t','r_chan_t':'lite_r_chan_t','axi_req_t':'lite_req_t','axi_resp_t':'lite_resp_t',
                'NoSlvPorts':2,'MaxTrans':1}, {'clk_i':'clk_i','rst_ni':'rst_ni','slv_reqs_i':f'c{i}_req',
                'slv_resps_o':f'c{i}_rsp','mst_req_o':f'cpu_{i}_req','mst_resp_i':f'cpu_{i}_rsp'}),
                f'  assign fetch_valid_o[{i}] = c{i}_ic && c{i}_iack;', f'  assign fetch_addr_o[{i}*32 +: 32] = c{i}_ia;']
        if i == 0:
            # The probe feeds the CPU0 mux above the DMA block; declare it
            # before first use so slang does not create an implicit net.
            lines += [f'  {dtype(all_ports["m_"+name+"_local_data_dma"], "req")} probe_req;',
                      f'  {dtype(d,"req")} cpu_data_{i}_req;',
                      f'  {dtype(d,"rsp")} cpu_data_{i}_rsp;',
                      f'  {dtype(c,"req")} cpu_config_{i}_req;',
                      f'  {dtype(c,"rsp")} cpu_config_{i}_rsp;',
                      f'  assign {req(d)} = DmaTestMode ? probe_req : cpu_data_{i}_req;',
                      f"  assign cpu_data_{i}_rsp = DmaTestMode ? '0 : {rsp(d)};",
                      f'  assign {req(c)} = DmaTestMode ? cfgprobe_req : '+('ddr_init_mode_i ? cfgprobe_req : ' if real_ddr_mode else '')+f'cpu_config_{i}_req;',
                      f"  assign cpu_config_{i}_rsp = "+('DmaTestMode || ddr_init_mode_i' if real_ddr_mode else 'DmaTestMode')+f" ? '0 : {rsp(c)};"]
        lines += [module('cpu_noc_adapter', 'u_edge_'+name, {
            'data_req_t':dtype(d,'req'),'data_rsp_t':dtype(d,'rsp'),'cfg_req_t':dtype(c,'req'),'cfg_rsp_t':dtype(c,'rsp'),
            'ConfigBase':f"32'h{cfg_base:08x}",'ConfigEnd':f"32'h{cfg_end:08x}"}, {
            'clk_i':'clk_i','rst_ni':'rst_ni','cpu_req_i':f'cpu_{i}_req','cpu_rsp_o':f'cpu_{i}_rsp',
            'data_req_o':f'cpu_data_{i}_req' if i == 0 else req(d),
            'data_rsp_i':f'cpu_data_{i}_rsp' if i == 0 else rsp(d),
            'cfg_req_o':f'cpu_config_{i}_req' if i == 0 else req(c),
            'cfg_rsp_i':f'cpu_config_{i}_rsp' if i == 0 else rsp(c)}),
            f'  always @(posedge clk_i) if (cpu_reset_n[{i}] && ((cpu_{i}_rsp.r_valid && cpu_{i}_req.r_ready && cpu_{i}_rsp.r.resp != 0) || (cpu_{i}_rsp.b_valid && cpu_{i}_req.b_ready && cpu_{i}_rsp.b.resp != 0))) $fatal(1, "CPU bus error {name}");']
        dma = all_ports[f'm_{name}_local_data_dma']
        lines += [f'  logic [63:0] dma_{i}_apb_addr, dma_{i}_apb_data;',
                  f'  logic dma_{i}_apb_write, dma_{i}_apb_select, dma_{i}_apb_enable;',
                  f'  logic dma_{i}_apb_ready, dma_{i}_apb_error;',
                  f'  logic [63:0] dma_{i}_apb_rdata;']
        if i == 0:
            for pin, _, ch, member in probe:
                if request_field(ch,member):
                    lines += [f'  assign {field("probe_req",ch,member)} = {pin};']
                elif real_ddr_mode:
                    # The probe cannot consume iDMA responses before CHECK.
                    lines += [f"  assign {pin} = ddr_negative_mode_i ? {field(rsp(dma),ch,member)} : '0;"]
                else:
                    lines += [f'  assign {pin} = DmaTestMode ? {field(rsp(d),ch,member)} : {field(rsp(dma),ch,member)};']
            lines += ["  assign probe_req.aw.atop = '0;"]
            for ch in ('aw','w','ar'):
                lines += [f"  assign probe_req.{ch}.user = '0;"]
        # Only after CPU/iDMA CHECK may the existing passive probe become an
        # active verification master at the real compute0 DMA NoC port.
        takeover = real_ddr_mode and i == 0
        dma_engine_req = f'dma_{i}_hw_req' if takeover else req(dma)
        dma_engine_rsp = f'dma_{i}_hw_rsp' if takeover else rsp(dma)
        if takeover:
            lines += [f'  {dtype(dma,"req")} {dma_engine_req};',
                      f'  {dtype(dma,"rsp")} {dma_engine_rsp};',
                      f'  assign {req(dma)} = ddr_negative_mode_i ? probe_req : {dma_engine_req};',
                      f"  assign {dma_engine_rsp} = ddr_negative_mode_i ? '0 : {rsp(dma)};",
                      f'  always @(posedge clk_i) if (ddr_negative_mode_i && ({dma_engine_req}.aw_valid || {dma_engine_req}.w_valid || {dma_engine_req}.ar_valid)) $fatal(1, "DDR probe takeover during active iDMA request");']
        engine_con = {'clk_i':'clk_i', 'rst_ni':'rst_ni',
                      'apb_addr_i':f'dma_{i}_apb_addr',
                      'apb_data_i':f'dma_{i}_apb_data',
                      'apb_write_i':f'dma_{i}_apb_write',
                      'apb_select_i':f'dma_{i}_apb_select',
                      'apb_enable_i':f'dma_{i}_apb_enable',
                      'apb_ready_o':f'dma_{i}_apb_ready',
                      'apb_rdata_o':f'dma_{i}_apb_rdata',
                      'apb_error_o':f'dma_{i}_apb_error',
                      'irq_o':f'dma_irq_o[{i}]'}
        for ch, members in CHANNELS.items():
            for member in [*members.values(), 'valid', 'ready']:
                is_req = request_field(ch, member)
                engine_con['dma_'+ch+member] = field(dma_engine_req if is_req else dma_engine_rsp, ch, member)
        dma_opts = dma_params_for(cfg, core)
        lines += [f'  if (DmaEnable) begin: gen_dma_{name}',
                  module('soc_idma_engine', 'u_dma_'+name, {
                      'NumAxInFlight': dma_opts['num_ax_in_flight'],
                      'BufferDepth': dma_opts['buffer_depth'],
                      'DescriptorPrefetch': dma_opts['descriptor_prefetch']
                  }, engine_con),
                  f'    assign {dma_engine_req}.aw.atop = \'0;',
                  *[f"    assign {dma_engine_req}.{ch}.user = '0;" for ch in ('aw','w','ar')],
                  '  end else begin: gen_dma_disabled_'+name]
        if i == 0:
            lines += [f"    assign {dma_engine_req} = " + ("'0;" if takeover else "ProbeEnable ? probe_req : '0;")]
        else:
            lines += [f"    assign {req(dma)} = '0;"]
        lines += [f"    assign dma_irq_o[{i}] = 1'b0;", '  end']
    # Exactly one agent drives PCIe0's data initiator in this opt-in mode.
    pcie = [s for s in cfg["subsystems"]
            if s["type"] == "peripheral" and s.get("ip") == "verilog_pcie"]
    if pcie_host_mode and len(pcie) != 1:
        raise ValueError("PCIe host mode requires exactly one PCIe subsystem")
    if pcie_host_mode:
        active = pcie[0]
        host = all_ports[f"m_{active['name']}_local_data_{active['data_initiator']}"]
        lines += [pcie_chip.bridge_lines(req(host), rsp(host))]
        if pcie_outbound_mode:
            lines += [pcie_outbound.requester_lines()]
        lines += [
            '  logic pcie_sram_valid, pcie_sram_write;',
            '  logic [63:0] pcie_sram_addr, pcie_sram_data;',
            '  logic [7:0] pcie_sram_strb;',
        ]
    if ethernet_mode:
        eth = ethernet[0]
        packet = all_ports[f"m_{eth['name']}_local_data_{eth['data_initiator']}"]
        region = next(r for r in cfg['address_map']['data']
                      if r['name']==eth['name']+'.sram')
        base = int(region['base'],0)
        bytes_available = cfg['boot']['simulation_sram_bytes']
        if bytes_available < 0x4000:
            raise ValueError('Ethernet needs at least 16 KiB of modeled SRAM')
        ddr = next(r for r in cfg['address_map']['data']
                   if r['name']=='memory0.ddr0')
        ddr_base = int(ddr['base'],0)
        model_bytes = 1 << cfg['verification']['memory']['model_address_bits']
        if model_bytes > int(ddr['size'],0):
            raise ValueError('modeled DDR backing exceeds configured DDR window')
        lines += [
            '  logic ethq_cfg_valid, ethq_cfg_write, ethq_cfg_ready, ethq_cfg_error;',
            '  logic [7:0] ethq_cfg_addr;',
            '  logic [31:0] ethq_cfg_wdata, ethq_cfg_rdata;',
            '  logic [3:0] ethq_cfg_wstrb;',
        ]
        eth_ports = {
            'logic_clk':'clk_i','logic_rst':'~rst_ni',
            'gmii_rx_clk':'gmii_rx_clk','gmii_rx_rst':'gmii_rx_rst',
            'gmii_tx_clk':'gmii_tx_clk','gmii_tx_rst':'gmii_tx_rst',
            'gmii_rxd':'gmii_rxd','gmii_rx_dv':'gmii_rx_dv',
            'gmii_rx_er':'gmii_rx_er','gmii_txd':'gmii_txd',
            'gmii_tx_en':'gmii_tx_en','gmii_tx_er':'gmii_tx_er',
            'irq_o':'eth_irq_o','frame_drop_o':'eth_drop_o',
            'rx_error_bad_fcs_o':'eth_bad_fcs_o',
            'tx_failed_o':'eth_tx_failed_o',
            'cfg_valid':'ethq_cfg_valid','cfg_write':'ethq_cfg_write',
            'cfg_addr':'ethq_cfg_addr','cfg_wdata':'ethq_cfg_wdata',
            'cfg_wstrb':'ethq_cfg_wstrb','cfg_ready':'ethq_cfg_ready',
            'cfg_rdata':'ethq_cfg_rdata','cfg_error':'ethq_cfg_error',
        }
        for channel, members in CHANNELS.items():
            for member in [*members.values(), 'valid', 'ready']:
                if member in ('qos','region'):
                    continue
                source = req(packet) if request_field(channel,member) else rsp(packet)
                eth_ports[f'axi_{channel}{member}'] = field(source,channel,member)
        eth_params = {
            'RX_RING_BASE':f"64'h{base+0x1000:016x}",
            'RX_RING_BYTES':"64'h200",
            'TX_RING_BASE':f"64'h{base+0x1400:016x}",
            'TX_RING_BYTES':"64'h200",
            'RX_CQ_BASE':f"64'h{base+0x1200:016x}",
            'TX_CQ_BASE':f"64'h{base+0x1600:016x}",
            'CQ_WINDOW_BYTES':"64'h200",
            'BUFFER_BASE':f"64'h{base+0x2000:016x}",
            'BUFFER_BYTES':f"64'h{bytes_available-0x2000:x}",
            'ALT_BUFFER_BASE':f"64'h{ddr_base:016x}",
            'ALT_BUFFER_BYTES':f"64'h{model_bytes:x}",
        }
        lines += [module('ethernet0_axi_mvp','u_ethernet_mvp',
                         eth_params,eth_ports)]
        for ch in ('aw','ar'):
            for member in ('qos','region','user'):
                lines += [f"  assign {req(packet)}.{ch}.{member} = '0;"]
        lines += [f"  assign {req(packet)}.aw.atop = '0;",
                  f"  assign {req(packet)}.w.user = '0;"]
    if cfg["networks"].get("direct_data"):
        # No memory-local DMA is attached yet: these deliberately exposed
        # reverse-link initiator ports must be held inactive, not floating.
        for sub in cfg["subsystems"]:
            if sub["type"] != "memory":
                continue
            name = "m_" + sub["name"] + "_local_data_memory_dma"
            if name not in all_ports:
                raise ValueError("missing selected memory DMA attachment")
            lines += [f"  assign {req(all_ports[name])} = '0;"]
    for sub in (s for s in cfg["subsystems"] if s["type"] == "peripheral"):
        for plane, endpoint in (("data", sub["data_initiator"]),
                                ("config", sub["config_initiator"])):
            if pcie_host_mode and sub is pcie[0] and plane == "data":
                continue
            if ethernet_mode and sub is ethernet[0] and plane == "data":
                continue
            port = all_ports[f"m_{sub['name']}_local_{plane}_{endpoint}"]
            lines += [f"  assign {req(port)} = '0;"]
    if real_ddr_mode:
        lines += ['  logic ddr_init_done, ddr_init_error;']
    # Leaf attachments: SRAM/ROM/flash use only upstream memory/IP modules.
    for p in noc_manifest['slaves']:
        ep = p['endpoint']
        if ep == 'sram' or ep in ('boot_rom','boot_flash'):
            region = p['regions'][0]
            is_rom = ep != 'sram'
            if is_rom:
                size = region['size']
                image = 'bootrom.hex' if ep == 'boot_rom' else 'flash.hex'
                mon = {f'mon_{k}_o':f'{ep}_{k}' for k in ('valid','write','addr','data','strb')}
                lines += [f'  logic {ep}_valid, {ep}_write;',f'  logic [63:0] {ep}_addr, {ep}_data;',f'  logic [7:0] {ep}_strb;']
            else:
                core = next((i for i,c in enumerate(cores)
                             if p['network'] == c['name']+'_local_data'), None)
                size = cfg['boot']['simulation_sram_bytes']
                image = ''
                mon = monitor(core) if core is not None else {
                    f'mon_{k}_o': ('pcie_sram_'+k if pcie_host_mode and p['network'] ==
                                  pcie[0]['name']+'_local_data' else '')
                    for k in ('valid','write','addr','data','strb')}
            if pcie_outbound_mode and p['network'] == pcie[0]['name']+'_local_data':
                lines += [module('pcie_dma_sram_target', 'u_'+p['name'], {
                    'req_t':dtype(p,'req'),'rsp_t':dtype(p,'rsp'),
                    'IdWidth':p['id_width'],
                    'Base':f"64'h{region['base']:016x}",'Bytes':size}, {
                    'clk_i':'clk_i','rst_ni':'rst_ni','req_i':req(p),
                    'rsp_o':rsp(p),**mon,**pcie_outbound.sram_ports()})]
            else:
                lines += [module('axi_sram_target', 'u_'+p['name'], {'req_t':dtype(p,'req'),'rsp_t':dtype(p,'rsp'),
                    'IdWidth':p['id_width'],'Base':f"64'h{region['base']:016x}",'Bytes':size,
                    'ReadOnly':int(is_rom),'InitFile':f'"{image_prefix}/{image}"' if image else '""'},
                    {'clk_i':'clk_i','rst_ni':'rst_ni','req_i':req(p),'rsp_o':rsp(p),**mon})]
        elif pcie_outbound_mode and ep == 'controller_regs' and p['network'] == pcie[0]['name']+'_local_config':
            pcie_csr = next(r for r in cfg['address_map']['config']
                            if r['name'] == pcie[0]['name']+'.ctrl')
            pcie_sram = next(r for r in cfg['address_map']['data']
                             if r['name'] == pcie[0]['name']+'.sram')
            lines += [module('pcie_requester_axi_regs', 'u_pcie_requester_csrs', {
                'axi_req_t':dtype(p,'req'), 'axi_rsp_t':dtype(p,'rsp'),
                'lite_req_t':'lite_req_t', 'lite_rsp_t':'lite_resp_t',
                'AxiIdWidth':p['id_width'],
                'CsrBase':f"32'h{int(pcie_csr['base'],0):08x}",
                'EndpointPrelink':"1'b1",
                'EndpointSramBase':f"32'h{int(pcie_sram['base'],0):08x}",
                'EndpointSramBytes':f"32'h{int(pcie_sram['size'],0):08x}"}, {
                'clk_i':'clk_i', 'rst_ni':'rst_ni',
                'cfg_req_i':req(p), 'cfg_rsp_o':rsp(p),
                # This variant has no actual OpenPCIe controller/PHY; keep
                # all hardware status inactive, never fabricate L0 or MSE.
                **{port:"1'b0" for port in (
                    'ep_phy_ready_i','ep_noc_ready_i','ep_link_up_i',
                    'ep_host_mem_enable_i','ep_host_cfg_violation_i',
                    'ep_ltssm_l0_i')},
                'ep_host_bar0_bus_base_i':"32'b0",
                'ep_bar_committed_o':'',
                'ep_ltssm_enable_o':'', 'ep_mem_ready_o':'',
                **pcie_outbound.csr_ports()})]
        elif ep == 'controller_regs' and p['network'] == 'memory0_local_config' and real_ddr_mode:
            # Live memory controller wrapper below owns this separate Config NoC target.
            pass
        elif ethernet_mode and ep == 'controller_regs' and p['network'] == ethernet[0]['name']+'_local_config':
            ctrl_region = next(r for r in cfg['address_map']['config']
                               if r['name'] == ethernet[0]['name']+'.ctrl')
            lines += [module('ethernet_queue_axi_regs','u_ethernet_queue_regs',{
                'axi_req_t':dtype(p,'req'),'axi_rsp_t':dtype(p,'rsp'),
                'lite_req_t':'lite_req_t','lite_rsp_t':'lite_resp_t',
                'AxiIdWidth':p['id_width'],
                'CsrBase':f"32'h{int(ctrl_region['base'],0):08x}"},{
                'clk_i':'clk_i','rst_ni':'rst_ni',
                'cfg_req_i':req(p),'cfg_rsp_o':rsp(p),
                'queue_valid_o':'ethq_cfg_valid','queue_write_o':'ethq_cfg_write',
                'queue_addr_o':'ethq_cfg_addr','queue_wdata_o':'ethq_cfg_wdata',
                'queue_wstrb_o':'ethq_cfg_wstrb',
                'queue_ready_i':'ethq_cfg_ready','queue_rdata_i':'ethq_cfg_rdata',
                'queue_error_i':'ethq_cfg_error'})]
        elif ep == 'controller_regs' and any(
                p['network'] == sub['name']+'_local_config'
                for sub in cfg['subsystems'] if sub['type']=='peripheral'):
            lines += [module('axi_err_slv','u_reserved_'+p['name'],{
                'AxiIdWidth':p['id_width'],'axi_req_t':dtype(p,'req'),
                'axi_resp_t':dtype(p,'rsp'),'ATOPs':0}, {
                'clk_i':'clk_i','rst_ni':'rst_ni',
                'slv_req_i':req(p),'slv_resp_o':rsp(p)})]
        elif ep == 'dma_regs':
            core = next((i for i,c in enumerate(cores) if p['network'] == c['name']+'_local_config'), None)
            if core is None:
                raise ValueError('DMA CSR endpoint not owned by configured compute subsystem')
            lines += [f'  if (DmaEnable) begin: gen_dma_csr_{cores[core]["name"]}',
                module('soc_dma_regs','u_dma_csr_'+cores[core]['name'],{
                    'axi_req_t':dtype(p,'req'), 'axi_rsp_t':dtype(p,'rsp'),
                    'lite_req_t':'lite_req_t','lite_rsp_t':'lite_resp_t',
                    'AxiIdWidth':p['id_width']}, {
                    'clk_i':'clk_i','rst_ni':'rst_ni','cfg_req_i':req(p),'cfg_rsp_o':rsp(p),
                    'apb_addr_o':f'dma_{core}_apb_addr','apb_data_o':f'dma_{core}_apb_data',
                    'apb_write_o':f'dma_{core}_apb_write','apb_select_o':f'dma_{core}_apb_select',
                    'apb_enable_o':f'dma_{core}_apb_enable','apb_ready_i':f'dma_{core}_apb_ready',
                    'apb_error_i':f'dma_{core}_apb_error',
                    'irq_raw_i':f'dma_irq_o[{core}]',
                    'irq_pending_o':f'dma_irq_pending_o[{core}]'}),
                '  end else begin: gen_dma_csr_disabled_'+cores[core]['name'],
                module('axi_err_slv','u_unused_'+p['name'],{
                    'AxiIdWidth':p['id_width'],'axi_req_t':dtype(p,'req'),
                    'axi_resp_t':dtype(p,'rsp'),'ATOPs':0},
                    {'clk_i':'clk_i','rst_ni':'rst_ni','slv_req_i':req(p),'slv_resp_o':rsp(p)}),
                f"    assign dma_irq_pending_o[{core}] = 1'b0;",
                '  end']
        elif ep == 'reset_ctrl':
            lines += ['  lite_req_t reset_req;', '  lite_resp_t reset_rsp;']
            lines += [module('axi_to_axi_lite','u_reset_convert',{
                'AxiAddrWidth':32,'AxiDataWidth':32,'AxiIdWidth':p['id_width'],'AxiUserWidth':1,
                'AxiMaxWriteTxns':2,'AxiMaxReadTxns':2,'full_req_t':dtype(p,'req'),'full_resp_t':dtype(p,'rsp'),
                'lite_req_t':'lite_req_t','lite_resp_t':'lite_resp_t'},
                {'clk_i':'clk_i','rst_ni':'rst_ni','slv_req_i':req(p),'slv_resp_o':rsp(p),
                 'mst_req_o':'reset_req','mst_resp_i':'reset_rsp'}),
                (module('soc_boot_reset_ctrl_regblock', 'u_reset_regs', {}, {
                    'clk':'clk_i', 'rst_n':'rst_ni',
                    's_axil_awvalid':'reset_req.aw_valid',
                    's_axil_awready':'reset_rsp.aw_ready',
                    's_axil_awaddr':'reset_req.aw.addr[11:0]',
                    's_axil_awprot':'reset_req.aw.prot',
                    's_axil_wvalid':'reset_req.w_valid',
                    's_axil_wready':'reset_rsp.w_ready',
                    's_axil_wdata':'reset_req.w.data',
                    's_axil_wstrb':'reset_req.w.strb',
                    's_axil_bready':'reset_req.b_ready',
                    's_axil_bvalid':'reset_rsp.b_valid',
                    's_axil_bresp':'reset_rsp.b.resp',
                    's_axil_arvalid':'reset_req.ar_valid',
                    's_axil_arready':'reset_rsp.ar_ready',
                    's_axil_araddr':'reset_req.ar.addr[11:0]',
                    's_axil_arprot':'reset_req.ar.prot',
                    's_axil_rready':'reset_req.r_ready',
                    's_axil_rvalid':'reset_rsp.r_valid',
                    's_axil_rdata':'reset_rsp.r.data',
                    's_axil_rresp':'reset_rsp.r.resp',
                    'hwif_out':'reset_hwif_out',
                }) if peakrdl_reset else
                module('axi_lite_regs','u_reset_regs',{'RegNumBytes':reg_bytes,'AxiAddrWidth':32,'AxiDataWidth':32,
                'req_lite_t':'lite_req_t','resp_lite_t':'lite_resp_t'}, {'clk_i':'clk_i','rst_ni':'rst_ni',
                'axi_req_i':'reset_req','axi_resp_o':'reset_rsp','reg_d_i':"'0",'reg_load_i':"'0",'reg_q_o':'reset_regs',
                'wr_active_o':'','rd_active_o':''}))]
        elif ep == 'target_crossbar':
            targets = cfg['memory_targets']
            window = {r['name']:r for r in cfg['address_map']['data']}
            for i,t in enumerate(targets):
                lines += [f'  {dtype(p,"req")} memory_{i}_req;',f'  {dtype(p,"rsp")} memory_{i}_rsp;']
                base = int(window[t['name']]['base'],0)
                if real_ddr_mode and t['name'] == 'memory0.ddr0':
                    control = all_ports['s_memory0_local_config_controller_regs']
                    lines += [module('ddr_litedram_fullchip_target','u_ddr_real',{
                        'data_req_t':dtype(p,'req'),'data_rsp_t':dtype(p,'rsp'),
                        'cfg_req_t':dtype(control,'req'),'cfg_rsp_t':dtype(control,'rsp'),
                        'WB_BASE':f"32'h{ddr_wb_base:08x}",
                        'WB_ADR_BITS':ddr_wb_adr_bits},{
                        'clk_i':'clk_i','rst_ni':'rst_ni',
                        'data_req_i':f'memory_{i}_req','data_rsp_o':f'memory_{i}_rsp',
                        'cfg_req_i':req(control),'cfg_rsp_o':rsp(control),
                        'ddr_init_done_o':'ddr_init_done','ddr_init_error_o':'ddr_init_error'}),
                        f"  assign memory_{i}_req.aw.atop = '0;"]
                else:
                    lines += [module('axi_sram_target',f'u_memory_model_{i}',{'req_t':dtype(p,'req'),'rsp_t':dtype(p,'rsp'),
                        'IdWidth':p['id_width'],'Base':f"64'h{base:016x}",'Bytes':1 << cfg['verification']['memory']['model_address_bits']},
                        {'clk_i':'clk_i','rst_ni':'rst_ni','req_i':f'memory_{i}_req','rsp_o':f'memory_{i}_rsp',
                         **{f'mon_{k}_o':'' for k in ('valid','write','addr','data','strb')}}),f"  assign memory_{i}_req.aw.atop = '0;"]
            xcon = {'clk':'clk_i','rst':'!rst_ni'}
            for side in ('s','m'):
                for ch,members in CHANNELS.items():
                    for member in [*members.values(),'user','valid','ready']:
                        if side == 's' and member == 'region':
                            continue
                        is_req = request_field(ch,member)
                        if side == 's':
                            expr = field(req(p) if is_req else rsp(p),ch,member)
                        else:
                            expr = '{'+', '.join(field(f'memory_{i}_{"req" if is_req else "rsp"}',ch,member) for i in reversed(range(len(targets))))+'}'
                        xcon[f'{side}_axi_{ch}{member}'] = expr
            bases = '{'+', '.join(f"64'h{int(window[t['name']]['base'],0):016x}" for t in reversed(targets))+'}'
            widths = '{'+', '.join(f"32'd{int(window[t['name']]['size'],0).bit_length()-1}" for t in reversed(targets))+'}'
            lines += [module('axi_crossbar','u_memory_crossbar',{'S_COUNT':1,'M_COUNT':len(targets),
                'DATA_WIDTH':64,'ADDR_WIDTH':64,'S_ID_WIDTH':p['id_width'],'M_ID_WIDTH':p['id_width'],
                'M_BASE_ADDR':bases,'M_ADDR_WIDTH':widths}, xcon)]
        else:
            lines += [module('axi_err_slv','u_unused_'+p['name'],{'AxiIdWidth':p['id_width'],
                'axi_req_t':dtype(p,'req'),'axi_resp_t':dtype(p,'rsp'),'ATOPs':0},
                {'clk_i':'clk_i','rst_ni':'rst_ni','slv_req_i':req(p),'slv_resp_o':rsp(p)})]
    if pcie_host_mode:
        lines += [
            '  always_ff @(posedge clk_i or negedge rst_ni) begin',
            "    if (!rst_ni) begin pcie_sram_write_count <= '0; pcie_sram_read_count <= '0;",
            "      pcie_sram_last_write_addr <= '0; pcie_sram_last_read_addr <= '0; end",
            '    else if (pcie_sram_valid) begin',
            '      if (pcie_sram_write) begin pcie_sram_write_count <= pcie_sram_write_count + 1;',
            '        pcie_sram_last_write_addr <= pcie_sram_addr; end',
            '      else begin pcie_sram_read_count <= pcie_sram_read_count + 1;',
            '        pcie_sram_last_read_addr <= pcie_sram_addr; end',
            '    end',
            '  end',
        ]
    lines += ['  always_ff @(posedge clk_i or negedge rst_ni)',
              "    if (!rst_ni) begin rom_reads_o <= '0; flash_reads_o <= '0; end",
              '    else begin', '      if (boot_rom_valid && !boot_rom_write) rom_reads_o <= rom_reads_o + 1;',
              '      if (boot_flash_valid && !boot_flash_write) flash_reads_o <= flash_reads_o + 1;',
              '    end', 'endmodule']
    (out/'soc_top.sv').write_text('\n'.join(lines)+'\n')
    emit_tb(cfg, fw, out, image_prefix=image_prefix,
            cpu_dma_mode=cpu_dma_mode, pcie_host_mode=pcie_host_mode,
            pcie_outbound_mode=pcie_outbound_mode,
            ethernet_mode=ethernet_mode, ethernet_cpu_mode=ethernet_cpu_mode,
            real_ddr_mode=real_ddr_mode,
            scenario_action_count=scenario_action_count)
    emit_dma_tb(cfg, fw, out, ethernet_mode=ethernet_mode)
    manifest = {'top':'soc_top','testbench':'full_chip_tb','dma_testbench':'full_chip_dma_tb',
                'cores':count,'networks':len(nets),
                'fabric_core':'gen/supernoc/soc_noc.sv','dma_engines_instantiated':count,
                'dma_configuration':'DmaEnable=1; default cold-boot mode DmaEnable=0',
                'memory_crossbar_inputs':1,
                'memory_crossbar_outputs':len(cfg['memory_targets']),
                'memory_controllers':('Pinned LiteDRAM RTL + modeled DFI for DDR; HBM SRAM model' if real_ddr_mode else 'AXI slave SRAM models only; no physical HBM/DDR RTL'),
                'peripheral_subsystems':[{
                    'name':s['name'],'ip':s['ip'],
                    'local_data_noc':s['name']+'_local_data',
                    'local_config_noc':s['name']+'_local_config',
                    'rtl_attachment':('live_pcie_tlp_axi_bridge' if pcie_host_mode and
                                      s.get('ip') == 'verilog_pcie' else
                                      'live_ethernet_gmii_queue_axi_mvp' if ethernet_mode and
                                      s.get('ip') == 'ethernet_queue_mac' else 'reserved_idle'),
                    **({'rtl_module':'pcie_axi_master','rtl_instance':'u_bridge',
                         **({'csr_module':'pcie_requester_axi_regs',
                             'csr_instance':'u_pcie_requester_csrs'}
                            if pcie_outbound_mode else {})}
                       if pcie_host_mode and s.get('ip') == 'verilog_pcie' else
                       {'rtl_module':'ethernet0_axi_mvp','rtl_instance':'u_ethernet_mvp',
                        'csr_module':'ethernet_queue_axi_regs','csr_instance':'u_ethernet_queue_regs'}
                       if ethernet_mode and s.get('ip') == 'ethernet_queue_mac' else {}),
                    'csr_attachment':('live_pcie_requester_axi4_lite' if pcie_outbound_mode and
                                      s.get('ip') == 'verilog_pcie' else
                                      'live_ethernet_queue_axi4_lite' if ethernet_mode and
                                      s.get('ip') == 'ethernet_queue_mac' else 'explicit_axi_error')}
                    for s in cfg['subsystems'] if s['type']=='peripheral'],
                'dma':'PULP iDMA engines generated for each compute, enabled by DmaEnable=1; data ports route via local FlooNoCs and 32-bit CSRs via local/global config FlooNoCs; old boot defaults to disabled.',
                'firmware':'firmware.json','reset_register_bytes':reg_bytes,
                'memory_models':[{'name':t['name'], 'base':int(next(r['base'] for r in cfg['address_map']['data'] if r['name']==t['name']),0),
                                  'modeled_bytes':1 << cfg['verification']['memory']['model_address_bits']}
                                 for t in cfg['memory_targets']],
                'verification_probe':'In DMA-only simulation, CPU0 AXI BFMs temporarily drive CPU0 data/config NoC ports with CPUs in reset; no PCIe/external host. Cold boot retains its separate legacy DMA-port probe.',
                'upstream':['PicoRV32','SERV','FlooNoC','PULP AXI','tech_cells_generic tc_sram','ZipCPU wbm2axilite','verilog-axi crossbar']}
    if peakrdl_reset:
        manifest['reset_register_provider'] = 'PeakRDL SystemRDL-generated RTL (opt-in, CPU/Config-NoC bound)'
    actors = {}
    for i, core in enumerate(cores):
        name=core['name']
        for plane in ('data','config'):
            actors[f'{name}_local_{plane}.cpu']={'kind':'rtl_cpu','label':f'{core["cpu"]["ip"]} {name} (RTL CPU)',
                                               'short_label':f'{name} {core["cpu"]["ip"]} ({plane})'}
        # Default chip-boot actor map describes the ACTUALLY ACTIVE scope.
        # Engines exist in optional generate blocks but DmaEnable is off.
        actors[f'{name}_local_data.dma'] = {
            'kind':'verification_bfm' if i == 0 else 'reserved_idle',
            'short_label':f'{name} boot test BFM at reserved DMA port' if i == 0 else f'{name} DMA disabled',
            'label':'Verification AXI BFM at inactive DMA port' if i == 0 else 'Inactive DMA port; DmaEnable=0'}
        actors[f'{name}_local_config.dma_regs'] = {
            'kind':'reserved_error',
            'label':'DMA CSR error responder; DmaEnable=0 in cold boot'}
    for port in noc_manifest['slaves']:
        endpoint=port['endpoint']
        actor={'kind':'rtl_model','label':'Upstream AXI SRAM/ROM model'} if endpoint in ('sram','boot_rom','boot_flash') else (
            {'kind':'rtl_registers','label':'Reset register bank (RTL)'} if endpoint=='reset_ctrl' else (
            {'kind':'rtl_model','label':'Memory crossbar and bounded AXI SRAM stand-ins'} if endpoint=='target_crossbar' else
            {'kind':'reserved_error','label':'DECERR responder: controller/DMA registers not integrated'}))
        if endpoint == 'dma_regs':
            continue
        if real_ddr_mode and port['network'] == 'memory0_local_config' and endpoint == 'controller_regs':
            actor = {'kind':'rtl_registers','label':'Pinned LiteDRAM DFII/CSR on Config NoC via Wishbone'}
        if ethernet_mode and port['network'] == ethernet[0]['name']+'_local_config' and endpoint == 'controller_regs':
            actor = {'kind':'rtl_registers','label':'Generated Ethernet queue Config NoC target and AXI-Lite CSRs'}
        if pcie_outbound_mode and port['network'] == pcie[0]['name']+'_local_config' and endpoint == 'controller_regs':
            actor = {'kind':'rtl_registers','label':'CPU-controlled PCIe0 requester Config-NoC AXI4-Lite descriptor CSRs'}
        if real_ddr_mode and endpoint == 'target_crossbar':
            actor = {'kind':'rtl_controller','label':'Memory0 local crossbar; pinned LiteDRAM+modeled DFI; HBM AXI SRAM'}
        actors[port['network']+'.'+endpoint]=actor
    if pcie_host_mode:
        manifest['pcie0_host'] = {
            'mode': 'real_pinned_TLP_AXI4_bridge_on_local_NoC',
            'root_complex': 'cocotbext_pcie_model', 'phy': 'modeled_no_LTSSM',
            'firmware': 'CPU0 remote PCIe0 SRAM handshake via global FlooNoC',
            'host_phase': firmware['external_host'],
            'no_host_sram_preload': True,
            'pcie_sram_monitor': 'actual_accepted_reads_and_writes'
        }
        if pcie_outbound_mode:
            manifest['pcie0_host']['outbound_requester'] = 'live pinned dma_if_pcie + 5-port tc_sram; CPU0 owns requester descriptor CSRs on Config NoC'
            manifest['pcie0_host']['outbound_dma_proof'] = 'requires actual CPU CSR AXI + RTL TLP + independent host RAM checks'
        for sub in pcie:
            key = sub['name'] + '_local_data.' + sub['data_initiator']
            actors[key] = {'kind':'rtl_pcie_bridge',
                           'label':'Pinned real PCIe TLP-AXI bridge; modeled Root Complex'}
    if ethernet_mode:
        manifest['ethernet0'] = {
            'mode':'opt_in_1g_gmii_mac_rx_tx_queue_dma_cq',
            'data_attachment':'single_pulp_axi_mux_six_sources_into_ethernet_local_data',
            'config_attachment':'pulp_axi_to_axi_lite_into_queue_csrs',
            'memory':('local_ethernet_sram_and_real_litedram_behavioral_dfi' if real_ddr_mode else
                      'local_ethernet_sram_and_bounded_modeled_ddr'),
            'gmii_test_proven':False,
            'completion_test_proven':False,
            'note':'Attachment is generated; exact-chip RTL traffic NOT yet measured',
        }
        actors[ethernet[0]['name']+'_local_data.'+
               ethernet[0]['data_initiator']] = {
            'kind':'rtl_ethernet_dma',
            'label':'Pinned GMII MAC and PULP AXI-muxed Ethernet RX/TX; requires GMII test'
        }
    if real_ddr_mode:
        manifest['real_ddr_controller'] = True
        manifest['verification_probe'] = 'PULP iDMA owns compute0 DMA NoC port until CPU CHECK; verification AXI master may take over only afterward'
    manifest['dma_parameters_by_compute'] = {
        core['name']: dma_params_for(cfg, core) for core in cores}
    manifest['axi_actors']=actors
    (out/'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True)+'\n')
    if cpu_dma_mode:
        manifest['dma_configuration'] = 'DmaEnable=1; real CPUs execute C DMA inside INIT/RUN/CHECK'
        manifest['verification_probe'] = 'No BFM drives CPU ports; real CPU0 issues DMA CSRs and checks SRAM through NoCs'
        for core in cores:
            name = core['name']
            actors[name+'_local_data.dma'] = {
                'kind':'rtl_dma', 'label':'Real PULP iDMA driven by CPU firmware'}
            actors[name+'_local_config.dma_regs'] = {
                'kind':'rtl_registers', 'label':'Real DMA CSR programmed by CPU firmware'}
        (out/'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True)+'\n')
    dma_actors = json.loads(json.dumps({'axi_actors': actors}))
    for core in cores:
        name = core['name']
        dma_actors['axi_actors'][name+'_local_data.dma'] = {
            'kind':'rtl_dma', 'short_label':name+' real PULP iDMA',
            'label':'Real generated PULP descriptor frontend + AXI backend (DmaEnable=1)'}
        dma_actors['axi_actors'][name+'_local_config.dma_regs'] = {
            'kind':'rtl_registers',
            'label':'Real 32-bit DMA CSR staging/doorbell and sticky IRQ bridge'}
    for plane in ('data', 'config'):
        dma_actors['axi_actors'][cores[0]['name']+'_local_'+plane+'.cpu'] = {
            'kind':'verification_bfm',
            'label':'CPU0 AXI BFM at held CPU0 boundary (simulation-only; no PCIe)'}
    (out/'dma_actors.json').write_text(json.dumps(dma_actors, indent=2, sort_keys=True)+'\n')
    return manifest


def emit_dma_tb(cfg, fw, out, *, ethernet_mode=False):
    """Dedicated reset-isolated DMA-through-NoC test (no firmware preload)."""
    probe = probe_ports('cpu0_data_bfm')
    cfgprobe = probe_ports('cpu0_config_bfm', addr_bits=32, data_bits=32, id_bits=1)
    lines = ['`timescale 1ns/1ps', '// CPU0 AXI BFMs drive data/config NoC manager ports during DMA-only simulation.',
             '// These are cocotb testbench initiators, not PCIe; CPUs are held in reset.',
             'module full_chip_dma_tb (',
             '  input logic clk_i, rst_ni,',
             f'  output logic [{len(fw["cores"])-1}:0] dma_irq_o, dma_irq_pending_o,',
             *[p[1] for p in probe], *[p[1] for p in cfgprobe]]
    if ethernet_mode:
        lines += [
            '  input logic gmii_rx_clk, gmii_rx_rst, gmii_tx_clk, gmii_tx_rst,',
            '  input logic [7:0] gmii_rxd,',
            '  input logic gmii_rx_dv, gmii_rx_er,',
            '  output logic [7:0] gmii_txd,',
            '  output logic gmii_tx_en, gmii_tx_er, eth_irq, eth_drop,',
            '  output logic eth_bad_fcs, eth_tx_failed,',
        ]
    lines[-1] = lines[-1].rstrip(',')
    lines += [');',
             "  soc_top #(.ProbeEnable(1'b1), .DmaEnable(1'b1), .DmaTestMode(1'b1)) dut (",
             '    .clk_i(clk_i), .rst_ni(rst_ni), .hold_mask_i(\'0),',
             '    .released_o(), .fetch_valid_o(), .fetch_addr_o(),',
             '    .sram_valid_o(), .sram_write_o(), .sram_addr_o(),',
             '    .sram_data_o(), .sram_strb_o(), .rom_reads_o(), .flash_reads_o(),',
             '    .dma_irq_o(dma_irq_o), .dma_irq_pending_o(dma_irq_pending_o),',
             *(['    .gmii_rx_clk, .gmii_rx_rst, .gmii_tx_clk, .gmii_tx_rst,',
                 '    .gmii_rxd, .gmii_rx_dv, .gmii_rx_er,',
                 '    .gmii_txd, .gmii_tx_en, .gmii_tx_er,',
                 '    .eth_irq_o(eth_irq), .eth_drop_o(eth_drop),',
                 '    .eth_bad_fcs_o(eth_bad_fcs), .eth_tx_failed_o(eth_tx_failed),']
               if ethernet_mode else []),
             '    '+',\n    '.join(
                 f'.{("probe_" if p[0].startswith("cpu0_data_bfm_") else "cfgprobe_") + p[0].split("_bfm_",1)[1]}({p[0]})'
                 for p in [*probe,*cfgprobe])+');',
             'endmodule']
    (out/'full_chip_dma_tb.sv').write_text('\n'.join(lines)+'\n')


def emit_tb(cfg, fw, out, *, image_prefix='gen/chip', cpu_dma_mode=False,
            pcie_host_mode=False, pcie_outbound_mode=False,
            ethernet_mode=False, ethernet_cpu_mode=False,
            real_ddr_mode=False, scenario_action_count=0):
    n = len(fw['cores'])
    words = [len(fw['images'][c['name']]) for c in fw['cores']]
    max_words = max(words)
    bases = '{'+', '.join(f"32'h{v:08x}" for v in reversed(fw['sram_bases']))+'}'
    counts = '{'+', '.join(f"32'd{v}" for v in reversed(words))+'}'
    opts = dict(cfg['verification']['full_chip_boot'])
    if real_ddr_mode:
        opts['timeout_cycles'] = max(opts['timeout_cycles'], 1500000)
        opts['phase_timeout_cycles'] = max(opts['phase_timeout_cycles'], 1200000)
    if real_ddr_mode and pcie_host_mode and ethernet_mode:
        # One full-chip route includes DFII init + serial CPU software,
        # three actual iDMA copies, Ethernet GMII and PCIe TLP/barriers.
        opts['timeout_cycles'] = max(opts['timeout_cycles'], 2500000)
        opts['phase_timeout_cycles'] = max(opts['phase_timeout_cycles'], 2300000)
    if pcie_host_mode:
        opts['timeout_cycles'] = max(opts['timeout_cycles'], 600000)
        opts['phase_timeout_cycles'] = max(opts['phase_timeout_cycles'], 500000)
    if cpu_dma_mode:
        # Compiled CPU C code executes over real NoCs: much longer than the
        # tiny minimal RV32I mailbox bootstrap, but still strictly bounded.
        opts['timeout_cycles'] = max(opts['timeout_cycles'], 1000000 if pcie_host_mode else 400000)
        opts['phase_timeout_cycles'] = max(opts['phase_timeout_cycles'], 900000 if pcie_host_mode else 350000)
    if scenario_action_count:
        # Source-selected typed C firmware executes more real RV32I
        # instructions than the hard-coded legacy two-copy routine. The
        # passive trace on the first failed exact-head run showed three
        # accepted allocation stages consuming ~3.6 ms; this is a bounded
        # simulator watchdog extension, NOT an AXI/DMA timeout bypass.
        # No normal boot, PCIe, DDR4 controller or BFM variant is affected.
        # Preserve the source-selected action count in the compiled variant.
        per_action_cycles = 100000
        opts['phase_timeout_cycles'] = max(
            opts['phase_timeout_cycles'], 350000 + per_action_cycles * scenario_action_count)
        opts['timeout_cycles'] = max(
            opts['timeout_cycles'], 400000 + per_action_cycles * scenario_action_count)
    probe = probe_ports()
    cfgprobe = probe_ports('cfgprobe', addr_bits=32, data_bits=32, id_bits=1)
    lines = ['`timescale 1ns/1ps', '// One boot/coordination checker shared by both simulators.',
        'module full_chip_tb (', *[p[1] for p in probe],
        *([p[1] for p in cfgprobe] if real_ddr_mode else [])]
    if pcie_host_mode:
        lines += pcie_chip.top_ports()
        if pcie_outbound_mode:
            lines += pcie_outbound.top_ports()
    lines[-1] = lines[-1].rstrip(',')
    lines += [');', f'  localparam integer N = {n}, MAX_WORDS = {max_words};',
        f'  localparam [N*32-1:0] BASES = {bases};', f'  localparam [N*32-1:0] WORDS = {counts};',
        f"  localparam [31:0] MAILBOX = 32'h{fw['mailbox']:08x};", f'  localparam integer DONE_OFFSET = {fw["done_offset"]};',
        '  reg clk = 0, rst_n = 0;',
        *(['  reg gmii_rx_clk = 0, gmii_tx_clk = 0;',
           '  reg gmii_rx_rst = 1, gmii_tx_rst = 1;',
           '  reg [7:0] gmii_rxd = 0;',
           '  reg gmii_rx_dv = 0, gmii_rx_er = 0;',
           '  wire [7:0] gmii_txd;',
           '  wire gmii_tx_en, gmii_tx_er, eth_irq, eth_drop, eth_bad_fcs, eth_tx_failed;']
          if ethernet_mode else []),
        *(['  reg ddr_init_mode = 1, ddr_negative_mode = 0;'] if real_ddr_mode else []),
        *(['  wire rst = ~rst_n;'] if pcie_host_mode else []),
        '`ifndef COCOTB_SIM', '  always #5 clk = ~clk;',
        '  initial begin repeat (10) @(negedge clk); rst_n = 1; end', '`endif',
        # In Cocotb modes the one authoritative clock driver is Cocotb's
        # Clock, exactly as for the already-qualified default CPU/NoC tests.
        # A Verilator-native SCN-2 clock made passive AXI AW/AR observations
        # incomplete despite CPU firmware PASS; do not mix clock authorities.
        '  reg [N-1:0] hold_mask = 0;', ('  initial if ($test$plusargs("HOLD_SECONDARY")) hold_mask[1] = 1;' if n > 1 else '  initial if ($test$plusargs("HOLD_SECONDARY")) $fatal(1, "single-CPU design has no secondary CPU to hold");'),
        '  wire [N-1:0] released, fetch_valid, sram_valid, sram_write;',
        '  wire [N*32-1:0] fetch_addr;', '  wire [N*64-1:0] sram_addr, sram_data;',
        '  wire [N*8-1:0] sram_strb;', '  wire [31:0] rom_reads, flash_reads;',
        *(['  wire [31:0] pcie_sram_write_count, pcie_sram_read_count;',
           '  wire [63:0] pcie_sram_last_write_addr, pcie_sram_last_read_addr;']
          if pcie_host_mode else []),
        '`ifdef COCOTB_SIM', '  localparam bit ProbeEnable = 1;', '`else', '  localparam bit ProbeEnable = 0;', '`endif',
        ("  soc_top #(.ProbeEnable(1'b0), .DmaEnable(1'b1)) dut (.clk_i(clk), .rst_ni(rst_n), .hold_mask_i(hold_mask),"
         if cpu_dma_mode else
         ("  soc_top #(.ProbeEnable(1'b0)) dut (.clk_i(clk), .rst_ni(rst_n), .hold_mask_i(hold_mask),"
          if pcie_host_mode else
          '  soc_top #(.ProbeEnable(ProbeEnable)) dut (.clk_i(clk), .rst_ni(rst_n), .hold_mask_i(hold_mask),')),
        '    .released_o(released), .fetch_valid_o(fetch_valid), .fetch_addr_o(fetch_addr),',
        '    .sram_valid_o(sram_valid), .sram_write_o(sram_write), .sram_addr_o(sram_addr),',
        '    .sram_data_o(sram_data), .sram_strb_o(sram_strb), .rom_reads_o(rom_reads), .flash_reads_o(flash_reads),',
        '    .dma_irq_o(), .dma_irq_pending_o(),',
        *(['    .ddr_init_mode_i(ddr_init_mode),',
           '    .ddr_negative_mode_i(ddr_negative_mode),'] if real_ddr_mode else []),
        '    '+',\n    '.join([*(f'.{p[0]}({p[0]})' for p in probe),
                           *(f'.{p[0]}({p[0]})' if real_ddr_mode else (f'.{p[0]}(\'0)' if request_field(p[2],p[3]) else f'.{p[0]}()')
                             for p in cfgprobe),
                             *(pcie_chip.instance_ports() if pcie_host_mode else []),
                             *(pcie_outbound.instance_ports() if pcie_outbound_mode else []),
                             *(['.gmii_rx_clk', '.gmii_rx_rst',
                                '.gmii_tx_clk', '.gmii_tx_rst',
                                '.gmii_rxd', '.gmii_rx_dv', '.gmii_rx_er',
                                '.gmii_txd', '.gmii_tx_en', '.gmii_tx_er',
                                '.eth_irq_o(eth_irq)', '.eth_drop_o(eth_drop)',
                                '.eth_bad_fcs_o(eth_bad_fcs)',
                                '.eth_tx_failed_o(eth_tx_failed)']
                               if ethernet_mode else []),
                             *(['.pcie_sram_write_count(pcie_sram_write_count)',
                                '.pcie_sram_read_count(pcie_sram_read_count)',
                                '.pcie_sram_last_write_addr(pcie_sram_last_write_addr)',
                                '.pcie_sram_last_read_addr(pcie_sram_last_read_addr)']
                               if pcie_host_mode else [])])+');',
        '  reg [31:0] expected [0:N*MAX_WORDS-1];', '  reg [MAX_WORDS-1:0] copied [0:N-1];',
        '  reg [N-1:0] init_mask = 0, hello_mask = 0, check_mask = 0, app_fetch = 0;',
        '  reg init_complete = 0, run_complete = 0, check_complete = 0, pass_flag = 0;',
        *(['  always @(posedge clk) if (rst_n && ddr_negative_mode && (!pass_flag || ddr_init_mode)) $fatal(1, "DDR negative test takeover before CPU CHECK/DFII init");'] if real_ddr_mode else []),
        *(['  reg [31:0] cpu_dma_evidence = 0;',
           '  reg cpu_dma_success = 0;',
           '  reg [191:0] cpu_dma_addresses = 0;',
           '  reg [5:0] cpu_dma_address_seen = 0;'] if cpu_dma_mode else []),
        '  reg [N-1:0] previous_release = 0;', '  integer phase = 0, previous_phase = 0, cycles = 0, stalled = 0;',
        '  integer i, lane, index, core, off;', '  reg [31:0] address, value;', '  reg copied_all;',
        '  initial begin']
    for i,c in enumerate(fw['cores']):
        lines += [f'    $readmemh("{image_prefix}/{c["name"]}.hex", expected, {i}*MAX_WORDS, {i}*MAX_WORDS+{words[i]-1});', f"    copied[{i}] = '0;"]
    lines += ['  end', '  always @(posedge clk) if (rst_n) begin', '    cycles <= cycles + 1;',
        f'    if (cycles > {opts["timeout_cycles"]}) $fatal(1, "FAIL fullchip overall boot timeout");',
        '    copied_all = 1;', '    for (i=0; i<N; i=i+1)',
        '      for (index=0; index<WORDS[i*32 +: 32]; index=index+1) if (!copied[i][index]) copied_all = 0;',
        '    for (i=0; i<N; i=i+1) begin',
        '      if (fetch_valid[i]) begin',
        '        if (!released[i]) $fatal(1, "FAIL fullchip fetch while CPU held in reset");',
        '        if (fetch_addr[i*32 +: 32] >= BASES[i*32 +: 32] && fetch_addr[i*32 +: 32] < BASES[i*32 +: 32] + WORDS[i*32 +: 32]*4) app_fetch[i] <= 1;',
        '      end', '      if (i>0 && released[i] && !previous_release[i] && !copied_all)',
        '        $fatal(1, "FAIL fullchip CPU released before bus-driven firmware copies");',
        '      if (sram_valid[i] && sram_write[i]) begin', '        for (lane=0; lane<2; lane=lane+1) begin',
        "          if (sram_strb[i*8 + lane*4 +: 4] == 4'hf) begin",
        "            address = (sram_addr[i*64 +: 32] & 32'hfffffff8) + lane*4;",
        '            value = sram_data[i*64 + lane*32 +: 32];',
        '            if (address >= BASES[i*32 +: 32] && address < BASES[i*32 +: 32] + WORDS[i*32 +: 32]*4) begin',
        '              index = (address - BASES[i*32 +: 32])/4;',
        '              if (value !== expected[i*MAX_WORDS+index]) $fatal(1, "FAIL fullchip copied firmware mismatch CPU=%0d word=%0d", i, index);',
        '              copied[i][index] <= 1;', '            end',
        *(['            if (i==0) begin',
            '              for (integer k=0; k<6; k=k+1) begin',
            '                if (address==MAILBOX+68+k*4) begin',
            '                  cpu_dma_addresses[k*32 +: 32] <= value;',
            '                  cpu_dma_address_seen[k] <= 1;',
            '                end',
            '              end',
            '            end'] if cpu_dma_mode else []),
        *(['            if (i==0 && address==MAILBOX+64) begin',
            '              cpu_dma_evidence <= value;',
            ("              if (value==32'he700600d) cpu_dma_success <= 1;" if ethernet_cpu_mode else
             "              if (value==32'h600dc0de) cpu_dma_success <= 1;"),
            '              $display("CPU C DMA evidence 0x%08x",value);',
            '            end'] if cpu_dma_mode else []),
        '            if (i==0 && address >= MAILBOX && address <= MAILBOX + DONE_OFFSET) begin',
        '              off = address - MAILBOX;', '              if (off==0 && value!=0) begin',
        '                if (value==2) begin', '                  if (&init_mask !== 1\'b1) $fatal(1, "FAIL fullchip run before all CPUs initialized");',
        '                  init_complete <= 1;',
                  *(['                  '+sv_event('init','cpu0','firmware_init','pass'),
                      '                  '+sv_event('run','cpu0','firmware_run','start')]
                    if (pcie_host_mode or cpu_dma_mode) else []),
                  '                  $display("PHASE init complete: all CPUs ready");',
        '                end else if (value==3) begin', '                  if (&hello_mask !== 1\'b1) $fatal(1, "FAIL fullchip check before all CPU greetings");',
        '                  run_complete <= 1;',
                  *(['                  '+sv_event('run','cpu0','firmware_run','pass'),
                      '                  '+sv_event('check','cpu0','firmware_check','start')]
                    if (pcie_host_mode or cpu_dma_mode) else []),
                  '                  $display("PHASE run complete: all CPUs greeted");',
        '                end else $fatal(1, "FAIL fullchip unsupported phase");', '                phase <= value;',
        '              end', '              for (core=0; core<N; core=core+1) begin',
        *(['                if (off==4+16*core && value==1) begin init_mask[core] <= 1;',
            "                  if (core==0) "+sv_event('init','cpu0','firmware_init','start'),
            '                end'] if (pcie_host_mode or cpu_dma_mode) else
           ['                if (off==4+16*core && value==1) init_mask[core] <= 1;']),
        '                if (off==8+16*core && value!=0) begin',
        '                  if (phase!=2 || value!=32\'h550+core) $fatal(1, "FAIL fullchip wrong-phase CPU greeting");',
        '                  hello_mask[core] <= 1;', '                  $display("hello world from CPU%0d (firmware mailbox)", core);',
        '                end', '                if (off==12+16*core && value==1) begin',
        '                  if (phase!=3) $fatal(1, "FAIL fullchip check acknowledgement out of phase");', '                  check_mask[core] <= 1;',
        '                end', '              end',
        "              if (off==DONE_OFFSET && value==32'h600d) begin",
        '                if (&check_mask !== 1\'b1 || &app_fetch !== 1\'b1 || !copied_all || rom_reads==0 || flash_reads==0)',
        '                  $fatal(1, "FAIL fullchip incomplete CPU execution/coordination");',
        *(['                if (!cpu_dma_success) $fatal(1, "FAIL fullchip CPU C hook evidence missing");',
            *([] if ethernet_cpu_mode else
              ["                if (cpu_dma_address_seen != 6'h3f) $fatal(1, \"FAIL fullchip CPU DMA physical allocation addresses missing\");"])]
           if cpu_dma_mode else []),
        '                check_complete <= 1;', '                pass_flag <= 1;',
         *(['                '+sv_event('check','cpu0','firmware_check','pass')]
           if (pcie_host_mode or cpu_dma_mode) else []),
        '                $display("PHASE check complete: coordinator observed all peer checks");',
        '                $display("PASS fullchip: %0d real CPUs, shared NoCs, cold boot, init/run/check", N);',
        '`ifndef COCOTB_SIM', '                $finish;', '`endif', '              end', '            end',
        '          end', '        end', '      end', '    end', '    previous_release <= released;',
        '    if (init_mask[0] && !pass_flag) begin', '      if (phase != previous_phase) stalled <= 0; else stalled <= stalled + 1;', '      previous_phase <= phase;',
        f'      if (stalled > {opts["phase_timeout_cycles"]}) begin',
        '        if (!init_complete) $fatal(1, "FAIL fullchip missing init acknowledgement mask=%h", init_mask);',
        '        else $fatal(1, "FAIL fullchip coordination phase timeout phase=%0d", phase);',
        '      end', '    end', '  end', 'endmodule']
    (out/'full_chip_tb.sv').write_text('\n'.join(lines)+'\n')
