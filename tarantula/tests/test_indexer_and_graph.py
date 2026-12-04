"""Tests for automatic AI keyword generation, graph edges, and ContextPacker."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.graph import ContextPacker, render_graph
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, MockLLMProvider
from spider_harness.markdown_store import encode_keyword_filename, read_file_card


class TestIndexerAndGraph(unittest.TestCase):
    def _mock_ai_handler(self, messages, _tools, _json_mode):
        user_msg = messages[-1]["content"]
        if "File: src/config.py" in user_msg:
            payload = {
                "summary": "JWT parameters and secret env references.",
                "keywords": ["jwt", "settings", "secret", "leeway", "config"],
                "themes": ["authentication"],
                "new_theme_methods": {
                    "authentication": "1. Load settings before JWT validation.\n2. Test expiration edge cases."
                },
            }
        elif "File: src/jwt_auth.py" in user_msg:
            payload = {
                "summary": "Validation and signing of JWT tokens.",
                "keywords": ["jwt", "token", "signature", "decode", "leeway"],
                "themes": ["authentication"],
                "new_theme_methods": {},
            }
        else:
            payload = {
                "summary": "HTTP handler protecting the /profile endpoint.",
                "keywords": ["http", "route", "bearer", "token", "profile"],
                "themes": ["http-api"],
                "new_theme_methods": {
                    "http-api": "1. Verify HTTP 401/403 status codes and Bearer headers."
                },
            }
        return LLMResponse(content=json.dumps(payload, ensure_ascii=False))

    def test_ai_sync_creates_cards_themes_edges_and_bounded_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "config.py").write_text(
                'JWT_ALG = "HS256"\nJWT_LEEWAY = 5\n', encoding="utf-8"
            )
            (root / "src" / "jwt_auth.py").write_text(
                "from src.config import JWT_ALG, JWT_LEEWAY\n\ndef verify_token(tok: str) -> bool:\n    return bool(tok and JWT_ALG and JWT_LEEWAY)\n",
                encoding="utf-8",
            )
            (root / "src" / "routes.py").write_text(
                "from src.jwt_auth import verify_token\n\ndef profile_handler(tok: str) -> int:\n    return 200 if verify_token(tok) else 401\n",
                encoding="utf-8",
            )

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            provider = MockLLMProvider(handler=self._mock_ai_handler)

            with SpiderDB(paths.db_file) as db:
                rep = SpiderIndexer().sync(paths, db, cfg, provider=provider, full=True)
                self.assertEqual(rep.scanned_files, 3)
                self.assertEqual(rep.ai_updated, 3)
                self.assertIn("authentication", rep.themes_created)
                self.assertGreater(rep.edges_count, 0)

                kw_card_path = paths.files_dir / encode_keyword_filename("src/jwt_auth.py")
                self.assertTrue(kw_card_path.exists())
                card = read_file_card(kw_card_path)
                self.assertEqual(card.keyword_origin, "ai")
                self.assertIn("jwt", card.keywords)
                self.assertIn("src/config.py", card.imports)

                auth_theme_path = paths.themes_dir / "authentication.md"
                self.assertTrue(auth_theme_path.exists())
                self.assertIn("Load settings before JWT validation", auth_theme_path.read_text("utf-8"))

                pack = ContextPacker().build_context_pack(
                    db, query="verify jwt token", budget_tokens=450, project_root=root
                )
                self.assertLessEqual(pack.token_count, 450)
                self.assertIn("authentication", pack.active_themes)
                self.assertIn("src/jwt_auth.py", pack.selected_files)
                self.assertIn("Working method", pack.text)
                self.assertIn("symbols:", pack.text)
                self.assertIn("verify_token", pack.text)

                mermaid = render_graph(db, fmt="mermaid")
                self.assertIn("flowchart LR", mermaid)
                self.assertIn("IMPORTS", mermaid)

    def test_context_pack_preinjects_small_explicit_file_and_collapses_boilerplate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tiny.py").write_text("VALUE = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db,
                    query="Update VALUE in `tiny.py`",
                    budget_tokens=400,
                    project_root=root,
                )
                self.assertLessEqual(pack.token_count, 400)
                self.assertIn("Focused File Excerpts", pack.text)
                self.assertIn("1: VALUE = 1", pack.text)
                self.assertIn("(no recorded errors)", pack.text)
                self.assertNotIn("### MCP Index", pack.text)

    def test_context_pack_preinjects_top_short_source_file_without_explicit_name_and_caps_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "security.py").write_text("JWT_LEEWAY_SECONDS = 0\n", encoding="utf-8")
            for i in range(7):
                (root / f"mod_{i}.py").write_text(f"VAL_{i} = {i}\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db,
                    query="fix jwt leeway seconds",
                    budget_tokens=700,
                    project_root=root,
                )
                self.assertLessEqual(len(pack.selected_files), 5)
                self.assertIn("Focused File Excerpts", pack.text)
                self.assertIn("1: JWT_LEEWAY_SECONDS = 0", pack.text)


if __name__ == "__main__":
    unittest.main()
