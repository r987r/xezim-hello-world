import copy
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
import bootgen
import regress
import sim_cocotb


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.config = regress.load_config(ROOT/'config/regression.yaml')

    def test_full_suite_covers_all_profiles_and_both_simulators(self):
        names = regress.expand(self.config, ['full'])
        self.assertEqual(set(names), {name for name, test in self.config['tests'].items()
                                      if not test.get('opt_in', False)})
        self.assertEqual(regress.expand(self.config, ['ddr-real']), ['chip-ddr4-real'])
        self.assertNotIn('chip-ddr4-real', names)
        self.assertTrue({'memory-full', 'memory-sparse', 'boot-relocated',
                         'supernoc', 'supernoc-negative', 'noc-xezim'} <= set(names))

    def test_list_displays_configured_names_and_preserves_invocation_selectors(self):
        from contextlib import redirect_stdout
        from io import StringIO

        output = StringIO()
        with patch.object(sys, 'argv', ['regress.py', 'chip-boot', 'ddr-real', '--list']), \
             patch.object(regress, 'run_target') as run_target, redirect_stdout(output):
            self.assertEqual(regress.main(), 0)
        run_target.assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), [
            'verilator/soc-default/multicore-cold-boot\tinvoke: chip-boot',
            'verilator/soc-ddr-cpu-dma/dma-controller-readback\tinvoke: chip-ddr4-real',
        ])

    def test_opt_in_requires_explicit_suite_and_boolean(self):
        import tempfile
        for bad in ("boolean", "unlisted", "default"):
            cfg = copy.deepcopy(self.config)
            if bad == "boolean":
                cfg["tests"]["chip-ddr4-real"]["opt_in"] = "yes"
            elif bad == "unlisted":
                cfg["suites"]["ddr-real"] = []
            else:
                cfg["suites"]["full"].append("chip-ddr4-real")
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "regression.yaml"
                p.write_text(yaml.safe_dump(cfg))
                with self.assertRaises(ValueError):
                    regress.load_config(p)

    def test_suite_errors_fail_closed(self):
        self.config['suites']['loop'] = ['loop']
        with self.assertRaisesRegex(ValueError, 'cyclic'):
            regress.expand(self.config, ['loop'])
        with self.assertRaisesRegex(ValueError, 'unknown'):
            regress.expand(self.config, ['typo'])

    def test_schema_typos_and_uncovered_tests_rejected(self):
        for mutation in ('unknown-field', 'missing-test'):
            cfg = copy.deepcopy(self.config)
            if mutation == 'unknown-field':
                cfg['tests']['boot']['timout_s'] = 1
            else:
                cfg['suites']['diagnostics'].remove('cpu-fetch')
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'regression.yaml'
                path.write_text(yaml.safe_dump(cfg))
                with self.assertRaises(ValueError):
                    regress.load_config(path)

    def test_scenario_source_is_explicit_and_matches_real_executor(self):
        self.assertEqual(self.config['tests']['chip-cpu-scenario']['flow_plan'],
                         'config/scenarios/cpu-bfm-ddr-roundtrip.json')
        self.assertEqual(self.config['tests']['chip-dma-scenario']['flow_plan'],
                         'config/scenarios/cpu-bfm-ddr-roundtrip.json')
        for mutation in ('missing','traversal','other','unregistered_mode'):
            cfg=copy.deepcopy(self.config)
            test=cfg['tests']['chip-cpu-scenario']
            if mutation=='missing':
                del test['flow_plan']
            elif mutation=='traversal':
                test['flow_plan']='../config/scenarios/cpu-bfm-ddr-roundtrip.json'
            elif mutation=='other':
                test['flow_plan']='config/scenarios/dma-roundtrip.json'
            else:
                test['firmware_mode']='ethernet_cpu'
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as temp:
                cfg_path=Path(temp)/'regression.yaml'
                cfg_path.write_text(yaml.safe_dump(cfg))
                with self.assertRaisesRegex(ValueError,
                    'scenario adapter requires explicit flow_plan'
                    if mutation=='missing' else
                    'unsupported or unsafe executable scenario path'):
                    regress.load_config(cfg_path)

    def test_config_drives_one_shared_compatible_scenario_source(self):
        with tempfile.NamedTemporaryFile(
                mode="w", prefix="scn_p1_", suffix=".json",
                dir=ROOT/"config/scenarios", delete=False) as handle:
            source = Path(handle.name)
            handle.write((ROOT/"config/scenarios/cpu-bfm-ddr-roundtrip.json").read_text())
        try:
            cfg = copy.deepcopy(self.config)
            relative = source.relative_to(ROOT).as_posix()
            for name in ("chip-cpu-scenario", "chip-dma-scenario"):
                cfg["tests"][name]["flow_plan"] = relative
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp)/"regression.yaml"
                path.write_text(yaml.safe_dump(cfg))
                selected = regress.load_config(path)
                self.assertEqual(
                    selected["tests"]["chip-cpu-scenario"]["flow_plan"], relative)
                cfg["tests"]["chip-dma-scenario"]["flow_plan"] = (
                    "config/scenarios/cpu-bfm-ddr-roundtrip.json")
                path.write_text(yaml.safe_dump(cfg))
                with self.assertRaisesRegex(ValueError, "must share one selected"):
                    regress.load_config(path)
        finally:
            source.unlink(missing_ok=True)

    def test_report_configuration_fails_closed(self):
        for mutation in ('engine','clock','limit','field'):
            cfg=copy.deepcopy(self.config)
            test=cfg['tests']['supernoc']
            if mutation=='engine': test['engine']='xezim'
            elif mutation=='clock': del test['report']['axi']['clock']
            elif mutation=='limit': test['report']['axi']['max_events']=0
            else: test['report']['axi']['unknown']=True
            with tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/'regression.yaml';path.write_text(yaml.safe_dump(cfg))
                with self.assertRaisesRegex(ValueError, 'invalid protocol report' if mutation == 'engine' else 'invalid AXI report'):
                    regress.load_config(path)

    def test_negative_requires_named_failure_and_failed_process(self):
        test = self.config['tests']['memory-negative']
        marker = test['expect_failure']
        for code, log, timed_out in [(0, marker, False), (1, 'compile error', False),
                                     (-9, marker, False), (1, marker, True),
                                     (1, marker + test['pass'], False)]:
            with self.subTest(code=code, log=log):
                self.assertFalse(regress.check_outcome(code, log, test, timed_out)[0])
        self.assertTrue(regress.check_outcome(1, marker, test)[0])

    def test_simulation_zero_exit_without_pass_is_failure(self):
        test = self.config['tests']['boot']
        self.assertFalse(regress.check_outcome(0, 'maximum time reached', test)[0])
        self.assertTrue(regress.check_outcome(0, test['pass'], test)[0])

    def test_filelists_preserve_order_and_options_and_reject_missing_rtl(self):
        a, b = ROOT/'rtl/memory/local_sram.sv', ROOT/'dv/memory/local_sram_tb.sv'
        files, dirs, defines = regress.parse_filelist(f'+incdir+{ROOT}/rtl\n+define+CHECK=1\n{a}\n{b}\n')
        self.assertEqual(files, [str(a), str(b)])
        self.assertEqual(dirs, [str(ROOT/'rtl')])
        self.assertEqual(defines, ['CHECK=1'])
        with self.assertRaisesRegex(ValueError, 'missing RTL'):
            regress.parse_filelist('missing-source.sv\n')

    def test_relocated_boot_emits_matching_addresses_and_real_firmware(self):
        overrides = self.config['tests']['boot-relocated']['boot_relocate']
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            regress.boot_variant(overrides, out)
            manifest = json.loads((out/'manifest.json').read_text())
            package = (out/'boot_config_pkg.sv').read_text()
            for key, region in [('sram0', 'compute0.sram'), ('sram1', 'compute1.sram'),
                                ('flash', 'boot.flash'), ('reset_ctrl', 'boot.reset_ctrl')]:
                address = int(overrides[region], 0)
                self.assertEqual(manifest['addresses'][key], address)
                self.assertIn(f"{key.upper()}_BASE = 32'h{address:08x}", package)
            cfg = yaml.safe_load((out/'soc.yaml').read_text())
            firmware = bootgen.build(cfg)
            self.assertEqual(len(firmware['images']['compute1']), 4)
            self.assertIn('none: CPU0 copies', manifest['sram_initialization'])

    def test_bender_vendor_sources_match_locked_allowlist(self):
        lock = yaml.safe_load((ROOT/'config/ip.lock.yaml').read_text())['third_party']
        bender = yaml.safe_load((ROOT/'Bender.yml').read_text())
        for ip in ('serv', 'picorv32', 'verilog_axi', 'wb2axip'):
            prefix = f'.tools/{ip}/'
            actual = {f[len(prefix):] for group in bender['sources'] for f in group['files'] if f.startswith(prefix)}
            self.assertEqual(actual, set(lock[ip]['modules']))

    def test_build_fingerprint_detects_changed_headers_and_rtl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rtl, header = root/'dut.sv', root/'defs.svh'
            rtl.write_text('module dut; endmodule\n')
            header.write_text('`define SIZE 4\n')
            plan = {'sources': [str(rtl)], 'includes': [str(root)], 'defines': [], 'top': 'dut'}
            with patch.object(sim_cocotb.shutil, 'which', return_value='/fake/verilator'), \
                 patch.object(sim_cocotb.subprocess, 'check_output', return_value=b'Verilator 5.020'), \
                 patch.dict(sys.modules, {'cocotb': types.SimpleNamespace(__version__='1.9.2')}):
                initial = sim_cocotb.build_fingerprint(plan)
                header.write_text('`define SIZE 8\n')
                self.assertNotEqual(initial, sim_cocotb.build_fingerprint(plan))
                header.write_text('`define SIZE 4\n')
                self.assertEqual(initial, sim_cocotb.build_fingerprint(plan))
                rtl.write_text('module dut; wire changed; endmodule\n')
                self.assertNotEqual(initial, sim_cocotb.build_fingerprint(plan))

    def test_static_and_structural_runs_share_canonical_workspace(self):
        # Check workspace routing only, not compiler/RTL behavior.
        originals = ('cpu-fetch', 'sram-synthesis', 'boot', 'boot-relocated',
                     'memory', 'memory-full', 'memory-sparse', 'memory-negative',
                     'chip-xezim-compile', 'noc-xezim', 'noc-verilator', 'chip-ddr4-real',
                     'supernoc', 'supernoc-negative', 'supernoc-latency', 'chip-boot', 'chip-dma')
        for name in originals:
            with self.subTest(target=name):
                self.assertTrue(regress.uses_canonical_workspace(
                    name, self.config['tests'][name]))
        for name in ('chip-ethernet-ddr-pcie',):
            with self.subTest(target=name):
                self.assertFalse(regress.uses_canonical_workspace(
                    name, self.config['tests'][name]))

    def test_supernoc_build_cache_is_independent_of_runtime_output(self):
        from test_identity import selected, relative_path
        catalog = self.config['tests']
        names = ('supernoc', 'supernoc-negative', 'supernoc-latency')
        plans = [copy.deepcopy(catalog[name]) for name in names]
        self.assertEqual({p['build'] for p in plans}, {'.tools/supernoc-obj'})
        self.assertFalse(plans[0].get('reuse_build', False))
        self.assertTrue(all(p.get('reuse_build') for p in plans[1:]))
        outputs = {relative_path(selected(name, p, run_id='local-012345abcdef'))
                   for name, p in zip(names, plans)}
        self.assertEqual(len(outputs), 3)
        self.assertFalse(regress.uses_canonical_workspace('supernoc-other', plans[0]))
        for change in ({'logical_test': 'different-test'}, {'firmware_mode': 'generated'},
                       {'flow_plan': 'config/scenarios/custom.json'}):
            self.assertFalse(regress.uses_canonical_workspace('supernoc', {**plans[0], **change}))

    def test_only_the_existing_static_chip_dma_selection_is_canonical(self):
        from test_identity import relative_path, selected

        plan = self.config['tests']['chip-dma']
        self.assertTrue(regress.uses_canonical_workspace('chip-dma', plan))
        identity = selected('chip-dma', plan, run_id='local-012345abcdef')
        self.assertEqual(relative_path(identity).as_posix(),
                         'verilator/soc-default/dma-fabric-roundtrip/local-012345abcdef')
        self.assertEqual(plan['build'], '.tools/chip-dma-obj')
        self.assertFalse(regress.uses_canonical_workspace('chip-dma-other', plan))
        for key, value in {
            'logical_test': 'different-test', 'engine': 'verilator',
            'sources': 'chip', 'top': 'full_chip_tb',
            'bender_targets': ['chip_boot', 'dma'],
            'firmware_mode': 'cpu_dma', 'flow_plan': 'config/scenarios/custom.json',
            'memory_config': 'config/examples/memory-fabric-sparse.yaml',
            'boot_relocate': 'custom-boot',
        }.items():
            with self.subTest(key=key):
                self.assertFalse(regress.uses_canonical_workspace(
                    'chip-dma', {**plan, key: value}))

    def test_memory_override_hashes_the_effective_config_without_leaking_path(self):
        from test_identity import config_target, sha

        test = self.config['tests']['memory-full']
        default = self.config['tests']['memory']
        alternate, data, metadata = regress.select_memory_config(default, None)
        self.assertFalse(alternate)
        self.assertEqual(metadata, {'source': 'config/soc.yaml', 'sha256': sha(data)})
        self.assertEqual(config_target(dict(default, memory_config_effective=metadata)),
                         'memory-default')
        sparse = 'config/examples/memory-fabric-sparse.yaml'
        alternate, data, metadata = regress.select_memory_config(test, sparse)
        self.assertTrue(alternate)
        self.assertEqual(metadata, {'source': sparse, 'sha256': sha(data)})
        self.assertEqual(config_target(dict(test, memory_config_effective=metadata)),
                         'memory-memory-fabric-sparse')
        self.assertNotEqual(test['memory_config'], sparse)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)/'caller path.yaml'
            private.write_bytes(data)
            _, selected_bytes, metadata = regress.select_memory_config(test, str(private))
        self.assertEqual(selected_bytes, data)
        self.assertEqual(metadata, {'source': 'custom', 'sha256': sha(data)})
        self.assertEqual(config_target(dict(test, memory_config_effective=metadata)),
                         f'memory-custom-{sha(data)[:12]}')

    def test_run_owned_firmware_cannot_use_another_variants_build(self):
        for name in ('chip-ethernet', 'chip-ethernet-cpu', 'chip-cpu-dma',
                     'chip-pcie-host', 'chip-pcie-outbound', 'chip-cpu-scenario',
                     'chip-dma-scenario'):
            with self.subTest(target=name):
                plan = self.config['tests'][name]
                self.assertTrue(regress.uses_canonical_workspace(name, plan))
                with self.assertRaisesRegex(ValueError, 'requires its own build'):
                    regress.run_target(name, plan, None,
                                       types.SimpleNamespace(stage='run'))
                one = regress._private_firmware_build(plan, 'local-012345abcdef')
                two = regress._private_firmware_build(plan, 'local-012345abcdee')
                self.assertEqual(one.parent, ROOT / plan['build'])
                self.assertNotEqual(one, two)
                self.assertFalse(one.is_relative_to(ROOT / '.tools/runs'))

    def test_csr_reset_selects_one_canonical_run_without_generic_variant_migration(self):
        from test_identity import relative_path, selected
        from run_workspace import uses_canonical_peakrdl_reset_workspace

        target = 'chip-peakrdl-reset'
        plan = self.config['tests'][target]
        self.assertTrue(uses_canonical_peakrdl_reset_workspace(target, plan))
        self.assertTrue(regress.uses_canonical_workspace(target, plan))
        identity = selected(target, plan, run_id='local-012345abcdef')
        self.assertEqual(relative_path(identity).as_posix(),
                         'verilator/soc-peakrdl-reset/reset-ack-register-access/local-012345abcdef')
        self.assertEqual(plan['build'], '.tools/chip-peakrdl-reset-obj')
        self.assertEqual(plan['report']['address_map']['csr_map'], 'csr/csr-map.json')
        self.assertFalse(uses_canonical_peakrdl_reset_workspace('another-csr-experiment', plan))
        for key, value in {
            'logical_test': 'other-csr-test', 'engine': 'xezim',
            'sources': 'chip', 'top': 'full_chip_dma_tb',
            'bender_targets': ['chip_boot', 'dma'], 'firmware_mode': 'cpu_dma',
            'flow_plan': 'config/scenarios/other.json',
        }.items():
            with self.subTest(key=key):
                self.assertFalse(uses_canonical_peakrdl_reset_workspace(
                    target, {**plan, key: value}))
        with self.assertRaisesRegex(ValueError, 'requires its own build'):
            regress.run_target(target, plan, None, types.SimpleNamespace(stage='run'))

    def test_combined_alias_from_alternate_config_fails_before_allocation(self):
        from runtime_contract import validate_migration_inventory

        original = regress.ddr_split.COMBINED
        alias = 'chip-ethernet'
        config = copy.deepcopy(self.config)
        tests = config['tests']
        tests[alias], tests[original] = tests[original], tests[alias]
        names = {alias: original, original: alias}
        for suite, targets in config['suites'].items():
            config['suites'][suite] = [names.get(name, name) for name in targets]
        # Both names are registered as opaque stimulus. The general
        # inventory cannot distinguish this swap from the original config.
        self.assertEqual(validate_migration_inventory(config),
                         validate_migration_inventory(self.config))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / 'alternate.yaml'
            config_path.write_text(yaml.safe_dump(config, sort_keys=False))
            legacy = root / '.tools' / 'regression' / alias
            legacy.mkdir(parents=True)
            prior = legacy / 'prior-report.json'
            prior.write_text('retained original bytes')
            with (patch.object(regress, 'capture') as generate,
                  patch.object(regress, 'Resolver') as resolver,
                  patch.object(regress, 'select_combined_variant') as materialize):
                for stage in ('files', 'build', 'run', 'all'):
                    with self.subTest(stage=stage):
                        with patch.object(sys, 'argv', [
                                'regress.py', alias, '--config', str(config_path), '--stage', stage]):
                            with self.assertRaisesRegex(ValueError, 'combined firmware requires'):
                                regress.main()
                        with (patch.object(regress, 'ROOT', root),
                              self.assertRaisesRegex(ValueError, 'combined firmware requires')):
                            regress.run_target(alias, tests[alias], None,
                                               types.SimpleNamespace(stage=stage))
                generate.assert_not_called()
                resolver.assert_not_called()
                materialize.assert_not_called()
            self.assertEqual(list((root/'.tools').iterdir()), [legacy.parent])
            self.assertEqual(list(legacy.iterdir()), [prior])
            self.assertEqual(prior.read_text(), 'retained original bytes')

    def test_combined_materializer_reuses_the_validated_hardware_selection(self):
        import run_workspace
        import test_identity

        target = regress.ddr_split.COMBINED
        test = self.config['tests'][target]
        build = regress.hardware_build.load_build()
        resolver = types.SimpleNamespace(sources=lambda _: (['baseline.sv'], [], []))
        options = types.SimpleNamespace(stage='files', arg=[])
        class Materialized(Exception):
            pass

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            def reserve(_root, _identity, materialize, *, plan):
                materialize(directory)
                raise Materialized

            with (patch.object(regress.hardware_build, 'load_build', return_value=build) as load,
                  patch.object(regress.hardware_build, 'compose_combined',
                               return_value=['selected.sv']) as compose,
                  patch.object(regress, 'noc_contracts', return_value={}),
                  patch.object(regress, 'append_pinned_dma_and_bender_sources'),
                  patch.object(run_workspace, 'snapshot_run_ids'),
                  patch.object(run_workspace, 'reserve_materialized_run', side_effect=reserve),
                  patch.object(test_identity, 'selected'),
                  self.assertRaises(Materialized)):
                regress.run_target(target, test, resolver, options)
            load.assert_called_once_with(root=ROOT)
            compose.assert_called_once_with(directory, ['baseline.sv'], build=build)
            self.assertIs(compose.call_args.kwargs['build'], build)
            self.assertEqual((directory / 'sources.f').read_text(), 'selected.sv\n')

    def test_unreviewed_cocotb_source_cannot_write_or_delete_legacy_output(self):
        # A target name alone cannot authorize a different engine/source
        # selection or an old target-scoped writer.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root/'.tools/regression/memory'
            legacy.mkdir(parents=True)
            prior = legacy/'original.log'
            prior.write_bytes(b'original historical bytes')
            options = types.SimpleNamespace(stage='files')
            test = {'engine': 'cocotb-verilator', 'sources': 'other', 'top': 'other_tb',
                    'logical_test': 'axi-routing-smoke'}
            with patch.object(regress, 'ROOT', root):
                with self.assertRaisesRegex(ValueError, 'no canonical workspace'):
                    regress.run_target('memory', test, None, options)
            self.assertEqual(list(legacy.iterdir()), [prior])
            self.assertEqual(prior.read_bytes(), b'original historical bytes')
            self.assertFalse((root/'.tools/runs').exists())


if __name__ == '__main__':
    unittest.main()
