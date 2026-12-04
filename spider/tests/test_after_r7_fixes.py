"""Two defects seen in the trial logs of the R7 measurement, fixed after it (not measured since).

* The harness crashed after the model's last answer when it wrote the index card of a file whose
  path is longer than a file name may be.
* `fs` refused an absolute path that points inside the project.

Offline: scripted model, real files.
"""

from __future__ import annotations

import unittest

from spider_harness.agent import SpiderAgent
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse
from spider_harness.markdown_store import encode_keyword_filename
from tests.test_audit_regressions import Scripted, Workspace, call

DEEP = "/".join(["exp_data", "evals", "run-" + "a" * 90, "warm=5000-lr=0p004-" + "b" * 90, "c" * 90])


class LongPathTests(unittest.TestCase):
    def test_a_card_name_fits_in_a_file_name_and_stays_distinct(self) -> None:
        one, two = encode_keyword_filename(DEEP + "/results.json"), encode_keyword_filename(DEEP + "/metrics.json")
        self.assertLessEqual(len(one.encode("utf-8")), 255)
        self.assertNotEqual(one, two)
        self.assertEqual(encode_keyword_filename("src/app.py"), "src__app.py.md")  # short names are unchanged

    def test_indexing_a_project_with_a_very_long_path_does_not_crash(self) -> None:
        ws = Workspace({DEEP + "/results.json": '{"score": 1}\n', "m.py": "x = 1\n"})
        self.addCleanup(ws.close)
        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            self.assertIsNotNone(db.get_file_row(DEEP + "/results.json"))
        self.assertTrue((ws.paths.files_dir / encode_keyword_filename(DEEP + "/results.json")).is_file())


class AbsolutePathTests(unittest.TestCase):
    def test_an_absolute_path_inside_the_project_is_read_like_the_relative_one(self) -> None:
        ws = Workspace({"notes/a.txt": "hello from inside\n"})
        ws.cfg.exec_policy.sandbox = "off"
        self.addCleanup(ws.close)
        absolute = str(ws.root.resolve() / "notes" / "a.txt")
        provider = Scripted([LLMResponse(tool_calls=[call("c1", "fs", action="read", path=absolute)]), LLMResponse(content="Read.")])
        with SpiderDB(ws.paths.db_file) as db:
            SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False, interactive=True).run_turn("Read notes/a.txt")
        self.assertIn("hello from inside", provider.prompts[1])

    def test_an_absolute_path_outside_the_project_is_still_refused_by_default(self) -> None:
        ws = Workspace({"m.py": "x = 1\n"})
        ws.cfg.exec_policy.sandbox = "off"
        self.addCleanup(ws.close)
        provider = Scripted([LLMResponse(tool_calls=[call("c1", "fs", action="read", path="/etc/hostname")]), LLMResponse(content="No.")])
        with SpiderDB(ws.paths.db_file) as db:
            SpiderAgent(ws.paths, db, ws.cfg, provider, auto_sync_before_turn=False, interactive=True).run_turn("Read /etc/hostname")
        self.assertIn("Relative path required", provider.prompts[1])


if __name__ == "__main__":
    unittest.main()
