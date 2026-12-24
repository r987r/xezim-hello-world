"""Source provenance, fail-closed runner behavior and no fabricated RTL PASS."""
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from tools import debug_repro


def clean_git(*args):
    return "a" * 40 if args[0] == "rev-parse" else ""


class DebugRecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # A fresh CI checkout has no ignored .tools directory yet.
        (debug_repro.ROOT / ".tools").mkdir(exist_ok=True)

    def test_repo_recipes_parse(self):
        profiles = debug_repro.load_profiles(debug_repro.ROOT / "config/debug.yaml")
        self.assertIn("framework-unit", profiles)
        self.assertIn("regression-unit", profiles)
        self.assertEqual(profiles["chip-pcie-host"]["command"],
                         ["python3", "tools/regress.py", "chip-pcie-host"])

    def test_reject_invalid_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.yaml"
            for body in (
                "schema_version: 2\nprofiles: {foo: {command: [python3], timeout_s: 5}}",
                "schema_version: 1\nprofiles: {foo: {command: [], timeout_s: 5}}",
                "schema_version: 1\nprofiles: {foo: {command: [python3], timeout_s: 0}}",
                "schema_version: 1\nprofiles: {foo: {command: [python3], timeout_s: 5, tool_versions: [curl]}}",
            ):
                path.write_text(body)
                with self.subTest(body=body), self.assertRaises(ValueError):
                    debug_repro.load_profiles(path)

    def test_wrong_tool_rejected_before_execution(self):
        profile = debug_repro.load_profiles(debug_repro.ROOT / "config/debug.yaml")["chip-pcie-host"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True):
            fake = Path(tmp) / "bin/verilator"
            fake.parent.mkdir()
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
            with mock.patch.object(debug_repro.shutil, "which", return_value=str(fake)), \
                    mock.patch.object(debug_repro, "git_output", side_effect=clean_git), \
                    mock.patch.object(debug_repro.subprocess, "Popen") as launch:
                with self.assertRaisesRegex(ValueError, "fingerprint"):
                    debug_repro.run_profile("chip-pcie-host", profile, Path(tmp) / "run", expected_sha="a"*40)
                launch.assert_not_called()

    def test_reference_required_before_verilator_probe_even_for_dirty_experiments(self):
        profile = debug_repro.load_profiles(debug_repro.ROOT / "config/debug.yaml")["chip-pcie-host"]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(debug_repro, "git_output", side_effect=clean_git), \
                mock.patch.object(debug_repro, "verify_verilator") as probe, \
                mock.patch.object(debug_repro.subprocess, "Popen") as launch:
            out = Path(tmp) / "run"
            for sha in (None, "", "a" * 7, "b" * 40):
                with self.subTest(sha=sha), self.assertRaisesRegex(ValueError, "expected-sha|mismatch"):
                    debug_repro.run_profile("chip-pcie-host", profile, out,
                                            expected_sha=sha, allow_dirty=True)
            probe.assert_not_called()
            launch.assert_not_called()
            self.assertFalse(out.exists())

    def test_post_run_source_drift_preserves_child_result(self):
        for final, status, child in (("b"*40, "", 0), ("a"*40, " M rtl.sv", 0),
                                     ("a"*40, None, 0), (None, "", 7)):
            with self.subTest(final=final, status=status, child=child), \
                    tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(debug_repro, "git_output",
                                      side_effect=["", "a"*40, "main", final, status]):
                out = Path(tmp) / "run"
                profile = {"command": [sys.executable, "-c", f"raise SystemExit({child})"],
                           "timeout_s": 5}
                result = debug_repro.run_profile("unit", profile, out, expected_sha="a"*40)
                record = json.loads((out / "run.json").read_text())
                self.assertEqual(result, child or 2)
                self.assertEqual(record["child_exit_code"], child)
                self.assertEqual(record["git_sha_after"], final)
                self.assertIn("source_error", record)

    def test_no_path_escape(self):
        root = debug_repro.ROOT / ".tools/debug-runs"
        self.assertEqual(debug_repro.safe_output_dir(root, Path(".tools/debug-runs/a")), root / "a")
        for name in (".", "../escape", ".tools/debug-runs/../../bad",
                     ".tools/debug-runs/../bad"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                debug_repro.safe_output_dir(root, Path(name))

    def test_cannot_overwrite_existing_evidence(self):
        with tempfile.TemporaryDirectory(dir=debug_repro.ROOT / ".tools") as temporary:
            output = Path(temporary)
            with mock.patch.object(debug_repro, "git_output", side_effect=clean_git):
                with self.assertRaises(FileExistsError):
                    debug_repro.run_profile("x", {"command": [sys.executable, "-c", "pass"],
                                                   "timeout_s": 5}, output)

    def test_dirty_tree_requires_explicit_override(self):
        with tempfile.TemporaryDirectory(dir=debug_repro.ROOT / ".tools") as temporary:
            output = Path(temporary) / "run"
            with mock.patch.object(debug_repro, "git_output", return_value=" M rtl/example.sv"):
                with self.assertRaisesRegex(ValueError, "tracked source is dirty"):
                    debug_repro.run_profile("x", {"command": [sys.executable, "-c", "pass"],
                                                   "timeout_s": 5}, output)
            self.assertFalse(output.exists())

    def test_subprocess_failure_is_not_qualified(self):
        with tempfile.TemporaryDirectory(dir=debug_repro.ROOT / ".tools") as temporary:
            output = Path(temporary) / "failed"
            profile = {"command": [sys.executable, "-c", "import sys; print('failed');sys.exit(7)"],
                       "timeout_s": 5, "tool_versions": ["python3"]}
            with mock.patch.object(debug_repro, "git_output", side_effect=clean_git):
                result = debug_repro.run_profile("failure", profile, output)
            self.assertEqual(result, 7)
            record = json.loads((output / "run.json").read_text())
            self.assertEqual(record["qualification"], "exploratory_only")
            self.assertEqual(record["exit_code"], 7)
            self.assertFalse(record["timed_out"])
            self.assertIn("failed", (output / "stdout-stderr.log").read_text())

    def test_timeout_kills_descendant_process_group(self):
        # A typical simulator wrapper launches subprocesses which must not
        # outlive the debug recipe's timeout or hold Vercel CPU resources.
        with tempfile.TemporaryDirectory(dir=debug_repro.ROOT / ".tools") as directory:
            output = Path(directory) / "timeout"
            childpid = Path(directory) / "descendant.pid"
            launcher = (
                "import subprocess,sys,time;"
                "p=subprocess.Popen([sys.executable,'-c',"
                "'import time; time.sleep(120)']);"
                "open(sys.argv[1],'w').write(str(p.pid));"
                "time.sleep(120)"
            )
            profile = {"command": [sys.executable, "-c", launcher, str(childpid)],
                       "timeout_s": 1}
            with mock.patch.object(debug_repro, "git_output", side_effect=clean_git):
                self.assertEqual(debug_repro.run_profile("timeout", profile, output), 124)
            record = json.loads((output / "run.json").read_text())
            self.assertTrue(record["timed_out"])
            self.assertEqual(record["exit_code"], 124)
            self.assertEqual(record["qualification"], "exploratory_only")
            self.assertTrue(childpid.is_file())
            pid = int(childpid.read_text())
            # A killed child may briefly remain a zombie until reaped by PID 1.
            # Inspect /proc state rather than treating a zombie as a live process.
            stat = Path(f"/proc/{pid}/stat")
            if stat.exists():
                self.assertEqual(stat.read_text().split()[2], "Z")

    def test_zero_exit_does_not_claim_rtl_pass(self):
        with tempfile.TemporaryDirectory(dir=debug_repro.ROOT / ".tools") as temporary:
            output = Path(temporary) / "success"
            profile = {"command": [sys.executable, "-c", "print('smoke')"], "timeout_s": 5}
            with mock.patch.object(debug_repro, "git_output", side_effect=clean_git):
                result = debug_repro.run_profile("smoke", profile, output)
            self.assertEqual(result, 0)
            record = json.loads((output / "run.json").read_text())
            self.assertEqual(record["qualification"], "exploratory_only")
            self.assertNotIn("test_pass", record)
            self.assertIsNone(record["seed"] if "SEED" not in __import__("os").environ else None)


if __name__ == "__main__":
    unittest.main()
