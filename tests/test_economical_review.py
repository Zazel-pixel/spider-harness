import json
from pathlib import Path
import tempfile
import unittest

from mygalia.harness import DOSSIER_REVIEW, ECONOME_CODE_REVIEW, Harness, Verification
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport


class RecordedFrontier:
    input_bytes = 4000

    def __init__(self, actions):
        self.usage = Usage()
        self.actions = iter(actions)
        self.turns = []

    def call(self, system, prompt, *, phase, light_review):
        self.usage.calls += 1
        self.turns.append((system, json.loads(prompt), phase, light_review))
        return json.dumps(next(self.actions))


class LocalCorrection:
    def __init__(self, source):
        self.source = source

    def run(self, worker, root, task, **options):
        if worker == "tarantula":
            (root / "app.py").write_text(self.source)
        return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

    def verify(self, root, argv, **options):
        return CommandResult(int((root / "app.py").read_text() != self.source), "")


class EconomicalReviewTests(unittest.TestCase):
    task = "Correct the application result while keeping the other settings."
    original = "keep_first = True\nresult = 1\nkeep_last = False\n"
    corrected = original.replace("result = 1", "result = 2")

    def execute(self, actions, *, original=None, corrected=None, max_calls=4, **options):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "app.py").write_text(self.original if original is None else original)
            (root / "helper.py").write_text("IMPORTANT_RULE = True\n")
            frontier = RecordedFrontier(actions)
            edits = LocalCorrection(self.corrected if corrected is None else corrected)

            class Sandbox:
                run = edits.verify

            report = Harness(Sandbox(), frontier, edits, max_calls=max_calls, **options).run(
                root, self.task, Verification(("verify",)),
            )
        return report, frontier.turns

    def test_exact_first_review_keeps_evidence_and_allows_inspection(self):
        inspect = {"action": "inspect", "items": [{"kind": "read", "path": "helper.py"}]}
        report, turns = self.execute([inspect, {"action": "finish"}], profile="code")
        self.assertEqual(report.status, "verified")
        system, packet, phase, light_review = turns[0]
        self.assertEqual((system, phase, light_review), (ECONOME_CODE_REVIEW, "review", True))
        self.assertTrue(report.frontier_phases[0]["compact_code_review"])
        self.assertEqual(packet, {
            "task": self.task, "calls_left": 4,
            "patch": "--- app.py\n+++ app.py\n@@ -2 +2 @@\n-result = 1\n+result = 2",
            "small_files": "app.py\n" + self.corrected,
        })
        self.assertTrue(turns[1][0].startswith(DOSSIER_REVIEW))
        self.assertEqual(turns[1][2], "review")
        self.assertFalse(turns[1][3])
        self.assertIn("IMPORTANT_RULE = True", turns[1][1]["evidence"])

    def test_truncated_diff_and_final_review_use_normal_instructions(self):
        before = "".join(f"setting_{index} = '{'x' * 40}'\n" for index in range(40))
        after = before.replace("x", "y")
        _, truncated = self.execute(
            [{"action": "stop"}, {"action": "finish"}], original=before, corrected=after, profile="code",
        )
        self.assertTrue(truncated[0][0].startswith(DOSSIER_REVIEW))
        self.assertTrue(truncated[0][1]["patch"].endswith(" ..."))
        self.assertIn("Controller's transmitted diff headers", truncated[1][1]["evidence"])
        _, final = self.execute([{"action": "finish"}], max_calls=1, profile="code")
        self.assertTrue(final[0][0].startswith(DOSSIER_REVIEW))
        self.assertEqual(final[0][2], "final_review")

    def test_enterprise_and_vorace_keep_their_review_instructions(self):
        for options in ({"profile": "enterprise"}, {"profile": "code", "vorace": True}):
            with self.subTest(options=options):
                _, turns = self.execute([{"action": "finish"}], **options)
                self.assertTrue(turns[0][0].startswith(DOSSIER_REVIEW))

    def test_exact_diff_without_the_complete_current_file_keeps_ordinary_effort(self):
        before = self.original + "# Configuration documentation.\n" * 40
        after = before.replace("result = 1", "result = 2")
        report, turns = self.execute([{"action": "finish"}], original=before, corrected=after, profile="code")
        self.assertEqual(report.status, "verified")
        self.assertEqual(turns[0][0], ECONOME_CODE_REVIEW)
        self.assertFalse(turns[0][3])
        self.assertEqual(turns[0][1]["small_files"], "")
        self.assertIn("+result = 2", turns[0][1]["patch"])

    def test_complete_changed_function_is_included_without_unrelated_large_data(self):
        original = ("# Large static configuration.\n" * 32
                    + "@cached\ndef calculate(value):\n    if value < 0:\n        raise ValueError('negative')\n"
                      "    checked = value\n    checked += 0\n    checked *= 1\n    return checked + 1\n")
        corrected = original.replace("return checked + 1", "return checked + 2")
        report, turns = self.execute([{"action": "finish"}], original=original, corrected=corrected, profile="code")
        self.assertEqual(report.status, "verified")
        system, packet, _, light_review = turns[0]
        self.assertIn("source_blocks", system)
        self.assertFalse(light_review)
        self.assertEqual(packet["small_files"], "")
        self.assertIn("+    return checked + 2", packet["patch"])
        definition = corrected[corrected.index("@cached"):].rstrip()
        self.assertEqual(packet["source_blocks"], [f"app.py (complete declaration, lines 33-40 of 40)\n{definition}"])
        self.assertEqual(report.frontier_phases[0]["code_review_blocks"], 1)

    def test_function_already_visible_in_the_diff_is_not_sent_twice(self):
        original = "# Large static configuration.\n" * 32 + "def calculate():\n    return 1\n"
        corrected = original.replace("return 1", "return 2")
        report, turns = self.execute([{"action": "finish"}], original=original, corrected=corrected, profile="code")
        self.assertEqual(report.status, "verified")
        self.assertNotIn("source_blocks", turns[0][1])
        self.assertIn(" def calculate():", turns[0][1]["patch"])
