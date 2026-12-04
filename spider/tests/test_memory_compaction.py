"""Tests for dedicated .errors.md files, open error recording, inline summary (0 extra LLM calls), and global compaction."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest

from spider_harness.config import SpiderPaths, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse, MockLLMProvider
from spider_harness.markdown_store import read_project_file, read_theme_card, read_turn_summary_card
from spider_harness.memory import (
    CompactionManager,
    ThemeMemoryManager,
    extract_inline_pair,
    extract_inline_summary,
)


class TestMemoryAndCompaction(unittest.TestCase):
    def test_dedicated_error_file_open_record_and_auto_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            tm = ThemeMemoryManager()

            with SpiderDB(paths.db_file) as db:
                # Open error recorded immediately into `.spider/themes/tests-pytest.errors.md`
                open_err = tm.record_open_error(
                    paths,
                    db,
                    theme_slug="tests-pytest",
                    signature="sqlite3.OperationalError: database is locked",
                    context_detail="Command pytest failed (exit_code=1).",
                )
                self.assertEqual(open_err.status, "open")
                err_file = paths.themes_dir / "tests-pytest.errors.md"
                self.assertTrue(err_file.exists())
                self.assertIn("database is locked", err_file.read_text("utf-8"))

                # 1st resolution updates the open record in place -> resolved
                err1, prom1 = tm.record_or_update_error(
                    paths,
                    db,
                    theme_slug="tests-pytest",
                    title="SQLite locked",
                    signature="sqlite3.OperationalError: database is locked",
                    cause="Unclosed connection in test.",
                    fix="Use `with SpiderDB(...) as db:`.",
                    prevention="Always open SpiderDB with a context manager.",
                    auto_promote_threshold=2,
                )
                self.assertFalse(prom1)
                self.assertEqual(err1.occurrences, 1)
                self.assertEqual(err1.status, "resolved")

                # 0-token lookup from stderr traceback
                hits = tm.lookup_known_error(
                    db,
                    "Traceback...\nsqlite3.OperationalError: database is locked\n",
                    active_themes=["tests-pytest"],
                )
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["code"], err1.code)

                # The same failure is seen again in a LATER turn: that is a recurrence. (Occurrences are
                # counted where the failure is seen, once per turn; resolving twice is not recurring twice.)
                tm.begin_turn(2)
                tm.record_open_error(
                    paths,
                    db,
                    theme_slug="tests-pytest",
                    signature="sqlite3.OperationalError: database is locked",
                    context_detail="Command pytest failed (exit_code=1).",
                )

                # 2nd occurrence -> promoted directly into theme's working method
                err2, prom2 = tm.record_or_update_error(
                    paths,
                    db,
                    theme_slug="tests-pytest",
                    title="SQLite locked",
                    signature="sqlite3.OperationalError: database is locked",
                    cause="Unclosed connection.",
                    fix="Use `with SpiderDB(...) as db:`.",
                    prevention="Always open SpiderDB with a context manager.",
                    auto_promote_threshold=2,
                )
                self.assertTrue(prom2)
                self.assertEqual(err2.occurrences, 2)
                self.assertEqual(err2.status, "promoted")

                card = read_theme_card(paths.themes_dir / "tests-pytest.md")
                self.assertIn("Always open SpiderDB with a context manager.", card.method_md)

    def test_inline_summary_zero_extra_calls_and_global_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            cm = CompactionManager()

            def compact_ai_handler(messages, _tools, _json_mode):
                prompt = messages[-1]["content"]
                if "GLOBAL COMPACTION" in prompt:
                    return LLMResponse(
                        content=json.dumps(
                            {
                                "compacted_project_md": (
                                    "# Project Memory\n\n"
                                    "## Goal & Architecture\n"
                                    "- Python API + SQLite FTS5 validated.\n"
                                    "- HS256 JWT authentication.\n"
                                )
                            },
                            ensure_ascii=False,
                        )
                    )
                raise AssertionError("finalize_turn must NOT make extra LLM calls!")

            provider = MockLLMProvider(handler=compact_ai_handler)
            with SpiderDB(paths.db_file) as db:
                for n in range(1, 6):
                    extra_lines = []
                    if n == 1:
                        extra_lines.append("!: Python API + SQLite FTS5 validated.")
                        extra_lines.append("!: Transient debug note.")
                    elif n == 4:
                        extra_lines.append("!: HS256 JWT authentication.")
                    if n == 5:
                        extra_lines.append("-: Add integration test for auth refresh.")
                        extra_lines.append("x: Staging SMTP port 587 timed out.")
                    raw_reply = "\n".join(
                        [
                            f"Detailed reply turn {n}",
                            "<spider_pair>",
                            f"?: Summary Request #{n}",
                            f"=: Criterion A (Request #{n}); Tests green",
                            f"+: Completed work for Request #{n}.",
                            *extra_lines,
                            "</spider_pair>",
                        ]
                    )
                    clean_reply, inline_sum = extract_inline_pair(raw_reply)
                    self.assertEqual(clean_reply, f"Detailed reply turn {n}")
                    self.assertIsNotNone(inline_sum)

                    card, ext_in, ext_out = cm.finalize_turn(
                        paths=paths,
                        db=db,
                        provider=provider,
                        turn_number=n,
                        user_request=f"Request #{n}: implement feature {n}",
                        trace_events=[{"type": "tool_call", "tool": "exec", "output": f"detailed log turn {n}"}],
                        final_reply=clean_reply,
                        files_touched=[f"src/mod_{n}.py"],
                        active_themes=["core"],
                        tokens_in=100,
                        tokens_out=50,
                        tokens_saved_est=300,
                        inline_summary=inline_sum,
                    )
                    self.assertEqual(ext_in, 0)
                    self.assertEqual(ext_out, 0)
                    self.assertEqual(len(provider.calls), 0)
                    self.assertTrue((paths.root / card.log_file).exists())
                    sum_file = paths.turns_dir / f"turn-{n:04d}.summary.md"
                    self.assertTrue(sum_file.exists())
                    sum_text = sum_file.read_text(encoding="utf-8")
                    self.assertIn("?: ", sum_text)
                    self.assertIn("+: ", sum_text)
                    if n != 5:
                        self.assertNotIn("-: ", sum_text)
                        self.assertNotIn("x: ", sum_text)
                    read_back = read_turn_summary_card(sum_file)
                    self.assertEqual(read_back.request_summary, f"Summary Request #{n}")
                    self.assertEqual(read_back.criteria, [f"Criterion A (Request #{n})", "Tests green"])
                    if n == 5:
                        self.assertEqual(read_back.remaining, "Add integration test for auth refresh.")
                        self.assertEqual(read_back.blockers, ["Staging SMTP port 587 timed out."])

                self.assertIn("Transient debug note.", read_project_file(paths.project_file))

                gres = cm.global_compact(paths, db, provider, keep_last=3)
                self.assertEqual(len(provider.calls), 1)
                self.assertTrue((paths.root / gres.backup_file).exists())
                self.assertEqual(gres.kept_turn_numbers, [3, 4, 5])

                pruned_project = read_project_file(paths.project_file)
                self.assertNotIn("Transient debug note.", pruned_project)
                self.assertIn("HS256 JWT authentication.", pruned_project)

                self.assertIn("[T0003]", gres.active_memory_block)
                self.assertIn("[T0004]", gres.active_memory_block)
                self.assertIn("[T0005]", gres.active_memory_block)
                self.assertIn("-: Add integration test for auth refresh.", gres.active_memory_block)
                self.assertIn("x: Staging SMTP port 587 timed out.", gres.active_memory_block)
                self.assertNotIn("[T0001]", gres.active_memory_block)
                self.assertNotIn("[T0002]", gres.active_memory_block)

                for n in range(1, 6):
                    self.assertTrue((paths.logs_dir / f"turn-{n:04d}.log.md").exists())

    def test_legacy_spider_summary_fallback_and_db_migration(self) -> None:
        legacy_reply = (
            "All good.\n"
            '<spider_summary>{"request_summary":"Legacy req","criteria":["c1"],'
            '"done_summary":"Done legacy.","remaining":"Follow-up check","blockers":["Missing key"],'
            '"project_updates":[]}</spider_summary>'
        )
        clean, parsed = extract_inline_summary(legacy_reply)
        self.assertEqual(clean, "All good.")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["request_summary"], "Legacy req")
        self.assertEqual(parsed["remaining"], "Follow-up check")
        self.assertEqual(parsed["blockers"], ["Missing key"])

        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            # Simulate pre-migration turns table without `remaining` / `blockers_json`
            conn = sqlite3.connect(str(paths.db_file))
            conn.execute(
                """
                CREATE TABLE turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_number INTEGER NOT NULL UNIQUE,
                    request_summary TEXT NOT NULL,
                    criteria_json TEXT NOT NULL,
                    done_summary TEXT NOT NULL,
                    files_touched_json TEXT NOT NULL,
                    themes_json TEXT NOT NULL,
                    log_file TEXT NOT NULL,
                    summary_file TEXT NOT NULL,
                    tokens_in INTEGER NOT NULL DEFAULT 0,
                    tokens_out INTEGER NOT NULL DEFAULT 0,
                    tokens_saved_est INTEGER NOT NULL DEFAULT 0,
                    compacted_global INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            with SpiderDB(paths.db_file) as db:
                cols = {
                    str(r["name"])
                    for r in db.conn.execute("PRAGMA table_info(turns)").fetchall()
                }
                self.assertIn("remaining", cols)
                self.assertIn("blockers_json", cols)

    def test_global_compact_skips_llm_when_below_min_llm_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            cm = CompactionManager()

            def must_not_be_called(_messages, _tools, _json_mode):
                raise AssertionError("LLM must not be called when PROJECT.md is below min_llm_tokens")

            provider = MockLLMProvider(handler=must_not_be_called)
            with SpiderDB(paths.db_file) as db:
                gres = cm.global_compact(paths, db, provider, keep_last=3, min_llm_tokens=250)
                self.assertEqual(gres.tokens_in, 0)
                self.assertEqual(gres.tokens_out, 0)
                self.assertEqual(len(provider.calls), 0)
                self.assertTrue((paths.root / gres.backup_file).exists())


if __name__ == "__main__":
    unittest.main()
