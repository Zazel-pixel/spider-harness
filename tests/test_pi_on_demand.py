from contextlib import nullcontext
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from mygalia.harness import Harness, Verification, pi_repair_startup
from mygalia.models import Frontier, ModelError, Usage
from mygalia.pi import AnthropicPiBridge, PI_REMOTE_INPUT, PiRunner, _PiContractReads, _PiRevisionChecks
from mygalia.pi_entry import READ_COUNT_LIMIT, RecentNativeReads
from mygalia.public_probe import PublicProbe
from mygalia.sandbox import CommandResult, Sandbox
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


MODEL = "claude-haiku-5-5"
CALL_ID = "toolu_gamma_offline_dispatch"
INSTRUCTION = "Update the synthetic version constant in app.py."


def anthropic_reply(index, *, tool=None):
    message = {"type": "message", "role": "assistant", "id": f"msg_bench_{index}", "model": MODEL,
               "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": 30, "output_tokens": 1}}
    if tool is not None:
        name, arguments = tool
        content = {"type": "tool_use", "id": CALL_ID if index == 1 else f"toolu_gamma_{index}",
                   "name": name, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
        stop = "tool_use"
    else:
        content = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": "The synthetic version was updated and verified."}
        stop = "end_turn"
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": content},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
         "usage": {"output_tokens": 12}},
        {"type": "message_stop"},
    ]
    return BytesIO("".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                           for event in events).encode())


class PiOnDemandTest(unittest.TestCase):
    def test_native_read_direction_only_reaches_opted_in_repair(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "print('x' * 1400, flush=True); assert False, 'EXPECTED_NATIVE_FIRST_ASSERTION'"),
                                timeout=5)
        first_requests = {}
        for repair, enabled in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(repair=repair, read_handoff=enabled):
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, output_tokens=4096, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=2, timeout=30, pi_bin=launcher, read_handoff=enabled)
                requests = []

                def fake_provider(request, *, timeout):
                    self.assertLessEqual(len(request.data), PI_REMOTE_INPUT)
                    requests.append(json.loads(request.data))
                    tool = ("read", {"path": "context.py", "offset": 2, "limit": 1}) if len(requests) == 1 else None
                    return anthropic_reply(len(requests), tool=tool)

                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    (root / "context.py").write_text("# synthetic file\nANSWER = 42\n")
                    initial = verifier.run(sandbox, root)
                    with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                        if repair:
                            result = runner.repair(root, "Diagnose the synthetic fixture.", verifier, initial, calls=2)
                        else:
                            result = runner.run(root, "Diagnose the synthetic fixture.", verifier, initial)
                self.assertEqual(len(requests), 2)
                first_requests[repair, enabled] = requests[0]
                user_text = json.dumps(requests[0]["messages"])
                self.assertEqual("use the native read tool with offset and limit" in user_text, repair and enabled)
                self.assertEqual("Use bash for shell commands and the independent check." in user_text, repair and enabled)
                self.assertEqual("AssertionError: EXPECTED_NATIVE_FIRST_ASSERTION" in user_text, repair)
                self.assertNotIn("ANSWER = 42", user_text)
                self.assertEqual(getattr(result, "read_selectors", ()),
                                 (("context.py", 2),) if repair and enabled else ())
                self.assertEqual(result.frontier, Usage(calls=2, input=60, output=24).report())
        self.assertEqual(first_requests[False, False], first_requests[False, True])
        self.assertTrue(all(request["tools"] == first_requests[False, False]["tools"] and request["max_tokens"] == 4096
                            for request in first_requests.values()))

    def test_native_repair_applies_its_output_cap_to_the_model_request(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, output_tokens=4096, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=1, timeout=30, pi_bin=launcher)
        verifier = Verification(("/usr/bin/python3", "-BI", "-c", "assert False"), timeout=5)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            initial = verifier.run(sandbox, root)
            with patch("mygalia.pi.HTTP.open", return_value=anthropic_reply(1)) as provider:
                result = runner.repair(root, "Diagnose the synthetic fixture.", verifier, initial,
                                       calls=1, output_tokens=2400)
        provider.assert_called_once()
        request = json.loads(provider.call_args.args[0].data)
        self.assertEqual(request["max_tokens"], 2400)
        self.assertEqual(frontier.output_tokens, 4096)
        self.assertEqual(result.frontier["calls"], 1)

    def test_revision_checks_skip_initial_manual_unstable_and_protected_revisions(self):
        red = CommandResult(1, "independent red")
        green = CommandResult(0, "independent green")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, test = root / "app.py", root / "test_keep.py"
            app.write_text("VERSION = 1\n")
            test.write_text("# protected\n")
            workspace = Workspace(root)
            manual, quick = Mock(return_value=red), Mock()
            checks = _PiRevisionChecks(workspace, workspace.snapshot(), manual, quick)
            self.assertFalse(checks.before_chat(1))

            app.write_text("VERSION = 2\n")
            self.assertEqual(checks.manual(), red)
            self.assertFalse(checks.before_chat(2))
            app.write_text("VERSION = 3\n")
            test.write_text("# rewritten\n")
            self.assertFalse(checks.before_chat(3))
            quick.assert_not_called()
            test.write_text("# protected\n")

            def unstable_check():
                app.write_text("VERSION = 4\n")
                return green

            quick.side_effect = unstable_check
            self.assertFalse(checks.before_chat(4))
            self.assertIsNone(checks.first_automatic_green_after_calls)
            quick.side_effect = None
            quick.return_value = red
            self.assertFalse(checks.before_chat(5))
            app.write_text("VERSION = 3\n")
            self.assertFalse(checks.before_chat(6))
            app.write_text("VERSION = 5\n")
            self.assertFalse(checks.before_chat(7))
            self.assertEqual(quick.call_count, 2)

    def test_native_pi_checks_two_new_revisions_then_hands_off_without_another_call(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=7, timeout=45, pi_bin=launcher, check_after_edit=True)
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 3\\n'"),
                                timeout=9)
        steps = iter((("read", {"path": "app.py"}),
                      ("edit", {"path": "app.py", "edits": [{"oldText": "VERSION = 1", "newText": "VERSION = 2"}]}),
                      ("read", {"path": "app.py"}),
                      ("bash", {"command": "/usr/bin/python3 -BI /pi-entry.py verify"}),
                      ("edit", {"path": "app.py", "edits": [{"oldText": "VERSION = 2", "newText": "VERSION = 3"}]})))
        requests = []

        def fake_provider(request, *, timeout):
            requests.append(json.loads(request.data))
            tool = next(steps, None)
            self.assertIsNotNone(tool, "The automatically verified revision should stop Pi before another call")
            return anthropic_reply(len(requests), tool=tool)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app.py").write_text("VERSION = 1\n")
            (root / "test_keep.py").write_text("# protected\n")
            initial = verifier.run(sandbox, root)
            self.assertEqual(initial.code, 1)
            with (patch("mygalia.pi.HTTP.open", side_effect=fake_provider),
                  patch.object(sandbox, "run", wraps=sandbox.run) as runs):
                result = runner.repair(root, "Change the synthetic version to three.", verifier, initial, calls=7)
            self.assertEqual((root / "app.py").read_text(), "VERSION = 3\n", result.report())
            self.assertEqual((root / "test_keep.py").read_text(), "# protected\n")
        verifier_calls = [(call.kwargs["timeout"], call.kwargs.get("write", False))
                          for call in runs.call_args_list if call.args[1] == list(verifier.argv)]
        self.assertEqual(verifier_calls, [(3, False), (9, False), (3, False), (9, False)])
        self.assertEqual(result.status, "handoff", result.report())
        self.assertEqual(result.verification["code"], 0)
        self.assertEqual(result.frontier, Usage(calls=5, input=150, output=60).report())
        self.assertEqual(result.native_termination["limit_reason"], "oracle_handoff")
        self.assertEqual(result.native_termination["automatic_checks"], 2)
        self.assertEqual(result.native_termination["first_automatic_green_after_calls"], 5)

    def test_native_pi_quick_check_budget_catches_first_green_after_two_red_revisions(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 4\\n'"),
                                timeout=9)
        for limit in (2, 3):
            with self.subTest(automatic_limit=limit), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app = root / "app.py"
                app.write_text("VERSION = 1\n")
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=4, timeout=45, pi_bin=launcher, check_after_edit=True,
                                  automatic_check_limit=limit)
                steps = [("edit", {"path": "app.py", "edits": [
                    {"oldText": f"VERSION = {version}", "newText": f"VERSION = {version + 1}"},
                ]}) for version in (1, 2, 3)]
                if limit == 2:
                    steps.append(("bash", {"command": "/usr/bin/python3 -BI /pi-entry.py verify"}))
                initial = verifier.run(sandbox, root)
                with patch("mygalia.pi.HTTP.open", side_effect=[anthropic_reply(index, tool=tool)
                           for index, tool in enumerate(steps, 1)]) as provider:
                    result = runner.repair(root, "Set the synthetic version to four.", verifier, initial, calls=4)
                self.assertEqual(provider.call_count, len(steps))
                self.assertEqual((result.status, result.verification["code"]), ("handoff", 0), result.report())
                self.assertEqual(app.read_text(), "VERSION = 4\n")
                self.assertEqual(result.frontier, Usage(calls=len(steps), input=30 * len(steps),
                                                       output=12 * len(steps)).report())
                self.assertEqual(result.native_termination["automatic_checks"], limit)
                self.assertEqual(result.native_termination["first_automatic_green_after_calls"],
                                 3 if limit == 3 else None)

    def test_native_pi_hands_off_only_after_primary_and_supplemental_checks_pass(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        public_failure = "Synthetic public cache is stale"
        supplemental = Verification(("/usr/bin/python3", "-BI", "-c",
                                     "from pathlib import Path\n"
                                     "if 'CACHE = 2' not in Path('app.py').read_text():\n"
                                     f"    print({public_failure!r}, flush=True)\n"
                                     "    raise AssertionError('Supplemental check rejected cache')"),
                                    timeout=9)
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert 'VERSION = 2' in Path('app.py').read_text()"),
                                timeout=9, supplemental=supplemental)
        original, partial, expected = ("VERSION = 1\nCACHE = 1\n", "VERSION = 2\nCACHE = 1\n", "VERSION = 2\nCACHE = 2\n")
        version_edit = ("edit", {"path": "app.py", "edits": [{"oldText": "VERSION = 1", "newText": "VERSION = 2"}]})
        cache_edit = ("edit", {"path": "app.py", "edits": [{"oldText": "CACHE = 1", "newText": "CACHE = 2"}]})
        check_tool = ("bash", {"command": "test ! -w test_keep.py && /usr/bin/python3 -BI /pi-entry.py verify"})
        for automatic in (False, True):
            with self.subTest(automatic=automatic), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app = root / "app.py"
                app.write_text(original, encoding="utf-8")
                (root / "test_keep.py").write_text("# preserved\n", encoding="utf-8")
                workspace = Workspace(root)
                before = workspace.snapshot()
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=4, timeout=45, pi_bin=launcher, check_after_edit=automatic)
                workers = Mock()
                workers.run.return_value = WorkerReport("spider", 0, {"files": ["app.py"]}, Usage())
                harness = Harness(sandbox, frontier, workers, max_calls=6, vorace=True, profile="code",
                                  worker_policy="none", pi_repair=runner)
                tools = [version_edit, check_tool, cache_edit]
                if not automatic:
                    tools.append(check_tool)
                native_calls, reviews, checks = [], [], []
                sandbox_run = sandbox.run

                def traced_check(root, argv, **options):
                    result = sandbox_run(root, argv, **options)
                    if tuple(argv) in (verifier.argv, supplemental.argv):
                        checks.append((tuple(argv), app.read_text(), result, options))
                    return result

                def fake_provider(request, *, timeout):
                    payload = json.loads(request.data)
                    if payload.get("stream") is not True:
                        self.assertEqual(app.read_text(), expected)
                        self.assertEqual(len(native_calls), len(tools))
                        reviews.append(payload)
                        return BytesIO(json.dumps({
                            "content": [{"type": "text", "text": '{"action":"finish"}'}],
                            "usage": {"input_tokens": 40, "output_tokens": 8},
                        }).encode())

                    step = len(native_calls)
                    self.assertLess(step, len(tools), "Pi must hand off before another model call")
                    native_calls.append(payload)
                    if step == 2:
                        results = [block for message in payload["messages"] for block in message["content"]
                                   if block["type"] == "tool_result" and block["tool_use_id"] == "toolu_gamma_2"]
                        self.assertEqual(len(results), 1)
                        self.assertTrue(results[0]["is_error"])
                        self.assertIn(public_failure, json.dumps(results[0]))
                        self.assertIn("AssertionError: Supplemental check rejected cache", json.dumps(results[0]))
                        self.assertEqual(app.read_text(), partial)
                    return anthropic_reply(step + 1, tool=tools[step])

                with (patch.object(sandbox, "run", side_effect=traced_check),
                      patch("mygalia.pi.HTTP.open", side_effect=fake_provider)):
                    result = harness.run(root, "Set the synthetic version and cache to two.", verifier)

                self.assertEqual((result.status, result.verification["code"]), ("verified", 0), result.report())
                self.assertEqual(result.changes, ["app.py"])
                self.assertEqual(workspace.snapshot() | {"app.py": before["app.py"]}, before)
                self.assertEqual([turn["phase"] for turn in result.frontier_phases], ["pi_repair", "review"])
                native, review = result.frontier_phases
                self.assertEqual((native["action"], native["calls"], native["check_after"]), ("handoff", len(tools), 0))
                self.assertEqual(native["native_termination"]["limit_reason"], "oracle_handoff")
                if automatic:
                    self.assertEqual(native["native_termination"]["automatic_checks"], 2)
                    self.assertEqual(native["native_termination"]["first_automatic_green_after_calls"], 3)
                self.assertEqual((review["action"], len(reviews)), ("finish", 1))
                self.assertEqual(result.frontier, Usage(calls=len(tools) + 1, input=len(tools) * 30 + 40,
                                                        output=len(tools) * 12 + 8).report())
                for index, (argv, revision, outcome, options) in enumerate(checks):
                    self.assertFalse(options.get("write", False))
                    if argv == supplemental.argv:
                        previous_argv, previous_revision, previous_outcome, previous_options = checks[index - 1]
                        self.assertEqual((previous_argv, previous_revision, previous_outcome.code),
                                         (verifier.argv, revision, 0))
                        self.assertLess(options["timeout"], previous_options["timeout"])
                        self.assertEqual(outcome.code, int(revision != expected))
                red_public = [options["timeout"] for argv, rev, outcome, options in checks
                              if argv == supplemental.argv and rev == partial and outcome.code == 1]
                self.assertEqual(len(red_public), 2 if automatic else 1)
                if automatic:
                    self.assertLessEqual(red_public[0], 3)

    def test_read_handoff_retains_only_recent_completed_text_reads(self):
        reads = RecentNativeReads(("alpha.py", "beta.py", "special.py", "@literal.py", "~/other.py", "file:/tmp/x"))

        def start(ident, path, **arguments):
            reads.observe({"type": "tool_execution_start", "toolName": "read", "toolCallId": ident,
                           "args": {"path": path, **arguments}})

        def end(ident, *, is_error=False, tool="read", body="synthetic source", details=None):
            reads.observe({"type": "tool_execution_end", "toolName": tool, "toolCallId": ident,
                           "isError": is_error, "result": {"content": [{"type": "text", "text": body}],
                                                         "details": details}})

        start("1", "./alpha.py")
        end("1")
        start("2", "/work/beta.py", offset=4)
        end("2")
        start("3", "special.py", offset=2)
        end("3", is_error=True)
        end("unmatched")
        start("4", "../special.py")
        end("4")
        start("5", "/tmp/beta.py")
        end("5")
        start("6", "special.py", offset=True)
        end("6")
        start("7", "test_keep.py")
        end("7")
        start("8", "special.py", limit=0)
        end("8")
        start("9", "special.py")
        end("9", tool="bash")
        start("10", "special.py")
        end("10", details={"truncation": {"firstLineExceedsLimit": True}})
        start("11", "special.py")
        end("11", body="\n\n[Output paged. Use ranges.]", details={"gammaPagedOutput": True})
        for alias in ("@literal.py", "~/other.py", "file:///tmp/x"):
            start("alias", alias)
            end("alias")
        start("duplicate", "special.py", offset=5)
        start("duplicate", "special.py", offset=6)
        end("duplicate")
        end("duplicate")
        self.assertEqual(reads.selectors, [("beta.py", 4), ("alpha.py", 1)])
        start("12", "alpha.py")
        end("12")
        self.assertEqual(reads.selectors, [("alpha.py", 1), ("beta.py", 4)])
        start("13", "special.py", limit=1)
        end("13")
        self.assertEqual(reads.selectors, [("special.py", 1), ("alpha.py", 1)])

    def test_native_read_counters_are_bounded_and_do_not_reveal_data(self):
        reads = RecentNativeReads(("alpha.py",))
        for _ in range(READ_COUNT_LIMIT + 10):
            reads.observe({"type": "tool_execution_start", "toolName": "read", "toolCallId": "id",
                           "args": {"path": "alpha.py", "offset": "0002", "limit": None}})
            reads.observe({"type": "tool_execution_end", "toolName": "read", "toolCallId": "id", "isError": False,
                           "result": {"content": [{"type": "text", "text": "source stays local"}]}})
        self.assertEqual(reads.selectors, [("alpha.py", 2)])
        self.assertEqual(reads.counts, {"read_starts": READ_COUNT_LIMIT, "eligible_read_starts": READ_COUNT_LIMIT,
                                       "successful_text_reads": READ_COUNT_LIMIT})

    def test_private_repair_read_selectors_obey_ablation_and_report_boundary(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=5, usd_cap=Decimal("1"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "context.py").write_text("# source only\n")
            (root / "test_keep.py").write_text("# protected\n")
            (root / "alias.py").symlink_to(root / "context.py")
            for enabled in (False, True):
                with self.subTest(read_handoff=enabled):
                    sandbox = Mock()
                    marker = {"stop_reason": "stop", "summary": "",
                              "read_handoff_counts": {"read_starts": 5, "eligible_read_starts": True,
                                                      "successful_text_reads": 1, "raw": "context.py"},
                              "read_selectors": [["context.py", 1], ["test_keep.py", 1]]}
                    sandbox.run.return_value = CommandResult(0, "GAMMA_PI_RESULT:" + json.dumps(marker))
                    verifier = Mock()
                    initial = CommandResult(1, "initial check still red")
                    verifier.run.return_value = initial
                    runner = PiRunner(sandbox, frontier, calls=4, timeout=30, pi_bin=launcher, read_handoff=enabled)
                    bridge = Mock(usage=Usage(), limit_reason=None, check_calls=0)
                    with patch("mygalia.pi.AnthropicPiBridge", return_value=nullcontext(bridge)):
                        result = runner.repair(root, "Keep the synthetic files.", verifier, initial, calls=4)
                    request = json.loads(sandbox.run.call_args.kwargs["input_text"])
                    self.assertEqual(request.get("read_handoff_paths"), ["context.py"] if enabled else None)
                    self.assertEqual(result.read_selectors, (("context.py", 1),) if enabled else ())
                    self.assertNotIn("read_selectors", result.native_termination)
                    self.assertNotIn("read_selectors", result.report().keys())
                    self.assertNotIn("context.py", json.dumps(result.report()))
                    self.assertNotIn("context.py", repr(result))
                    self.assertEqual(result.native_termination.get("read_handoff_counts"),
                                     {"read_starts": 5, "successful_text_reads": 1} if enabled else None)

    def test_native_pi_hands_off_successful_reads_without_serializing_them(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=8, timeout=45, pi_bin=launcher, read_handoff=True)
        verifier = Verification(("/usr/bin/python3", "-BI", "-c", "assert False"), timeout=5)
        steps = iter(({"path": "old.py"}, {"path": "readings.py", "offset": "2", "limit": "1"},
                      {"path": "/work/latest.py", "offset": None, "limit": None}, {"path": "old.py", "offset": 10},
                      {"path": "test_keep.py"}, {"path": "/tmp/no-fixture.py"}))
        answered = []

        def fake_provider(request, *, timeout):
            body = json.loads(request.data)
            answered.append(body)
            action = next(steps, None)
            return anthropic_reply(len(answered), tool=("read", action) if action else None)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in ("old.py", "readings.py", "latest.py", "test_keep.py"):
                (root / name).write_text("# first\n# private proof body\n")
            initial = verifier.run(sandbox, root)
            with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                result = runner.repair(root, "Read first. Final check still red in this test.", verifier, initial,
                                       calls=8)
            self.assertEqual(result.status, "failed", result.report())
            self.assertEqual(result.verification["code"], 1)

        self.assertEqual(len(answered), 7)
        self.assertEqual(result.read_selectors, (("latest.py", 1), ("readings.py", 2)))
        self.assertEqual(result.native_termination["read_handoff_counts"],
                         {"read_starts": 6, "eligible_read_starts": 4, "successful_text_reads": 4})
        public = json.dumps(result.report())
        for value in ("read_selectors", "latest.py", "readings.py", "test_keep.py", "private proof body"):
            self.assertNotIn(value, public)

    def test_contract_read_telemetry_counts_only_complete_pairs_with_a_visible_anchor(self):
        path, source = "règles.md", "Règle synthétique complète.\n"
        anchor = json.dumps({"cited_documents": {path: source}}, ensure_ascii=False, separators=(",", ":"))
        startup = {"role": "user", "content": [{"type": "text", "text": "Follow the policy.\n" + anchor}]}
        observer = _PiContractReads(anchor, {path: source})

        def exchange(ident, *, read_path=path, result=source, error=False, reply_id=None, tool="read", **read_args):
            return [
                {"role": "assistant", "content": [{"type": "tool_use", "id": ident, "name": tool,
                                                   "input": {"path": read_path, **read_args}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": reply_id or ident,
                                              "content": result, "is_error": error}]},
            ]

        first = exchange("first", read_path=f"./{path}")
        observer.observe([startup, *first])
        self.assertEqual(observer.report(), {
            "packets_with_anchor": 1, "unique_exact_reads": 1, "exact_read_occurrences": 1,
            "exact_read_text_bytes": len(source.encode()),
        })

        weak = (
            exchange("other-path", read_path="other.md"),
            exchange("outside", read_path=f"/tmp/{path}"),
            exchange("offset", offset=2),
            exchange("boolean-offset", offset=True),
            exchange("limit", limit=99),
            exchange("changed", result=source.rstrip()),
            exchange("error", error=True),
            exchange("unmatched", reply_id="different-id"),
            exchange("different-tool", tool="bash"),
        )
        second = exchange("second", read_path=f"/work/{path}", offset=1)
        observer.observe([startup, *first, *(message for pair in weak for message in pair), *second])
        expected = {"packets_with_anchor": 2, "unique_exact_reads": 2, "exact_read_occurrences": 3,
                    "exact_read_text_bytes": 3 * len(source.encode())}
        self.assertEqual(observer.report(), expected)

        summary = {"role": "user", "content": "Compacted task without the complete policy."}
        embedded = {"role": "user", "content": "A quoted example of the startup: " + anchor}
        observer.observe([summary, *first, *exchange("after-compaction")])
        observer.observe([embedded, *exchange("embedded-anchor")])
        self.assertEqual(observer.report(), expected)
        observer.observe([*exchange("anchor-too-late"), startup])
        after = observer.report()
        for field in ("unique_exact_reads", "exact_read_occurrences", "exact_read_text_bytes"):
            self.assertEqual(after[field], expected[field])
        for private in (path, source.strip(), "after-compaction"):
            self.assertNotIn(private, json.dumps(after, ensure_ascii=False))

    def test_native_pi_contract_read_telemetry_preserves_the_provider_exchange(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        contract, uncited = "operator-rules.md", "spare-copy.md"
        source = "Keep the name of the synthetic version constant.\nThe allowed version is 2.\n"
        task = f"Update VERSION from 1 to 2 in app.py, following {contract}."
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 2\\n'"),
                                timeout=5)
        actions = (
            ("read", {"path": f"./{contract}"}),
            ("read", {"path": f"/work/{contract}", "offset": 1}),
            ("read", {"path": contract, "limit": 99}),
            ("read", {"path": uncited}),
            ("edit", {"path": "app.py", "edits": [{"oldText": "VERSION = 1", "newText": "VERSION = 2"}]}),
            ("bash", {"command": "/usr/bin/python3 -BI /pi-entry.py verify"}),
        )
        trials = {}
        for enabled in (False, True):
            with self.subTest(contract_reads=enabled), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                (root / "app.py").write_text("VERSION = 1\n")
                (root / contract).write_text(source)
                (root / uncited).write_text(source)
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=7, timeout=45, pi_bin=launcher,
                                  observe_contract_reads=enabled, observe_context=enabled)
                workers = Mock()
                workers.run.return_value = WorkerReport("spider", 0, {"files": ["app.py"]}, Usage())
                harness = Harness(sandbox, frontier, workers, max_calls=9, vorace=True, profile="code",
                                  worker_policy="none", pi_repair=runner)
                requests, native = [], []

                def fake_provider(request, *, timeout):
                    requests.append(request.data)
                    payload = json.loads(request.data)
                    if payload.get("stream"):
                        index = len(native)
                        native.append(payload)
                        return anthropic_reply(index + 1, tool=actions[index])
                    return BytesIO(json.dumps({
                        "content": [{"type": "text", "text": '{"action":"finish"}'}],
                        "usage": {"input_tokens": 40, "output_tokens": 8},
                    }).encode())

                with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                    report = harness.run(root, task, verifier)
                self.assertEqual((report.status, report.verification["code"]), ("verified", 0), report.report())
                self.assertEqual(report.changes, ["app.py"])
                self.assertEqual((root / contract).read_text(), source)
                self.assertEqual([turn["phase"] for turn in report.frontier_phases], ["pi_repair", "review"])
                self.assertEqual(len(native), len(actions))
                self.assertIn("cited_documents", json.dumps(native[0]["messages"]))
                result_ids = [block["tool_use_id"] for payload in native for message in payload["messages"]
                              if isinstance(message["content"], list)
                              for block in message["content"] if block["type"] == "tool_result"]
                self.assertGreater(result_ids.count(CALL_ID), 1)
                termination = report.frontier_phases[0]["native_termination"]
                counters = termination.get("contract_reads")
                expected = {"packets_with_anchor": 6, "unique_exact_reads": 2, "exact_read_occurrences": 9,
                            "exact_read_text_bytes": 9 * len(source.encode())}
                self.assertEqual(counters, expected if enabled else None)
                context = termination.get("context_trace")
                if enabled:
                    traced = context["measured"]
                    self.assertEqual(context["bridge_rejected"], [])
                    self.assertEqual([row["request_sha256"] for row in traced],
                                     [sha256(body).hexdigest() for body in requests[:len(native)]])
                    self.assertGreater(traced[0]["system_bytes"], 0)
                    self.assertGreater(traced[0]["tools_bytes"], 0)
                    self.assertGreater(traced[0]["message_bytes"], 0)
                    self.assertGreater(traced[-1]["tool_result_content_bytes_by_name"]["read"], 0)
                    self.assertEqual(traced[-1]["tool_result_counts_by_name"]["read"], 4)
                    self.assertGreaterEqual(traced[-1]["repeated_read_path_calls"], 2)
                    self.assertLess(traced[-1]["new_tool_result_content_bytes"], traced[-1]["tool_result_content_bytes"])
                    self.assertEqual(sum(row["input_tokens"] + row["output_tokens"] for row in traced),
                                     report.frontier_phases[0]["tokens"])
                    summary = context["summary"]
                    self.assertEqual(summary["requests"], len(traced))
                    self.assertEqual(summary["bridge_rejections"], 0)
                    self.assertEqual(summary["total_input_tokens"] + summary["total_output_tokens"],
                                     report.frontier_phases[0]["tokens"])
                    self.assertEqual(summary["max_repeated_read_path_calls"], traced[-1]["repeated_read_path_calls"])
                else:
                    self.assertIsNone(context)
                for private in (contract, uncited, CALL_ID, *source.splitlines()):
                    self.assertNotIn(private, json.dumps(termination))
                trials[enabled] = (requests, report.frontier)

        self.assertEqual(trials[False], trials[True])

    def test_startup_keeps_the_cited_contract_and_follows_the_public_python_method(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "pkg").mkdir()
            sources = {
                "pkg/__init__.py": "from .service import Ledger\n",
                "pkg/service.py": "from .batch import replay\nclass Ledger:\n    def apply(self):\n        replay()\n",
                "pkg/batch.py": "from .engine import apply_row\ndef replay():\n    apply_row()\n",
                "pkg/engine.py": "from .history import remember\ndef apply_row():\n    remember()\n",
                "pkg/history.py": "def remember():\n    return 'source body stays local'\n",
                "docs/Contract.md": "Exact original rule.\n" + "A complete line of business policy.\n" * 89,
                "docs/other.txt": "A document mentioned only by a glob.\n",
                "test_keep.py": "# Preserved fixture\n",
            }
            (root / "docs").mkdir()
            for path, text in sources.items():
                (root / path).write_text(text, encoding="utf-8")
            workspace = Workspace(root)
            before = workspace.snapshot()
            task = "Read `docs/Contract.md` then repair Ledger.apply. Context may be in docs/* or test_keep.py."
            mapped = ("test_keep.py", "pkg/__init__.py")
            context = pi_repair_startup(workspace, task, before, before, mapped)
            packet = json.loads(context.rsplit("\n", 1)[-1])
            self.assertGreater(len(sources["docs/Contract.md"].encode()), 3000)
            self.assertEqual(packet["cited_documents"], {"docs/Contract.md": sources["docs/Contract.md"]})
            self.assertIn(["pkg/engine.py", "pkg/history.py"], packet["python_map"]["relative_calls"])
            self.assertNotIn("source body stays local", context)
            self.assertNotIn("test_keep.py", context)
            self.assertNotIn("docs/other.txt", context)
            self.assertLessEqual(len(context.rsplit("\n", 1)[-1].encode()), 4400)

            (root / "docs/Contract.md").write_text("Edited rule.\n")
            after = workspace.snapshot()
            stale = pi_repair_startup(workspace, task, before, after, mapped)
            self.assertNotIn("cited_documents", json.loads(stale.rsplit("\n", 1)[-1]))
            self.assertNotIn("Edited rule.", stale)

    def test_bridge_requires_one_unused_provider_tool_id(self):
        bridge = object.__new__(AnthropicPiBridge)
        bridge.delegate = Mock(return_value={"verification": 0})
        bridge.delegation_ids = set()
        bridge.delegated = False
        bridge.qwen_tool_requests = 0
        delegation = {"operation": "delegate_qwen", "id": CALL_ID, "instruction": INSTRUCTION}

        with self.assertRaises(ModelError):
            bridge.dispatch(delegation)
        bridge.remember_delegation(anthropic_reply(1, tool=("delegate_qwen", {"instruction": INSTRUCTION})).getvalue(),
                                   True)
        with self.assertRaises(ModelError):
            bridge.dispatch({**delegation, "id": "different_tool_call"})
        bridge.delegate.assert_not_called()

        self.assertEqual(bridge.dispatch(delegation), {"verification": 0})
        bridge.delegate.assert_called_once_with(INSTRUCTION)
        with self.assertRaises(ModelError):
            bridge.dispatch(delegation)

    def test_native_pi_can_delegate_after_haiku_requests_qwen(self):
        launcher = (Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi")
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=4, timeout=30, pi_bin=launcher)
        timeline, provider_payloads = [], []
        workers = Mock(model="qwen3:8b", timeout=8, steps=2)
        local_usage = Usage(calls=1, input=91, output=12)

        def fake_provider(request, *, timeout):
            sequence = len(provider_payloads) + 1
            timeline.append(f"provider-{sequence}")
            provider_payloads.append(json.loads(request.data))
            tool = ("delegate_qwen", {"instruction": INSTRUCTION}) if sequence == 1 else None
            return anthropic_reply(sequence, tool=tool)

        def fake_worker(name, root, task, **options):
            timeline.append("worker")
            (root / "app.py").write_text("VERSION = 2\n", encoding="utf-8")
            options["verify"]()
            return WorkerReport("tarantula", 0.1, {"reply": "synthetic worker output to keep local",
                                                    "checks": 1, "model": "qwen3:8b"}, local_usage)

        workers.run.side_effect = fake_worker
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 2\\n'"),
                                timeout=5)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
            initial = verifier.run(sandbox, root)
            self.assertEqual(initial.code, 1, initial.output)
            with patch("mygalia.pi.HTTP.open", side_effect=fake_provider) as transport:
                result = runner.run_on_demand(root, "Set the synthetic version to two.", verifier, initial, workers,
                                              assign_repair=True)
            self.assertEqual((root / "app.py").read_text(encoding="utf-8"), "VERSION = 2\n",
                             (timeline, result.report()))

        self.assertEqual(result.status, "verified", result.report())
        self.assertEqual(result.mode, "pi_worker")
        self.assertIs(result.native_termination["qwen_requested"], True)
        self.assertEqual(result.native_termination["qwen_tool_requests"], 1)
        self.assertEqual(timeline, ["provider-1", "worker", "provider-2"])
        workers.run.assert_called_once()
        self.assertEqual(workers.run.call_args.args[0], "tarantula")
        self.assertIn(INSTRUCTION, workers.run.call_args.args[2])
        self.assertTrue(all(call.args[0].full_url == "https://api.anthropic.com/v1/messages"
                            for call in transport.call_args_list))
        self.assertTrue(all(payload["model"] == MODEL and payload["stream"] for payload in provider_payloads))
        self.assertIn("delegate_qwen", {tool["name"] for tool in provider_payloads[0]["tools"]})
        self.assertIn("Before making any edits", json.dumps(provider_payloads[0]["messages"]))
        tool_results = [item for message in provider_payloads[1]["messages"]
                        if isinstance(message.get("content"), list) for item in message["content"]
                        if item.get("type") == "tool_result"]
        self.assertEqual([item["tool_use_id"] for item in tool_results], [CALL_ID])
        self.assertIn("app.py", json.dumps(tool_results))
        self.assertNotIn("synthetic worker output to keep local", json.dumps(tool_results))
        self.assertEqual(result.frontier, Usage(calls=2, input=60, output=24).report())
        self.assertEqual(result.workers[0]["trigger"], "native_tool")
        self.assertEqual((result.workers[0]["check_before"], result.workers[0]["check_after"]), (1, 0))
        self.assertEqual(result.workers[0]["usage"], local_usage.report())
        self.assertEqual(result.changes, ["app.py"])

    def test_native_pi_repairs_then_gamma_uses_its_reserved_review(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=4, timeout=45, pi_bin=launcher)
        workers = Mock()
        workers.run.return_value = WorkerReport("spider", 0, {"files": ["app.py"]}, Usage())
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 2\\n', 'capacity'"),
                                timeout=5)
        probe = PublicProbe(("/usr/bin/python3", "-BI", "-c", "import json; print(json.dumps({"
                            "'control': 'accepted', 'variant': 'rejected', 'reads': [{'path': 'app.py', 'start': 1}]}))"),
                            ("capacity",), pi_source_windows=False)
        harness = Harness(sandbox, frontier, workers, max_calls=5, vorace=True, profile="code",
                          worker_policy="none", pi_repair=runner, public_probe=probe)
        provider_payloads = []

        def fake_provider(request, *, timeout):
            payload = json.loads(request.data)
            provider_payloads.append(payload)
            if payload.get("stream") is True:
                if len(provider_payloads) == 2:
                    return anthropic_reply(1, tool=("edit", {"path": "app.py", "edits": [
                        {"oldText": "VERSION = 1", "newText": "VERSION = 2"},
                    ]}))
                self.assertEqual(len(provider_payloads), 3)
                return anthropic_reply(2, tool=("bash", {"command": (
                    "test ! -w test_keep.py && /usr/bin/python3 -BI /pi-entry.py verify"
                )}))
            action = '{"action":"finish"}'
            if len(provider_payloads) == 1:
                self.assertIn("Public requirement exercised: capacity", json.dumps(payload))
                action = '{"action":"stop","summary":"Use native Pi to repair"}'
            else:
                self.assertIn("VERSION = 1", json.dumps(payload))
                self.assertIn("VERSION = 2", json.dumps(payload))
            return BytesIO(json.dumps({
                "content": [{"type": "text", "text": action}],
                "usage": {"input_tokens": 40, "output_tokens": 8},
            }).encode())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
            (root / "test_keep.py").write_text("# preserved\n", encoding="utf-8")
            (root / "RULES.md").write_text("Preserve the version constant's name.\n", encoding="utf-8")
            with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                result = harness.run(root, "Set the synthetic version to two and keep the rules in RULES.md.", verifier)
            self.assertEqual((root / "app.py").read_text(), "VERSION = 2\n", result.report())
            self.assertEqual((root / "test_keep.py").read_text(), "# preserved\n")

        self.assertEqual((result.status, result.verification["code"]), ("verified", 0), result.report())
        self.assertEqual([turn["phase"] for turn in result.frontier_phases], ["public_probe", "pi_repair", "review"])
        _, native, review = result.frontier_phases
        self.assertEqual((native["action"], native["calls"], native["check_after"]), ("handoff", 2, 0))
        self.assertGreater(native["initial_context_bytes"], 0)
        self.assertEqual(native["public_probe_windows"], 1)
        for request in provider_payloads[1:3]:
            user_text = json.dumps(request["messages"])
            self.assertIn("Preserve the version constant's name.", user_text)
            self.assertIn("public_reproduction", user_text)
            self.assertIn("AssertionError: capacity", user_text)
            self.assertNotIn("python_map", user_text)
        self.assertNotIn("VERSION = 1", json.dumps(provider_payloads[1]["messages"]))
        self.assertEqual(native["native_termination"]["limit_reason"], "oracle_handoff")
        self.assertEqual((review["action"], review["calls"]), ("finish", 1))
        self.assertEqual(result.frontier, Usage(calls=4, input=140, output=40).report())
        self.assertEqual(len(provider_payloads), 4)

    def test_native_pi_can_edit_from_a_public_source_window_without_a_read_call(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        sandbox = Sandbox()
        try:
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        original, revised = "VERSION = 1", "VERSION = 2"
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() "
                                 "== 'VERSION = 2\\n', 'capacity'"), timeout=5)
        probe_argv = ("/usr/bin/python3", "-BI", "-c", "import json; print(json.dumps({"
                      "'control': 'accepted', 'variant': 'rejected', 'reads': [{'path': 'app.py', 'start': 1}]}))")
        measurements = {}
        with tempfile.TemporaryDirectory() as directory:
            for enabled in (False, True):
                root = Path(directory) / str(enabled)
                root.mkdir()
                (root / "app.py").write_text(original + "\n", encoding="utf-8")
                (root / "test_keep.py").write_text("# preserved\n", encoding="utf-8")
                workspace = Workspace(root)
                before = workspace.snapshot()
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=3, timeout=45, pi_bin=launcher)
                workers = Mock()
                workers.run.return_value = WorkerReport("spider", 0, {"files": ["app.py"]}, Usage())
                probe = PublicProbe(probe_argv, ("capacity",), edit_before_pi=False, pi_source_windows=enabled)
                harness = Harness(sandbox, frontier, workers, max_calls=5, vorace=True, profile="code",
                                  worker_policy="none", pi_repair=runner, public_probe=probe)
                native_bytes, review_bytes, issued_tools = [], [], []

                def fake_provider(request, *, timeout):
                    payload = json.loads(request.data)
                    if payload.get("stream") is not True:
                        review_bytes.append(len(request.data))
                        self.assertIn(original, json.dumps(payload))
                        self.assertIn(revised, json.dumps(payload))
                        return BytesIO(json.dumps({
                            "content": [{"type": "text", "text": '{"action":"finish"}'}],
                            "usage": {"input_tokens": 40, "output_tokens": 8},
                        }).encode())

                    native_bytes.append(len(request.data))
                    self.assertLessEqual(native_bytes[-1], PI_REMOTE_INPUT)
                    first_message = payload["messages"][0]["content"]
                    user_text = "\n".join(block["text"] for block in first_message if block["type"] == "text")
                    packet = next(json.loads(line) for line in user_text.splitlines()
                                  if line.startswith("{") and '"public_reproduction"' in line)
                    public_hint = packet["public_reproduction"]
                    self.assertEqual(public_hint["locations"], [{"path": "app.py", "start": 1}])
                    source_windows = public_hint.get("source_windows", [])
                    self.assertEqual(source_windows, [{"location": 1, "text": "1: " + original}] if enabled else [])
                    if "edit" in issued_tools:
                        tool = ("bash", {"command": "/usr/bin/python3 -BI /pi-entry.py verify"})
                    elif source_windows or "read" in issued_tools:
                        if not source_windows:
                            tool_results = [block for message in payload["messages"] for block in message["content"]
                                            if block["type"] == "tool_result" and block["tool_use_id"] == CALL_ID]
                            self.assertEqual(len(tool_results), 1)
                            self.assertIn(original, json.dumps(tool_results))
                        tool = ("edit", {"path": "app.py", "edits": [{"oldText": original, "newText": revised}]})
                    else:
                        tool = ("read", {"path": "app.py", "offset": 1, "limit": 1})
                    issued_tools.append(tool[0])
                    return anthropic_reply(len(native_bytes), tool=tool)

                with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                    result = harness.run(root, "Set the synthetic version to two and keep the tests.", verifier)
                self.assertEqual((result.status, result.verification["code"]), ("verified", 0), result.report())
                self.assertEqual(result.changes, ["app.py"])
                after = workspace.snapshot()
                self.assertEqual(after | {"app.py": before["app.py"]}, before)
                self.assertEqual((root / "app.py").read_bytes(), (revised + "\n").encode())
                self.assertEqual([turn["phase"] for turn in result.frontier_phases], ["pi_repair", "review"])
                native, review = result.frontier_phases
                self.assertEqual(native["public_probe_windows"], 1)
                self.assertEqual(native.get("public_probe_source_windows", 0), int(enabled))
                self.assertEqual(native["native_termination"]["limit_reason"], "oracle_handoff")
                self.assertEqual(len(review_bytes), 1)
                self.assertEqual((review["action"], review["calls"]), ("finish", 1))
                self.assertEqual(issued_tools, ["edit", "bash"] if enabled else ["read", "edit", "bash"])
                calls = len(native_bytes)
                self.assertEqual(native["calls"], calls)
                self.assertEqual(result.frontier, Usage(calls=calls + 1, input=30 * calls + 40,
                                                        output=12 * calls + 8).report())
                measurements[enabled] = (sum(native_bytes), sum(native_bytes + review_bytes), before, after)

        control, candidate = measurements[False], measurements[True]
        self.assertEqual(control[2:], candidate[2:])
        self.assertLess(candidate[0], control[0])
        self.assertLess(candidate[1], control[1])

    def test_native_pi_can_edit_from_a_verified_partial_repair_receipt(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        original, partial, final = "FLAGS = (0, False)", "FLAGS = (1, False)", "FLAGS = (1, True)"
        contract = "Keep the FLAGS assignment and its tuple shape.\nOnly change the two tuple values.\n"
        task = "Set FLAGS to revision one and enable emission in app.py, following RULES.md."
        verifier = Verification(("/usr/bin/python3", "-BI", "-c", "\n".join((
            "from ast import literal_eval",
            "from pathlib import Path",
            "revision, emit = literal_eval(Path('app.py').read_text().split(' = ', 1)[1])",
            "assert type(revision) is int and revision == 1, 'revision_unset'",
            "assert emit is True, 'emission_disabled'",
        ))), timeout=5)
        probe_argv = ("/usr/bin/python3", "-BI", "-c", "\n".join((
            "import json, sys",
            "from ast import literal_eval",
            "from pathlib import Path",
            "revision, emit = literal_eval(Path('app.py').read_text().split(' = ', 1)[1])",
            "failed = {'revision_unset': revision != 1, 'emission_disabled': emit is not True}",
            "assert failed[sys.argv[1]]",
            "print(json.dumps({'control': 'accepted', 'variant': sys.argv[1],",
            "                  'reads': [{'path': 'app.py', 'start': 1}]}))",
        )))
        measurements = {}
        for enabled in (False, True):
            with self.subTest(receipt=enabled), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app = root / "app.py"
                app.write_text(original + "\n", encoding="utf-8")
                (root / "RULES.md").write_text(contract, encoding="utf-8")
                (root / "test_keep.py").write_text("# preserved\n", encoding="utf-8")
                workspace = Workspace(root)
                before = workspace.snapshot()
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
                    frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
                runner = PiRunner(sandbox, frontier, calls=4, timeout=45, pi_bin=launcher)
                workers = Mock()
                workers.run.return_value = WorkerReport("spider", 0, {"files": ["app.py", "RULES.md"]}, Usage())
                probe = PublicProbe(probe_argv, ("revision_unset", "emission_disabled"),
                                    pi_source_windows=False, pi_revision_receipt=enabled)
                harness = Harness(sandbox, frontier, workers, max_calls=6, vorace=True, profile="code",
                                  worker_policy="none", pi_repair=runner, public_probe=probe)
                native_bytes, all_bytes, issued_tools = [], [], []

                def fake_provider(request, *, timeout):
                    all_bytes.append(len(request.data))
                    payload = json.loads(request.data)
                    if not payload.get("stream"):
                        if len(all_bytes) == 1:
                            self.assertEqual(app.read_text(), original + "\n")
                            self.assertIn("Public requirement exercised: revision_unset", json.dumps(payload))
                            action = {"action": "change", "items": [
                                {"path": "app.py", "start": 1, "end": 1, "new": partial},
                            ]}
                        else:
                            self.assertEqual(app.read_text(), final + "\n")
                            action = {"action": "finish"}
                        return BytesIO(json.dumps({
                            "content": [{"type": "text", "text": json.dumps(action)}],
                            "usage": {"input_tokens": 40, "output_tokens": 8},
                        }).encode())

                    native_bytes.append(len(request.data))
                    self.assertLessEqual(native_bytes[-1], PI_REMOTE_INPUT)
                    first_message = payload["messages"][0]["content"]
                    user_text = "\n".join(block["text"] for block in first_message if block["type"] == "text")
                    packet = next(json.loads(line) for line in user_text.splitlines()
                                  if line.startswith("{") and '"cited_documents"' in line)
                    self.assertEqual(packet["cited_documents"], {"RULES.md": contract})
                    public_hint = packet["public_reproduction"]
                    self.assertEqual(public_hint["diagnostic"], "emission_disabled")
                    self.assertNotIn("source_windows", public_hint)
                    self.assertIn("AssertionError: emission_disabled", user_text)
                    receipt = packet.get("partial_repair")
                    self.assertEqual(receipt is not None, enabled)
                    if receipt is not None:
                        self.assertEqual(receipt["changed_paths"], ["app.py"])
                        self.assertEqual((receipt["failed_before"], receipt["failed_after"]),
                                         ("revision_unset", "emission_disabled"))
                        self.assertIn("-" + original, receipt["diff"])
                        self.assertIn("+" + partial, receipt["diff"])
                    if "edit" in issued_tools:
                        self.assertEqual(app.read_text(), final + "\n")
                        tool = ("bash", {"command": "test ! -w test_keep.py && /usr/bin/python3 -BI /pi-entry.py verify"})
                    elif receipt is not None or "read" in issued_tools:
                        self.assertEqual(app.read_text(), partial + "\n")
                        if receipt is None:
                            reads = [block for message in payload["messages"] for block in message["content"]
                                     if block["type"] == "tool_result" and block["tool_use_id"] == CALL_ID]
                            self.assertEqual(len(reads), 1)
                            self.assertIn(partial, json.dumps(reads))
                        tool = ("edit", {"path": "app.py", "edits": [{"oldText": partial, "newText": final}]})
                    else:
                        self.assertNotIn(partial, user_text)
                        tool = ("read", {"path": "app.py", "offset": 1, "limit": 1})
                    issued_tools.append(tool[0])
                    return anthropic_reply(len(native_bytes), tool=tool)

                with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                    report = harness.run(root, task, verifier)
                self.assertEqual((report.status, report.verification["code"]), ("verified", 0), report.report())
                self.assertEqual(report.changes, ["app.py"])
                self.assertEqual(app.read_bytes(), (final + "\n").encode())
                after = workspace.snapshot()
                self.assertEqual(after | {"app.py": before["app.py"]}, before)
                self.assertEqual([turn["phase"] for turn in report.frontier_phases], ["public_probe", "pi_repair", "review"])
                first, native, review = report.frontier_phases
                self.assertEqual((first["action"], first["calls"], first["check_after"]), ("change", 1, 1))
                self.assertEqual(native["native_termination"]["limit_reason"], "oracle_handoff")
                self.assertEqual((native["action"], native["calls"], native["check_after"]),
                                 ("handoff", len(native_bytes), 0))
                self.assertEqual(native.get("pi_revision_receipt_bytes", 0) > 0, enabled)
                self.assertEqual((review["action"], review["calls"]), ("finish", 1))
                self.assertEqual(issued_tools, ["edit", "bash"] if enabled else ["read", "edit", "bash"])
                self.assertEqual((report.frontier["calls"], len(all_bytes)), (len(issued_tools) + 2,) * 2)
                measurements[enabled] = (sum(native_bytes), sum(all_bytes), before, after)

        control, candidate = measurements[False], measurements[True]
        self.assertEqual(control[2:], candidate[2:])
        self.assertLess(candidate[0], control[0])
        self.assertLess(candidate[1], control[1])

    def test_native_pi_pages_large_tool_results_then_repairs_and_checks(self):
        launcher = Path.home() / ".cache/migalia-gamma/pi-1.7.0/node_modules/.bin/pi"
        if not launcher.is_file() or shutil.which("node") is None:
            self.skipTest("This integration requires the local Pi 1.7.0 installation and Node")
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-offline-fixture"}, clear=True):
            frontier = Frontier("anthropic", MODEL, timeout=10, usd_cap=Decimal("1"))
        runner = PiRunner(sandbox, frontier, calls=7, timeout=45, pi_bin=launcher, paged_output=True)
        verifier = Verification(("/usr/bin/python3", "-BI", "-c",
                                 "from pathlib import Path; assert Path('app.py').read_text() == 'VERSION = 2\\n'"),
                                timeout=5)
        lines = [f"line-{i:03d} " + 'é📦"\\' * 19 for i in range(1, 281)]
        self.assertGreater(len(json.dumps("\n".join(lines), ensure_ascii=False).encode()), PI_REMOTE_INPUT)
        calls = []
        next_line = None

        def fake_provider(request, *, timeout):
            nonlocal next_line
            self.assertLessEqual(len(request.data), PI_REMOTE_INPUT)
            payload = json.loads(request.data)
            calls.append(payload)
            step = len(calls)
            if step == 1:
                tool = ("read", {"path": "large.txt", "offset": 2})
            else:
                results = [block["content"] for msg in payload["messages"] if isinstance(msg.get("content"), list)
                           for block in msg["content"] if block["type"] == "tool_result"]
                result = results[-1]
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()),
                                     8192)
                latest = result if isinstance(result, str) else "".join(block["text"] for block in result)
                if step == 2:
                    offset = re.search(r"offset=(\d+)", latest)
                    self.assertIsNotNone(offset, "The read page must expose its continuation offset")
                    next_line = int(offset[1])
                    shown = [line for line in latest.splitlines() if line.startswith("line-")]
                    self.assertGreater(next_line, 2)
                    self.assertEqual(shown, lines[1:next_line - 1])
                    tool = ("read", {"path": "large.txt", "offset": next_line, "limit": 1})
                elif step == 3:
                    self.assertTrue(latest.startswith(lines[next_line - 1] + "\n"))
                    tool = ("bash", {"command": "printf 'executed\\n' >> /tmp/gamma-pager-once && cat large.txt"})
                elif step == 4:
                    spill = re.search(r"/tmp/gamma-pi-output-[A-Za-z0-9]+/result\.txt", latest)
                    self.assertIsNotNone(spill, "A Bash result must remain available without rerunning the command")
                    tool = ("read", {"path": spill[0], "offset": 1, "limit": 1})
                elif step == 5:
                    self.assertTrue(latest.startswith(lines[0] + "\n"))
                    tool = ("edit", {"path": "app.py", "edits": [{"oldText": "VERSION = 1", "newText": "VERSION = 2"}]})
                elif step == 6:
                    tool = ("bash", {"command": 'test "$(cat /tmp/gamma-pager-once)" = executed '
                                               '&& /usr/bin/python3 -BI /pi-entry.py verify'})
                else:
                    self.fail("A verified repair must hand off before another model call")
            return anthropic_reply(step, tool=tool)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
            (root / "large.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
            initial = verifier.run(sandbox, root)
            self.assertEqual(initial.code, 1)
            with patch("mygalia.pi.HTTP.open", side_effect=fake_provider):
                result = runner.repair(root, "Inspect the evidence and set the synthetic version to two.", verifier,
                                       initial, calls=7)
            self.assertEqual(result.status, "handoff", result.report())
            self.assertEqual(result.changes, ["app.py"])

        self.assertEqual(len(calls), 6)
        self.assertEqual(result.frontier, Usage(calls=6, input=180, output=72).report())
        self.assertEqual(result.native_termination["paged_tool_results"], 2)
        self.assertEqual(result.native_termination["limit_reason"], "oracle_handoff")
        self.assertNotIn("automatic_checks", result.native_termination)
