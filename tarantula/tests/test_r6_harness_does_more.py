"""R6, second part: the harness does by itself what used to cost an exchange with the model.

* it runs the known check before accepting an answer, instead of asking the model to run it;
* it reruns alone a check whose exit code was hidden (`pytest | tail`);
* a plan is optional, the check is worked out from the workspace;
* an answer that says "work remains" is sent back once;
* an "open" permissions profile exists for disposable machines, and only the command line or the
  environment can switch it on.

Offline: scripted model, real subprocesses.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from spider_harness.agent import _WEB_CAPPED, _check_core, _shell_segments, _web_changes
from spider_harness.config import apply_permissions_profile, default_config, load_config, write_default_config
from spider_harness.llm import LLMResponse
from tests.test_audit_regressions import Workspace, call

CALC = "def add(a, b):\n    return a - b\n"
TEST_ADD = "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
RUN_ADD = f"{sys.executable} -m unittest tests/test_add.py"
FIX = dict(action="edit", path="calc.py", target="return a - b", replacement="return a + b")


class Base(unittest.TestCase):
    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = Workspace({"tests/__init__.py": "", **files})
        ws.cfg.exec_policy.sandbox = "off"
        self.addCleanup(ws.close)
        return ws


class ShellReadingTests(unittest.TestCase):
    def test_operators_are_found_outside_quotes_and_redirections_are_not_operators(self) -> None:
        self.assertEqual(_shell_segments("cd app && pytest -q 2>&1 | tail -5"),
                         [("cd app", "&&"), ("pytest -q 2>&1", "|"), ("tail -5", "")])
        self.assertEqual(_shell_segments("echo 'a | b; c' ; ls &> out.txt"), [("echo 'a | b; c'", ";"), ("ls &> out.txt", "")])
        self.assertEqual(_shell_segments("pytest || true"), [("pytest", "||"), ("true", "")])

    def test_the_check_alone_and_whether_its_exit_code_is_hidden(self) -> None:
        is_check = lambda segment: segment.startswith("pytest")  # noqa: E731
        self.assertEqual(_check_core("cd app && pytest -q 2>&1 | tail -5", is_check), ("cd app && pytest -q 2>&1", True))
        self.assertEqual(_check_core("pytest; echo done", is_check), ("pytest", True))
        self.assertEqual(_check_core("pytest || true", is_check), ("pytest", True))
        self.assertEqual(_check_core("pytest && echo ok", is_check), ("pytest", False))
        self.assertEqual(_check_core("cd app && pytest", is_check), ("cd app && pytest", False))

    def test_past_the_bound_the_web_only_says_that_it_moved(self) -> None:
        full = {**{f"f{i}": (1, 1) for i in range(50)}, _WEB_CAPPED: (0, 0)}
        shifted = {**{f"g{i}": (1, 1) for i in range(50)}, _WEB_CAPPED: (0, 0)}
        self.assertEqual(_web_changes(full, shifted), ["*"])
        self.assertEqual(_web_changes(full, dict(full)), [])

    def test_the_walk_counts_every_entry_and_stops_at_its_bound(self) -> None:
        from unittest import mock

        from spider_harness import agent as agent_module

        with tempfile.TemporaryDirectory() as tmp:
            for i in range(30):
                (Path(tmp) / f"d{i}").mkdir()  # empty folders count too
            with mock.patch.object(agent_module, "_WEB_MAX_ENTRIES", 10):
                self.assertIn(_WEB_CAPPED, agent_module._web_state(Path(tmp)))
            self.assertNotIn(_WEB_CAPPED, agent_module._web_state(Path(tmp)))


class HiddenCheckTests(Base):
    def test_a_check_piped_through_tail_is_rerun_alone_and_its_failure_is_seen(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=f"{RUN_ADD} 2>&1 | tail -3")]),
             LLMResponse(content="The tests pass."),
             LLMResponse(content="The tests fail.")],
            "Run the tests and tell me the result",
        )
        self.assertIn("[CHECK_RERUN", provider.prompts[1])
        self.assertIn("FAILS", provider.prompts[1])
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, f"{RUN_ADD} 2>&1")

    def test_the_piped_form_of_a_check_closes_the_plain_form_that_failed(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "fs", **FIX)]),
             LLMResponse(tool_calls=[call("c3", "exec", command=f"{RUN_ADD} 2>&1 | tail -5")]),
             LLMResponse(content="Fixed.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertTrue(result.verified)
        self.assertEqual(result.failing_check, "")

    def test_without_the_rerun_a_hidden_exit_code_proves_nothing(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        ws.cfg.verify.rerun_hidden_checks = False
        ws.cfg.verify.final_check = False
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", **FIX)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=f"{RUN_ADD} || true")]),
             LLMResponse(content="Done."),
             LLMResponse(content="Done.")],
            "Fix calc.py",
        )
        self.assertNotIn("[CHECK_RERUN", " ".join(provider.prompts))
        self.assertFalse(result.verified)


class FinalCheckTests(Base):
    def test_the_harness_runs_the_declared_check_itself_instead_of_asking_for_it(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["fix add"], verify_command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c1", "fs", **FIX)]),
             LLMResponse(content="Fixed."),
             LLMResponse(content="never reached")],
            "Fix calc.py",
        )
        self.assertEqual(len(provider.prompts), 3)  # no exchange spent on "now run the check"
        self.assertFalse(any("[VERIFY_REQUIRED]" in p for p in provider.prompts))
        self.assertTrue(result.verified)

    def test_when_that_check_fails_the_model_gets_the_failure_at_once(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["fix add"], verify_command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="calc.py", target="return a - b", replacement="return a * b")]),
             LLMResponse(content="Fixed."),
             LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a * b", replacement="return a + b")]),
             LLMResponse(content="Fixed for good.")],
            "Fix calc.py",
        )
        self.assertIn("Before accepting your answer the harness ran", provider.prompts[3])
        self.assertIn("AssertionError", provider.prompts[3])
        self.assertTrue(result.verified)  # second answer: the harness ran the check again, and it passes
        self.assertEqual(result.reply, "Fixed for good.")

    def test_a_declared_check_that_was_never_run_is_run_before_the_answer_is_accepted(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["start the service"], verify_command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c1", "exec", command="echo started")]),
             LLMResponse(content="The service is up."),
             LLMResponse(content="It is not: the check fails.")],
            "Start the service and make sure the check passes",
        )
        self.assertTrue(any("Before accepting your answer the harness ran" in p for p in provider.prompts))
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, RUN_ADD)

    def test_a_report_only_request_is_not_sent_back(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["look"], verify_command=RUN_ADD)]),
             LLMResponse(content="The add function subtracts."),
             LLMResponse(content="never reached")],
            "What is wrong in calc.py? Do not edit any file.",
        )
        self.assertEqual(len(provider.prompts), 2)
        self.assertEqual(result.reply, "The add function subtracts.")

    def test_a_shell_only_turn_with_no_known_check_costs_no_extra_exchange(self) -> None:
        ws = self.workspace({"notes.txt": "a\n"})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="printf 'b\\n' >> notes.txt && mkdir -p out && cp notes.txt out/")]),
             LLMResponse(content="Copied."),
             LLMResponse(content="never reached")],
            "Append a line to notes.txt and copy it to out/",
        )
        self.assertEqual(len(provider.prompts), 2)
        self.assertFalse(result.verified)  # files changed and nothing checked them: said, not hidden
        self.assertIn("notes.txt", result.unverified_files)


class OptionalPlanTests(Base):
    def test_an_edit_needs_no_plan_when_disabled_or_minimal(self) -> None:
        ws = self.workspace({"x.py": "VALUE = 1\n", "tests/test_x.py": TEST_ADD.replace("calc.add(2, 3), 5", "1, 1").replace("import calc\n", "")})
        ws.cfg.budgets.require_plan = False
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="x.py", target="VALUE = 1", replacement="VALUE = 2")]),
             LLMResponse(content="Done.")],
            "Corrige la valeur dans x.py",
        )
        self.assertFalse(any("[PLAN_REQUIRED]" in p for p in provider.prompts))
        self.assertEqual((ws.root / "x.py").read_text(encoding="utf-8"), "VALUE = 2\n")

    def test_the_index_is_built_without_the_model_unless_asked(self) -> None:
        self.assertFalse(default_config().budgets.ai_index)
        self.assertFalse(default_config().budgets.require_plan)


class UnfinishedTests(Base):
    def test_an_answer_that_says_work_remains_is_sent_back_once(self) -> None:
        ws = self.workspace({"calc.py": CALC})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo step")]),
             LLMResponse(content="Partly done. The remaining work is to make the grouping global."),
             LLMResponse(content="Still the remaining work is the same."),
             LLMResponse(content="never reached")],
            "Implement the scheduler in calc.py",
        )
        self.assertEqual(sum("[UNFINISHED]" in p for p in provider.prompts[-1:]), 1)
        self.assertEqual(len(provider.prompts), 3)  # once, not in a loop
        self.assertEqual(result.reply, "Still the remaining work is the same.")

    def test_a_report_may_say_that_something_still_fails(self) -> None:
        ws = self.workspace({"calc.py": CALC})
        _, provider = ws.run(
            [LLMResponse(content="The add function still fails for negative numbers."), LLMResponse(content="never reached")],
            "What is wrong in calc.py? Do not edit any file.",
        )
        self.assertEqual(len(provider.prompts), 1)

    def test_it_can_be_switched_off(self) -> None:
        ws = self.workspace({"calc.py": CALC})
        ws.cfg.budgets.continue_on_unfinished = False
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo step")]),
             LLMResponse(content="The remaining work is to tune it."),
             LLMResponse(content="never reached")],
            "Implement the scheduler in calc.py",
        )
        self.assertEqual(len(provider.prompts), 2)


class OpenProfileTests(Base):
    def test_outside_the_project_fs_is_refused_by_default_and_allowed_by_the_open_profile(self) -> None:
        with tempfile.TemporaryDirectory() as elsewhere:
            target = Path(elsewhere) / "etc" / "service.conf"
            ws = self.workspace({"m.py": "x = 1\n"})
            script = lambda: [LLMResponse(tool_calls=[call("c1", "fs", action="write", path=str(target), content="port = 8080\n")]),  # noqa: E731
                              LLMResponse(content="Written.")]
            ws.run(script(), "Write the service configuration")
            self.assertFalse(target.exists())
            apply_permissions_profile(ws.cfg, "open")
            _, provider = ws.run(script(), "Write the service configuration")
            self.assertEqual(target.read_text(encoding="utf-8"), "port = 8080\n")
            self.assertIn("[OUTSIDE_PROJECT]", provider.prompts[1])

    def test_a_secret_file_stays_out_of_reach_even_then(self) -> None:
        with tempfile.TemporaryDirectory() as elsewhere:
            secret = Path(elsewhere) / ".env"
            secret.write_text("TOKEN=abc\n", encoding="utf-8")
            ws = self.workspace({"m.py": "x = 1\n"})
            apply_permissions_profile(ws.cfg, "open")
            _, provider = ws.run(
                [LLMResponse(tool_calls=[call("c1", "fs", action="read", path=str(secret))]), LLMResponse(content="Read.")],
                "Read the environment file",
            )
            self.assertIn("[SENSITIVE_FILE]", provider.prompts[1])
            self.assertNotIn("TOKEN=abc", provider.prompts[1])

    def test_a_configuration_file_cannot_switch_the_open_profile_on(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        write_default_config(ws.paths, ws.cfg)
        text = ws.paths.config_file.read_text(encoding="utf-8")
        ws.paths.config_file.write_text(text.replace("[exec]", "[exec]\nfs_outside_root = true\npermissions = \"open\""), encoding="utf-8")
        self.assertFalse(load_config(ws.paths).exec_policy.fs_outside_root)

    def test_an_unknown_profile_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            apply_permissions_profile(default_config(), "everything")


if __name__ == "__main__":
    unittest.main()
