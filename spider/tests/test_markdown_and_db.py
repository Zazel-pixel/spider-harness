"""Unit tests for Markdown frontmatter cards and SQLite/FTS5 store."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spider_harness.db import SpiderDB, safe_fts_query
from spider_harness.markdown_store import (
    FileCard,
    ThemeCard,
    ThemeError,
    encode_keyword_filename,
    parse_frontmatter,
    read_file_card,
    read_theme_card,
    render_frontmatter,
    write_file_card,
    write_theme_card,
)


class TestMarkdownAndDB(unittest.TestCase):
    def test_frontmatter_roundtrip_colons_and_lists(self) -> None:
        meta = {
            "source": "src/auth/jwt.py",
            "summary": "JWT validation: error handling #1, strict mode",
            "keywords": ["jwt", "security:token", "refresh-token"],
            "count": 42,
            "active": True,
        }
        rendered = render_frontmatter(meta, "## Notes\n\nCustom notes.")
        parsed_meta, parsed_body = parse_frontmatter(rendered)
        self.assertEqual(parsed_meta["source"], meta["source"])
        self.assertEqual(parsed_meta["summary"], meta["summary"])
        self.assertEqual(parsed_meta["keywords"], meta["keywords"])
        self.assertEqual(parsed_meta["count"], 42)
        self.assertIs(parsed_meta["active"], True)
        self.assertIn("Custom notes.", parsed_body)

    def test_encode_keyword_filename_collision_safe(self) -> None:
        a = encode_keyword_filename("a/b.py")
        b = encode_keyword_filename("a__b.py")
        self.assertNotEqual(a, b)
        self.assertEqual(a, "a__b.py.md")
        self.assertTrue(b.startswith("a__b.py__") and b.endswith(".md"))

    def test_file_and_theme_card_roundtrip_and_fts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fcard = FileCard(
                source="src/auth/jwt.py",
                sha256="abc123",
                lang="python",
                summary="Decode and verify JWT tokens.",
                keyword_origin="ai",
                keywords=["jwt", "token", "signature", "leeway"],
                themes=["authentication"],
                imports=["src/config.py"],
                notes_md="Never accept `alg: none`.",
            )
            fpath = root / "files" / "src__auth__jwt.py.md"
            write_file_card(fpath, fcard)
            loaded_f = read_file_card(fpath)
            self.assertEqual(loaded_f.keywords, fcard.keywords)
            self.assertEqual(loaded_f.themes, ["authentication"])
            self.assertEqual(loaded_f.notes_md, fcard.notes_md)

            tcard = ThemeCard(
                theme="authentication",
                aliases=["auth", "jwt"],
                seed_keywords=["token", "bearer"],
                related_themes=["security"],
                method_md="1. Check JWT config.\n2. Run pytest auth.",
                errors=[
                    ThemeError(
                        code="ERR-AUTH-001",
                        title="JWT clock skew",
                        status="promoted",
                        occurrences=3,
                        last_seen="2026-12-01T00:00:00Z",
                        signature="ExpiredSignatureError: leeway",
                        cause="Clock skew in tests",
                        fix="Inject now_fn and leeway=5",
                        prevention="Always inject clock in token validators.",
                    )
                ],
            )
            tpath = root / "themes" / "authentication.md"
            write_theme_card(tpath, tcard)
            err_path = root / "themes" / "authentication.errors.md"
            self.assertTrue(err_path.exists())
            self.assertIn("ERR-AUTH-001", err_path.read_text(encoding="utf-8"))
            self.assertNotIn("ERR-AUTH-001", tpath.read_text(encoding="utf-8"))

            loaded_t = read_theme_card(tpath)
            self.assertEqual(loaded_t.theme, "authentication")
            self.assertIn("Check JWT config", loaded_t.method_md)
            self.assertEqual(len(loaded_t.errors), 1)
            self.assertEqual(loaded_t.errors[0].code, "ERR-AUTH-001")
            self.assertEqual(loaded_t.errors[0].occurrences, 3)
            self.assertEqual(loaded_t.errors[0].status, "promoted")

            with SpiderDB(root / "graph.db") as db:
                db.upsert_theme_card(loaded_t, ".spider/themes/authentication.md")
                db.upsert_file_card(loaded_f, ".spider/files/src__auth__jwt.py.md", loc=30)

                q = safe_fts_query("File 'jwt.py', line 12: ExpiredSignatureError (leeway)!")
                self.assertTrue(q)
                files_hit = db.search_files("jwt.py: ExpiredSignatureError?")
                self.assertEqual(len(files_hit), 1)
                self.assertEqual(files_hit[0]["path"], "src/auth/jwt.py")

                err_hit = db.search_errors("Traceback: ExpiredSignatureError [leeway]!")
                self.assertEqual(len(err_hit), 1)
                self.assertEqual(err_hit[0]["code"], "ERR-AUTH-001")


if __name__ == "__main__":
    unittest.main()
