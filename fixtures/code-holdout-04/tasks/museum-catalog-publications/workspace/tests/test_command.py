import json
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
import unittest


class CommandTests(unittest.TestCase):
    def test_public_example_exports_in_object_code_order(self):
        root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / "export.json"
            process = run([sys.executable, "-B", "-m", "catalogue", "--seed", "examples/objects.json",
                           "--events", "examples/publication.jsonl", "--output", str(destination)],
                          cwd=root, capture_output=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr.decode())
            exported = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual([row["code"] for row in exported["catalog"]], ["CE-012", "DR-099"])
