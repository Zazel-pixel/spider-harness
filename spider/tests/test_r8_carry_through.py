"""R8: what the failed trials of R7's measurement showed.

Under this harness the model gave up early and said so, where the same model went on under another
harness. R8 changes how the work is led, not the tools:

* the system prompt asks for a check that decides when the work is done, and for scripts rather
  than one hand edit after another;
* in a one-shot run, an answer that says the work is not done is sent back up to three times;
* a call with a missing argument is a slip, not a dead branch;
* the open permissions profile shows longer tool results and stops masking token-shaped strings;
* what the harness tells the model between two steps is written to the turn log.

Offline: scripted model, real files.
"""

from __future__ import annotations

import json
import unittest

from spider_harness import agent as agent_module
from spider_harness.agent import SpiderAgent
from spider_harness.config import (apply_permissions_profile, default_config, load_config, scrub_secrets,
                                   set_secret_pattern_masking, write_default_config)
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse
from tests.test_audit_regressions import Scripted, Workspace, call

TOKEN = "ghp_" + "a1B2c3D4e5" * 3


def last_message(provider: Scripted, index: int) -> str:
    return str(json.loads(provider.prompts[index])[-1]["content"])


class Base(unittest.TestCase):
    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = Workspace(files)
        ws.cfg.exec_policy.sandbox = "off"
        self.addCleanup(ws.close)
        self.addCleanup(set_secret_pattern_masking, True)
        return ws

    def run_turn(self, ws: Workspace, script: list[LLMResponse], request: str, interactive: bool = False):
        provider = Scripted(script)
        with SpiderDB(ws.paths.db_file) as db:
            agent = SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False, interactive=interactive)
            result = agent.run_turn(request)
        return result, provider


class PromptTests(Base):
    def test_the_rules_ask_for_a_check_and_for_scripts_and_no_longer_for_stopping_early(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = self.run_turn(ws, [LLMResponse(content="It sets x.")], "What does m.py do? Do not edit any file.")
        system = provider.prompts[0]  # every message of the first request, system prompt included
        for part in ("it decides when you are done", "script many similar changes", "no reason to stop"):
            self.assertIn(part, system)
        self.assertNotIn("token-efficient", system)
        self.assertNotIn("Stop early", system)

    def test_the_earlier_wording_is_one_setting_away(self) -> None:
        cfg = default_config()
        self.assertTrue(cfg.budgets.work_rules)
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.budgets.work_rules = False
        write_default_config(ws.paths, ws.cfg)
        self.assertFalse(load_config(ws.paths).budgets.work_rules)


class SendBackTests(Base):
    GIVES_UP = "Three warnings remain. I was not able to remove them and I'm stopping here."

    def script(self, give_ups: int) -> list[LLMResponse]:
        return ([LLMResponse(tool_calls=[call("c1", "exec", command="echo step")])]
                + [LLMResponse(content=self.GIVES_UP)] * give_ups
                + [LLMResponse(content="All warnings are gone. Done."), LLMResponse(content="never reached")])

    def test_in_a_one_shot_run_giving_up_is_sent_back_and_the_second_time_names_another_method(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = self.run_turn(ws, self.script(2), "Remove every warning from the build")
        self.assertEqual(result.reply, "All warnings are gone. Done.")
        first, second = last_message(provider, 2), last_message(provider, 3)
        self.assertIn("[BEFORE_FINISH]", first)
        self.assertIn("Nobody else will finish this", first)
        self.assertNotIn("change method", first)
        self.assertIn("change method", second)
        self.assertIn("do not widen it", second)

    def test_after_three_send_backs_the_answer_is_accepted_as_it_is(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = self.run_turn(ws, self.script(4), "Remove every warning from the build")
        self.assertEqual(result.reply, self.GIVES_UP)
        self.assertEqual(len(provider.prompts), 5)  # the tool step, then four answers of which three were sent back

    def test_in_a_conversation_one_send_back_is_all(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = self.run_turn(ws, self.script(2), "Remove every warning from the build", interactive=True)
        self.assertEqual(result.reply, self.GIVES_UP)
        self.assertEqual(len(provider.prompts), 3)

    def test_the_number_is_a_setting(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.verify.send_backs = 1
        result, provider = self.run_turn(ws, self.script(2), "Remove every warning from the build")
        self.assertEqual(result.reply, self.GIVES_UP)
        write_default_config(ws.paths, ws.cfg)
        self.assertEqual(load_config(ws.paths).verify.send_backs, 1)

    def test_bold_markers_do_not_hide_the_admission(self) -> None:
        self.assertIsNotNone(agent_module._UNFINISHED_RE.search(agent_module._EMPHASIS_RE.sub("", "it does **not** yet meet the requirement")))
        self.assertIsNone(agent_module._UNFINISHED_RE.search("All tests pass and no warning is left."))
        for gives_up in ("2. The test suite runs cleanly: Not done.", "**Suggested next steps**", "To finish I need one of: your original file"):
            self.assertIsNotNone(agent_module._UNFINISHED_RE.search(agent_module._EMPHASIS_RE.sub("", gives_up)), gives_up)
        # Choosing to stop is not an admission of failure: a pilot trial sent back on these words went on
        # to rewrite the git history, which the request had not asked for.
        self.assertIsNone(agent_module._UNFINISHED_RE.search("The secrets are replaced in every file. I am stopping here."))


class RequestKindTests(unittest.TestCase):
    def test_fencing_off_a_file_does_not_make_the_request_a_report(self) -> None:
        asks = agent_module._request_requires_action
        self.assertTrue(asks("Ensure main.tex compiles. The only edits you may make are in input.tex. Do not edit main.tex or synonyms.txt."))
        self.assertTrue(asks("Fix calc.py but do not modify the tests directory."))
        self.assertTrue(asks("Change the port; do not change it in prod.yaml"))
        self.assertFalse(asks("What does m.py do? Do not edit any file."))
        self.assertFalse(asks("Explain the bug in calc.py without editing."))
        self.assertFalse(asks("Briefly inspect `src/cache/lru.py` without editing it."))

    def test_in_a_one_shot_run_a_request_is_work_to_do_whatever_its_verb(self) -> None:
        asks = agent_module._request_requires_action
        self.assertFalse(asks("Recover the flag hidden in the binary and put it in out.txt."))  # no verb of the list
        self.assertTrue(asks("Recover the flag hidden in the binary and put it in out.txt.", assume_action=True))
        self.assertFalse(asks("What does m.py do? Do not edit any file.", assume_action=True))
        self.assertFalse(asks("Which port does the server use?", assume_action=True))


class SlipTests(Base):
    def test_a_missing_path_says_what_is_missing_and_does_not_start_a_rewind(self) -> None:
        ws = self.workspace({"notes.txt": "one two\n"})
        slip = [call("c1", "fs", action="edit", target="one", replacement="1"), call("c2", "fs", action="edit", target="two", replacement="2")]
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=slip), LLMResponse(content="Noted.")], "Change the words in notes.txt", interactive=True)
        results = " ".join(str(m.get("content")) for m in json.loads(provider.prompts[1]) if m["role"] in ("tool", "user"))
        self.assertIn("`path` is missing", results)
        self.assertNotIn("[BLOCKED_PIVOT]", results)
        self.assertNotIn("Pruned", results)


class OpenProfileTests(Base):
    def test_the_open_profile_shows_longer_results_and_real_tokens(self) -> None:
        cfg = apply_permissions_profile(default_config(), "open")
        self.assertGreaterEqual(cfg.budgets.tool_output_tokens, 6000)
        self.assertGreaterEqual(cfg.budgets.history_tool_tokens, 40000)
        self.assertGreaterEqual(cfg.budgets.history_compact_trigger_tokens, 60000)
        self.assertFalse(cfg.privacy.mask_secret_patterns)
        closed = default_config()
        self.assertEqual((closed.budgets.history_tool_tokens, closed.budgets.history_compact_trigger_tokens), (4000, 12000))
        self.assertEqual(closed.budgets.tool_output_tokens, 1200)
        self.assertTrue(closed.privacy.mask_secret_patterns)

    def test_masking_is_on_by_default_and_the_harness_keys_stay_masked_when_it_is_off(self) -> None:
        import os
        self.addCleanup(set_secret_pattern_masking, True)
        self.assertNotIn(TOKEN, scrub_secrets(f"url https://{TOKEN}@github.com"))
        set_secret_pattern_masking(False)
        self.assertIn(TOKEN, scrub_secrets(f"url https://{TOKEN}@github.com"))
        os.environ["SPIDER_TEST_KEY_R8"] = "value-of-the-harness-key"
        self.addCleanup(os.environ.pop, "SPIDER_TEST_KEY_R8", None)
        self.assertNotIn("value-of-the-harness-key", scrub_secrets("x value-of-the-harness-key y", extra_env_vars=("SPIDER_TEST_KEY_R8",)))

    def test_with_the_open_profile_the_model_reads_the_token_it_is_asked_to_remove(self) -> None:
        ws = self.workspace({"deploy.sh": f"git clone https://{TOKEN}@github.com/x/y\n"})
        apply_permissions_profile(ws.cfg, "open")
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=[call("c1", "exec", command="cat deploy.sh")]), LLMResponse(content="Seen.")],
                                    "Show deploy.sh", interactive=True)
        self.assertIn(TOKEN, provider.prompts[1])

    def test_without_it_the_token_is_masked_as_before(self) -> None:
        ws = self.workspace({"deploy.sh": f"git clone https://{TOKEN}@github.com/x/y\n"})
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=[call("c1", "exec", command="cat deploy.sh")]), LLMResponse(content="Seen.")],
                                    "Show deploy.sh", interactive=True)
        self.assertNotIn(TOKEN, provider.prompts[1])  # neither in the command's output nor in the file excerpt of the context
        self.assertIn("[REDACTED]", provider.prompts[1])


class TurnLogTests(Base):
    def test_a_reminder_is_written_to_the_turn_log(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        self.run_turn(ws, SendBackTests().script(1), "Remove every warning from the build")
        logs = sorted(ws.paths.logs_dir.glob("turn-*.log.md"))
        self.assertTrue(logs)
        text = logs[-1].read_text(encoding="utf-8")
        self.assertIn("— reminder", text)
        self.assertIn("[BEFORE_FINISH]", text)
        self.assertIn("(answer sent back: Three warnings remain.", text)


if __name__ == "__main__":
    unittest.main()
