import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
import chip_bootgen
import full_chip_gen


class FullChipTests(unittest.TestCase):
    def setUp(self):
        self.cfg = yaml.safe_load((ROOT/'config/soc.yaml').read_text())

    def test_hello_images_are_real_rv32i_and_fit_declared_slots(self):
        fw = chip_bootgen.build(self.cfg)
        self.assertEqual([c['name'] for c in fw['cores']], ['compute0','compute1'])
        for code in fw['images'].values():
            self.assertLessEqual(len(code)*4, fw['stride'])
            self.assertTrue({0x03,0x23,0x63} <= {w & 0x7f for w,_ in code})
            self.assertEqual(code[-1][0], 0x6f)
        self.assertTrue(any('copy_1' in asm for _,asm in fw['rom']))

    def test_more_serv_cores_use_same_bounded_barrier_firmware(self):
        cfg = copy.deepcopy(self.cfg)
        for index in range(2,16):
            name = f'compute{index}'
            cfg['subsystems'].insert(-1, {'name':name, 'type':'compute', 'cpu':
                {'ip':'serv','bus':'wishbone','adapter':'serv_wishbone'}})
            cfg['address_map']['data'].append({'name':name+'.sram','base':hex(0x10000000+index*0x1000000),'size':'0x100000'})
        fw = chip_bootgen.build(cfg)
        self.assertEqual(len(fw['images']),16)
        self.assertTrue(all(len(code)*4 <= fw['stride'] for code in fw['images'].values()))

    def test_relocated_map_changes_firmware_without_a_preload(self):
        for region in self.cfg['address_map']['data']:
            if region['name']=='compute0.sram': region['base']='0x13000000'
            if region['name']=='compute1.sram': region['base']='0x14000000'
        with tempfile.TemporaryDirectory() as tmp:
            _, meta = chip_bootgen.emit(self.cfg, Path(tmp))
            self.assertEqual(meta['mailbox'],0x13000400)
            self.assertEqual([c['sram_base'] for c in meta['cores']],[0x13000000,0x14000000])
            self.assertIn('none:',meta['sram_initialization'])

    def test_chip_and_bfm_share_one_real_noc_assembly(self):
        meta = json.loads((ROOT/'gen/supernoc/manifest.json').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            chip = full_chip_gen.emit(self.cfg,meta,ROOT/'gen/noc/floonoc',root)
            top=(root/'soc_top.sv').read_text()
            self.assertEqual(chip['cores'],2)
            self.assertEqual(chip['networks'],12)
            self.assertEqual(chip['memory_crossbar_inputs'],1)
            self.assertIn('soc_noc u_noc',top)
            self.assertIn('axi_crossbar #(',top)
            self.assertIn('axi_to_axi_lite #(',top)
            self.assertIn('ProbeEnable ? probe_req',top)
            declaration='floo_xezim_compute0_local_data_noc_pkg::axi_in_req_t probe_req;'
            first_use='assign m_compute0_local_data_cpu_req = DmaTestMode ? probe_req'
            self.assertEqual(top.count(declaration),1)
            self.assertLess(top.index(declaration),top.index(first_use),
                            'probe must be typed before CPU0 mux use')
            self.assertEqual(len(chip['memory_models']),2)
            self.assertNotIn('$readmemh',top)  # SRAM initialization cannot be hidden in top wiring

    def test_full_chip_resolved_build_ir_preserves_tracked_rtl(self):
        from soc_ir import compile_build_ir
        meta = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())
        knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())
        plan = compile_build_ir(self.cfg, knobs)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            full_chip_gen.emit(self.cfg, meta, ROOT / "gen/noc/floonoc", out,
                               build_ir=plan)
            for path in sorted(out.iterdir()):
                self.assertEqual(path.read_bytes(),
                                 (ROOT / "gen/chip" / path.name).read_bytes(), path.name)

    def test_invalid_component_bindings_fail_before_any_output(self):
        from soc_ir import compile_build_ir
        knobs = yaml.safe_load((ROOT / "config/interface_contracts.yaml").read_text())
        original = json.loads((ROOT / "gen/supernoc/manifest.json").read_text())
        for mutation in ("missing_port", "id_width", "stale_route", "duplicate_owner",
                         "unknown_ip", "bad_dma", "cpu_adapter", "missing_live_ddr",
                         "clock", "changed_plan"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                cfg, meta = copy.deepcopy(self.cfg), copy.deepcopy(original)
                options = {}
                plan = compile_build_ir(cfg, knobs)
                if mutation == "missing_port":
                    meta["masters"].pop()
                elif mutation == "id_width":
                    meta["masters"][1]["id_width"] += 1
                elif mutation == "stale_route":
                    meta["slaves"][0]["regions"][0]["base"] += 0x10000
                elif mutation == "duplicate_owner":
                    meta["slaves"].append(copy.deepcopy(meta["slaves"][0]))
                elif mutation == "unknown_ip":
                    cfg["subsystems"][3]["ip"] = "unregistered"
                    plan = compile_build_ir(cfg, knobs)
                elif mutation == "bad_dma":
                    cfg["subsystem_types"]["compute"]["dma_parameters"]["buffer_depth"] = 0
                    plan = compile_build_ir(cfg, knobs)
                elif mutation == "cpu_adapter":
                    cfg["subsystems"][0]["cpu"].update(bus="wishbone", adapter="serv_wishbone")
                    plan = compile_build_ir(cfg, knobs)
                elif mutation == "missing_live_ddr":
                    for target in cfg["memory_targets"]:
                        if target["name"] == "memory0.ddr0":
                            target["name"] = "memory0.ddr_other"
                    for region in cfg["address_map"]["data"]:
                        if region["name"] == "memory0.ddr0":
                            region["name"] = "memory0.ddr_other"
                    for output in cfg["networks"]["global_data"]["outputs"]:
                        if output["target"] == "memory0.ddr0":
                            output["target"] = "memory0.ddr_other"
                    plan = compile_build_ir(cfg, knobs)
                    options = {"real_ddr_mode": True, "cpu_dma_mode": True,
                               "cpu0_run_hook": 0x20001000}
                elif mutation == "clock":
                    plan["noc_ports"][0]["clock"] = "other"
                else:
                    cfg["boot"]["flash_slot_stride"] = 512
                out = Path(tmp) / "chip"
                reason = {"cpu_adapter": "CPU native bus/adapter",
                          "missing_live_ddr": "exactly one supported memory0.ddr0"}.get(mutation, ".")
                with self.assertRaisesRegex(ValueError, reason):
                    full_chip_gen.emit(cfg, meta, ROOT / "gen/noc/floonoc", out,
                                       build_ir=plan, **options)
                self.assertFalse(out.exists(), mutation)

    def test_peakrdl_reset_opt_in_is_isolated_and_keeps_real_cpu_noc(self):
        meta=json.loads((ROOT/'gen/supernoc/manifest.json').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            normal=base/'normal'
            generated=base/'peakrdl'
            baseline=full_chip_gen.emit(self.cfg,meta,ROOT/'gen/noc/floonoc',normal)
            live=full_chip_gen.emit(self.cfg,meta,ROOT/'gen/noc/floonoc',generated,
                                    peakrdl_reset=True)
            old=(normal/'soc_top.sv').read_text()
            rtl=(generated/'soc_top.sv').read_text()
            self.assertIn('axi_lite_regs #(',old)
            self.assertIn('soc_boot_reset_ctrl_regblock u_reset_regs',rtl)
            self.assertIn('.hwif_out(reset_hwif_out)',rtl)
            self.assertIn('soc_noc u_noc',rtl)
            self.assertIn('picorv32_cpu_adapter u_cpu_compute0',rtl)
            self.assertIn('serv_cpu_adapter',rtl)
            self.assertNotIn('axi_lite_regs #(',rtl)
            self.assertIn('PeakRDL',live['reset_register_provider'])
            self.assertNotIn('reset_register_provider',baseline)
            self.assertEqual((normal/'bootrom.hex').read_bytes(),
                             (generated/'bootrom.hex').read_bytes())
            expanded=copy.deepcopy(self.cfg)
            expanded['subsystems'].append({'name':'compute2','type':'compute',
                    'cpu':{'ip':'serv','bus':'wishbone','adapter':'serv_wishbone'}})
            with self.assertRaisesRegex(ValueError,'two-core'):
                full_chip_gen.emit(expanded,meta,ROOT/'gen/noc/floonoc',
                                   base/'unsupported',peakrdl_reset=True)

    def test_dma_wiring_is_generated_for_every_compute_and_real_config_target(self):
        meta = json.loads((ROOT/'gen/supernoc/manifest.json').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            chip = full_chip_gen.emit(self.cfg, meta, ROOT/'gen/noc/floonoc', out)
            top = (out/'soc_top.sv').read_text()
            tb = (out/'full_chip_dma_tb.sv').read_text()
            self.assertEqual(chip['dma_engines_instantiated'], 2)
            self.assertEqual(top.count('soc_idma_engine #('), 2)
            self.assertEqual(top.count('soc_dma_regs #('), 2)
            for name in ('compute0','compute1'):
                self.assertIn('u_dma_'+name,top)
                self.assertIn('u_dma_csr_'+name,top)
                self.assertIn('m_'+name+'_local_data_dma_req',top)
                self.assertIn('s_'+name+'_local_config_dma_regs_req',top)
            self.assertIn('DmaEnable',top)
            self.assertIn('DmaTestMode',tb)
            self.assertIn('cpu0_data_bfm_awid', tb)
            self.assertIn('cpu0_config_bfm_awid', tb)
            self.assertIn('.probe_awid(cpu0_data_bfm_awid)', tb)
            self.assertIn('.cfgprobe_awid(cpu0_config_bfm_awid)', tb)
            self.assertIn('NumAxInFlight(2)',top)
            self.assertIn('DescriptorPrefetch(0)',top)
            self.assertEqual(chip['dma_parameters_by_compute']['compute0'],
                             self.cfg['subsystem_types']['compute']['dma_parameters'])
            # Host-driven NoC traffic must not leak B/R replies back into the
            # held CPU adapter; its width-converter arbiter asserts otherwise.
            self.assertIn("assign cpu_data_0_rsp = DmaTestMode ? '0 :", top)
            self.assertIn("assign cpu_config_0_rsp = DmaTestMode ? '0 :", top)
            self.assertNotIn('$readmemh',top)
            self.assertTrue((out/'dma_actors.json').exists())

    def test_cpu_dma_variant_reuses_real_boot_generator_and_checker(self):
        meta = json.loads((ROOT/'gen/supernoc/manifest.json').read_text())
        cfg=copy.deepcopy(self.cfg)
        flash=next(r for r in cfg['address_map']['data']
                   if r['name']=='boot.flash')
        hook=int(flash['base'],0)+0x1000
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            result=full_chip_gen.emit(
                cfg,meta,ROOT/'gen/noc/floonoc',out,
                cpu0_run_hook=hook,image_prefix='tmp/shared-cpu-dma',
                cpu_dma_mode=True)
            fw=json.loads((out/'firmware.json').read_text())
            self.assertEqual(fw['cpu0_run_hook'],hook)
            self.assertEqual(result['dma_engines_instantiated'],2)
            self.assertIn('real CPUs execute C',result['dma_configuration'])
            self.assertEqual(result['axi_actors']['compute0_local_data.dma']['kind'],'rtl_dma')
            tb=(out/'full_chip_tb.sv').read_text()
            top=(out/'soc_top.sv').read_text()
            image=(out/'compute0.lst').read_text()
            self.assertIn(".DmaEnable(1'b1)",tb)
            self.assertIn('cpu_dma_success',tb)
            self.assertIn('CPU C DMA evidence',tb)
            self.assertIn('tmp/shared-cpu-dma/compute0.hex',tb)
            self.assertIn('"tmp/shared-cpu-dma/flash.hex"',top)
            self.assertIn('jalr ra, 0(a0)',image)
            self.assertIn('bne a0, zero, dma_error',image)
            self.assertNotIn('$readmemh',top)
            self.assertLessEqual(len(fw['cores'][0]['words'])*4,
                                 cfg['boot']['flash_slot_stride'])
            with self.assertRaises(ValueError):
                full_chip_gen.emit(cfg,meta,ROOT/'gen/noc/floonoc',out,
                                   cpu_dma_mode=True)

    def test_source_selected_cpu_action_budget_is_scoped_and_bounded(self):
        meta = json.loads((ROOT/'gen/supernoc/manifest.json').read_text())
        flash = next(r for r in self.cfg['address_map']['data']
                     if r['name'] == 'boot.flash')
        hook = int(flash['base'], 0) + 0x1000
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            baseline = base/'ordinary-cpu'
            scenario = base/'selected-scn'
            full_chip_gen.emit(self.cfg, meta, ROOT/'gen/noc/floonoc', baseline,
                               cpu0_run_hook=hook, cpu_dma_mode=True)
            full_chip_gen.emit(self.cfg, meta, ROOT/'gen/noc/floonoc', scenario,
                               cpu0_run_hook=hook, cpu_dma_mode=True,
                               scenario_action_count=8)
            normal_tb = (baseline/'full_chip_tb.sv').read_text()
            selected_tb = (scenario/'full_chip_tb.sv').read_text()
            self.assertIn('stalled > 350000', normal_tb)
            self.assertIn('stalled > 1150000', selected_tb)
            self.assertNotIn('stalled > 1150000', normal_tb)
            self.assertIn('cycles > 1200000', selected_tb)
            # Same top and ROM: this opt-in change only extends a watchdog,
            # never modifies physical bus acceptance, check, or memory RTL.
            self.assertEqual((baseline/'soc_top.sv').read_bytes(),
                             (scenario/'soc_top.sv').read_bytes())
            for bad in (-1, True, 4097):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    full_chip_gen.emit(self.cfg, meta, ROOT/'gen/noc/floonoc',
                                       base/'bad', cpu0_run_hook=hook,
                                       cpu_dma_mode=True, scenario_action_count=bad)
            with self.assertRaises(ValueError):
                full_chip_gen.emit(self.cfg, meta, ROOT/'gen/noc/floonoc',
                                   base/'plain', scenario_action_count=8)

    def test_cpu_dma_hook_is_bounded_to_immutable_flash(self):
        import chip_bootgen
        cfg=copy.deepcopy(self.cfg)
        flash=next(r for r in cfg['address_map']['data'] if r['name']=='boot.flash')
        base=int(flash['base'],0)
        for bad in (base,base+0x10,base+0x1001,base+int(flash['size'],0)):
            with self.subTest(addr=bad),self.assertRaises(ValueError):
                chip_bootgen.build(cfg,cpu0_run_hook=bad)

    def test_dma_parameters_are_per_compute_and_fail_closed(self):
        compute0=self.cfg['subsystems'][0]
        compute1=self.cfg['subsystems'][1]
        self.assertEqual(full_chip_gen.dma_params_for(self.cfg, compute0),
                         {'num_ax_in_flight':2,'buffer_depth':3,'descriptor_prefetch':0})
        cfg=copy.deepcopy(self.cfg)
        cfg['subsystems'][0]['dma_parameters']={
            'num_ax_in_flight':3, 'descriptor_prefetch':4}
        self.assertEqual(full_chip_gen.dma_params_for(cfg,cfg['subsystems'][0]),
                         {'num_ax_in_flight':3,'buffer_depth':3,'descriptor_prefetch':4})
        self.assertEqual(full_chip_gen.dma_params_for(cfg,cfg['subsystems'][1])['num_ax_in_flight'],2)
        for bad in ({'num_ax_in_flight':0},{'num_ax_in_flight':1},{'descriptor_prefetch':-1},
                    {'buffer_depth':0},{'invented_option':123}):
            cfg['subsystems'][0]['dma_parameters']=bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                full_chip_gen.dma_params_for(cfg,cfg['subsystems'][0])

    def test_unimplemented_runtime_and_memory_provider_fail_closed(self):
        for field,value in [('phases',['init','run']),('memory_model','pretend_ddr')]:
            cfg=copy.deepcopy(self.cfg)
            cfg['verification']['full_chip_boot'][field]=value
            with self.assertRaises(ValueError): chip_bootgen.build(cfg)
