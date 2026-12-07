"""Historical Git pin samples stay separate from actual selected SoC proof."""
import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import selected_diff_examples as examples


class SelectedDiffExamplesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copytree(ROOT / examples.FIXTURES, self.root / examples.FIXTURES)
        self.output = self.root / "output"

    def pins(self):
        return examples.generate_pin_example(self.root, self.output / examples.PIN_PREFIX)

    def test_actual_git_source_pin_additions_are_hash_verified_and_source_only(self):
        pins = self.pins()
        self.assertEqual(pins["before"]["sha256"], "927ac488da10d3af67d99c7f8f6eb09466cad80f8863c7e254e7609818ad5acb")
        self.assertEqual(pins["after"]["sha256"], "37cacf84332e605648cb9a05c89c826dafaddd6cc1926f468fead7fc12fff5a4")
        self.assertEqual(pins["pins"]["added"], ["pcie_endpoint_openpcie", "pcie_host_pcievhost", "pcie_host_vproc"])
        self.assertEqual(pins["pins"]["unchanged"], 9)
        self.assertEqual(pins["pins"]["changed"], {})
        self.assertEqual(pins["pins"]["removed"], [])
        self.assertFalse(pins["historical_actions_archives_replayed"])
        self.assertFalse(pins["selected_soc_qualification"])
        self.assertFalse(pins["runtime_traffic_observed"])

    def test_changed_bytes_blob_identity_source_url_and_path_fail_closed(self):
        directory = self.root / examples.FIXTURES
        receipt_path = directory / examples.PIN_RECEIPT
        receipt = json.loads(receipt_path.read_text())
        raw = (directory / receipt["before"]["source_file"]).read_bytes()
        for corruption in ("bytes", "git_blob", "source_url", "path"):
            bad = copy.deepcopy(receipt)
            (directory / receipt["before"]["source_file"]).write_bytes(raw)
            if corruption == "bytes":
                (directory / bad["before"]["source_file"]).write_bytes(raw + b"\n")
            elif corruption == "git_blob":
                bad["before"]["git_blob_sha"] = "0" * 40
            elif corruption == "source_url":
                bad["before"]["source_url"] = "https://example.invalid/foreign"
            else:
                bad["before"]["source_file"] = "../foreign.yaml"
            receipt_path.write_text(json.dumps(bad))
            with self.subTest(corruption=corruption), self.assertRaises(ValueError):
                self.pins()

    def test_archive_replay_recomputes_pin_delta_and_preserves_fixture_tiers(self):
        pins = self.pins()
        # Width reader has its own actual compiler/AST tests. This narrow test
        # substitutes its canonical return to isolate envelope/member custody.
        width = {"evidence": examples.WIDTH_TIER, "selected_soc_qualification": False,
                 "runtime_traffic_observed": False,
                 "variants": {side: {"ports": {"width_fixture.data": {"width": value}}}
                              for side, value in (("before", 16), ("after", 32))},
                 "diff": {"added": [], "removed": [], "changed": {
                     "width_fixture.data": {"width": {"before": 16, "after": 32}}}, "unchanged": 0}}
        head = "1" * 40
        document = examples._envelope(head, pins, width)
        reader = lambda member: (self.output / member).read_bytes()
        width_receipt = self.output / examples.WIDTH_PREFIX / "compiler-width-example.json"
        width_receipt.parent.mkdir(parents=True)
        width_receipt.write_text(json.dumps(width))
        fake = types.SimpleNamespace(verify_width_example=lambda value, read: width)
        with patch.dict(sys.modules, {"selected_width_example": fake}):
            self.assertEqual(examples.verify_examples(document, reader, expected_head=head), document)
            with self.assertRaisesRegex(ValueError, "selected CI source"):
                examples.verify_examples(document, reader, expected_head="2" * 40)
            altered = copy.deepcopy(document)
            altered["source_pin_history"]["pins"]["added"] = []
            altered["examples_sha256"] = examples._canonical_sha({k: v for k, v in altered.items() if k != "examples_sha256"})
            with self.assertRaisesRegex(ValueError, "delta differs"):
                examples.verify_examples(altered, reader, expected_head=head)
            width_receipt.write_text(json.dumps({**width, "runtime_traffic_observed": True}))
            with self.assertRaisesRegex(ValueError, "standalone compiler width receipt"):
                examples.verify_examples(document, reader, expected_head=head)
        markdown = examples.examples_markdown(document)
        self.assertIn("3 added pins", markdown)
        self.assertIn("| `width_fixture.data` | 16 | 32 |", markdown)
        self.assertIn("historical Actions archives are not replayed", markdown.replace("\n", " "))
        self.assertNotIn("](focused-review-examples/", markdown)
        self.assertNotIn("semantic_snapshot", document)
        for member in ("../foreign", "/absolute", "./current"):
            with self.assertRaisesRegex(ValueError, "unsafe"):
                examples._member(reader, member)

    def test_self_resigned_replacement_git_receipt_cannot_invent_a_commit(self):
        pins = self.pins()
        receipt_path = self.output / examples.PIN_PREFIX / examples.PIN_RECEIPT
        receipt = json.loads(receipt_path.read_text())
        receipt["before"]["commit"] = "f" * 40
        receipt["before"]["source_url"] = (
            "https://github.com/r987r/xezim-hello-world/blob/" + "f" * 40 + "/config/ip.lock.yaml")
        raw = (json.dumps(receipt, indent=2) + "\n").encode()
        receipt_path.write_bytes(raw)
        pins["before"].update(commit=receipt["before"]["commit"], source_url=receipt["before"]["source_url"])
        pins["original_receipt_sha256"] = examples._sha(raw)
        document = examples._envelope("1" * 40, pins, {
            "evidence": examples.WIDTH_TIER, "selected_soc_qualification": False,
            "runtime_traffic_observed": False})
        with self.assertRaisesRegex(ValueError, "receipt differs from reviewed source"):
            examples.verify_examples(document, lambda member: (self.output / member).read_bytes(), expected_head="1" * 40)
