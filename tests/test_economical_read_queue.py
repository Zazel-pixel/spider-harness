import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.harness import Harness, Verification
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport


class CatalogCheck:
    def run(self, root, *_args, **_kwargs):
        passed = (root / "result.txt").read_text() == "accepted\n"
        return CommandResult(0 if passed else 1, "check")


class NoEditWorkers:
    def run(self, worker, *_args, **_kwargs):
        return WorkerReport(worker, 0, {"files": []}, Usage())


class CatalogReader:
    input_bytes = 2600

    def __init__(self):
        self.usage = Usage()
        self.seen = set()
        self.sources = {
            letter: {"kind": "read", "path": f"{letter}.txt"}
            for letter in "abc"
        }

    def call(self, system, prompt, *, light_review=False, phase=None):
        self.usage.calls += 1
        self.usage.input += len((system + prompt).encode())
        request = json.loads(prompt)
        observation = request.get("observation", "")
        for letter in self.sources:
            if f"{letter}.txt: Lines" in observation and f"5: {letter * 80}" in observation:
                self.seen.add(letter)
        if phase in {"review", "final_review"}:
            return '{"action":"finish"}'
        if self.seen == self.sources.keys():
            return json.dumps({"action": "change", "items": [
                {"path": "result.txt", "old": "pending", "new": "accepted"},
            ]})
        return json.dumps({"action": "inspect", "items": list(self.sources.values())})


class EconomicalReadQueueTests(unittest.TestCase):
    def test_queued_complete_reads_advance_despite_repeat_of_the_same_batch(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "result.txt").write_text("pending\n")
            for letter in "abc":
                (root / f"{letter}.txt").write_text((letter * 80 + "\n") * 5)
            reader = CatalogReader()
            report = Harness(CatalogCheck(), reader, NoEditWorkers(), max_calls=8, profile="enterprise").run(
                root, "Reconcile the document results", Verification(("check",)),
            )

        self.assertEqual(report.status, "verified")
        self.assertEqual(report.frontier["calls"], 5)
        self.assertEqual(report.events, ["inspect", "inspect", "inspect", "change", "finish"])
        visibility = [turn["inspection_visibility"] for turn in report.frontier_phases
                      if "inspection_visibility" in turn]
        self.assertEqual(visibility, [
            {"shown": 1, "new": 1, "pending_text": 2},
            {"shown": 1, "new": 1, "pending_text": 1},
            {"shown": 1, "new": 1, "pending_text": 0},
        ])
