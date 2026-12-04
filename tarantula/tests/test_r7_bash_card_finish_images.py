"""R7: what the trial logs of R6 showed it still lost time on.

* commands run with bash when it is there (models write bash, a plain `sh` rejects it);
* three lines in the context pack say which common tools exist where commands run;
* a command may run 120 s by default;
* in a one-shot run, one reminder before the answer is accepted when the answer asks a question
  nobody will read, or when nothing has checked what was changed;
* `fs.read` on a picture attaches it for a provider that reads images.

Offline: scripted model, real subprocesses.
"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from unittest import mock

from spider_harness.agent import SpiderAgent
from spider_harness.config import ProviderConfig
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse, PIIRedactingProvider, _anthropic_messages
from spider_harness.pii import PIIRedactor
from tests.test_audit_regressions import Scripted, Workspace, call

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        p = mock.patch.dict(os.environ, {"SPIDER_HOME": self._home.name})
        p.start()
        self.addCleanup(p.stop)

    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = Workspace(files)
        ws.cfg.exec_policy.sandbox = "off"
        self.addCleanup(ws.close)
        return ws

    def run_turn(self, ws: Workspace, script: list[LLMResponse], request: str, interactive: bool = False):
        provider = Scripted(script)
        with SpiderDB(ws.paths.db_file) as db:
            agent = SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False, interactive=interactive)
            result = agent.run_turn(request)
        return result, provider


class ShellTests(Base):
    BASHISM = "[[ 3 -gt 2 ]] && v=abc && echo ${v//b/X}"

    @unittest.skipUnless(os.access("/bin/bash", os.X_OK), "no bash on this machine")
    def test_a_bash_line_runs(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=[call("c1", "exec", command=self.BASHISM)]), LLMResponse(content="ok")], "Run it", interactive=True)
        self.assertIn("aXc", provider.prompts[1])

    @unittest.skipUnless(os.path.realpath("/bin/sh") != os.path.realpath("/bin/bash"), "sh is bash here")
    def test_plain_sh_can_still_be_asked_for(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.exec_policy.shell = "sh"
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=[call("c1", "exec", command=self.BASHISM)]), LLMResponse(content="ok")], "Run it", interactive=True)
        self.assertNotIn("aXc", provider.prompts[1])

    def test_the_default_time_limit_is_a_setting_and_its_message_says_what_to_do(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        self.assertEqual(ws.cfg.exec_policy.default_timeout, 120)
        ws.cfg.exec_policy.default_timeout = 1
        _, provider = self.run_turn(ws, [LLMResponse(tool_calls=[call("c1", "exec", command="sleep 5")]), LLMResponse(content="ok")], "Run it", interactive=True)
        self.assertIn("Timeout after 1s", provider.prompts[1])
        self.assertIn("Pass a longer `timeout`", provider.prompts[1])


class EnvironmentCardTests(Base):
    def test_the_first_prompt_says_which_tools_exist_and_names_nobody(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = self.run_turn(ws, [LLMResponse(content="Nothing to do.")], "What is in m.py?", interactive=True)
        first = provider.prompts[0]
        self.assertIn("### Environment", first)
        self.assertIn("python3", first)
        for private in (os.environ.get("USER") or "\x00", os.path.expanduser("~"), os.uname().nodename):
            self.assertNotIn(private, first.split("### Environment")[1].split("###")[0])

    def test_it_can_be_switched_off(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.budgets.environment_card = False
        _, provider = self.run_turn(ws, [LLMResponse(content="Nothing to do.")], "What is in m.py?", interactive=True)
        self.assertNotIn("### Environment", provider.prompts[0])

    def test_it_is_probed_once(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        with SpiderDB(ws.paths.db_file) as db:
            agent = SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)
            first = agent._environment_card()
            agent._shell = lambda: (_ for _ in ()).throw(AssertionError("probed twice"))  # type: ignore[method-assign]
            self.assertEqual(agent._environment_card(), first)


class BeforeFinishTests(Base):
    OFFER = "The Rust side still needs its comment closed. I can attempt that next if you'd like me to keep going."

    def test_in_a_one_shot_run_an_offer_to_continue_is_sent_back_once(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = self.run_turn(
            ws,
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo step")]), LLMResponse(content=self.OFFER),
             LLMResponse(content="Closed the comment. Done."), LLMResponse(content="never reached")],
            "Write the polyglot file",
        )
        last = provider.prompts[2]
        self.assertIn("[BEFORE_FINISH]", last)
        self.assertIn("nobody will answer", last)
        self.assertEqual(len(provider.prompts), 3)
        self.assertEqual(result.reply, "Closed the comment. Done.")

    def test_in_a_conversation_the_user_is_there_to_answer(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = self.run_turn(
            ws,
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo step")]), LLMResponse(content="Shall I also update the docs?"),
             LLMResponse(content="never reached")],
            "Write the helper", interactive=True,
        )
        self.assertEqual(len(provider.prompts), 2)

    def test_in_a_one_shot_run_unchecked_changes_get_one_reminder_with_every_reason_at_once(self) -> None:
        ws = self.workspace({"notes.txt": "a\n"})
        _, provider = self.run_turn(
            ws,
            [LLMResponse(tool_calls=[call("c1", "exec", command="printf 'b\\n' >> notes.txt")]),
             LLMResponse(content="Appended. The remaining work is the second file; shall I continue?"),
             LLMResponse(content="Both files done."), LLMResponse(content="never reached")],
            "Append a line to notes.txt and write the second file",
        )
        reminder = provider.prompts[2]
        self.assertEqual(reminder.count("[BEFORE_FINISH]"), 1)
        for part in ("not complete", "nobody will answer", "nothing has checked"):
            self.assertIn(part, reminder)
        self.assertEqual(len(provider.prompts), 3)  # one reminder, whatever the number of reasons

    def test_a_report_only_request_is_left_alone_and_the_reminder_can_be_switched_off(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = self.run_turn(ws, [LLMResponse(content="It sets x. Would you like me to change it?"), LLMResponse(content="never")],
                                    "What does m.py do? Do not edit any file.")
        self.assertEqual(len(provider.prompts), 1)
        ws.cfg.verify.before_finish = False
        _, provider = self.run_turn(
            ws, [LLMResponse(tool_calls=[call("c1", "exec", command="echo step")]), LLMResponse(content="Shall I continue?"), LLMResponse(content="never")],
            "Write the helper")
        self.assertEqual(len(provider.prompts), 2)


class PictureTests(Base):
    def workspace_with_picture(self) -> Workspace:
        ws = self.workspace({"m.py": "x = 1\n"})
        (ws.root / "board.png").write_bytes(PNG)
        (ws.root / "other.png").write_bytes(PNG)
        return ws

    def test_reading_a_picture_attaches_it_to_the_tool_result_sent_to_claude(self) -> None:
        ws = self.workspace_with_picture()
        captured: list[list[dict]] = []

        class Keeps(Scripted):
            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                captured.append([dict(m) for m in messages])
                return super().chat(messages, tools=tools, json_mode=json_mode, temperature=temperature)

        provider = Keeps([LLMResponse(tool_calls=[call("c1", "fs", action="read", path="board.png")]), LLMResponse(content="A white pixel.")])
        with SpiderDB(ws.paths.db_file) as db:
            SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False).run_turn("Look at board.png")
        tool_message = captured[1][-1]
        self.assertEqual(tool_message["images"][0]["media_type"], "image/png")
        _, converted = _anthropic_messages(captured[1])
        result_block = converted[-1]["content"][-1]
        self.assertEqual(result_block["type"], "tool_result")
        self.assertEqual([b["type"] for b in result_block["content"]], ["text", "image"])
        self.assertEqual(base64.b64decode(result_block["content"][1]["source"]["data"]), PNG)

    def test_only_the_newest_picture_stays_in_the_history(self) -> None:
        ws = self.workspace_with_picture()
        captured: list[list[dict]] = []

        class Keeps(Scripted):
            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                captured.append([dict(m) for m in messages])
                return super().chat(messages, tools=tools, json_mode=json_mode, temperature=temperature)

        provider = Keeps([LLMResponse(tool_calls=[call("c1", "fs", action="read", path="board.png")]),
                          LLMResponse(tool_calls=[call("c2", "fs", action="read", path="other.png")]), LLMResponse(content="Two pixels.")])
        with SpiderDB(ws.paths.db_file) as db:
            SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False).run_turn("Look at both pictures")
        with_pictures = [m for m in captured[2] if m.get("images")]
        self.assertEqual(len(with_pictures), 1)
        self.assertIn("other.png", with_pictures[0]["content"])

    def test_redaction_does_not_touch_a_picture(self) -> None:
        seen: list[list[dict]] = []

        class Inner(Scripted):
            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                seen.append(messages)
                return LLMResponse(content="ok", tokens_in=1, tokens_out=1)

        data = base64.b64encode(b"4111 1111 1111 1111 call +33 6 12 34 56 78 " * 20).decode("ascii")
        wrapper = PIIRedactingProvider(Inner([]), PIIRedactor(), restore_in_responses=True, explain_placeholders=False)
        wrapper.chat([{"role": "user", "content": "mail a.b@example.org"},
                      {"role": "tool", "tool_call_id": "t1", "name": "fs", "content": "picture", "images": [{"media_type": "image/png", "data": data}]}],
                     tools=[{"type": "function", "function": {"name": "fs", "parameters": {"type": "object", "properties": {}}}}])
        self.assertEqual(seen[0][1]["images"][0]["data"], data)
        self.assertNotIn("a.b@example.org", seen[0][0]["content"])

    def test_a_picture_can_be_left_as_a_plain_file(self) -> None:
        ws = self.workspace_with_picture()
        ws.cfg.budgets.read_images = False
        with SpiderDB(ws.paths.db_file) as db:
            agent = SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)
            agent._run_fs({"action": "read", "path": "board.png"}, [], [])
            self.assertEqual(agent._pending_images, [])


if __name__ == "__main__":
    unittest.main()
