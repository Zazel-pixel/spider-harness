import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from mygalia.cocoon import CocoonRedactor
from mygalia.harness import (
    PI_INITIAL_MAP_BYTES, PI_REVISION_RECEIPT_BYTES, pi_partial_repair_receipt, pi_public_reproduction,
    public_probe_packet,
)
from mygalia.public_probe import PublicProbe, PublicProbeResult
from mygalia.sandbox import CommandResult, Sandbox
from mygalia.workspace import Workspace


def reply(reads=None, *, control="accepted", variant="capacity"):
    selectors = [{"path": "app.py", "start": 1}] if reads is None else reads
    return json.dumps({"control": control, "variant": variant, "reads": selectors})


class PublicProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "app.py").write_text("value = 1\n")
        self.sandbox = Mock()
        self.probe = PublicProbe(("python3", "public_probe.py"))

    def run_reply(self, output, *, code=0, timed_out=False):
        self.sandbox.run.return_value = CommandResult(code, output, timed_out)
        return self.probe.run(self.sandbox, self.root)

    def test_runs_read_only_and_returns_exact_selectors_in_order(self):
        (self.root / "helpers.py").write_text("def helper():\n    return 2\n")
        result = self.run_reply(reply([{"path": "helpers.py", "start": 2}, {"path": "app.py", "start": 1}]))
        self.assertEqual(result, PublicProbeResult("accepted", "capacity", (
            {"kind": "read", "path": "helpers.py", "start": 2}, {"kind": "read", "path": "app.py", "start": 1},
        )))
        self.sandbox.run.assert_called_once_with(
            self.root, ["python3", "public_probe.py"], write=False, timeout=6, limit=4000,
        )

    def test_selects_only_one_declared_diagnostic_from_the_assertion_reason(self):
        probe = PublicProbe.from_json(json.dumps({
            "argv": ["python3", "public_probe.py"], "diagnostics": ["event_collision", "capacity"],
        }))
        self.sandbox.run.return_value = CommandResult(0, reply(variant="duplicate"))
        for reason in ("", "an unexpected_capacity mismatch", "expected capacity after event_collision"):
            with self.subTest(reason=reason):
                self.assertIsNone(probe.run(self.sandbox, self.root, assertion=reason))
        self.sandbox.run.assert_not_called()
        result = probe.run(self.sandbox, self.root, assertion="Expected an event_collision rejection for input #")
        self.assertEqual((result.diagnostic, result.variant), ("event_collision", "duplicate"))
        self.sandbox.run.assert_called_once_with(
            self.root, ["python3", "public_probe.py", "event_collision"], write=False, timeout=6, limit=4000,
        )

    def test_parse_rejects_invalid_diagnostic_configuration(self):
        for labels in ({}, [], [7], ["-c"], ["Révision"], ["capacity", "capacity"]):
            with self.subTest(labels=labels):
                with self.assertRaises(ValueError):
                    PublicProbe.from_json(json.dumps({"argv": ["python3"], "diagnostics": labels}))
        with self.assertRaises(ValueError):
            PublicProbe.from_json('{"argv":["python3"],"diagnostics":["a"],"diagnostics":["b"]}')

    def test_edit_before_pi_is_optional_and_strictly_boolean(self):
        argv = ["python3", "public_probe.py"]
        named = {"argv": argv, "diagnostics": ["event_collision"]}
        self.assertTrue(PublicProbe.from_json(json.dumps(argv)).edit_before_pi)
        self.assertTrue(PublicProbe.from_json(json.dumps(named)).edit_before_pi)
        self.assertFalse(PublicProbe.from_json(json.dumps({**named, "edit_before_pi": False})).edit_before_pi)
        for value in (0, "false", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PublicProbe.from_json(json.dumps({**named, "edit_before_pi": value}))

    def test_pi_source_windows_switch_is_strictly_boolean(self):
        named = {"argv": ["python3"], "diagnostics": ["capacity"]}
        self.assertTrue(PublicProbe.from_json(json.dumps(named)).pi_source_windows)
        self.assertFalse(PublicProbe.from_json(json.dumps({**named, "pi_source_windows": False})).pi_source_windows)
        for value in (0, "false", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PublicProbe.from_json(json.dumps({**named, "pi_source_windows": value}))

    def test_companion_diagnostics_select_at_most_two_distinct_declared_labels(self):
        named = {"argv": ["python3"], "diagnostics": ["capacity", "event_collision", "revision_conflict"]}
        self.assertEqual(PublicProbe.from_json(json.dumps(named)).companion_diagnostics, ())
        self.assertEqual(PublicProbe.from_json(json.dumps({**named, "companion_diagnostics": ["capacity"]}))
                         .companion_diagnostics, ("capacity",))
        for value in ("capacity", ["missing"], ["capacity", "capacity"], named["diagnostics"], [[]]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PublicProbe.from_json(json.dumps({**named, "companion_diagnostics": value}))

    def test_revision_receipt_is_opt_in_and_strictly_boolean(self):
        named = {"argv": ["python3"], "diagnostics": ["capacity"]}
        self.assertFalse(PublicProbe.from_json(json.dumps(named)).pi_revision_receipt)
        self.assertTrue(PublicProbe.from_json(json.dumps({**named, "pi_revision_receipt": True})).pi_revision_receipt)
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PublicProbe.from_json(json.dumps({**named, "pi_revision_receipt": value}))

    def test_revision_receipt_omits_large_diff_and_refuses_a_stale_digest(self):
        app = self.root / "app.py"
        original = {"app.py": app.read_bytes()}
        app.write_text(f"value = {'é' * PI_REVISION_RECEIPT_BYTES!r}\n")
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        receipt = pi_partial_repair_receipt(workspace, checked, original, "capacity", None)
        self.assertEqual(receipt, {"changed_paths": ["app.py"], "failed_before": "capacity", "failed_after": None})
        app.write_text("value = 3\n")
        self.assertIsNone(pi_partial_repair_receipt(workspace, checked, original, "capacity", None))

    def test_pi_source_windows_keep_bounded_exact_excerpts_and_all_locations(self):
        (self.root / "large.py").write_text(f"value = {'é' * 400!r}\n")
        (self.root / "helper.py").write_text("def helper():\n    return 'été'\n")
        (self.root / "other.py").write_text("value = 4\n")
        paths = ("large.py", "app.py", "helper.py", "other.py")
        result = PublicProbeResult("accepted", "capacity", tuple(
            {"kind": "read", "path": path, "start": 1} for path in paths
        ), "capacity")
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        hint = pi_public_reproduction(workspace, result, checked)
        self.assertEqual(hint["locations"], [{"path": path, "start": 1} for path in paths])
        self.assertEqual(hint["source_windows"], [
            {"location": 2, "text": "1: value = 1"},
            {"location": 3, "text": "1: def helper():\n2:     return 'été'"},
        ])
        wire = json.dumps({"public_reproduction": hint}, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(wire.encode()), PI_INITIAL_MAP_BYTES)
        self.assertEqual(pi_public_reproduction(workspace, result, checked, include_sources=False),
                         {key: value for key, value in hint.items() if key != "source_windows"})
        (self.root / "helper.py").write_text("def helper():\n    return 3\n")
        self.assertIsNone(pi_public_reproduction(workspace, result, checked))

    def test_rejects_process_failures_without_salvaging_the_output(self):
        self.assertIsNone(self.run_reply(reply(), code=1))
        self.assertIsNone(self.run_reply(reply(), timed_out=True))
        self.assertIsNone(self.run_reply("[output truncated]\n" + reply()))
        self.assertIsNone(self.run_reply(" " * 4000 + reply()))
        self.sandbox.run.side_effect = OSError("read-only sandbox unavailable")
        self.assertIsNone(self.probe.run(self.sandbox, self.root))

    def test_stock_probe_distinguishes_stale_event_on_second_replay(self):
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        suite = Path(__file__).resolve().parents[1] / "fixtures" / "challenge-suite-01"
        root = copytree(suite / "tasks" / "stock-reservation-events" / "workspace", self.root / "stock")
        workspace = Workspace(root)
        workspace.edit("stock_reservations/service.py", "replay(self._state, events)",
                       "replay(self._state.copy(), events)")
        workspace.edit("stock_reservations/closing.py", "    return previous.close(event)",
                       '    if event.action == "fulfill":\n        stock[previous.location] -= previous.quantity\n'
                       "    return previous.close(event)")
        argv = ("/usr/bin/python3", "-BI", "-c")
        guard = (*argv, (suite / "probes" / "stock_reservation_review_check.py").read_text())
        probe_argv = (*argv, (suite / "probes" / "stock_reservation.py").read_text())
        label = "retry_after_failure"
        before = workspace.snapshot()
        self.assertEqual(sandbox.run(root, list(guard), write=False, timeout=6).code, 0)
        self.assertEqual(sandbox.run(root, [*probe_argv, label], write=False, timeout=6), CommandResult(1, ""))
        self.assertEqual(workspace.snapshot(), before)

        history = "stock_reservations/history.py"
        workspace.edit(history, "    return event.event_id in history",
                       '    if any(prior.action == "fulfill" and prior.reservation == event.reservation\n'
                       "           and prior.revision > event.revision for prior in history.values()):\n"
                       "        return False\n"
                       "    return event.event_id in history")
        mutant = workspace.snapshot()
        failure = sandbox.run(root, list(guard), write=False, timeout=6)
        self.assertEqual(failure.code, 1)
        self.assertTrue(failure.output.rstrip().endswith(f"AssertionError: {label}"), failure.output)
        result = PublicProbe(probe_argv, (label,)).run(sandbox, root, assertion=label)
        self.assertIsNotNone(result)
        self.assertEqual((result.diagnostic, result.control, result.variant), (label, "committed", "replay_reports_stale"))
        self.assertIn({"kind": "read", "path": history, "start": 1}, result.items)
        self.assertLessEqual(len(result.items), 4)
        self.assertEqual(workspace.snapshot(), mutant)

    def test_stock_edge_probes_use_public_calibrations_and_masked_windows(self):
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        fixtures = Path(__file__).resolve().parents[1] / "fixtures"
        out = self.root / "stock-review"
        prepared = subprocess.run([sys.executable, "-B", str(fixtures / "stock-review-01" / "prepare.py"),
                                   "--out", str(out)], capture_output=True, text=True, timeout=40)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        source = (fixtures / "challenge-suite-01" / "probes" / "stock_reservation.py").read_text()
        argv = ("/usr/bin/python3", "-BI", "-c", source)
        diagnostics = ("zero_stock_row", "closed_stale_collision")
        probe = PublicProbe(argv, diagnostics)
        expectations = {"A": ("zero_stock_row", "zero_row_missing", "closing.py", "close_reservation"),
                        "D": ("closed_stale_collision", "collision_reported_duplicate", "engine.py", "apply_event")}
        private_contact = "review-contact@example.org"
        for case in "ABCD":
            with self.subTest(case=case):
                root = out / "snapshots" / case
                workspace = Workspace(root)
                expected_label, variant, filename, function = expectations.get(case, (None, None, None, None))
                if filename is not None:
                    path = root / "stock_reservations" / filename
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(f"\n# Contact: {private_contact}\n")
                before = workspace.snapshot()
                for label in diagnostics:
                    raw = sandbox.run(root, [*argv, label], write=False, timeout=6)
                    if label != expected_label:
                        self.assertEqual(raw, CommandResult(1, ""))
                        continue
                    self.assertEqual(raw.code, 0)
                    self.assertNotIn(private_contact, raw.output)
                    self.assertNotIn(str(root), raw.output)
                    payload = json.loads(raw.output)
                    self.assertEqual(set(payload), {"control", "variant", "reads"})
                    evidence = probe.run(sandbox, root, assertion=label)
                    self.assertIsNotNone(evidence)
                    self.assertEqual((evidence.diagnostic, evidence.variant, len(evidence.items)), (label, variant, 4))
                    for read in evidence.items:
                        self.assertTrue(read["path"].startswith("stock_reservations/"))
                        self.assertIn(read["path"], before)
                        line = (root / read["path"]).read_text().splitlines()[read["start"] - 1]
                        if read["path"].endswith("/" + filename):
                            self.assertTrue(line.startswith(f"def {function}("), line)
                    self.assertIn(f"stock_reservations/{filename}", {read["path"] for read in evidence.items})
                    masker = CocoonRedactor()
                    fitted = public_probe_packet(workspace, evidence, "Preserve the public stock contract.",
                                                 before, before, 4, 8000, masker)
                    self.assertIsNotNone(fitted)
                    outgoing, _, count = fitted
                    self.assertEqual(count, 4)
                    self.assertNotIn(private_contact, outgoing)
                    restored = masker.restore(json.loads(outgoing))
                    self.assertIn(private_contact, restored["observation"])
                self.assertEqual(workspace.snapshot(), before)

    def test_rejects_empty_ambiguous_or_malformed_payloads(self):
        for output in ("", "{}", "[]", reply() + "\n" + reply(), reply(control="capacity"),
                       reply(control="Accepted"), reply(variant="a" * 41), reply(variant="défaut"),
                       reply().replace('"reads":', '"extra": 1, "reads":'),
                       reply().replace('"variant":', '"variant": "other", "variant":'),
                       reply().replace('"start":', '"start": 2, "start":')):
            with self.subTest(output=output):
                self.assertIsNone(self.run_reply(output))

    def test_rejects_invalid_selectors_as_a_whole(self):
        valid = {"path": "app.py", "start": 1}
        (self.root / "alias.py").symlink_to(self.root / "app.py")
        for selectors in ([], [valid] * 2, [{"path": "app.py", "start": start} for start in range(1, 6)],
                          *([valid, {"path": path, "start": 1}] for path in (
                              "./app.py", "../app.py", "/work/app.py", "a/../app.py", "alias.py",
                              ".env", "tests/app.py", "one\ntwo.py",
                          )),
                          *([valid, {"path": "other.py", "start": start}] for start in (True, 0, -1, 1.5, "1")),
                          [valid, {**valid, "kind": "read"}]):
            with self.subTest(selectors=selectors):
                self.assertIsNone(self.run_reply(reply(selectors)))
