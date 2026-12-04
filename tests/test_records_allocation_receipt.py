import csv
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.cocoon import CocoonRedactor
from mygalia.records_allocation import calculate_allocation
from mygalia.records_allocation_receipt import fit_allocation_receipt
from mygalia.records_plan import apply_records_plan, prepare_records_plan
from mygalia.workspace import Workspace
from test_records_allocation import _SCOPE, request


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def csv_text(rows, columns=None):
    out = StringIO(newline="")
    writer = csv.DictWriter(out, columns or tuple(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


class AllocationReceiptTests(unittest.TestCase):
    def setUp(self):
        private = TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        self.workspace = Workspace(self.root)
        self.scope = {
            "inputs": ["requests.csv", "limits.json", "other.csv"], "policies": ["policy.md"],
            "csv": "out.csv", "json": "summary.json", "review_inputs": ["requests.csv", "limits.json"],
            "allocation": deepcopy(_SCOPE),
        }
        first = request("SYNTHETIC-EARLY-1", rev=10, units=4)
        rows = [
            request("SYNTHETIC-EARLY-1", rev=2, units=1), first, first.copy(),
            request("SYNTHETIC-EARLY-1", rev=11, units=99, published="2031-02-02"),
            request("SYNTHETIC-LATE-1", units=4, service="standard"),
            request("SYNTHETIC-TIE-1", rev=3, units=1), request("SYNTHETIC-TIE-1", rev=3, units=2),
            request("SYNTHETIC-NOT-READY", state="cancelled"),
        ]
        (self.root / "requests.csv").write_text(csv_text(rows), encoding="utf-8")
        (self.root / "limits.json").write_text(
            '[{"area":"02","limit":5},{"area":"UNUSED-ENVELOPE","limit":0}]\n', encoding="utf-8")
        (self.root / "other.csv").write_text("never_reviewed\nprivate-marker\n", encoding="utf-8")
        (self.root / "policy.md").write_text(
            "Contrôler la clôture selon le périmètre et transmettre les deux livrables.\n"
            "Contact administratif dans ce dossier synthétique : example@example.test.\n", encoding="utf-8")
        self.csv = self.root / self.scope["csv"]
        self.json = self.root / self.scope["json"]
        self.columns = tuple(self.scope["allocation"]["columns"])
        self.csv.write_text(csv_text([], self.columns), encoding="utf-8")
        self.json.write_text("{}\n", encoding="utf-8")
        self.starter = {"out.csv": self.csv.read_text().rstrip("\n"), "summary.json": "{}"}
        self.prepared = prepare_records_plan(self.workspace, self.scope, "Review the allocation.")
        outcome = calculate_allocation(self.prepared.allocation, self.prepared.inputs)
        self.verify_reads = []

        def verify():
            self.verify_reads.append((self.csv.read_bytes(), self.json.read_bytes()))
            return {"code": 0}

        apply_records_plan(self.workspace, self.prepared, encode(outcome), verify)
        self.manifest = self.workspace.snapshot()
        self.current = outcome
        self.system = "Relis le dossier complet de clôture."

    def packet(self):
        paths = ["policy.md", *self.scope["review_inputs"]]
        complete = []
        for path in sorted([self.scope["csv"], self.scope["json"], *paths]):
            complete.append(f"{path}\n{(self.root / path).read_bytes().decode('utf-8')}")
        return {
            "task": "Review the allocation.", "operator_scope": self.scope,
            "patch": "", "uncovered_files": 0, "input_files": paths,
            "previous_outputs": self.starter, "small_files": "\n\n".join(complete),
        }

    def fit(self, packet=None, *, prepared=None, manifest=None, limit=8_000, masker=None):
        return fit_allocation_receipt(
            self.workspace, prepared or self.prepared, self.manifest if manifest is None else manifest,
            self.system, encode(self.packet() if packet is None else packet), limit, masker=masker,
        )

    def test_exact_review_preserves_dossier_and_provides_aggregate_facts_with_byte_bound(self):
        packet = self.packet()
        system, prompt = self.fit(packet)
        actual = json.loads(prompt)
        receipt = actual.pop("allocation_checks")
        self.assertEqual(actual, packet)
        self.assertTrue(system.startswith(self.system))
        self.assertEqual(receipt["visible_ids"], 4)
        self.assertEqual(receipt["eligible_rows"], 2)
        self.assertEqual(receipt["conflicts"], 1)
        self.assertEqual(receipt["excluded_status"], 1)
        self.assertEqual(receipt["capacity_groups"], 2)
        self.assertEqual(receipt["empty_groups"], 1)
        self.assertEqual(len(receipt["checked"]), 3)
        for raw in ("SYNTHETIC", "UNUSED-ENVELOPE", "example@example.test", "private-marker"):
            self.assertNotIn(raw, encode(receipt))
        self.assertNotIn("private-marker", prompt)
        bound = len((system + prompt).encode("utf-8"))
        self.assertEqual(self.fit(packet, limit=bound), (system, prompt))
        self.assertIsNone(self.fit(packet, limit=bound - 1))
        omitted_patch = {key: value for key, value in packet.items() if key != "patch"}
        self.assertIsNotNone(self.fit(omitted_patch))
        self.assertEqual(self.verify_reads, [(self.csv.read_bytes(), self.json.read_bytes())])
        self.assertEqual(self.workspace.snapshot(), self.manifest)

    def test_never_attaches_receipt_if_sources_are_unauthorized_incomplete_or_masked(self):
        packet = self.packet()
        incomplete = (
            ("small_files", packet["small_files"].removesuffix("\n")),
            ("input_files", ["requests.csv", "limits.json"]),
            ("input_files", ["other.csv", *packet["input_files"]]),
            ("operator_scope", {}),
            ("patch", "Unexpected diff in complete allocation packet."),
            ("uncovered_files", False),
            ("previous_outputs", {}),
        )
        for field, value in incomplete:
            with self.subTest(field=field, value=value if field != "small_files" else "truncated"):
                self.assertIsNone(self.fit({**packet, field: value}))
        self.assertIsNone(self.fit(packet, prepared=replace(self.prepared, review_inputs=("limits.json",))))
        self.assertIsNone(self.fit(packet, prepared=replace(self.prepared, prefix_columns={"version": "v"})))
        masker = CocoonRedactor()
        self.assertIsNone(self.fit(packet, masker=masker))
        self.assertEqual(masker.redacted_count, 0)

    def test_snapshot_or_input_drift_drops_the_receipt(self):
        self.assertIsNone(self.fit(manifest={**self.manifest, "policy.md": "invalid"}))
        packet = self.packet()
        self.csv.write_bytes(self.csv.read_bytes() + b"\n")
        self.assertIsNone(self.fit(packet))
        source = self.root / "requests.csv"
        source.write_bytes(source.read_bytes() + b"\n")
        self.assertIsNone(self.fit(manifest=self.workspace.snapshot()))

    def test_checks_serialized_rows_and_summary_on_the_supplied_revision(self):
        grants = deepcopy(self.current)
        for row, shift in zip(grants["rows"], (-1, 1), strict=True):
            row["provided"] += shift
            row["unfilled"] -= shift
        self.assertEqual(sum(row["provided"] for row in grants["rows"]), self.current["summary"]["total"])
        self.assertEqual(grants["summary"], self.current["summary"])
        obsolete = deepcopy(self.prepared.inputs)
        obsolete["requests.csv"] = [row for row in obsolete["requests.csv"] if row["rev"] != "10"]
        stale = calculate_allocation(self.prepared.allocation, obsolete)
        missing = deepcopy(self.current)
        del missing["summary"]["by_region"]["UNUSED-ENVELOPE"]
        swapped = {**self.current, "rows": self.current["rows"][::-1]}
        for case, result in (("equal-total priority transfer", grants), ("recomputed stale revision", stale),
                             ("missing empty group", missing), ("wrong row order", swapped)):
            with self.subTest(case=case):
                self.csv.write_text(csv_text(result["rows"], self.columns), encoding="utf-8")
                self.json.write_text(encode(result["summary"]), encoding="utf-8")
                self.assertIsNone(self.fit(manifest=self.workspace.snapshot()))
