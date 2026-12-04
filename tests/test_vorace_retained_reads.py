import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.cocoon import CocoonRedactor
from mygalia.harness import Harness, Verification, line_edit_receipts, retain_work_reads
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


class WorkspaceCheck:
    def run(self, root, *args, **kwargs):
        code = 0 if (root / "anchor.py").read_text().startswith("flag = 2") else 1
        return CommandResult(code, "The flag must be 2")


class NoEditWorkers:
    def run(self, worker, *args, **kwargs):
        return WorkerReport(worker, 0, {"files": []}, Usage())


class ScriptedFrontier:
    input_bytes = 8000

    def __init__(self, actions):
        self.usage = Usage()
        self.actions = iter(actions)
        self.requests = []

    def call(self, system, prompt, *, phase, **kwargs):
        self.requests.append((phase, system, prompt))
        self.usage.calls += 1
        return json.dumps(next(self.actions))


def inspect(*paths):
    return {"action": "inspect", "items": [{"kind": "read", "path": path} for path in paths]}


class RetainedWorkReadTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = Workspace(self.root)

    def put(self, path, source):
        (self.root / path).write_text(source)

    def read_evidence(self, path, **item):
        action = inspect(path)
        action["items"][0].update(item)
        return ("read", Harness._tools(self.workspace, action, wide_read=True))

    def test_retains_displaced_source_without_replacing_new_reads_or_review_evidence(self):
        self.put("anchor.py", "flag = 1\n" + "# Existing business rule for every nightly report\n" * 16)
        self.put("reader.py", "# Existing reader validation logic for nightly report\n" * 19)
        self.put("writer.py", "# Existing writer validation logic for nightly report\n" * 19)
        client = ScriptedFrontier([
            inspect("anchor.py"), inspect("reader.py", "writer.py"),
            {"action": "change", "items": [{"path": "anchor.py", "old": "flag = 1", "new": "flag = 2"}]},
            {"action": "finish"},
        ])
        report = Harness(WorkspaceCheck(), client, NoEditWorkers(), max_calls=5, vorace=True, profile="code").run(
            self.root, "Inspect the nightly report flow and set its flag to 2.", Verification(("verify",)),
        )

        self.assertEqual(report.status, "verified")
        _, _, before = client.requests[1]
        _, system, current = client.requests[2]
        data = json.loads(current)
        self.assertIn("anchor.py: Lines 1-17 of 17.", json.loads(before)["observation"])
        self.assertIn("reader.py: Lines 1-19 of 19.", data["observation"])
        self.assertIn("writer.py: Lines 1-19 of 19.", data["observation"])
        self.assertNotIn("anchor.py: Lines ", data["observation"])
        self.assertIn("anchor.py: Lines 1-17 of 17.\n1: flag = 1", data["repair_context"][0])
        self.assertLessEqual(len((system + current).encode()), client.input_bytes)
        self.assertEqual(report.frontier_phases[2]["inspection_visibility"], {
            "shown": 2, "new": 2, "pending_text": 0,
        })
        self.assertEqual(report.frontier_phases[2]["retained_work_reads"], 1)
        self.assertNotIn("repair_context", json.loads(client.requests[3][2]))

    def test_requires_full_original_delivery_and_the_checked_revision(self):
        self.put("anchor.py", "flag = 1\n# Careful\n")
        self.put("partial.py", "value = " + "0" * 1500 + "\n")
        evidence = {"a": self.read_evidence("anchor.py"), "p": self.read_evidence("partial.py")}
        before = self.workspace.snapshot()
        packet = {"observation": "new evidence", "inspection_receipt": {"pending_count": 0}}
        prompt = json.dumps(packet)

        def pack(delivered, available=6000):
            return retain_work_reads(self.workspace, prompt, evidence, delivered, before, set(), available=available)

        packed, count = pack(set(evidence.values()))
        self.assertEqual(count, 1)
        retained = json.loads(packed)
        self.assertEqual(retained.pop("repair_context"), [evidence["a"][1]])
        self.assertEqual(retained, packet)
        self.assertEqual(pack(set()), (prompt, 0))
        self.assertEqual(pack(set(evidence.values()), len(packed.encode()) - 1), (prompt, 0))
        self.put("anchor.py", "flag = 2\n# Careful\n")
        self.assertEqual(pack(set(evidence.values())), (prompt, 0))

    def test_checks_cocoon_wire_size_without_mutating_the_mask_table(self):
        self.put("anchor.py", 'address = "a@b.test"\n')
        evidence = {"a": self.read_evidence("anchor.py")}
        prompt = '{"observation":"new evidence"}'
        masker = CocoonRedactor()
        args = (self.workspace, prompt, evidence, set(evidence.values()), self.workspace.snapshot(), set())
        packed, count = retain_work_reads(*args, available=8000, masker=masker)
        self.assertEqual(count, 1)
        self.assertEqual(masker.redacted_count, 0)
        outgoing = json.dumps(masker.mask(json.loads(packed)), ensure_ascii=False, separators=(",", ":"))
        self.assertNotIn("a@b.test", outgoing)
        self.assertGreater(len(outgoing.encode()), len(packed.encode()))
        self.assertEqual(retain_work_reads(*args, available=len(outgoing.encode()) - 1, masker=masker), (prompt, 0))

    def test_retains_two_nonredundant_windows_from_the_same_file(self):
        self.put("anchor.py", "\n".join(f"rule_{i} = 'scope {i}'" for i in range(45)) + "\n")
        first = self.workspace.read("anchor.py", 1, byte_limit=480)
        next_start = int(first.splitlines()[0].split("Next start: ")[-1].rstrip("."))
        second = self.workspace.read("anchor.py", next_start, byte_limit=480)
        a = ("read", "anchor.py: " + first)
        b = ("read", "anchor.py: " + second)
        evidence = {"a": a, "b": b, "repeat": b}
        manifest = self.workspace.snapshot()
        prompt = '{"observation":"new evidence"}'
        packed, count = retain_work_reads(self.workspace, prompt, evidence, {a, b}, manifest, {"anchor.py"},
                                         available=5500)
        self.assertEqual(count, 2)
        request = json.loads(packed)
        self.assertEqual(request["repair_context"], [b[1], a[1]])
        receipts = line_edit_receipts(self.workspace, request, evidence, manifest)
        self.assertEqual({span[0] for span in receipts["anchor.py"]}, {1, next_start})

    def test_vorace_edits_one_occurrence_from_a_delivered_read(self):
        self.put("anchor.py", "flag = 1\n# independent occurrence below\nflag = 1\n")
        client = ScriptedFrontier([
            inspect("anchor.py"),
            {"action": "change", "items": [{"path": "anchor.py", "start": 1, "end": 1, "new": "flag = 2"}]},
            {"action": "finish"},
        ])
        report = Harness(WorkspaceCheck(), client, NoEditWorkers(), max_calls=4, vorace=True, profile="code").run(
            self.root, "Correct the first flag and preserve the second.", Verification(("verify",)),
        )
        self.assertIn('"end":4', client.requests[1][1])
        self.assertEqual((self.root / "anchor.py").read_text(), "flag = 2\n# independent occurrence below\nflag = 1\n")
        self.assertEqual(report.frontier_phases[1]["line_edit_requests"], 1)
        self.assertEqual(report.frontier_phases[1]["change_batch"]["applied"], 1)
        self.assertEqual(report.status, "verified")

    def test_vorace_rejects_broken_python_and_reuses_the_original_read(self):
        invalid_changes = (
            {"path": "anchor.py", "start": 1, "end": 1, "new": "    flag = 2"},
            {"path": "anchor.py", "old": "flag = 1", "new": "    flag = 2"},
        )
        for invalid in invalid_changes:
            with self.subTest(invalid=invalid):
                self.put("anchor.py", "flag = 1\n")
                client = ScriptedFrontier([
                    inspect("anchor.py"),
                    {"action": "change", "items": [invalid]},
                    {"action": "change", "items": [{"path": "anchor.py", "start": 1, "end": 1, "new": "flag = 2"}]},
                    {"action": "finish"},
                ])
                report = Harness(WorkspaceCheck(), client, NoEditWorkers(), max_calls=5, vorace=True,
                                 profile="code").run(self.root, "Correct the flag.", Verification(("verify",)))
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.frontier_phases[1]["change_batch"], {"requested": 1, "applied": 0, "rejected": 1})
                self.assertEqual(report.frontier_phases[2]["change_batch"], {"requested": 1, "applied": 1, "rejected": 0})
                _, _, next_prompt = client.requests[2]
                packet = json.loads(next_prompt)
                self.assertIn("Python syntax check rejected line 1: unexpected indent", packet["feedback"])
                self.assertIn("1: flag = 1", packet["observation"])

    def test_line_edit_proof_requires_an_entire_exact_block_in_the_current_request(self):
        self.put("anchor.py", "flag = 1\n# independent occurrence below\nflag = 1\n")
        self.put("wide.py", "flag = " + "0" * 1500 + "\n")
        anchor, wide = self.read_evidence("anchor.py"), self.read_evidence("wide.py")
        evidence = {"a": anchor, "w": wide}
        checked = self.workspace.snapshot()
        truncated = anchor[1].rsplit("\n", 1)[0]
        self.assertEqual(line_edit_receipts(self.workspace, {"observation": truncated + "\n\n" + wide[1]},
                                           evidence, checked), {})
        self.assertEqual(line_edit_receipts(self.workspace, {"observation": "held", "repair_context": [anchor[1]]},
                                           evidence, checked), {"anchor.py": [(1, 3, checked["anchor.py"])]})
        self.put("anchor.py", "flag = 3\n")
        self.assertEqual(line_edit_receipts(self.workspace, {"observation": anchor[1]}, evidence, checked), {})

    def test_retained_read_uses_the_canonical_path_for_its_fingerprint(self):
        self.put("anchor.py", "flag = 1\n")
        observed = self.read_evidence("./anchor.py")
        checked = self.workspace.snapshot()
        packed, count = retain_work_reads(self.workspace, '{"observation":"new evidence"}', {"a": observed},
                                         {observed}, checked, set(), available=8000)
        self.assertEqual(count, 1)
        self.assertEqual(line_edit_receipts(self.workspace, json.loads(packed), {"a": observed}, checked),
                         {"anchor.py": [(1, 1, checked["anchor.py"])]})

    def test_line_edit_rejects_a_concurrent_change_after_delivery(self):
        self.put("anchor.py", "flag = 1\n")
        path = self.root / "anchor.py"

        class ConcurrentFrontier(ScriptedFrontier):
            def call(self, system, prompt, **kwargs):
                if len(self.requests) == 1:
                    path.write_text("flag = 3\n")
                return super().call(system, prompt, **kwargs)

        client = ConcurrentFrontier([
            inspect("anchor.py"),
            {"action": "change", "items": [{"path": "anchor.py", "start": 1, "end": 1, "new": "flag = 2"}]},
            {"action": "stop"},
        ])
        report = Harness(WorkspaceCheck(), client, NoEditWorkers(), max_calls=4, vorace=True, profile="code").run(
            self.root, "Set the verified flag to 2.", Verification(("verify",)),
        )
        self.assertEqual(path.read_text(), "flag = 3\n")
        self.assertEqual(report.frontier_phases[1]["change_batch"]["rejected"], 1)
        self.assertEqual(report.verification["code"], 1)

    def test_line_edits_of_one_file_in_the_same_batch_are_rejected_before_writing(self):
        path = self.root / "anchor.py"
        original = "flag = 1\nbackup = 1\n"
        self.put("anchor.py", original)
        digest = self.workspace.snapshot()["anchor.py"]
        change = {"action": "change", "items": [
            {"path": "anchor.py", "start": 1, "end": 1, "new": "flag = 2"},
            {"path": "./anchor.py", "start": 2, "end": 2, "new": "backup = 2"},
        ]}
        report = {"requested": 2, "applied": 0, "rejected": 0}
        Harness._tools(self.workspace, change, change_batch=report, line_receipts={"anchor.py": [(1, 2, digest)]})
        self.assertEqual(report, {"requested": 2, "applied": 0, "rejected": 2})
        self.assertEqual(path.read_text(), original)

    def test_line_edit_restores_filename_alias_in_actual_cocoon_request(self):
        path = "owner@example.invalid.py"
        self.put(path, "value = 1\n")
        root = self.root

        class Check:
            def run(self, _root, *_args, **_kwargs):
                return CommandResult(int((root / path).read_text() != "value = 2\n"), "Fix the value")

        class AliasFrontier(ScriptedFrontier):
            def call(self, system, prompt, **kwargs):
                if len(self.requests) == 1:
                    packet = json.loads(prompt)
                    alias = packet["inspection_receipt"]["shown"][0]["path"]
                    self.requests.append((kwargs["phase"], system, prompt))
                    self.usage.calls += 1
                    return json.dumps({"action": "change", "items": [
                        {"path": alias, "start": 1, "end": 1, "new": "value = 2"},
                    ]})
                return super().call(system, prompt, **kwargs)

        client = AliasFrontier([inspect(path), {"action": "finish"}])
        report = Harness(Check(), client, NoEditWorkers(), max_calls=4, vorace=True, profile="code",
                         cocoon="full").run(self.root, "Correct the value in the known file.", Verification(("verify",)))
        self.assertNotIn(path, client.requests[1][2])
        self.assertIn("__COCOON_", client.requests[1][2])
        self.assertEqual(report.status, "verified")


if __name__ == "__main__":
    unittest.main()
