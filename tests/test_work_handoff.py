import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.harness import Harness, Verification, work_handoff_paths
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


TASK = "Apply the `rules/weekly.md` policy and update `reports/total.txt`."
POLICY = "rules/weekly.md"
RATES = "imports/rates.csv"
REPORT = "reports/total.txt"
TEST = "tests/test_weekly.py"


class ExhaustedWorkers:
    def run(self, worker, root, task, **options):
        data = {"files": ["overview.md", TEST]} if worker == "spider" else {}
        return WorkerReport(worker, 0, data, Usage())


class CheckTotal:
    def run(self, root, *args, **kwargs):
        policy = (root / POLICY).read_text().split("factor=")[1].splitlines()[0]
        with (root / RATES).open() as source:
            total = sum(int(row["amount"]) for row in csv.DictReader(source)) * int(policy)
        if (root / REPORT).read_text().strip() == f"total={total}":
            return CommandResult(0, "total matches")
        return CommandResult(1, "The report disagrees with rates.csv")


class ContextDrivenFrontier:
    def __init__(self, *, input_bytes=4400):
        self.usage = Usage()
        self.input_bytes = input_bytes
        self.requests = []
        self.phases = []

    def call(self, system, prompt, *, light_review=False, phase=None, **limits):
        size = len(system.encode()) + len(prompt.encode())
        assert size <= min(self.input_bytes, limits.get("input_bytes", self.input_bytes))
        packet = json.loads(prompt)
        self.requests.append(packet)
        self.phases.append(phase)
        self.usage.calls += 1
        self.usage.input += size
        if phase in {"review", "final_review"}:
            return '{"action":"finish"}'
        sources = packet.get("small_files", "") + "\n" + packet["observation"]
        missing = {path: needle for path, needle in (
            (POLICY, "factor=3"), (RATES, "two,9"), (REPORT, "total=0"),
        ) if needle not in sources}
        if missing:
            return json.dumps({"action": "inspect", "items": [
                {"kind": "read", "path": path, "match": needle} for path, needle in missing.items()
            ]})
        return json.dumps({"action": "change", "items": [{"path": REPORT, "old": "total=0", "new": "total=42"}]})


class WorkHandoffTests(unittest.TestCase):
    def make_workspace(self, root):
        self.sources = {
            POLICY: "Guidance for producers.\n" * 34 + "Owner: reviewer@example.com\nfactor=3\n",
            RATES: "item,amount\none,5\ntwo,9\n",
            REPORT: "total=0\n",
            TEST: "# PRIVATE_TEST_CODE\n",
            "overview.md": "Unrelated project details.\n",
        }
        for path, source in self.sources.items():
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)

    def run_case(self, client, *, cocoon="false", max_calls=5):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_workspace(root)
            result = Harness(CheckTotal(), client, ExhaustedWorkers(), max_calls=max_calls,
                             profile="enterprise", cocoon=cocoon).run(root, TASK, Verification(("verify",)))
            for path, text in self.sources.items():
                if path != REPORT:
                    self.assertEqual((root / path).read_text(), text)
            return result

    def test_explicit_and_diagnostic_sources_save_an_inspection(self):
        baseline = ContextDrivenFrontier()
        with patch("mygalia.harness.work_handoff_paths", return_value=()):
            previous = self.run_case(baseline)
        candidate = ContextDrivenFrontier()
        result = self.run_case(candidate)

        self.assertEqual((previous.status, result.status), ("verified", "verified"))
        self.assertEqual(previous.changes, [REPORT])
        self.assertEqual(result.changes, previous.changes)
        self.assertEqual(previous.events[0], "inspect")
        self.assertEqual(result.events[0], "change")
        self.assertEqual((previous.frontier["calls"], result.frontier["calls"]), (3, 2))
        self.assertLess(candidate.usage.input, baseline.usage.input)
        first = candidate.requests[0]
        self.assertEqual(first["task"], TASK)
        for path in (POLICY, RATES, REPORT):
            self.assertIn(f"{path}\n{self.sources[path]}", first["small_files"])
        self.assertNotIn("PRIVATE_TEST_CODE", json.dumps(first))

    def test_prefetch_stays_within_the_cap_and_masks_document_data(self):
        candidate = ContextDrivenFrontier(input_bytes=4000)
        result = self.run_case(candidate, cocoon="partial")
        self.assertEqual(result.status, "verified")
        self.assertEqual(candidate.requests[0]["task"], TASK)
        first_sources = candidate.requests[0]["small_files"]
        self.assertIn("factor=3", first_sources)
        self.assertNotIn("reviewer@example.com", first_sources)
        self.assertRegex(first_sources, r"Owner: __COCOON_[0-9a-f]+_\d+__")

    def test_incomplete_preload_preserves_first_inspection(self):
        for cap in (2500, 2800):
            with self.subTest(cap=cap):
                candidate = ContextDrivenFrontier(input_bytes=cap)
                result = self.run_case(candidate, max_calls=2)
                self.assertEqual(candidate.phases[0], "work")
                self.assertEqual(result.events[0], "inspect")

    def test_path_resolution_excludes_protected_and_external_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_workspace(root)
            (root / "second").mkdir()
            (root / "second/rates.csv").touch()
            (root / "mirrored.txt").symlink_to(root / REPORT)
            (root / ".env").touch()
            workspace = Workspace(root)
            mentioned = (
                "Inspect `tests/test_weekly.py`, .env, ../../rules/weekly.md, "
                '"/outside/weekly.md", mirrored.txt, rates.csv and "./reports/total.txt".'
            )
            self.assertEqual(work_handoff_paths(workspace, workspace.snapshot(), mentioned, ""), (REPORT,))


if __name__ == "__main__":
    unittest.main()
