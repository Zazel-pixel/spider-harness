from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mygalia.records import parse_query, select_records
from mygalia.workspace import Workspace


_BASE = {"group_by": ["id"], "rank": [["revision", "int"]]}


class RecordSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)

    def csv(self, value):
        (self.root / "source.csv").write_text(value, encoding="utf-8")
        return "source.csv"

    def records(self, values):
        (self.root / "source.json").write_text(json.dumps(values), encoding="utf-8")
        return "source.json"

    def test_prefilter_before_numeric_rank_with_tied_alternatives_and_oldest(self):
        source = self.csv(
            "id,revision,known_on,status,note\n"
            "X,2,2028-04-04,open,old\n"
            "X,10,2028-04-15,void,one\n"
            "Y,1,2028-04-15,open,only\n"
            "X,11,2028-04-16,open,future\n"
            "X,10,2028-04-15,void,one\n"
            "X,10,2028-04-15,open,different\n"
        )
        earlier = select_records(self.workspace, source, {
            **_BASE, "pre": [["known_on", "le", "date", "2028-04-15"]], "min": [["known_on", "date"]],
        })
        self.assertEqual(earlier["rows_after_pre"], [6, 5])
        selected = earlier["groups"][0]
        self.assertEqual((selected["key"], selected["rank"], selected["min"]), (["X"], [10], {"known_on": "2028-04-04"}))
        self.assertEqual([item["source_rows"] for item in selected["winners"]], [[2, 5], [6]])
        self.assertEqual([item["values"]["status"] for item in selected["winners"]], ["void", "open"])
        latest = select_records(self.workspace, source, _BASE)
        self.assertEqual(latest["groups"][0]["rank"], [11])
        self.assertEqual(latest["groups"][0]["winners"][0]["source_rows"], [4])

    def test_json_multi_column_rank_and_scope_counts_remain_explicit(self):
        source = self.records([
            {"id": "N", "revision": 99, "effective": "2028-02-29", "known": "2028-02-28", "flags": [False]},
            {"id": "N", "revision": 2, "effective": "2028-03-01", "known": "2028-03-01", "flags": [True, "stored"]},
            {"id": "N", "revision": 10, "effective": "2028-03-01", "known": "2028-04-16", "flags": []},
            {"id": "M", "revision": 1, "effective": "2028-04-29", "known": "2028-04-14", "flags": []},
        ])
        report = select_records(self.workspace, source, {
            "group_by": ["id"], "rank": [["effective", "date"], ["revision", "int"]],
            "pre": [["known", "le", "date", "2028-04-15"], ["effective", "le", "date", "2028-04-01"]],
        })
        self.assertEqual(report["rows_after_pre"], [4, 3, 2])
        self.assertEqual(report["groups"][0]["rank"], ["2028-03-01", 2])
        self.assertEqual(report["groups"][0]["winners"][0]["values"]["flags"], [True, "stored"])

    def test_timestamp_offsets_compare_instants_and_keep_raw_variants(self):
        source = self.csv(
            "id,permission,revision,instant\n"
            "A,pay,2,2028-04-15T09:00:00+02:00\n"
            "A,pay,2,2028-04-15T02:00:00-05:00\n"
            "A,pay,3,2028-04-15T02:05:00-05:00\n"
            "A,read,1,2028-04-14T23:59:59-07:00\n"
        )
        report = select_records(self.workspace, source, {
            "group_by": ["id", "permission"], "rank": [["instant", "timestamp"], ["revision", "int"]],
            "pre": [["instant", "le", "timestamp", "2028-04-15T07:00:00Z"]],
        })
        pay, read = report["groups"]
        self.assertEqual(report["rows_after_pre"], [4, 3])
        self.assertEqual(pay["rank"], ["2028-04-15T07:00:00Z", 2])
        self.assertEqual([item["values"]["instant"][-6:] for item in pay["winners"]], ["+02:00", "-05:00"])
        self.assertEqual(read["rank"], ["2028-04-15T06:59:59Z", 1])

    def test_pagination_never_clips_a_tied_group(self):
        source = self.records([
            {"id": "A", "revision": 1, "note": "a" * 4100},
            {"id": "B", "revision": 1, "note": "b" * 4100},
        ])
        first = select_records(self.workspace, source, _BASE)
        self.assertEqual(first["groups_total"], 2)
        self.assertEqual([group["key"] for group in first["groups"]], [["A"]])
        self.assertEqual(first["next_offset"], 1)
        second = select_records(self.workspace, source, {**_BASE, "offset": first["next_offset"]})
        self.assertEqual([group["key"] for group in second["groups"]], [["B"]])
        self.assertIsNone(second["next_offset"])
        tied = self.records([
            {"id": "T", "revision": 2, "note": "a" * 4100},
            {"id": "T", "revision": 2, "note": "b" * 4100},
        ])
        with self.assertRaisesRegex(ValueError, "group exceeds"):
            select_records(self.workspace, tied, _BASE)

    def test_typed_values_reject_invalid_dates_ranks_and_unzoned_timestamps(self):
        for value, kind in ((True, "int"), ("1.5", "int"), ("2027-02-29", "date"),
                            ("2028-04-15T08:00:00", "timestamp"), ("2028-04-15T08:00:00+02:99", "timestamp")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, f"Invalid {kind}"):
                select_records(self.workspace, self.records([{"id": "X", "revision": value}]),
                               {**_BASE, "rank": [["revision", kind]]})

    def test_malformed_tabular_inputs_and_bounds_fail_explicitly(self):
        for data, message in (("id,id\nA,B\n", "distinct"), ("id,revision\nA\n", "header width"),
                              ("id,revision\n" + "A,1\n" * 513, "512 rows"),
                              ("id,revision\nA,1," + "x" * (64 * 1024), "64 KiB")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                select_records(self.workspace, self.csv(data), _BASE)
        duplicate = self.root / "bad.json"
        duplicate.write_text('[{"id":"A","revision":1,"revision":2}]')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            select_records(self.workspace, "bad.json", _BASE)
        with self.assertRaisesRegex(ValueError, "scalars"):
            select_records(self.workspace, self.records([{"id": "A", "revision": 1, "nested": {"x": 1}}]), _BASE)
        with self.assertRaisesRegex(ValueError, "absent"):
            select_records(self.workspace, self.csv("id,other\n"), _BASE)
        with self.assertRaisesRegex(ValueError, "8 KiB"):
            parse_query(" " * (8 * 1024 + 1))

    def test_cli_exec_preserves_source_and_reports_logical_csv_record_positions(self):
        source = self.root / self.csv('id,revision,note\nB,1,"line one\nline two"\nB,1,"line one\nline two"\n')
        before = source.read_bytes()
        alias = self.root / "alias.csv"
        alias.symlink_to(source)
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            select_records(self.workspace, "alias.csv", _BASE)
        entry = Path(__file__).resolve().parents[1] / "mygalia" / "records_entry.py"
        run = subprocess.run([sys.executable, "-BI", str(entry), "select", source.name, json.dumps(_BASE)],
                             check=True, capture_output=True, text=True, cwd=self.root)
        winner, = json.loads(run.stdout)["groups"][0]["winners"]
        self.assertEqual(winner, {"source_rows": [1, 2], "values": {"id": "B", "revision": "1", "note": "line one\nline two"}})
        self.assertEqual(source.read_bytes(), before)

    def test_cli_preserves_distinct_decimals_and_deduplicates_true_copies(self):
        raw = ('[{"id":"A","revision":4,"amount":9007199254740992.1},'
               '{"id":"A","revision":4,"amount":9007199254740992.2},'
               '{"id":"A","revision":4,"amount":9007199254740992.1}]')
        (self.root / "source.json").write_text(raw, encoding="utf-8")
        entry = Path(__file__).resolve().parents[1] / "mygalia" / "records_entry.py"
        result = subprocess.run([sys.executable, "-BI", str(entry), "select", "source.json", json.dumps(_BASE)],
                                check=True, capture_output=True, text=True, cwd=self.root)
        winners = json.loads(result.stdout, parse_float=Decimal)["groups"][0]["winners"]
        self.assertEqual([item["source_rows"] for item in winners], [[1, 3], [2]])
        self.assertEqual([item["values"]["amount"] for item in winners],
                         [Decimal("9007199254740992.1"), Decimal("9007199254740992.2")])

    def test_declines_files_with_another_hard_link(self):
        source = self.root / self.csv("id,revision\nY,1\n")
        alias = self.root / "linked.csv"
        os.link(source, alias)
        for path in (source, alias):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, "one hard link"):
                select_records(self.workspace, path.name, _BASE)
