import io
import json
from pathlib import Path
import resource
import sys
import unittest
from unittest.mock import Mock, patch

from mygalia import records_runtime as runtime
from mygalia.sandbox import CommandResult, Sandbox


_PROGRAM = """from datetime import date as day
from decimal import Decimal, ROUND_HALF_UP
from collections import Counter

def summarize(data):
    rows = []
    counts = Counter()
    for (name,), entries in sorted(group(data, 'customer').items()):
        winners = latest(entries, lambda row: int(row['revision']))
        row = winners[0]
        cents = int((Decimal(row['amount']) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        signed = round_ratio(cents, 2)
        age = (day.fromisoformat('2028-04-15') - day.fromisoformat(row['date'])).days
        rows.append({'customer': name, 'cents': signed, 'age': age})
        counts.update([name])
    return {'rows': rows, 'summary': dict(counts)}

result = summarize(inputs['records.csv'])
"""
_INPUTS = {
    "records.csv": [
        {"customer": "B", "revision": "1", "amount": "5.12", "date": "2028-04-12"},
        {"customer": "A", "revision": "2", "amount": "-1.235", "date": "2028-04-14"},
        {"customer": "A", "revision": "1", "amount": "99.99", "date": "2028-04-11"},
        {"customer": "B", "revision": "1", "amount": "5.12", "date": "2028-04-12"},
    ],
}
_RESULT = {
    "rows": [{"customer": "A", "cents": -62, "age": 1}, {"customer": "B", "cents": 256, "age": 3}],
    "summary": {"A": 1, "B": 1},
}


class RecordsRuntimeTests(unittest.TestCase):
    def run_child(self, source, inputs, **options):
        wire = io.BytesIO(json.dumps({"program": source, "inputs": inputs, **options}).encode())
        output = io.StringIO()
        with patch.object(sys, "stdin", io.TextIOWrapper(wire)), patch.object(sys, "stdout", output), \
                patch.object(runtime, "_set_limits"):
            runtime._main()
        return output.getvalue()

    def test_helpers_transform_complete_tables(self):
        output = self.run_child(_PROGRAM, _INPUTS)
        self.assertEqual(json.loads(output), _RESULT)
        self.assertTrue(output.endswith("\n"))

    def test_workbook_envelope_accepts_only_groups_and_keeps_records_compatibility(self):
        workbook = "result = {'groups': [{'sheet': 'Totals', 'start': 'B2', 'rows': [[len(inputs['x'])]]}]}"
        output = self.run_child(workbook, {"x": [{"A": 1}, {"A": 2}]}, result_kind="workbook")
        self.assertEqual(json.loads(output), {"groups": [{"sheet": "Totals", "start": "B2", "rows": [[2]]}]})
        with self.assertRaisesRegex(ValueError, "groups as a list"):
            self.run_child(_PROGRAM, _INPUTS, result_kind="workbook")
        with self.assertRaisesRegex(ValueError, "rows as a list"):
            self.run_child(workbook, {"x": []})

    def test_workbook_imports_are_limited_to_pure_in_memory_helpers(self):
        source = ("import json as codec, datetime\n"
                  "from io import StringIO\n"
                  "cutoff = datetime.date.fromisoformat('2028-04-15')\n"
                  "value = codec.loads(codec.dumps(inputs['x']))[0]['name'].zfill(2)\n"
                  "result = {'groups': [{'rows': [[cutoff.day, value]]}]}\n")
        output = self.run_child(source, {"x": [{"name": "7"}]}, result_kind="workbook")
        self.assertEqual(json.loads(output), {"groups": [{"rows": [[15, "07"]]}]})
        with self.assertRaises(ValueError):
            self.run_child(source, {"x": []})
        for bad in ("import os", "import json as inputs", "from io import open"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_child(bad + "\nresult = {'groups': []}", {}, result_kind="workbook")

    def test_records_supports_grouped_imports_and_normalizes_text_in_memory(self):
        source = """import collections as grouping, datetime as dt, decimal
from decimal import (Decimal as Money, ROUND_HALF_UP as nearest)

totals = grouping.defaultdict(int)
for row in inputs['amounts']:
    revision = row['revision'].rstrip()
    if revision.isdigit():
        day = dt.date.fromisoformat(row['date']).day
        amount = decimal.Decimal(row['amount']).quantize(Money('0.01'), rounding=nearest)
        totals[str(day)] += int(amount * 100)
result = {'rows': [], 'summary': dict(totals)}
"""
        rows = [
            {"revision": "7  ", "date": "2028-04-15", "amount": "2.505"},
            {"revision": "8\t", "date": "2028-04-15", "amount": "1.001"},
            {"revision": "none", "date": "unavailable", "amount": "unavailable"},
        ]
        output = self.run_child(source, {"amounts": rows})
        self.assertEqual(json.loads(output), {"rows": [], "summary": {"15": 351}})
        _, preloaded = runtime._prepare_program("import datetime as dt\npass")
        self.assertIs(type(preloaded["dt"]), runtime.SimpleNamespace)
        self.assertEqual(set(vars(preloaded["dt"])), {"date", "datetime", "timedelta", "timezone"})

    def test_records_imports_expose_only_explicit_names_at_the_top_level(self):
        for source in (
            "import collections, os", "import csv", "import io", "import json", "import collections.abc",
            "from .datetime import date", "from datetime import *", "from collections import abc",
            "import datetime as inputs", "import decimal as result", "import datetime as __alias",
            "x = 0\nimport datetime", "if True:\n    import datetime",
            "import collections\nx = collections.__dict__", "import datetime\ndatetime.date = 0",
            "import decimal\nx = decimal.getcontext()", "import collections\nx = collections.read()",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                runtime._prepare_program(source)
        with self.assertRaisesRegex(ValueError, "Records import unavailable: email$"):
            runtime._prepare_program("from email.message import EmailMessage")
        with self.assertRaisesRegex(ValueError, "A records helper module is unavailable$"):
            runtime._prepare_program("import private_vendor_alias")

    def test_records_grouped_imports_count_toward_the_ast_budget(self):
        source = "import collections, datetime, decimal\npass"
        with patch.object(runtime, "_AST_NODES", 5):
            with self.assertRaisesRegex(ValueError, "syntax budget"):
                runtime._prepare_program(source)
            runtime._prepare_program(source, workbook=True)

    def test_workbook_data_conversion_can_catch_named_exceptions_without_bindings(self):
        source = """def to_integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None

result = {'groups': [to_integer(value) for value in inputs['amounts']]}
"""
        output = self.run_child(source, {"amounts": ["15", "heading", None]}, result_kind="workbook")
        self.assertEqual(json.loads(output), {"groups": [15, None, None]})
        with self.assertRaisesRegex(ValueError, "Unavailable records syntax: Try"):
            self.run_child(source, {"amounts": ["15"]})
        for handler in ("except:", "except BaseException:", "except ValueError as error:",
                        "except factory():"):
            with self.subTest(handler=handler), self.assertRaisesRegex(ValueError, "without bindings"):
                runtime._prepare_program(f"try:\n    x = 1\n{handler}\n    x = 0", workbook=True)

    def test_exact_record_duplicates_include_arrays_and_keep_distinct_json_types(self):
        rows = [{"id": "A", "rules": ["fee", "limit"], "value": True},
                {"rules": ["fee", "limit"], "value": True, "id": "A"},
                {"id": "A", "rules": ["fee", "limit"], "value": 1}]
        program = "result = {'rows': unique(inputs['table']), 'summary': {}}"
        result = json.loads(self.run_child(program, {"table": rows}))
        self.assertEqual(result["rows"], [rows[0], rows[2]])
        self.assertIs(result["rows"][0]["value"], True)
        self.assertIs(type(result["rows"][1]["value"]), int)

    def test_latest_as_of_filters_before_ranking_and_preserves_distinct_ties(self):
        first = {"zone": "south", "id": "A", "known": "2028-04-15", "rev": "10", "details": [True]}
        tied = first | {"details": [1]}
        second = {"zone": "south", "id": "B", "known": "2028-04-14", "rev": "3", "details": []}
        stale = first | {"known": "2028-04-14", "rev": "2"}
        future = {"zone": "south", "id": "A", "known": "2028-04-16"}
        rows = [stale, second, first, future, dict(reversed(list(first.items()))), tied]
        before = json.dumps(rows)
        winners = runtime.latest_as_of(rows, ("zone", "id"), "known", "2028-04-15",
                                       lambda row: int(row["rev"]))
        self.assertEqual(list(winners), [("south", "A"), ("south", "B")])
        self.assertEqual(winners[("south", "A")], [first, tied])
        self.assertIs(winners[("south", "A")][0]["details"][0], True)
        self.assertIs(type(winners[("south", "A")][1]["details"][0]), int)
        self.assertEqual(winners[("south", "B")], [second])
        self.assertEqual(json.dumps(rows), before)

    def test_latest_as_of_compares_timestamps_by_instant_and_keeps_cutoff_inclusive(self):
        rows = [{"id": "A", "known": "2028-07-07T01:00+01:00", "rev": 2},
                {"id": "A", "known": "2028-07-06T23:59-01:00", "rev": 5},
                {"id": "A", "known": "2028-07-06T23:59:59.999999Z", "rev": 1},
                {"id": "A", "known": "2028-07-07T00:00:00.000001Z", "rev": 4}]
        winners = runtime.latest_as_of(rows, ["id"], "known", "2028-07-07T00:00:00Z", lambda row: row["rev"])
        self.assertEqual(winners, {("A",): [rows[0]]})
        clocks = [{"id": "A", "known": "11:30", "rev": 1}, {"id": "A", "known": "11:31", "rev": 2}]
        self.assertEqual(runtime.latest_as_of(clocks, ["id"], "known", "11:30", lambda row: row["rev"]),
                         {("A",): [clocks[0]]})
        indexes = [{"id": "A", "known": 10, "rev": 1}, {"id": "A", "known": 11, "rev": 2}]
        self.assertEqual(runtime.latest_as_of(indexes, ["id"], "known", 10, lambda row: row["rev"]),
                         {("A",): [indexes[0]]})

    def test_latest_as_of_rejects_mixed_invalid_or_unbounded_inputs(self):
        cutoff = "2028-07-07T00:00:00Z"
        for bad in ("2028-07-07", "12:00", "2028-07-07T00:00:00", "2028-07-07T00:00:00+01:60", True):
            with self.subTest(bad=bad), self.assertRaises(runtime._ProgramError):
                runtime.latest_as_of([{"id": "A", "known": bad}], ["id"], "known", cutoff, lambda row: 1)
        with patch.object(runtime, "_HELPER_ITEMS", 1), self.assertRaisesRegex(ValueError, "bounded"):
            runtime.latest_as_of([{}, {}], ["id"], "known", 0, lambda row: 1)

    def test_allocate_integer_honors_each_cap_order_zero_grants_and_remainder(self):
        caps = [0, 5, 3, 7]
        self.assertEqual(runtime.allocate_integer(6, caps), ([0, 5, 1, 0], 0))
        self.assertEqual(caps, [0, 5, 3, 7])
        self.assertEqual(runtime.allocate_integer(8, (2, 3)), ([2, 3], 3))
        self.assertEqual(runtime.allocate_integer(8, []), ([], 8))
        self.assertEqual(runtime.allocate_integer(0, [0, 5]), ([0, 0], 0))
        for total, capacities in ((-1, []), (True, []), (0, [-1]), (0, [False]), (1, [1.0])):
            with self.subTest(total=total, capacities=capacities), self.assertRaises(runtime._ProgramError):
                runtime.allocate_integer(total, capacities)
        with patch.object(runtime, "_HELPER_ITEMS", 1), self.assertRaisesRegex(ValueError, "bounded"):
            runtime.allocate_integer(0, [0, 0])

    def test_revision_and_allocation_helpers_are_available_only_for_records(self):
        source = """groups = latest_as_of(inputs['rows'], ['id'], 'known', 1, lambda row: row['rev'])
ordered = [matches[0]['demand'] for matches in groups.values() if len(matches) == 1]
grants, remainder = allocate_integer(3, ordered)
result = {'rows': grants, 'summary': {'remainder': remainder}}
"""
        rows = [{"id": "A", "known": 1, "rev": 1, "demand": 2},
                {"id": "B", "known": 1, "rev": 1, "demand": 4},
                {"id": "B", "known": 2, "rev": 2, "demand": 8}]
        self.assertEqual(json.loads(self.run_child(source, {"rows": rows})), {"rows": [2, 1], "summary": {"remainder": 0}})
        for name in ("latest_as_of", "allocate_integer"):
            with self.subTest(name=name), self.assertRaises(NameError):
                self.run_child(f"result = {{'groups': [{name}]}}", {}, result_kind="workbook")

    def test_adapter_mounts_a_single_runner_in_a_new_read_only_workspace(self):
        def capture(root, command, **options):
            self.assertEqual(list(root.iterdir()), [])
            self.assertFalse(options["write"])
            self.assertEqual(options["mounts"], ((Path(runtime.__file__).resolve(), runtime._RUNNER),))
            self.assertEqual(command[-3:], ["/usr/bin/python3", "-BSP", runtime._RUNNER])
            self.assertEqual(options["timeout"], runtime._WALL_SECONDS)
            self.assertEqual(options["limit"], runtime._RESULT_BYTES + 1)
            self.assertEqual(json.loads(options["input_text"]), {"program": _PROGRAM, "inputs": _INPUTS})
            return CommandResult(124, "Timed out", timed_out=True)

        sandbox = Mock()
        sandbox.run.side_effect = capture
        result = runtime.run_records_program(sandbox, _PROGRAM, _INPUTS)
        self.assertEqual(result, CommandResult(124, "Timed out", timed_out=True))
        root = sandbox.run.call_args.args[0]
        self.assertFalse(root.exists())

    def test_adapter_rejects_input_before_opening_a_sandbox(self):
        sandbox = Mock()
        for source, inputs in (
            ("", _INPUTS), (" " * 12_000 + "x", _INPUTS), (_PROGRAM, {"bad": 1}),
            (_PROGRAM, {"source": [{"huge": "x" * 65_536}]}),
            (_PROGRAM, {"source": [{"number": float("inf")}]}),
        ):
            with self.subTest(source_size=len(source), input_names=list(inputs)):
                self.assertEqual(runtime.run_records_program(sandbox, source, inputs).code, 2)
        sandbox.run.assert_not_called()

    def test_program_syntax_is_an_allowlist(self):
        for source in (
            "import math", "from fractions import Fraction", "from decimal import Decimal as inputs",
            "if True:\n    from decimal import Decimal", "x = dict.__doc__", "x = (1).bit_count()",
            "class Record:\n    pass", "while False:\n    pass", "x = 0\nfrom datetime import date",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                runtime._prepare_program(source)
        with self.assertRaisesRegex(ValueError, "syntax budget"):
            runtime._prepare_program("x = 0\n" * 1_500)
        with self.assertRaisesRegex(ValueError, "Records name unavailable: unknown"):
            self.run_child("result = lookup_unknown('sample')", {})

    def test_records_next_selects_optional_matches_without_expanding_workbook_builtins(self):
        source = """first = next((row['id'] for row in inputs['events'] if row['accepted']), None)
missing = next((row['id'] for row in inputs['events'] if row['id'] == 'D'), 'none')
result = {'rows': [], 'summary': {'first': first, 'missing': missing}}
"""
        events = [{"id": "A", "accepted": False}, {"id": "B", "accepted": True}, {"id": "C", "accepted": True}]
        self.assertEqual(json.loads(self.run_child(source, {"events": events})), {
            "rows": [], "summary": {"first": "B", "missing": "none"},
        })
        with self.assertRaises(NameError):
            self.run_child("result = {'groups': [next((x for x in []), None)]}", {}, result_kind="workbook")

    def test_records_name_diagnostics_are_closed_and_preserve_workbook_errors(self):
        secret_name = "fixture_contact_name"
        cases = (
            ("result = float('0.25')", "float", 1),
            ("result = filter(None, [])", "filter", 1),
            ("result = re", "re", 1),
            ("result = local_inputs['events']", "local_inputs", 1),
            (f"result = {secret_name}", "unknown", 1),
            ("def pending():\n    value = value + 1\n    return value\nresult = pending()", "unbound_local", 2),
        )
        for source, code, line in cases:
            with self.subTest(code=code), self.assertRaises(runtime._ProgramError) as failure:
                self.run_child(source, {})
            self.assertIn(code, runtime.RECORDS_NAME_HINTS)
            self.assertEqual(str(failure.exception), f"Records name unavailable: {code} at line {line}")
            self.assertNotIn(secret_name, str(failure.exception))
        with self.assertRaises(UnboundLocalError):
            self.run_child(cases[-1][0], {}, result_kind="workbook")

    def test_records_type_error_reports_only_the_innermost_program_line(self):
        source = "def derive(row):\n    return row['amount'] + 10\nresult = derive(inputs['source'][0])"
        inputs = {"source": [{"amount": "private-amount-1"}]}
        with self.assertRaises(runtime._ProgramError) as failure:
            self.run_child(source, inputs)
        self.assertEqual(str(failure.exception), "Records program failed (TypeError) at line 2")
        with self.assertRaises(TypeError):
            self.run_child(source, inputs, result_kind="workbook")

    def test_records_value_error_reports_the_line_without_the_bad_value(self):
        source = "row = inputs['source'][0]\nresult = int(row['amount'])"
        with self.assertRaises(runtime._ProgramError) as failure:
            self.run_child(source, {"source": [{"amount": "private-amount-1"}]})
        self.assertEqual(str(failure.exception), "Records program failed (ValueError) at line 2")

    def test_records_only_names_known_unavailable_attributes(self):
        for expression, message in (
            ("'subject: draft'.partition(':')", "Records attribute unavailable: partition at line 1"),
            ("'subject: draft'.private_workspace_attribute()", "A records attribute is unavailable"),
        ):
            with self.subTest(expression=expression), self.assertRaises(runtime._ProgramError) as failure:
                self.run_child("result = " + expression, {})
            self.assertEqual(str(failure.exception), message)

    def test_records_accepts_bounded_literal_numeric_f_strings(self):
        source = """amount = Decimal('1.239').quantize(Decimal('0.01'))
result = {'rows': [{'label': f"EUR {amount}"}], 'summary': {}}
"""
        output = self.run_child(source, {})
        self.assertEqual(json.loads(output)["rows"], [{"label": "EUR 1.24"}])
        for expression in ("f'{1!r}'", "f'{1:1000d}'", "f'{1:{2}d}'"):
            with self.subTest(expression=expression), self.assertRaisesRegex(ValueError, "plain f-string"):
                runtime._prepare_program(expression)
        source = """cents = 123456
amount = Decimal(cents) / 100
result = {'rows': [], 'summary': {'amount': f'{amount:,.2f}', 'digits': f'{cents % 100:02d}'}}
"""
        output = self.run_child(source, {})
        self.assertEqual(json.loads(output)["summary"], {"amount": "1,234.56", "digits": "56"})
        with self.assertRaisesRegex(ValueError, "plain f-string"):
            runtime._prepare_program("x = f'{1:02d}'", workbook=True)

    def test_result_shape_and_size_are_checked(self):
        for source, problem in (
            ("rows = []", "Records result variable is missing"),
            ("result = {}", "rows as a list"),
            ("result = {'rows': {}, 'summary': {}}", "Records result rows must be a list"),
            ("result = {'rows': [], 'summary': []}", "Records result summary must be an object"),
            ("result = {'rows': ['x' * 65536], 'summary': {}}", "exceeds 64 KiB"),
        ):
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, problem):
                self.run_child(source, {})

    def test_resource_caps_are_applied_before_execution(self):
        with patch.object(resource, "setrlimit") as limits:
            runtime._set_limits()
        declared = dict((call.args[0], call.args[1]) for call in limits.call_args_list)
        self.assertEqual(declared[resource.RLIMIT_AS], (256 * 1024 * 1024,) * 2)
        self.assertEqual(declared[resource.RLIMIT_CPU], (3, 4))
        self.assertEqual(declared[resource.RLIMIT_FSIZE], (runtime._RESULT_BYTES + 1,) * 2)
        self.assertEqual(declared[resource.RLIMIT_NOFILE], (24, 24))
        self.assertEqual(declared[resource.RLIMIT_CORE], (0, 0))

    def test_bubblewrap_smoke_when_namespaces_are_available(self):
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        execution = runtime.run_records_program(sandbox, _PROGRAM, _INPUTS)
        self.assertEqual(execution.code, 0, execution.output)
        self.assertEqual(json.loads(execution.output), _RESULT)
        workbook = runtime.run_records_program(sandbox, "result = {'groups': []}", {}, result_kind="workbook")
        self.assertEqual(workbook.code, 0, workbook.output)
        self.assertEqual(json.loads(workbook.output), {"groups": []})


if __name__ == "__main__":
    unittest.main()
