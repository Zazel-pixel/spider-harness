import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.harness import REVIEW_INPUT_PATHS, Harness, Verification, fit_wide_review, review_input_paths
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


class EnterpriseReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = Workspace(self.root)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_manifest_resolution_rejects_external_root_and_recursive_globs(self):
        for name in (
            "data/current.csv", "data/nested/child.csv", "data/different.json", "data/secret_notes.csv",
            "manuals/Accounting policy.md", "receipts/rates.csv", "other/rates.csv", "misc/unique.tsv",
            "misc/from_abs.csv", "misc/from_windows.csv", "misc/from_traversal.csv", "top-level.csv",
            "reports/result.csv", "tests/example.md",
        ):
            self.write(name, "a,b\n1,2\n")
        (self.root / "data/symlink.csv").symlink_to(self.root / "misc/unique.tsv")
        task = (
            f"Use `data/*.csv`, 'manuals/Accounting policy.md' and unique.tsv. Ignore unsupported patterns "
            f"`*`, `./*`, `{self.root}/misc/from_abs.csv`, C:\\repo\\misc\\from_windows.csv, `../misc/from_traversal.csv`, "
            "and `data/**/*`. `rates.csv` is ambiguous. Update `reports/result.csv`."
        )
        paths = review_input_paths(self.workspace, self.workspace.snapshot(), task, ("reports/result.csv",))
        self.assertEqual(paths, ("manuals/Accounting policy.md", "misc/unique.tsv", "data/current.csv"))

    def test_explicit_names_survive_a_glob_larger_than_the_manifest_read_bound(self):
        for index in range(REVIEW_INPUT_PATHS + 4):
            self.write(f"receipts/record-{index:02}.csv", "invoice,line\n")
        last = f"receipts/record-{REVIEW_INPUT_PATHS + 3:02}.csv"
        paths = review_input_paths(self.workspace, self.workspace.snapshot(), f"Use `receipts/*` and `{last}`.", ())
        self.assertEqual(len(paths), REVIEW_INPUT_PATHS)
        self.assertEqual(paths[0], last)
        self.assertEqual(paths[1], "receipts/record-00.csv")

    def test_explicit_directory_reference_includes_only_its_safe_immediate_inputs(self):
        for name in ("in/contact.csv", "in/terms.md", "in/subdir/archive.md",
                     "in/secret_notes.csv", "elsewhere.txt", "out/draft.txt"):
            self.write(name, "reference\n")
        (self.root / "in/link.txt").symlink_to(self.root / "elsewhere.txt")
        task = f"Read the records in in/. Revise out/draft.txt. Ignore `../in/` and {self.root}/out/."
        paths = review_input_paths(self.workspace, self.workspace.snapshot(), task, ("out/draft.txt",))
        self.assertEqual(paths, ("in/contact.csv", "in/terms.md"))

    def test_changed_evidence_precedes_complete_inputs_then_redundant_representations(self):
        report, orders, wide = "reports/check.txt", "data/posted.csv", "data/archive.csv"
        start = "total=" + "a" * 520 + "\n"
        updated = "total=" + "b" * 520 + "\n"
        order_data = "invoice,amount\n" + "order,100\n" * 52
        self.write(report, start)
        self.write(orders, order_data)
        self.write(wide, "unrelated,large-file\n" * 200)
        original = self.workspace.snapshot()
        self.write(report, updated)
        data = {"task": "Use the task inputs to validate the report.", "files": report, "patch": "", "small_files": ""}
        for cap, all_inputs_fit in ((1700, True), (1100, False)):
            with self.subTest(cap=cap):
                prompt, _ = fit_wide_review(self.workspace, {report: start.splitlines()}, original, [report], data,
                                            {"patch": 1600, "files": 260}, cap, inputs=(orders, wide))
                packet = json.loads(prompt)
                self.assertEqual(packet["input_files"], [orders, wide])
                self.assertEqual(packet["task"], data["task"])
                self.assertEqual(packet["uncovered_files"], 0)
                self.assertIn(f"{report}\n{updated}", packet["small_files"])
                self.assertEqual(f"{orders}\n{order_data}" in packet["small_files"], all_inputs_fit)
                self.assertNotIn(wide, packet["small_files"])
                self.assertEqual(packet["patch"], "")
                self.assertLessEqual(len(prompt.encode()), cap)

    def test_first_enterprise_review_names_and_masks_inputs_before_explicit_stop(self):
        report, orders = "reports/check.txt", "incoming/actual_orders.csv"
        recipient = "receiver@example.test"
        old, current = "total=0\n", "total=140\n"
        self.write(orders, f"owner,amount\n{recipient},140\n")
        task = "Check incoming/* and update reports/check.txt with the reconciled total."

        class Worker:
            def run(self, worker, root, *_args, **_kwargs):
                if worker == "tarantula":
                    (root / report).write_text(current)
                return WorkerReport(worker, 0, {"files": [report]}, Usage())

        class Check:
            def run(self, root, *_args, **_kwargs):
                return CommandResult(int((root / report).read_text() != current), "check")

        class Frontier:
            input_bytes = 8000

            def __init__(self):
                self.usage = Usage()
                self.requests = []

            def call(self, system, prompt, *, phase, **_kwargs):
                self.requests.append((phase, json.loads(prompt), len(system.encode()) + len(prompt.encode())))
                self.usage.calls += 1
                return json.dumps({"action": "stop", "summary": "The operator must confirm the total.",
                                   "path": report, "quote": "total=140"})

        for profile in ("enterprise", "code"):
            with self.subTest(profile=profile):
                self.write(report, old)
                frontier = Frontier()
                result = Harness(Check(), frontier, Worker(), max_calls=3, vorace=True, profile=profile,
                                 cocoon="partial").run(self.root, task, Verification(("verify",)))
                self.assertEqual(result.status, "stopped")
                self.assertEqual(result.verification["code"], 0)
                self.assertEqual(len(frontier.requests), 1)
                phase, packet, size = frontier.requests[0]
                self.assertEqual(phase, "review")
                self.assertLessEqual(size, frontier.input_bytes)
                self.assertEqual(packet["task"], task)
                if profile == "enterprise":
                    self.assertEqual(packet["input_files"], [orders])
                    self.assertIn(f"{orders}\nowner,amount\n__COCOON_", packet["small_files"])
                    self.assertNotIn(recipient, json.dumps(packet))
                else:
                    self.assertNotIn("input_files", packet)
                    self.assertNotIn(orders, packet["small_files"])

    def test_mask_expansion_cannot_displace_a_fitting_modified_file_diff(self):
        report, orders = "reports/check.txt", "data/orders.csv"
        original, revised = "total=" + "a" * 290 + "\n", "total=" + "b" * 290 + "\n"
        self.write(report, original)
        self.write(orders, "id,amount\n1,58\n")
        before = self.workspace.snapshot()
        self.write(report, revised)

        def grow_report_source(packet):
            if f"{report}\n" in packet["small_files"]:
                return {**packet, "small_files": packet["small_files"] + "z" * 700}
            return packet

        data = {"task": "Use the order records to check this report.", "files": report, "patch": "", "small_files": ""}
        prompt, _ = fit_wide_review(self.workspace, {report: original.splitlines()}, before, [report], data,
                                    {"patch": 1600, "files": 260}, 1000, mask=grow_report_source, inputs=(orders,))
        packet = json.loads(prompt)
        self.assertEqual(packet["input_files"], [orders])
        self.assertEqual(packet["uncovered_files"], 0)
        self.assertIn("+" + revised.strip(), packet["patch"])
        self.assertIn(f"{orders}\nid,amount\n", packet["small_files"])
        wire = json.dumps(grow_report_source(packet), ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(wire.encode()), 1000)
