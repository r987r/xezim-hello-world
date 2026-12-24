`timescale 1ns/1ps
// Experimental independent RC <-> original endpoint RTL bench.
// This harness NEVER sets link_up_o or LTSSM state. Do not claim L0 from compile.
module test #(
  // OFF by default: PCIe timer reduction must be explicit in CI.
  // This accelerates LTSSM timers only; it never drives link_up.
  parameter bit SIM_FORCE_FAST_LTSSM = 1'b0,
  parameter bit PARTNER_PRESENT = 1'b1,
  parameter bit VERIFY_MEM_INGRESS = 1'b0,
  // Dedicated real OpenPCIe->pcie_axi_master->generated NoC->SRAM write.
  parameter bit VERIFY_REAL_MEM_WRITE = 1'b0,
  parameter integer MAX_PIPE_CYCLES = 100000
);
  logic symbol_clk = 0;
  logic pipe_clk = 0;
  logic core_clk = 0;
  always #2 symbol_clk = ~symbol_clk; // Gen1 250 MHz
  always #4 pipe_clk = ~pipe_clk;     // 16-bit Gen1: 125 MHz, upstream PHY's actual PIPE width
  always #5 core_clk = ~core_clk;     // Endpoint core CLK_RATE=100 MHz
  logic nreset = 0;
  initial begin
    if (SIM_FORCE_FAST_LTSSM)
      $display("PCIE_SIM_FORCE_FAST_LTSSM: ENABLED override=512x");
    else
      $display("PCIE_SIM_FORCE_FAST_LTSSM: DISABLED");
  end
  // Test-only CPU/Config-NoC surrogate for the standalone cross-link bench.
  // Real CPU firmware and Config NoC integration remain separate proof gates.
  logic prelink_wr = 0;
  logic [12:0] prelink_addr = '0;
  logic [31:0] prelink_wdata = '0;
  wire [31:0] prelink_rdata, bar_aperture, bar_target, bar_mask;
  wire prelink_error, bar_committed, ltssm_permitted, bar_mem_ready;
  // The isolated real NoC/SRAM fixture is initialized by reset release.
  // It is NOT CPU0 boot proof; full-chip readiness stays a separate gate.
  wire noc_ready = VERIFY_REAL_MEM_WRITE && nreset;
  // All aliases are driven by the original endpoint's completed host Cfg
  // TLPs. They are not TB-programmed and never go back to the host.
  wire [31:0] bar_host_base;
  wire host_cfg_violation, host_memory_enable, ep_link_up;
  wire [20:0] ltssm_debug_state;
  // From actual host configuration TLP, not a TB-assigned enable.
  pcie_endpoint_prelink_ctrl prelink (
    .clk_i(core_clk), .rst_ni(nreset), .cfg_wr_i(prelink_wr),
    .cfg_addr_i(prelink_addr), .cfg_wdata_i(prelink_wdata),
    .cfg_wstrb_i(4'hf), .cfg_rdata_o(prelink_rdata),
    .cfg_error_o(prelink_error), .phy_ready_i(nreset),
    .noc_ready_i(noc_ready), .link_up_i(ep_link_up),
    .host_mem_enable_i(host_memory_enable),
    .host_bar0_bus_base_i(bar_host_base),
    .host_cfg_violation_i(host_cfg_violation),
    .ltssm_l0_i(ltssm_debug_state == 21'h005),
    .bar0_aperture_o(bar_aperture), .bar0_local_target_o(bar_target),
    .bar0_size_mask_o(bar_mask), .bar_config_committed_o(bar_committed),
    .ltssm_enable_o(ltssm_permitted), .bar_mem_ready_o(bar_mem_ready)
  );

  task automatic cfg_prelink(input logic [12:0] addr,
                              input logic [31:0] data);
    @(negedge core_clk);
    prelink_addr = addr; prelink_wdata = data; prelink_wr = 1'b1;
    @(negedge core_clk);
    prelink_wr = 1'b0;
  endtask

  initial begin
    repeat (16) @(negedge pipe_clk);
    nreset = 1;
    // Host may already be running its independent root-complex model.
    // Device decides which BAR capability to present before enabling LTSSM.
    repeat (4) @(negedge core_clk);
    if (ltssm_permitted || ep_link_up)
      $fatal(1, "link started before device BAR preconfiguration");
    cfg_prelink(13'h1000, 32'h0000_1000);
    cfg_prelink(13'h1004, 32'h1200_0000);
    cfg_prelink(13'h1008, 32'h0000_0001);
    if (!bar_committed || bar_mask != 32'hffff_f000 || prelink_error)
      $fatal(1, "prelink BAR configuration commit did not succeed");
    $display("PCIE_DEVICE_PRELINK: committed BAR0 size=%h target=%h mask=%h",
             bar_aperture, bar_target, bar_mask);
    cfg_prelink(13'h1008, 32'h0000_0002);
    if (!ltssm_permitted)
      $fatal(1, "device did not permit LTSSM after BAR commit");
    $display("PCIE_DEVICE_PRELINK: LTSSM enable released after BAR commit");
  end
  // Passive device DBI access check. Only original host Cfg TLPs can
  // change host_memory_enable/bar_host_base; this read does not assist either
  // LTSSM or the RC. Same physical state is visible in two address spaces.
  initial begin
    wait (host_memory_enable);
    @(negedge core_clk);
    prelink_addr = 13'h1010;
    #1;
    if (prelink_rdata !== (bar_host_base & 32'hffff_fff0))
      $fatal(1,"CPU DBI BAR mirror differs from over-link host BAR");
    $display("PCIE_DEVICE_DBI_ALIAS: BAR0=%08h",prelink_rdata);
    @(negedge core_clk);
    prelink_addr = 13'h1014;
    #1;
    if (prelink_rdata !== 32'h0000_0002)
      $fatal(1,"CPU DBI COMMAND.MSE mirror differs from host configuration");
    $display("PCIE_DEVICE_DBI_ALIAS: COMMAND=%08h",prelink_rdata);
  end

  // Upstream endpoint reports Gen1 PIPE_WIDTH=16, so run the RC at 16 bits
  // rather than incorrectly presenting four host bytes per endpoint beat.
  // The 32-bit adapter shell is zero-extended only: the physical exchange
  // remains exactly two bytes + two K flags per 125 MHz PIPE beat.
  wire [15:0] rc_txdata16, rc_rxdata16;
  wire [1:0] rc_txdatak2, rc_rxdatak2;
  wire [31:0] host_txdata, host_rxdata, ep_txdata, ep_rxdata;
  wire [3:0] host_txdatak, host_rxdatak, ep_txdatak, ep_rxdatak;
  assign host_txdata = {16'h0, rc_txdata16};
  assign host_txdatak = {2'b00, rc_txdatak2};
  assign rc_rxdata16 = host_rxdata[15:0];
  assign rc_rxdatak2 = host_rxdatak[1:0];
  wire host_txelecidle, host_rxelecidle;
  wire ep_txdata_valid, ep_txelecidle, ep_rxdata_valid, ep_rxelecidle;
  wire ep_txdetectrx, phy_phystatus;
  wire [2:0] phy_rxstatus;
  // The genuine PCIe config path resides inside the original DLLP receiver.
  // Device prelink BAR signals enter it through PHY→DLL hierarchy. There is
  // NO second external config wrapper or host/device software backchannel.
  wire ep_mem_rx_ready;
  wire [31:0] ep_rx_tlp_data;
  wire [3:0] ep_rx_tlp_keep;
  wire [4:0] ep_rx_tlp_user;
  wire ep_rx_tlp_valid, ep_rx_tlp_last;
  wire host_bar_probe;
  wire ep_fc_initialized;
  wire [1:0] phy_powerdown;
  wire [2:0] phy_rate;
  wire [7:0] pipe_width;
  wire [4:0] ep_function;
  wire [7:0] ep_bus;
  wire [4:0] ep_device;
  wire [2:0] ep_func;
  integer detect_count = 0;
  integer phy_status_count = 0;
  integer ep_tx_count = 0;
  integer rc_tx_count = 0;
  logic endpoint_l0_reported = 1'b0;

  // Host root complex is the original pinned GPL simulation-only model.
  pcieVHostPipex1 #(.NodeNum(0), .EndPoint(0), .DataWidth(16)) host (
    .pcieclk(symbol_clk), .pclk(pipe_clk), .nreset(nreset),
    .Gen2ClkSel(), .ClkOut(), .ElecIdleOut(host_txelecidle),
    .ElecIdleIn(host_rxelecidle),
    .RxData(rc_rxdata16), .RxDataK(rc_rxdatak2),
    .TxData(rc_txdata16), .TxDataK(rc_txdatak2)
  );

  // Electrical idle and data-valid are not interchangeable.
  pcie_pipe_x1_adapter adapter (
    .reset_n(nreset),
    .ep_txdata(ep_txdata), .ep_txdatak(ep_txdatak),
    .ep_txdata_valid(ep_txdata_valid), .ep_txelecidle(ep_txelecidle),
    .ep_rxdata(ep_rxdata), .ep_rxdatak(ep_rxdatak),
    .ep_rxdata_valid(ep_rxdata_valid), .ep_rxelecidle(ep_rxelecidle),
    .host_txdata(host_txdata), .host_txdatak(host_txdatak),
    .host_txelecidle(host_txelecidle), .host_sample_valid(1'b1),
    .host_rxdata(host_rxdata), .host_rxdatak(host_rxdatak),
    .host_rxelecidle(host_rxelecidle)
  );

  // Behavioral PHY responds to a real receiver detection request; no L0 hack.
  pcie_phy_status_responder #(.RESPONSE_CYCLES(4)) phy (
    .clk(pipe_clk), .reset_n(nreset),
    .receiver_detect(ep_txdetectrx),
    .remote_termination_present(PARTNER_PRESENT),
    .phy_phystatus(phy_phystatus), .phy_rxstatus(phy_rxstatus)
  );

  wire [31:0] ep_tx_tlp_data;
  wire [3:0] ep_tx_tlp_keep;
  wire ep_tx_tlp_valid,ep_tx_tlp_last,ep_tx_tlp_ready;
  wire [4:0] ep_tx_tlp_user;
  // Original OpenPCIe endpoint RTL. Unused Gen2+ EQ inputs tied off.
  // Simulation-only acceleration of the original LTSSM's Detect.Quiet
  // timeout. State transitions and TS1/TS2 processing remain original RTL.
  pcie_phy_top #(.SIM_FAST_LINK(SIM_FORCE_FAST_LTSSM), .CLK_RATE(100), .MAX_NUM_LANES(1), .DATA_WIDTH(32),
                 .IS_ROOT_PORT(0), .IS_UPSTREAM(1)) ep (
    .clk_i(core_clk), .rst_i(~nreset), .en_i(ltssm_permitted),
    .pipe_rx_usr_clk_i(pipe_clk), .pipe_tx_usr_clk_i(pipe_clk),
    .fc_initialized_o(ep_fc_initialized),
    .bar0_device_committed_i(bar_committed),
    .bar0_device_aperture_i(bar_aperture),
    .bar0_host_bus_base_o(bar_host_base),
    .bar0_host_memory_enable_o(host_memory_enable),
    .bar0_probe_o(host_bar_probe),
    .bar0_cfg_violation_o(host_cfg_violation),
    .phy_txdata(ep_txdata), .phy_txdata_valid(ep_txdata_valid),
    .phy_txdatak(ep_txdatak), .phy_txstart_block(), .phy_txsync_header(),
    .phy_rxdata(ep_rxdata), .phy_rxdata_valid(ep_rxdata_valid),
    .phy_rxdatak(ep_rxdatak),
    .phy_rxstart_block(1'b0), .phy_rxsync_header(2'b00),
    .phy_txdetectrx(ep_txdetectrx), .phy_txelecidle(ep_txelecidle),
    .phy_txcompliance(), .phy_rxpolarity(),
    .phy_powerdown(phy_powerdown), .phy_rate(phy_rate),
    .phy_rxvalid(ep_rxdata_valid), .phy_phystatus(phy_phystatus),
    .phy_phystatus_rst(1'b0), .phy_rxelecidle(ep_rxelecidle),
    .phy_rxstatus(phy_rxstatus),
    .phy_txmargin(), .phy_txswing(), .phy_txdeemph(),
    .phy_txeq_ctrl(), .phy_txeq_preset(),
    .phy_txeq_coeff(), .phy_txeq_fs(6'b0), .phy_txeq_lf(6'b0),
    .phy_txeq_new_coeff(18'b0), .phy_txeq_done(1'b0),
    .phy_rxeq_ctrl(), .phy_rxeq_txpreset(),
    .phy_rxeq_preset_sel(1'b0), .phy_rxeq_new_txcoeff(18'b0),
    .phy_rxeq_adapt_done(1'b0), .phy_rxeq_done(1'b0),
    .pipe_width_o(pipe_width),
    .cfg_bus_number_o(ep_bus), .cfg_device_number_o(ep_device),
    .cfg_function_number_o(ep_func),
    .as_mac_in_detect(), .as_cdr_hold_req(),
    .ltssm_debug_state(ltssm_debug_state),
    .tx_elec_idle(1'b0), .phy_ready_en(ltssm_permitted), .link_up_o(ep_link_up),
    // Original internal config block consumes over-link Cfg and sends Cpl.
    // Non-config TLP bridge to FlooNoC is a distinct later qualification.
    .s_tlp_axis_tdata(ep_tx_tlp_data), .s_tlp_axis_tkeep(ep_tx_tlp_keep),
    .s_tlp_axis_tvalid(ep_tx_tlp_valid), .s_tlp_axis_tlast(ep_tx_tlp_last),
    .s_tlp_axis_tuser(ep_tx_tlp_user), .s_tlp_axis_tready(ep_tx_tlp_ready),
    .m_tlp_axis_tdata(ep_rx_tlp_data), .m_tlp_axis_tkeep(ep_rx_tlp_keep),
    .m_tlp_axis_tvalid(ep_rx_tlp_valid), .m_tlp_axis_tlast(ep_rx_tlp_last),
    .m_tlp_axis_tuser(ep_rx_tlp_user), .m_tlp_axis_tready(ep_mem_rx_ready)
  );

  // Legacy L0/BAR-only builds do not compile the connected NoC/bridge RTL.
  // The connected-memory job must opt in to the actual pinned sources.
`ifdef PCIE_CONNECTED_MEM
  generate if (VERIFY_REAL_MEM_WRITE) begin : real_mem_write
    string trace_path;
    initial if ($value$plusargs("connected_fst=%s", trace_path)) begin
      $dumpfile(trace_path);
      $dumpvars(0, test);
    end

    wire [63:0] req_data;
    wire [127:0] req_hdr;
    wire req_valid, req_sop, req_eop, req_ready;
    wire [31:0] received_beats, emitted_requests;
    wire [63:0] cpl_data;
    wire [1:0] cpl_strb;
    wire [127:0] cpl_hdr;
    wire cpl_valid, cpl_sop, cpl_eop, cpl_ready;
    wire [31:0] completion_return_count;
    wire err_cor, err_uncor;
    wire [31:0] write_count, read_count;
    wire [63:0] last_write_addr, last_read_addr;
    wire relocation_enabled;
    wire adapter_ready;
    assign ep_mem_rx_ready = bar_mem_ready && adapter_ready;
    openpcie_axis_req_to_tlp u_mem_axis (
      .clk_i(core_clk), .rst_i(~nreset),
      .s_data_i(ep_rx_tlp_data), .s_keep_i(ep_rx_tlp_keep),
      .s_valid_i(ep_rx_tlp_valid && bar_mem_ready),
      .s_last_i(ep_rx_tlp_last), .s_ready_o(adapter_ready),
      .tlp_data_o(req_data), .tlp_hdr_o(req_hdr),
      .tlp_valid_o(req_valid), .tlp_sop_o(req_sop),
      .tlp_eop_o(req_eop), .tlp_ready_i(req_ready),
      .accepted_count_o(received_beats), .emitted_count_o(emitted_requests)
    );
    // Independently delay the two one-beat requests at the adapter output.
    // The selected counts describe injected cycles, excluding downstream stalls.
    int unsigned write_delay, read_delay, injected;
    initial begin
      if (!$value$plusargs("write_delay=%d", write_delay)) write_delay = 0;
      if (!$value$plusargs("read_delay=%d", read_delay)) read_delay = 0;
      if (write_delay > 15 || read_delay > 15)
        $fatal(1,"request delay must fit within fifteen cycles");
    end
    wire bridge_ready;
    wire [31:0] delay_target = emitted_requests == 0 ? write_delay : read_delay;
    wire pause_req = injected < delay_target;
    assign req_ready = bridge_ready && !pause_req;
    wire [193:0] req_bits = {req_hdr,req_data,req_sop,req_eop};
    logic [193:0] pending_req;
    logic pending_valid;
    always @(posedge core_clk) begin
      if (!nreset) begin
        injected <= 0;
        pending_valid <= 0;
        pending_req <= '0;
      end else begin
        if (pending_valid && (req_valid !== 1'b1 || req_bits !== pending_req))
          $fatal(1,"request changed or disappeared under backpressure");
        if (req_valid && !req_ready) begin
          pending_valid <= 1;
          pending_req <= req_bits;
          if (pause_req) injected <= injected + 1;
        end
        if (req_valid && req_ready) begin
          if (emitted_requests > 1 || req_hdr[126] !== (emitted_requests == 0) ||
              !req_sop || !req_eop || injected != delay_target)
            $fatal(1,"unexpected request type, sequence or delay");
          if (injected != 0)
            $display("PCIE_CONNECTED_REQ_STALL: write=%0d cycles=%0d stable=1 accepted=1",
                     req_hdr[126], injected);
          pending_valid <= 0;
          injected <= 0;
        end
      end
    end
    // A genuine pinned verilog-pcie bridge and generated FlooNoC serve
    // the posted MWr. Read completion return is a separate required gate.
    pcie_noc_tb #(.BAR0_RELOCATE(1'b1)) u_mem_noc (
      .clk(core_clk), .rst(~nreset),
      .rx_req_tlp_data(req_data), .rx_req_tlp_hdr(req_hdr),
      .rx_req_tlp_valid(req_valid && !pause_req), .rx_req_tlp_sop(req_sop),
      .rx_req_tlp_eop(req_eop), .rx_req_tlp_ready(bridge_ready),
      .tx_cpl_tlp_data(cpl_data), .tx_cpl_tlp_strb(cpl_strb),
      .tx_cpl_tlp_hdr(cpl_hdr), .tx_cpl_tlp_valid(cpl_valid),
      .tx_cpl_tlp_sop(cpl_sop), .tx_cpl_tlp_eop(cpl_eop),
      .tx_cpl_tlp_ready(cpl_ready),
      .completer_id({ep_bus,ep_device,ep_func}),
      .max_payload_size(3'd0),
      .status_error_cor(err_cor), .status_error_uncor(err_uncor),
      .sram_write_count(write_count), .sram_read_count(read_count),
      .sram_last_write_addr(last_write_addr),
      .sram_last_read_addr(last_read_addr),
      .bar0_relocation_enabled(relocation_enabled)
    );
    // Return genuine read completion from the existing SRAM/AXI bridge to
    // the ORIGINAL OpenPCIe endpoint transmitter. The RC must accept it.
    // Stall the bridge side only in the second replay. Gate both handshake
    // directions so the serializer cannot consume a beat hidden from the bridge.
    wire reply_ready;
    bit stall_test;
    initial stall_test = $test$plusargs("stall_bridge_cpl");
    logic [3:0] held_cycles;
    logic accepted;
    wire hold_reply = stall_test && held_cycles < 4'd8;
    assign cpl_ready = reply_ready && !hold_reply;
    wire [195:0] reply_bits = {cpl_hdr,cpl_data,cpl_strb,cpl_sop,cpl_eop};
    logic [195:0] first_reply;
    always @(posedge core_clk) begin
      if (!nreset) begin
        held_cycles <= 0;
        accepted <= 0;
        first_reply <= '0;
      end else if (stall_test) begin
        if (held_cycles != 0 && !accepted &&
            (cpl_valid !== 1'b1 || reply_bits !== first_reply))
          $fatal(1,"bridge withdrew or changed stalled CplD before acceptance");
        if (cpl_valid && !cpl_ready) begin
          if (held_cycles == 0) first_reply <= reply_bits;
          if (held_cycles == 8) $fatal(1,"serializer did not release CplD");
          held_cycles <= held_cycles + 1'b1;
        end
        if (cpl_valid && cpl_ready) begin
          if (accepted || held_cycles != 8)
            $fatal(1,"duplicate or premature CplD acceptance");
          accepted <= 1;
          $display("PCIE_CONNECTED_CPL_STALL: cycles=%0d stable=1 accepted=1",held_cycles);
        end
      end
    end
    openpcie_cpl_to_axis u_mem_reply (
      .clk_i(core_clk), .rst_i(~nreset),
      .cpl_data_i(cpl_data), .cpl_strb_i(cpl_strb),
      .cpl_hdr_i(cpl_hdr), .cpl_valid_i(cpl_valid && !hold_reply),
      .cpl_sop_i(cpl_sop), .cpl_eop_i(cpl_eop),
      .cpl_ready_o(reply_ready),
      .m_data_o(ep_tx_tlp_data), .m_keep_o(ep_tx_tlp_keep),
      .m_valid_o(ep_tx_tlp_valid), .m_last_o(ep_tx_tlp_last),
      .m_user_o(ep_tx_tlp_user), .m_ready_i(ep_tx_tlp_ready),
      .completed_count_o(completion_return_count)
    );
    logic write_seen = 0;
    logic read_seen = 0, return_seen = 0;
    always @(posedge core_clk) if (nreset) begin
      if (!read_seen && read_count > 0) begin
        if (last_read_addr !== 64'h12000100 || !write_seen)
          $fatal(1,"SRAM read address/order mismatch addr=%h write_seen=%b",
                 last_read_addr,write_seen);
        read_seen <= 1;
        $display("PCIE_CONNECTED_SRAM_READ: real_sram_read=1 addr=%h",last_read_addr);
      end
      if (!return_seen && completion_return_count > 0) begin
        if (!read_seen)
          $fatal(1,"endpoint completion preceded real SRAM read");
        return_seen <= 1;
        $display("PCIE_CONNECTED_EP_TX_CPLD: returned_completion=1 from_actual_sram=1");
      end
    end
    // Check actual bytes at the real SRAM primitive's native memory port,
    // never just the originating host request or bridge-issued AW/W.
    always @(posedge core_clk) if (nreset &&
       u_mem_noc.mem_valid && u_mem_noc.mem_write) begin
       if (u_mem_noc.mem_addr !== 64'h12000100 ||
           u_mem_noc.mem_data[31:0] !== 32'ha5c36e91 ||
           u_mem_noc.mem_strb !== 8'h0f)
         $fatal(1,"real SRAM bytes mismatch addr=%h data=%h strb=%h",
                u_mem_noc.mem_addr,u_mem_noc.mem_data,u_mem_noc.mem_strb);
       $display("PCIE_CONNECTED_SRAM_DATA_OK: addr=%h data=%h strb=%h",
                u_mem_noc.mem_addr,u_mem_noc.mem_data,u_mem_noc.mem_strb);
    end
    always @(posedge core_clk) if (nreset) begin
      if (err_uncor || err_cor)
        $fatal(1,"unexpected bridge AXI error");
      if (!write_seen && write_count > 0) begin
        if (!relocation_enabled || last_write_addr != 64'h12000100 ||
            emitted_requests != 1 || received_beats != 4 ||
            !bar_mem_ready || !ep_link_up)
          $fatal(1,"unqualified real SRAM posted write addr=%h count=%0d beats=%0d req=%0d gate=%b",
                 last_write_addr,write_count,received_beats,emitted_requests,bar_mem_ready);
        write_seen <= 1;
        $display("PCIE_CONNECTED_SRAM_WRITE: actual_host_mwr=1 real_bridge=1 generated_noc=1 real_sram_write=1 addr=%h beats=%0d",
                 last_write_addr,received_beats);
      end
    end
  end else begin : no_mem_write
    assign ep_mem_rx_ready = 1'b0;
    assign ep_tx_tlp_data = '0;
    assign ep_tx_tlp_keep = '0;
    assign ep_tx_tlp_valid = 1'b0;
    assign ep_tx_tlp_last = 1'b0;
    assign ep_tx_tlp_user = '0;
  end endgenerate
`else
  // Source-limited link tests intentionally reject all non-config ingress;
  // the feature cannot silently claim live SRAM if its real RTL is absent.
  assign ep_mem_rx_ready = 1'b0;
  assign ep_tx_tlp_data = '0;
  assign ep_tx_tlp_keep = '0;
  assign ep_tx_tlp_valid = 1'b0;
  assign ep_tx_tlp_last = 1'b0;
  assign ep_tx_tlp_user = '0;
`endif

  // Original endpoint non-config TLP interface is deliberately NOT accepted
  // until real TLP/AXI/FlooNoC bridge is physically connected. Observe
  // valid under backpressure; no false posted-write/NoC PASS marker.
  logic mem_ingress_held = 1'b0;
  logic [31:0] mem_held_data = '0;
  logic [3:0] mem_held_keep = '0;
  logic mem_held_last = 1'b0;
  always @(posedge core_clk) if (nreset && VERIFY_MEM_INGRESS) begin
    if (ep_rx_tlp_valid && !mem_ingress_held) begin
      if (ltssm_debug_state != 21'h005 || !host_memory_enable || !bar_committed)
        $fatal(1, "memory ingress before real L0/MSE/commit");
      mem_ingress_held <= 1'b1;
      mem_held_data <= ep_rx_tlp_data;
      mem_held_keep <= ep_rx_tlp_keep;
      mem_held_last <= ep_rx_tlp_last;
      $display("PCIE_EP_MEM_TLP_BACKPRESSURE: original endpoint valid ready=0 data=%08h keep=%h last=%b at %0t",
               ep_rx_tlp_data, ep_rx_tlp_keep, ep_rx_tlp_last, $time);
    end else if (ep_rx_tlp_valid && mem_ingress_held &&
                (ep_rx_tlp_data !== mem_held_data ||
                 ep_rx_tlp_keep !== mem_held_keep ||
                 ep_rx_tlp_last !== mem_held_last))
      $fatal(1, "original endpoint TLP changed while backpressured");
    else if (!ep_rx_tlp_valid && mem_ingress_held)
      $fatal(1, "original endpoint TLP valid dropped while backpressured");
  end

  // Endpoint Data Link Layer diagnostics: pure reads of the original
  // OpenPCIe's real accepted PHY DLLP boundaries and FC state. Do not
  // change data, synthesize FC packets or poke the independent host.
  integer fc_rx_beats = 0, fc_tx_beats = 0, fc_samples = 0;
  logic fc_previously_initialized = 0;
  always @(posedge core_clk) if (nreset) begin
    if (ep_fc_initialized && !fc_previously_initialized)
      $display("PCIE_EP_FC_INIT_DONE: original RTL fc_initialized_o at %0t", $time);
    fc_previously_initialized <= ep_fc_initialized;
    if (ep_link_up && ep.m_dllp_axis_tvalid && ep.m_dllp_axis_tready) begin
      fc_rx_beats <= fc_rx_beats + 1;
      if (fc_rx_beats < 24)
        $display("PCIE_EP_DLLP_RX_BEAT: data=%08h keep=%h last=%b at %0t",
                 ep.m_dllp_axis_tdata, ep.m_dllp_axis_tkeep,
                 ep.m_dllp_axis_tlast,$time);
    end
    if (ep_link_up && ep.s_dllp_axis_tvalid && ep.s_dllp_axis_tready) begin
      fc_tx_beats <= fc_tx_beats + 1;
      if (fc_tx_beats < 24)
        $display("PCIE_EP_DLLP_TX_BEAT: data=%08h keep=%h last=%b at %0t",
                 ep.s_dllp_axis_tdata, ep.s_dllp_axis_tkeep,
                 ep.s_dllp_axis_tlast,$time);
    end
    if (ep_link_up && fc_samples < 12) begin
      $display("PCIE_EP_FC_PROGRESS: link=%b initialized=%b init=%b fc1=%b fc2=%b soft_rst=%b dl_state=%0d at %0t",
               ep_link_up,ep_fc_initialized,
               ep.pcie_datalink_layer_inst.init_flow_control,
               ep.pcie_datalink_layer_inst.fc1_values_stored,
               ep.pcie_datalink_layer_inst.fc2_values_stored,
               ep.pcie_datalink_layer_inst.soft_reset,
               ep.pcie_datalink_layer_inst.link_status,$time);
      fc_samples <= fc_samples + 1;
    end
  end

  // Passive evidence from the ONE internal OpenPCIe configuration path.
  integer observed_ep_cfg_rx_beats = 0;
  integer observed_ep_cfg_cpl_beats = 0;
  always @(posedge core_clk) if (nreset && ep_link_up) begin
    if (ep.pcie_datalink_layer_inst.dllp_receive_inst.tlp_to_mac_tvalid &&
        ep.pcie_datalink_layer_inst.dllp_receive_inst.tlp_to_mac_tready) begin
      observed_ep_cfg_rx_beats <= observed_ep_cfg_rx_beats + 1;
      if (observed_ep_cfg_rx_beats < 64)
        $display("PCIE_EP_INTERNAL_CFG_RX_BEAT: data=%08h keep=%h last=%b at %0t",
                 ep.pcie_datalink_layer_inst.dllp_receive_inst.tlp_to_mac_tdata,
                 ep.pcie_datalink_layer_inst.dllp_receive_inst.tlp_to_mac_tkeep,
                 ep.pcie_datalink_layer_inst.dllp_receive_inst.tlp_to_mac_tlast,$time);
    end
    if (ep.pcie_datalink_layer_inst.cpl_from_cfg_tvalid &&
        ep.pcie_datalink_layer_inst.cpl_from_cfg_tready) begin
      observed_ep_cfg_cpl_beats <= observed_ep_cfg_cpl_beats + 1;
      if (observed_ep_cfg_cpl_beats < 64)
        $display("PCIE_EP_INTERNAL_CFG_CPL_TX_BEAT: data=%08h keep=%h last=%b at %0t",
                 ep.pcie_datalink_layer_inst.cpl_from_cfg_tdata,
                 ep.pcie_datalink_layer_inst.cpl_from_cfg_tkeep,
                 ep.pcie_datalink_layer_inst.cpl_from_cfg_tlast,$time);
    end
  end

  // Even if L0 trains before NoC boot, do not enable inbound MMIO early.
  always @(posedge core_clk) if (nreset) begin
    if (!bar_committed && ep_link_up)
      $fatal(1, "endpoint L0 observed before BAR configuration commit");
    if (bar_mem_ready && (!noc_ready || !host_memory_enable || !ep_link_up))
      $fatal(1, "BAR memory gate accepted traffic before readiness");
  end

  logic [20:0] ltssm_previous = '0;
  integer detect_quiet_entries = 0, detect_active_entries = 0;
  integer polling_entries = 0, configuration_entries = 0;
  integer ep_ts1_count = 0, ep_ts2_count = 0;
  // Passive *testbench-only* monitors; these wires are never supplied to
  // host firmware or the endpoint state machine as decision inputs.
  always @(posedge pipe_clk) if (nreset) begin
    if (ltssm_debug_state != ltssm_previous) begin
      $display("PCIE_EP_STATE: %h -> %h at %0t", ltssm_previous, ltssm_debug_state, $time);
      if (ltssm_debug_state[19:0] == 20'h041) detect_quiet_entries <= detect_quiet_entries + 1;
      if (ltssm_debug_state[19:0] == 20'h061) detect_active_entries <= detect_active_entries + 1;
      if (ltssm_debug_state[3:0] == 4'h2) polling_entries <= polling_entries + 1;
      if (ltssm_debug_state[3:0] == 4'h3) configuration_entries <= configuration_entries + 1;
    end
    ltssm_previous <= ltssm_debug_state;
    if (ep.ts1_valid[0]) ep_ts1_count <= ep_ts1_count + 1;
    if (ep.ts2_valid[0]) ep_ts2_count <= ep_ts2_count + 1;
  end

  // Never let a mismatched host width masquerade as a protocol failure.
  // The endpoint's own lane manager chooses the PIPE width; this is an
  // independent assertion, not an input or a forced width override.
  logic width_verified = 1'b0;
  always @(posedge pipe_clk) if (nreset && ltssm_permitted &&
                                ltssm_debug_state[3:0] == 4'h2 &&
                                !width_verified) begin
    if (pipe_width !== 8'd16)
      $fatal(1, "Gen1 endpoint PIPE width %0d does not match independent RC DataWidth=16", pipe_width);
    width_verified <= 1'b1;
    $display("PCIE_PIPE_WIDTH_MATCH: RC 16-bit and EP %0d-bit PIPE @125MHz", pipe_width);
  end

  // Passive PIPE diagnostics. This observes encoded lane words on each
  // independent participant's local PIPE port; it does not control either
  // LTSSM, decode data into artificial TS, or relay software state.
  integer host_pipe_words = 0, ep_pipe_words = 0;
  integer host_pipe_samples_printed = 0, ep_pipe_samples_printed = 0;
  always @(posedge pipe_clk) if (nreset && ltssm_permitted) begin
    if (ep_rxdata_valid && !ep_rxelecidle) begin
      host_pipe_words <= host_pipe_words + 1;
      if (ltssm_debug_state[3:0] == 4'h2 && host_pipe_samples_printed < 16) begin
        $display("PCIE_PIPE_RC_TO_EP: data=%h k=%h idle=%b valid=%b at %0t",
                 ep_rxdata, ep_rxdatak, ep_rxelecidle, ep_rxdata_valid, $time);
        host_pipe_samples_printed <= host_pipe_samples_printed + 1;
      end
    end
    if (ep_txdata_valid && !ep_txelecidle) begin
      ep_pipe_words <= ep_pipe_words + 1;
      if (ltssm_debug_state[3:0] == 4'h2 && ep_pipe_samples_printed < 16) begin
        $display("PCIE_PIPE_EP_TO_RC: data=%h k=%h idle=%b valid=%b at %0t",
                 ep_txdata, ep_txdatak, ep_txelecidle, ep_txdata_valid, $time);
        ep_pipe_samples_printed <= ep_pipe_samples_printed + 1;
      end
    end
  end

  // Only observations; no manual injection or forced state.
  always @(posedge pipe_clk) if (nreset) begin
    if (ep_txdetectrx && detect_count == 0) begin
      $display("PCIE_TRACE: receiver-detect request");
      detect_count <= 1;
    end
    if (phy_phystatus) begin
      if (!PARTNER_PRESENT || phy_rxstatus != 3'b011)
        $fatal(1, "PHY status without detected partner");
      phy_status_count <= phy_status_count + 1;
      $display("PCIE_TRACE: PHY receiver present");
    end
    if (ep_txdata_valid && !ep_txelecidle) ep_tx_count <= ep_tx_count + 1;
    if (!host_txelecidle) rc_tx_count <= rc_tx_count + 1;
    if (ep_link_up && phy_status_count == 0)
      $fatal(1, "Endpoint L0 without receiver detection");
    if (ep_link_up && !endpoint_l0_reported) begin
      if (ep_tx_count == 0 || rc_tx_count == 0)
        $fatal(1, "Endpoint L0 without bidirectional PIPE activity");
      endpoint_l0_reported <= 1'b1;
      $display("PCIE_ENDPOINT_L0: original endpoint asserts link_up after receiver-detect and bidirectional PIPE traffic");
    end
  end
  // Original GPL pcievhost hardcodes test.Fatal for fatal bridge events.
  task Fatal;
    $fatal(1, "pcievhost reported a fatal root-complex error");
  endtask

  initial begin
    repeat (MAX_PIPE_CYCLES) @(posedge pipe_clk);
    $display("PCIE_TRACE: timeout detect=%0d phy=%0d epTx=%0d hostTx=%0d ltssm=%h link=%b quiet=%0d active=%0d polling=%0d cfg=%0d ts1=%0d ts2=%0d rcPipe=%0d epPipe=%0d",
       detect_count, phy_status_count, ep_tx_count, rc_tx_count,
       ltssm_debug_state, ep_link_up,
       detect_quiet_entries, detect_active_entries, polling_entries,
       configuration_entries, ep_ts1_count, ep_ts2_count,
       host_pipe_words, ep_pipe_words);
    $fatal(1, "Unqualified cross-provider link: no proven L0 handshake");
  end
endmodule
