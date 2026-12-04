from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.bancs.holdout import load_suite


_TEXT = b"  First row\r\nsecond row\r\n"
_BINARY = b"PK\x00\xff\xfe\x80\r\n"
_PROMPT = "Traiter le classeur en préservant ses onglets.\r\n".encode("utf-8")
_ORACLE = b"# This program must never run during loading.\r\nraise RuntimeError('checker executed')\r\n"


class HoldoutTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.parent = Path(area.name).resolve()
        self.root = self.parent / "holdout"
        self.root.mkdir()
        self.manifest = {
            "suite_root": str(self.root),
            "rubric_path": str(self.root / "RUBRIC.md"),
            "tasks": [],
        }
        self.working = self.make_case("first", "enterprise-xlsx")

    def write_manifest(self):
        path = self.root / "manifest.json"
        path.write_text(json.dumps(self.manifest), encoding="utf-8")
        return path

    def make_case(self, name, category):
        task = self.root / "tasks" / name
        workspace = task / "workspace"
        oracle = self.root / "oracles" / name / "check.py"
        oracle.parent.mkdir(parents=True)
        oracle.write_bytes(_ORACLE)
        workspace.mkdir(parents=True)
        prompt = task / "prompt.txt"
        prompt.write_bytes(_PROMPT)
        inputs = {"data/notes.txt": _TEXT, "output.xlsx": _BINARY, "__init__.py": b""}
        for path, content in inputs.items():
            target = workspace / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        self.manifest["tasks"].append({
            "slug": name,
            "category": category,
            "prompt_path": str(prompt),
            "workspace_path": str(workspace),
            "oracle_path": str(oracle),
            "reference_script": str(self.root / "solutions" / name / "apply_reference.py"),
            "partial_script": str(self.root / "solutions" / name / "apply_partial.py"),
            "workspace_sha256": {path: sha256(content).hexdigest() for path, content in inputs.items()},
        })
        self.write_manifest()
        return workspace

    def test_loads_raw_inputs_and_oracle_without_touching_solutions(self):
        # A symlink in the unused solutions path cannot affect runtime staging.
        (self.root / "solutions").symlink_to(self.parent / "outside", target_is_directory=True)
        case, = load_suite(self.root)
        self.assertEqual((case.slug, case.category), ("first", "enterprise-xlsx"))
        self.assertEqual(case.task.encode(), _PROMPT)
        self.assertEqual(case.oracle().encode(), _ORACLE)
        self.assertEqual(case.sources(), {"data/notes.txt": _TEXT, "output.xlsx": _BINARY, "__init__.py": b""})
        returned = case.sources()
        returned["data/notes.txt"] = b"mutated"
        self.assertEqual(case.sources()["data/notes.txt"], _TEXT)

    def test_reads_only_the_requested_cases_and_preserves_selection_order(self):
        self.make_case("second", "code")
        selected = load_suite(str(self.root), ("second", "first"))
        self.assertEqual([case.slug for case in selected], ["second", "first"])
        (self.root / "oracles/first/check.py").unlink()
        case, = load_suite(self.root, "second")
        self.assertEqual(case.slug, "second")
        for names in (["missing"], [], ["second", "second"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                load_suite(self.root, names)

    def test_detects_changes_to_declared_prompt_and_oracle(self):
        entry = self.manifest["tasks"][0]
        entry.update(prompt_sha256=sha256(_PROMPT).hexdigest(), oracle_sha256=sha256(_ORACLE).hexdigest())
        self.write_manifest()
        self.assertEqual(len(load_suite(self.root)), 1)
        for field, content in (("prompt", _PROMPT), ("oracle", _ORACLE)):
            path = Path(entry[f"{field}_path"])
            with self.subTest(field=field):
                path.write_bytes(content + b"\n")
                with self.assertRaisesRegex(ValueError, f"{field} SHA-256 mismatch"):
                    load_suite(self.root)
                path.write_bytes(content)
        entry["oracle_sha256"] = None
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "invalid oracle_sha256"):
            load_suite(self.root)

    def test_rejects_modified_unmanifested_and_missing_files(self):
        target = self.working / "data/notes.txt"
        target.write_bytes(_TEXT + b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            load_suite(self.root)
        target.write_bytes(_TEXT)
        extra = self.working / "extra.txt"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "Unmanifested"):
            load_suite(self.root)
        extra.unlink()
        target.unlink()
        with self.assertRaisesRegex(ValueError, "Missing holdout workspace"):
            load_suite(self.root)

    def test_rejects_filesystem_links_and_never_uses_an_external_oracle_path(self):
        target = self.working / "data/notes.txt"
        target.unlink()
        outside = self.parent / "outside"
        outside.write_bytes(_TEXT)
        target.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "Nonregular"):
            load_suite(self.root)
        target.unlink()
        os.link(outside, target)
        with self.assertRaisesRegex(ValueError, "without links"):
            load_suite(self.root)
        target.unlink()
        target.write_bytes(_TEXT)
        checker = self.root / "oracles/first/check.py"
        checker.unlink()
        checker.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "safely"):
            load_suite(self.root)
        self.manifest["tasks"][0]["oracle_path"] = str(outside)
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "noncanonical oracle_path"):
            load_suite(self.root)

    def test_rejects_impersonated_suite_paths_and_duplicate_manifest_keys(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "safely"):
            load_suite(alias)
        manifest_path = self.root / "manifest.json"
        raw = manifest_path.read_text(encoding="utf-8")
        manifest_path.write_text(raw.replace("{", '{"suite_root": "ambiguous",', 1), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate key"):
            load_suite(self.root)

    def test_rejects_forbidden_paths_invalid_oracles_and_out_of_budget_files(self):
        self.manifest["tasks"][0]["workspace_sha256"]["solutions/reference.py"] = "0" * 64
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "Invalid holdout workspace path"):
            load_suite(self.root)
        del self.manifest["tasks"][0]["workspace_sha256"]["solutions/reference.py"]
        self.write_manifest()
        with patch("mygalia.bancs.holdout._MAX_FILE_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "byte budget"):
                load_suite(self.root)
        (self.root / "oracles/first/check.py").write_text("def impossible(", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid Python"):
            load_suite(self.root)
