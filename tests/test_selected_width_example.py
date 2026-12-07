"""Fixture parser controls; actual official compiler replay runs when installed."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from selected_width_example import (SOURCE_FILE, TOP, generate_width_example,
                                    port_signatures_from_ast, verify_width_example)


def ast_fixture(width):
    """Synthetic AST-shape fixture, separate from the genuine compiler test."""
    datatype = {"kind": "PackedArrayType", "elementType": {"kind": "ScalarType", "name": "logic"},
                "range": f"[{width - 1}:0]"}
    return {"design": {"kind": "Root", "members": [{"kind": "Instance", "name": TOP,
        "source_file": SOURCE_FILE, "source_line": 2, "body": {"kind": "InstanceBody", "name": TOP,
        "members": [{"kind": "Parameter", "name": "Width", "value": f"32'd{width}", "isPort": True, "isLocal": False},
                    {"kind": "Port", "name": "data_i", "direction": "In", "type": datatype,
                     "source_file": SOURCE_FILE, "source_line": 3, "internalSymbol": "20 data_i"},
                    {"kind": "Net", "name": "data_i", "type": datatype, "addr": 20,
                     "source_file": SOURCE_FILE, "source_line": 3}]}}]}}


class CompilerWidthExampleTests(unittest.TestCase):
    def test_evaluated_ast_ranges_feed_existing_signature_primitive(self):
        for width in (16, 32):
            self.assertEqual(port_signatures_from_ast(ast_fixture(width), width), {
                TOP + ".data_i": {"direction": "In", "bounds": [0, width - 1], "width": width}})

    def test_wrong_top_parameter_width_direction_source_and_net_are_rejected(self):
        for mutation in ("top", "parameter", "width", "direction", "source", "net", "duplicate"):
            with self.subTest(mutation=mutation):
                ast = ast_fixture(16)
                instance = ast["design"]["members"][0]
                members = instance["body"]["members"]
                if mutation == "top":
                    instance["name"] = "soc_top"
                elif mutation == "parameter":
                    members[0]["value"] = "32'd32"
                elif mutation == "width":
                    members[1]["type"]["range"] = "[31:0]"
                elif mutation == "direction":
                    members[1]["direction"] = "Out"
                elif mutation == "source":
                    members[1]["source_file"] = "another.sv"
                elif mutation == "net":
                    members[1]["internalSymbol"] = "99 data_i"
                else:
                    members.append(copy.deepcopy(members[1]))
                with self.assertRaises(ValueError):
                    port_signatures_from_ast(ast, 16)

    def test_missing_compiler_does_not_emit_a_fixture_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            with self.assertRaisesRegex(ValueError, "official Slang"):
                generate_width_example(ROOT, "missing-official-slang-width-example", out)
            self.assertFalse((out / "compiler-width-example.json").exists())

    @unittest.skipUnless((ROOT / ".tools/bin/slang").is_file(), "official Slang installed by mandatory comparison producer")
    def test_actual_official_frontend_and_original_receipts_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            document = generate_width_example(ROOT, str(ROOT / ".tools/bin/slang"), output)
            read = lambda name: (output / name).read_bytes()
            verified = verify_width_example(document, read)
            self.assertEqual(verified["diff"]["changed"][TOP + ".data_i"]["width"], {"before": 16, "after": 32})
            self.assertFalse(verified["selected_soc_qualification"])
            for mutation in ("tier", "extra_claim", "command", "claimed_width", "tool", "source_bytes", "ast_bytes", "resigned_ast"):
                with self.subTest(mutation=mutation):
                    changed = copy.deepcopy(document)
                    replacements = {}
                    if mutation == "tier":
                        changed["selected_soc_qualification"] = True
                    elif mutation == "extra_claim":
                        changed["runtime_pass"] = True
                    elif mutation == "command":
                        changed["variants"]["before"]["command"].append("-GWidth=32")
                    elif mutation == "claimed_width":
                        changed["variants"]["after"]["ports"][TOP + ".data_i"]["width"] = 64
                    elif mutation == "tool":
                        changed["tool"]["binary_sha256"] = "f" * 64
                    elif mutation == "source_bytes":
                        replacements[SOURCE_FILE] = read(SOURCE_FILE) + b"\n"
                    elif mutation == "ast_bytes":
                        replacements["before.ast.json"] = read("before.ast.json") + b"\n"
                    else:
                        payload = json.loads(read("before.ast.json"))
                        instance = next(row for row in payload["design"]["members"] if row.get("kind") == "Instance")
                        port = next(row for row in instance["body"]["members"] if row.get("kind") == "Port")
                        port["type"]["range"] = "[31:0]"
                        raw = json.dumps(payload).encode()
                        replacements["before.ast.json"] = raw
                        changed["variants"]["before"]["ast_sha256"] = hashlib.sha256(raw).hexdigest()
                    with self.assertRaises(ValueError):
                        verify_width_example(changed, lambda name: replacements.get(name, read(name)))


if __name__ == "__main__":
    unittest.main()
