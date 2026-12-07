import copy
import io
import json
from pathlib import Path
import stat
import sys
import unittest
import warnings
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import compare_selected_elaboration as pair
from design_explorer import _semantic_snapshot_digest, selected_attachment_states
from selected_preprocessor import context_sha256, context_summary, COCOTB_RUNNER_SHA256
from tests.test_selected_preprocessor import compiler_context_fixture, fixture_runner_pin

HEAD = "a" * 40


class Client:
    repository = "owner/repo"

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, path):
        self.calls.append(path)
        return copy.deepcopy(self.responses[path])


def run(kind="default", **changes):
    return {"id": 1 if kind == "default" else 2, "run_attempt": 1,
            "head_sha": HEAD, "path": ".github/workflows/" + pair.PRODUCERS[kind]["workflow"],
            "repository": {"full_name": Client.repository}, "head_repository": {"id": 123},
            "status": "completed", "conclusion": "success", "created_at": "2026-01-01T00:00:00Z",
            **changes}


def jobs(kind="default", **changes):
    return {"total_count": 1, "jobs": [{"name": pair.PRODUCERS[kind]["job"],
            "status": "completed", "conclusion": "success", "steps": [
                {"status": "completed", "conclusion": "success"}], **changes}]}


def artifact(**changes):
    return {"id": 99, "name": "connect46-real-chip-1-1", "expired": False,
            "expires_at": "2999-01-01T00:00:00Z", "size_in_bytes": 400,
            "digest": "sha256:" + "b" * 64,
            "workflow_run": {"id": 1, "head_sha": HEAD, "head_repository_id": 123}, **changes}


def current_record():
    # Parser/UI fixture derived from the retained geometry. This function does
    # not supply an archive or participate in a positive evidence replay.
    record = json.loads((ROOT / "config/design-a-historical-ports.json").read_text())
    record["qualification"] = {"evidence": "verified_same_head_ci_pair", "tested_head": HEAD,
        "comparison_run_id": record["opt_in"]["run_id"], "comparison_attempt": record["opt_in"]["attempt"],
        "runtime_traffic_observed": False, "cdc_qualified": False}
    for kind in ("default", "opt_in"):
        receipt = record[kind]
        receipt["tested_head"] = HEAD
        receipt["producer_job"] = pair.PRODUCERS[kind]["job"]
        receipt["contract_sha256"] = "f" * 64
        snapshot = receipt["semantic_snapshot"]
        snapshot["source"]["tested_head"] = HEAD
        # Compact UI fixture only: raw archive qualification is exercised by
        # the shared context replay tests, not this rendering fixture.
        context = compiler_context_fixture()
        with fixture_runner_pin():
            preprocessing = context_summary(context)
        preprocessing['cocotb_runner_sha256'] = COCOTB_RUNNER_SHA256
        compiler_context = context_sha256(context)
        overrides = {"DmaEnable": "1'b0"}
        snapshot["parameter_selection"] = {
            "scope": "selected_simulation_instance", "simulation_parameters_attested": True,
            "effective_preprocessor_context": preprocessing,
            "overrides": overrides, "source": {
                "evidence": "elaborated_simulation_instance_parameters",
                "instance": snapshot["source"]["simulation_top"] + ".dut",
                "filelist_sha256": snapshot["source"]["filelist_sha256"],
                "plan_sha256": "1" * 64, "top_source_sha256": "2" * 64,
                "effective_compiler_context_sha256": compiler_context,
                "parameters_sha256": _semantic_snapshot_digest(overrides)},
            "queries": [{"name": "DmaEnable", "output": "parameter-DmaEnable.json", "output_sha256": "3" * 64}]}
        manifest_path = ('gen/chip/manifest.json' if kind == 'default' else
                         'gen/projects/xezim_soc_dv/variants/ethernet-ddr-pcie/rtl/manifest.json')
        manifest_raw = (ROOT / manifest_path).read_bytes()
        snapshot['source_attachments'] = {'status': 'available',
            'evidence': 'hash_verified_selected_attachment_declarations_not_bit_proof',
            'sha256': pair.sha(manifest_raw), 'source_path': manifest_path,
            'values': selected_attachment_states(json.loads(manifest_raw))}
        if kind == 'opt_in':
            source_path = next(iter(snapshot['source_files']))
            snapshot['dfi_boundary'] = {'status': 'available',
                'evidence': 'selected_internal_dfi_alias_identity_not_phy_behavior',
                'source_file': source_path, 'source_sha256': snapshot['source_files'][source_path]['sha256'],
                'graph_sha256': snapshot['source']['graph_sha256'], 'frontend_report_sha256': '5' * 64,
                'effective_compiler_context_sha256': compiler_context,
                'runtime_traffic_observed': False, 'cdc_qualified': False, 'physical_ddr_proven': False,
                'values': {'dfi_p0_address': {'phase': 0, 'field': 'address',
                    'source': 'soc_top.u_ddr_real.u_controller.master_p0_address',
                    'destination': 'soc_top.u_ddr_real.u_controller.phy_p0_address',
                    'source_slice': [0, 14], 'destination_slice': [0, 14], 'declared_bit_count': 15,
                    'consumed_bit_count': 15, 'internal_model_consumed_bit_count': 15,
                    'consumer_class': 'model', 'scope': 'exact_internal_symbol_alias_with_original_ingress_and_egress'}}}
        snapshot["snapshot_sha256"] = _semantic_snapshot_digest(
            {key: value for key, value in snapshot.items() if key != "snapshot_sha256"})
        names = (["awready_disconnect", "rdata_bit_swap", "awid_truncation", "wrong_root_clock"]
                 if kind == "default" else ["cross_domain_clock"])
        receipt["rtl_negative_replay"] = {
            "evidence": "replayed_actual_RTL_negative_exports", "profile": receipt["profile"],
            "original_netlist_sha256": receipt["graph_sha256"], "original_contract_sha256": receipt["contract_sha256"],
            "effective_compiler_context_sha256": compiler_context,
            "cdc_qualified": False, "noc_routed_traffic_observed": False,
            "requested_cases": names, "reverified_case_count": len(names),
            "cases": [{"name": name, "reverified_diagnostic": "test parser fixture"} for name in names]}
    return record


class SameHeadCollectionTests(unittest.TestCase):
    def test_current_own_run_requires_completed_producer_not_completed_workflow(self):
        client = Client({"/repos/owner/repo/actions/runs/2/attempts/1/jobs?per_page=100": jobs("opt_in")})
        value = run("opt_in", status="in_progress", conclusion=None)
        self.assertEqual(pair.validate_run(client, value, "opt_in", HEAD, attempt=1, allow_running=True), value)
        with self.assertRaises(pair.ProducerPending):
            pair.validate_run(client, value, "opt_in", HEAD)

    def test_foreign_head_repository_workflow_and_stale_attempt_fail(self):
        for change in ({"head_sha": "c" * 40}, {"repository": {"full_name": "foreign/repo"}},
                       {"path": ".github/workflows/other.yml"}, {"run_attempt": 2}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "foreign head"):
                pair.validate_run(Client({}), run(**change), "default", HEAD, attempt=1)

    def test_incomplete_or_failed_producer_step_is_not_evidence(self):
        key = "/repos/owner/repo/actions/runs/1/attempts/1/jobs?per_page=100"
        for changes in ({"steps": []}, {"conclusion": "failure"}, {"steps": [{"status": "in_progress", "conclusion": None}]}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "did not succeed"):
                pair.validate_run(Client({key: jobs(**changes)}), run(), "default", HEAD)

    def test_latest_failed_run_does_not_fall_back_to_old_green(self):
        latest = run(id=3, created_at="2026-01-02T00:00:00Z", conclusion="failure")
        client = Client({
            "/repos/owner/repo/actions/workflows/soc-netlist-ports.yml/runs?head_sha=" + HEAD + "&per_page=100":
                {"total_count": 2, "workflow_runs": [run(), latest]},
            "/repos/owner/repo/actions/runs/3": latest})
        with self.assertRaisesRegex(ValueError, "refusing older evidence"):
            pair.latest_default(client, HEAD)
        self.assertFalse(any("/runs/1/" in call for call in client.calls))

    def test_latest_attempt_is_reloaded_before_acceptance(self):
        latest = run(run_attempt=2, conclusion="failure")
        client = Client({
            "/repos/owner/repo/actions/workflows/soc-netlist-ports.yml/runs?head_sha=" + HEAD + "&per_page=100":
                {"total_count": 1, "workflow_runs": [run()]}, "/repos/owner/repo/actions/runs/1": latest})
        with self.assertRaisesRegex(ValueError, "refusing older evidence"):
            pair.latest_default(client, HEAD)

    def test_expired_foreign_or_undigested_archive_is_rejected(self):
        key = "/repos/owner/repo/actions/runs/1/artifacts?per_page=100"
        value = artifact()
        client = Client({key: {"total_count": 1, "artifacts": [value]}})
        self.assertEqual(pair.artifact_for(client, run(), "default"), value)
        for change in ({"id": -1}, {"id": True}, {"expired": True}, {"digest": None}, {"size_in_bytes": pair.MAX_ZIP + 1},
                       {"expires_at": "2000-01-01T00:00:00Z"},
                       {"workflow_run": {"id": 1, "head_sha": "c" * 40, "head_repository_id": 123}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pair.artifact_for(Client({key: {"total_count": 1, "artifacts": [artifact(**change)]}}), run(), "default")

    def test_wrong_attempt_duplicate_and_partial_list_never_select_archive(self):
        key = "/repos/owner/repo/actions/runs/1/artifacts?per_page=100"
        for value in ({"total_count": 1, "artifacts": [artifact(name="connect46-real-chip-1-2")]},
                      {"total_count": 2, "artifacts": [artifact(), artifact()]},
                      {"total_count": 101, "artifacts": [artifact()]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pair.artifact_for(Client({key: value}), run(), "default")

    def test_archive_paths_duplicates_symlinks_and_member_ambiguity(self):
        for name in ("../a", "/a", "x/../a", "x\\a", "x//a"):
            stream = io.BytesIO()
            with ZipFile(stream, "w") as archive:
                archive.writestr(name, "bytes")
            with ZipFile(stream) as archive, self.assertRaises(ValueError):
                pair.check_archive(archive)
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            item = ZipInfo("link")
            item.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(item, "target")
        with ZipFile(stream) as archive, self.assertRaises(ValueError):
            pair.check_archive(archive)
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            archive.writestr("a.json", "{}")
            archive.writestr("a.json", "{}")
        with ZipFile(stream) as archive, self.assertRaises(ValueError):
            pair.check_archive(archive)
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("a/graph.json", "{}")
            archive.writestr("b/graph.json", "{}")
        with ZipFile(stream) as archive, self.assertRaisesRegex(ValueError, "ambiguous"):
            pair.unique_member(archive, "graph.json")

    def test_current_pair_rejects_mixed_head_parameters_or_negative_evidence(self):
        record = current_record()
        record['default']['artifact_url'] = 'javascript:alert(1)'
        self.assertIs(pair.validate_pair_record(record, HEAD), record)
        mutations = [lambda r: r["default"].update(tested_head="c" * 40),
                     lambda r: r["qualification"].update(comparison_attempt=77),
                     lambda r: r["opt_in"]["rtl_negative_replay"].update(reverified_case_count=0),
                     lambda r: r["opt_in"]["rtl_negative_replay"].update(effective_compiler_context_sha256="7" * 64),
                     lambda r: r["default"]["rtl_negative_replay"]["cases"].pop(),
                     lambda r: r["default"]["semantic_snapshot"]["parameter_selection"].update(
                         scope="standalone_hardware_top_defaults", simulation_parameters_attested=False)]
        for mutation in mutations:
            changed = copy.deepcopy(record)
            mutation(changed)
            with self.assertRaises(ValueError):
                pair.validate_pair_record(changed, HEAD)

    def test_existing_explorer_renders_current_pair_and_original_negative_links(self):
        from publish_site import render_historical_ports
        record = current_record()
        record['default']['artifact_url'] = 'javascript:alert(1)'
        template = (ROOT / "tools/templates/site_explorer.html").read_text()
        result = render_historical_ports(template, record, Client.repository)
        self.assertIn("Design A: selected elaboration comparison", result)
        self.assertIn("Both original CI archives were replayed for commit " + HEAD, result)
        self.assertIn('id="arch-rtl-negative-replay"', result)
        self.assertIn("Default: 4 rejected exports", result)
        self.assertIn("Opt-in: 1 rejected exports", result)
        self.assertNotIn("not the sources published on this page", result)
        self.assertNotIn('javascript:', result)
        self.assertIn('data-semantic-category="dfi_aliases"', result)
        self.assertIn('1 exact internal aliases covering 15 bits', result)
        self.assertIn('Selected simulator preprocessing', result)

    def test_dfi_geometry_source_and_consumer_promotions_fail_closed(self):
        mutations = [lambda d: d.update(source_sha256='9' * 64),
                     lambda d: d.update(graph_sha256='8' * 64),
                     lambda d: d.update(effective_compiler_context_sha256='9' * 64),
                     lambda d: d.update(physical_ddr_proven=True),
                     lambda d: d['values']['dfi_p0_address'].update(consumer_class='observation_only'),
                     lambda d: d['values']['dfi_p0_address'].update(destination_slice=[1, 14]),
                     lambda d: d['values']['dfi_p0_address'].update(destination_slice=[1, 15]),
                     lambda d: d['values']['dfi_p0_address'].update(scope='physical_ddr_verified')]
        for mutation in mutations:
            changed = current_record()
            snapshot = changed['opt_in']['semantic_snapshot']
            mutation(snapshot['dfi_boundary'])
            snapshot['snapshot_sha256'] = _semantic_snapshot_digest(
                {key: value for key, value in snapshot.items() if key != 'snapshot_sha256'})
            with self.assertRaisesRegex(ValueError, 'DFI'):
                pair.validate_pair_record(changed, HEAD)

    def test_published_pair_requires_merged_head_and_complete_git_tree_equality(self):
        site_sha, tree = "c" * 40, "d" * 40
        value = run("opt_in", event="pull_request", head_branch="reviewed-branch")
        client = Client({
            "/repos/owner/repo/commits/" + HEAD: {"sha": HEAD, "commit": {"tree": {"sha": tree}}},
            "/repos/owner/repo/commits/" + site_sha: {"sha": site_sha, "commit": {"tree": {"sha": tree}}}})
        self.assertIsNone(pair.publication_tree_binding(client, value, site_sha, {}, {}))
        heads = {(HEAD, "reviewed-branch"): 4}
        binding = pair.publication_tree_binding(client, value, site_sha, heads, {})
        self.assertEqual(binding["git_tree"], tree)
        record = current_record()
        record["publication"] = binding
        self.assertIs(pair.validate_published_pair(record, site_sha), record)
        with self.assertRaisesRegex(ValueError, "Git tree binding"):
            pair.validate_published_pair(record, "e" * 40)
        client.responses["/repos/owner/repo/commits/" + site_sha]["commit"]["tree"]["sha"] = "f" * 40
        self.assertIsNone(pair.publication_tree_binding(client, value, site_sha, heads, {}))


if __name__ == "__main__":
    unittest.main()
