"""Tests of the third pass on PII redaction: names, postal addresses, birth dates, per-category switch,
values learnt from the project's own data, and the notice given to the model. Offline."""

from __future__ import annotations

import glob
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from spider_harness.config import default_config, load_config, write_default_config
from spider_harness.llm import LLMProvider, LLMResponse, PIIRedactingProvider
from spider_harness.pii import CATEGORIES, MODEL_NOTICE, PIIRedactor, harvest_structured_terms
from tests.test_audit_regressions import Workspace, call

PACKAGE = Path(__file__).resolve().parent.parent / "spider_harness"


class Recorder(LLMProvider):
    name = "mock"
    model = "mock"

    def __init__(self) -> None:
        self.seen: list[list[dict]] = []

    def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
        self.seen.append(json.loads(json.dumps(messages)))
        return LLMResponse(content="ok <PII_NAME_1>", tokens_in=1, tokens_out=1)


class PatternTests(unittest.TestCase):
    def redact(self, text: str, **kwargs: object) -> str:
        return PIIRedactor(**kwargs).redact_text(text)[0]  # type: ignore[arg-type]

    def test_postal_addresses_in_french_and_english(self) -> None:
        self.assertEqual(self.redact("Livrer au 12 rue des Lilas, 75011 Paris avant midi"), "Livrer au <PII_ADDRESS_1> avant midi")
        self.assertEqual(self.redact("Ship to 221B Baker Street, London today"), "Ship to <PII_ADDRESS_1> today")
        self.assertEqual(self.redact("3 bis avenue du Vercors"), "<PII_ADDRESS_1>")

    def test_a_date_is_masked_only_when_the_text_calls_it_a_birth_date(self) -> None:
        self.assertEqual(self.redact("born on 1969-04-06 in Lyon"), "born on <PII_BIRTHDATE_1> in Lyon")
        self.assertEqual(self.redact("née le 6 avril 1969"), "née le <PII_BIRTHDATE_1>")
        self.assertEqual(self.redact("Date de naissance : 06/04/1969"), "Date de naissance : <PII_BIRTHDATE_1>")
        self.assertEqual(self.redact("released on 2026-12-01, build 2026-11-30"), "released on 2026-12-01, build 2026-11-30")

    def test_names_after_a_title_or_a_common_given_name(self) -> None:
        self.assertEqual(self.redact("Ticket de Mme Castanet"), "Ticket de Mme <PII_NAME_1>")
        self.assertEqual(self.redact("Dr. Navarin called"), "Dr. <PII_NAME_1> called")
        self.assertEqual(self.redact("Sophie Martin a écrit"), "<PII_NAME_1> a écrit")

    def test_code_and_product_names_are_left_alone(self) -> None:
        for text in ("max_steps = 12  # Max Steps", "Claude Code and Claude API", "class Victor: pass",
                     "2 place holders, 3 way merge, 5 cours items", "Paris is in France", "Mark Verified",
                     "an approximation to z*M.  To avoid loss of precision", "Hugo Site and Ruby Gems", "Jasmine Tests",
                     "Docker Compose", "Visual Studio Code"):
            self.assertEqual(self.redact(text), text)

    def test_given_names_of_several_languages_are_recognised(self) -> None:
        for name in ("Greta Garrigue", "Jonas Hautefort", "Giulia Rossi", "Wolfgang Hörmann", "Youssef Benali",
                     "Marc-Andre Lemburg"):
            self.assertNotIn(name, self.redact(f"Called {name} about the invoice."))

    def test_no_new_false_positive_in_the_package_source(self) -> None:
        found: list[tuple[str, str, str]] = []
        for path in sorted(glob.glob(str(PACKAGE / "*.py"))):
            if path.endswith("pii.py"):
                continue  # its own patterns and notice mention placeholders
            redactor = PIIRedactor()
            redactor.redact_text(Path(path).read_text(encoding="utf-8"))
            rows = redactor._conn.execute("SELECT category, original_value FROM pii_mappings").fetchall()  # type: ignore[union-attr]
            found += [(Path(path).name, cat, val) for cat, val in rows if cat in {"NAME", "ADDRESS", "BIRTHDATE"}]
        self.assertEqual(found, [])

    def test_a_long_integer_is_not_taken_for_a_card_number(self) -> None:
        self.assertEqual(self.redact("fib(90) = 2880067194370816120"), "fib(90) = 2880067194370816120")
        self.assertEqual(self.redact("id 1234567890123452 done"), "id 1234567890123452 done")  # checksum fits, no card network starts with 1
        self.assertEqual(self.redact("card 4000 0087 0442 6068"), "card <PII_CARD_1>")
        self.assertEqual(self.redact("card 5555555555554444"), "card <PII_CARD_1>")

    def test_a_category_can_be_left_in_clear(self) -> None:
        text = "10.0.3.7 failed, mail ops@example.org, 12 rue des Lilas"
        self.assertEqual(self.redact(text, skip_categories=["ip", "ADDRESS"]), "10.0.3.7 failed, mail <PII_EMAIL_1>, 12 rue des Lilas")
        self.assertIn("IP", CATEGORIES)
        self.assertIn("NAME", CATEGORIES)

    def test_values_are_restored(self) -> None:
        redactor = PIIRedactor()
        masked, _ = redactor.redact_text("Mme Castanet, 12 rue des Lilas, 75011 Paris, née le 06/04/1969")
        self.assertNotIn("Castanet", masked)
        self.assertEqual(redactor.restore_text(masked), "Mme Castanet, 12 rue des Lilas, 75011 Paris, née le 06/04/1969")


class LearningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        conn = sqlite3.connect(str(self.root / "crm.sqlite"))
        conn.execute("CREATE TABLE customers (id INTEGER, name TEXT, email TEXT, address TEXT, birth_date TEXT)")
        conn.execute("INSERT INTO customers VALUES (1, 'Quena Orgeval', 'q@example.org', '7 passage du Gué, 44000 Nantes', '1988-02-11')")
        conn.execute("CREATE TABLE products (id INTEGER, name TEXT, price REAL)")
        conn.execute("INSERT INTO products VALUES (1, 'Garden Chair', 49.0)")
        conn.commit()
        conn.close()
        (self.root / "staff.csv").write_text("first_name,last_name,team\nFalko,Kervadec,ops\n", encoding="utf-8")
        (self.root / ".spider").mkdir()
        hidden = sqlite3.connect(str(self.root / ".spider" / "graph.db"))
        hidden.execute("CREATE TABLE people (full_name TEXT)")
        hidden.execute("INSERT INTO people VALUES ('Never Learnt')")
        hidden.commit()
        hidden.close()

    def test_personal_columns_are_learnt_from_sqlite_and_csv(self) -> None:
        found = harvest_structured_terms(self.root)
        self.assertIn("Quena Orgeval", found["NAME"])
        self.assertIn("Orgeval", found["NAME"])  # the family name alone
        self.assertIn("Falko", found["NAME"])
        self.assertIn("Kervadec", found["NAME"])
        self.assertIn("7 passage du Gué, 44000 Nantes", found["ADDRESS"])
        self.assertIn("7 passage du Gué", found["ADDRESS"])
        self.assertEqual(found["BIRTHDATE"], ["1988-02-11"])

    def test_the_name_of_a_product_and_the_harness_own_database_are_not_personal(self) -> None:
        names = harvest_structured_terms(self.root)["NAME"]
        self.assertNotIn("Garden Chair", names)
        self.assertNotIn("Never Learnt", names)

    def test_learnt_values_are_replaced_whatever_the_shape_of_the_text(self) -> None:
        redactor = PIIRedactor()
        for category, values in harvest_structured_terms(self.root).items():
            redactor.add_terms(category, values)
        masked, _ = redactor.redact_text("1|Quena Orgeval|1988-02-11\nM. Orgeval, 7 passage du Gué\nKervadecs and orgeval stay")
        self.assertEqual(masked, "1|<PII_NAME_1>|<PII_BIRTHDATE_1>\nM. <PII_NAME_2>, <PII_ADDRESS_1>\nKervadecs and orgeval stay")
        self.assertEqual(redactor.restore_text(masked).splitlines()[0], "1|Quena Orgeval|1988-02-11")

    def test_the_bound_on_learnt_values_is_respected(self) -> None:
        found = harvest_structured_terms(self.root, max_values=2)
        self.assertLessEqual(sum(len(v) for v in found.values()), 2)

    def test_the_agent_learns_before_the_first_request_and_after_a_command(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        os.environ["SPIDER_HOME"] = home.name
        self.addCleanup(lambda: os.environ.pop("SPIDER_HOME", None))
        ws = Workspace({})
        self.addCleanup(ws.close)
        conn = sqlite3.connect(str(ws.root / "crm.sqlite"))
        conn.execute("CREATE TABLE customers (name TEXT, email TEXT)")
        conn.execute("INSERT INTO customers VALUES ('Quena Orgeval', 'q@example.org')")
        conn.commit()
        conn.close()
        make_csv = "echo last_name > staff.csv; echo Kervadec >> staff.csv; cat staff.csv"
        recorder = Recorder()
        script = [LLMResponse(tool_calls=[call("c1", "exec", command=make_csv)]),
                  LLMResponse(tool_calls=[call("c2", "exec", command="cat staff.csv; echo Quena Orgeval")]),
                  LLMResponse(content="done")]

        class Scripted(Recorder):
            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                self.seen.append(json.loads(json.dumps(messages)))
                if json_mode or not tools:
                    return LLMResponse(content="{}", tokens_in=1, tokens_out=1)
                return script.pop(0) if script else LLMResponse(content="done")

        inner = Scripted()
        provider = PIIRedactingProvider(inner=inner, redactor=PIIRedactor())
        from spider_harness.agent import SpiderAgent
        from spider_harness.db import SpiderDB

        with SpiderDB(ws.paths.db_file) as db:
            SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False).run_turn(
                "Tell me about Quena Orgeval. Do not edit any file.")
        sent = json.dumps(inner.seen, ensure_ascii=False)
        self.assertNotIn("Quena Orgeval", sent)  # learnt from the database before the first request
        self.assertNotIn("Kervadec", json.dumps(inner.seen[2:], ensure_ascii=False))  # learnt after the command that created the file
        del recorder


class NoticeTests(unittest.TestCase):
    TOOLS = [{"type": "function", "function": {"name": "fs", "description": "", "parameters": {"type": "object"}}}]

    def test_the_model_is_told_once_per_request_of_the_tool_loop(self) -> None:
        inner = Recorder()
        provider = PIIRedactingProvider(inner=inner, redactor=PIIRedactor())
        provider.chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}], tools=self.TOOLS)
        provider.chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}], tools=self.TOOLS)
        first, second = inner.seen
        self.assertEqual(first[0]["content"], second[0]["content"])  # identical prefix: the prompt cache still serves
        self.assertEqual(first[0]["content"].count(MODEL_NOTICE), 1)
        self.assertIn("<PII_EMAIL_1>", MODEL_NOTICE)
        self.assertIn("You may say that masking is on", MODEL_NOTICE)  # the notice never asks to hide anything
        self.assertLess(len(MODEL_NOTICE), 700)

    def test_no_notice_for_one_shot_calls_or_when_switched_off(self) -> None:
        inner = Recorder()
        PIIRedactingProvider(inner=inner, redactor=PIIRedactor()).chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}])
        PIIRedactingProvider(inner=inner, redactor=PIIRedactor(), explain_placeholders=False).chat(
            [{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}], tools=self.TOOLS)
        self.assertNotIn(MODEL_NOTICE, json.dumps(inner.seen))

    def test_the_new_settings_survive_a_round_trip_through_the_config_file(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        os.environ["SPIDER_HOME"] = home.name
        self.addCleanup(lambda: os.environ.pop("SPIDER_HOME", None))
        ws = Workspace({})
        self.addCleanup(ws.close)
        cfg = default_config()
        self.assertTrue(cfg.privacy.learn_from_project_data)
        self.assertTrue(cfg.privacy.explain_placeholders)
        cfg.privacy.skip_categories = ["IP"]
        cfg.privacy.learn_from_project_data = False
        cfg.privacy.learn_max_values = 123
        write_default_config(ws.paths, cfg)
        loaded = load_config(ws.paths)
        self.assertEqual(loaded.privacy.skip_categories, ["IP"])
        self.assertFalse(loaded.privacy.learn_from_project_data)
        self.assertEqual(loaded.privacy.learn_max_values, 123)


class CheapGainTests(unittest.TestCase):
    """Third pass, changes that cost few tokens (AUDIT.md section 12)."""

    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        os.environ["SPIDER_HOME"] = self.home.name
        self.addCleanup(self.home.cleanup)
        self.addCleanup(lambda: os.environ.pop("SPIDER_HOME", None))

    def agent(self, ws: Workspace):  # type: ignore[no-untyped-def]
        from spider_harness.agent import SpiderAgent
        from spider_harness.db import SpiderDB
        from tests.test_audit_regressions import Scripted

        db = SpiderDB(ws.paths.db_file)
        self.addCleanup(db.close)
        return SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)

    def history(self, size: int) -> list[dict]:
        messages: list[dict] = [{"role": "system", "content": "rules"}, {"role": "user", "content": "task"}]
        for index in range(6):
            messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{index}", "name": "fs", "arguments": {"action": "read"}}]})
            messages.append({"role": "tool", "tool_call_id": f"c{index}", "name": "fs", "content": "line\n" + "x" * size})
        return messages

    def test_a_short_history_is_left_untouched_so_the_prompt_cache_keeps_serving(self) -> None:
        ws = Workspace({})
        self.addCleanup(ws.close)
        # Tarantula uses 1-knob `history_tool_tokens` (4000) with `stepped_compaction` as trigger (`0` forces trim).
        ws.cfg.budgets.history_tool_tokens = 4000
        agent = self.agent(ws)
        small = self.history(400)
        before = json.dumps(small)
        agent._compact_mid_loop_messages(small)
        self.assertEqual(json.dumps(small), before)

    def test_a_long_history_is_trimmed_in_one_go(self) -> None:
        ws = Workspace({})
        self.addCleanup(ws.close)
        ws.cfg.budgets.history_tool_tokens = 4000
        agent = self.agent(ws)
        large = self.history(12_000)
        agent._compact_mid_loop_messages(large)
        summaries = [m for m in large if m["role"] == "tool" and "[tool summary]" in m["content"]]
        self.assertEqual(len(summaries), 4)  # every result but the last two
        before = json.dumps(large)
        agent._compact_mid_loop_messages(large)
        self.assertEqual(json.dumps(large), before)  # back under the trigger: nothing more is rewritten

    def test_the_prompt_asks_to_carry_on_and_commands_may_run_longer(self) -> None:
        from spider_harness.agent import _PERSIST_RULE, _SYSTEM_PROMPT, COMPACT_TOOLS
        from spider_harness.config import default_config

        self.assertIn("not a blocker", _PERSIST_RULE)
        self.assertNotIn("not a blocker", _SYSTEM_PROMPT)  # the rule can be switched off
        self.assertTrue(default_config().budgets.persist_rule)
        exec_tool = next(t for t in COMPACT_TOOLS if t["function"]["name"] == "exec")
        self.assertIn("max 900", exec_tool["function"]["parameters"]["properties"]["timeout"]["description"])

    def test_function_names_are_searchable_without_a_model(self) -> None:
        from spider_harness.db import SpiderDB
        from spider_harness.indexer import SpiderIndexer

        ws = Workspace({"timekeeper.py": "def rewind_messages(history):\n    return history[:-2]\n\n\nclass RollbackPlanner:\n    pass\n",
                        "other.py": "VALUE = 1\n"})
        self.addCleanup(ws.close)
        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            hits = [h["path"] for h in db.search_files("after a rewind the planner must roll back")]
        self.assertEqual(hits[:1], ["timekeeper.py"])


if __name__ == "__main__":
    unittest.main()
