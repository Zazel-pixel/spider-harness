"""SQLite + FTS5 graph database for spider-harness."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from .markdown_store import FileCard, ThemeCard, TurnSummaryCard, utc_now_iso
from .tool_tracker import ToolExecutionRecord


# Version of the tables below, stored in `PRAGMA user_version`. Raise it together with a migration in
# `_MIGRATIONS` whenever a table changes shape.
def _migrate_v2_tarantula_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS prey_nodes (
            id TEXT PRIMARY KEY,
            turn_number INTEGER NOT NULL,
            parent_id TEXT,
            depth INTEGER NOT NULL DEFAULT 0,
            goal TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            verify_command TEXT NOT NULL DEFAULT '',
            strategy_level INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_error_sig TEXT NOT NULL DEFAULT '',
            workaround_note TEXT NOT NULL DEFAULT '',
            resources_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS model_profiles (
            model_key TEXT PRIMARY KEY,
            current_tier TEXT NOT NULL DEFAULT 'standard',
            total_turns INTEGER NOT NULL DEFAULT 0,
            clean_streak INTEGER NOT NULL DEFAULT 0,
            discipline_error_streak INTEGER NOT NULL DEFAULT 0,
            total_discipline_errors INTEGER NOT NULL DEFAULT 0,
            difficulty_signals INTEGER NOT NULL DEFAULT 0,
            verified_tool_turns INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        """
    )


# A Prey team is a set of role sessions (lead, coordinator, worker, checker). A link is a message from
# one session to another: the brief of a session is exactly the payloads of the links that reach it.
_PREY_TEAM_SQL = """
    CREATE TABLE IF NOT EXISTS prey_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        turn_number INTEGER NOT NULL,
        role TEXT NOT NULL,
        subject TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'running',
        enforcement TEXT NOT NULL DEFAULT '',
        write_paths_json TEXT NOT NULL DEFAULT '[]',
        steps INTEGER NOT NULL DEFAULT 0,
        tool_calls INTEGER NOT NULL DEFAULT 0,
        denied INTEGER NOT NULL DEFAULT 0,
        tokens_in INTEGER NOT NULL DEFAULT 0,
        tokens_out INTEGER NOT NULL DEFAULT 0,
        report TEXT NOT NULL DEFAULT '',
        transcript TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        ended_at TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS prey_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        from_session INTEGER NOT NULL REFERENCES prey_sessions(id) ON DELETE CASCADE,
        to_session INTEGER NOT NULL REFERENCES prey_sessions(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_prey_sessions_turn ON prey_sessions(turn_number);
    CREATE INDEX IF NOT EXISTS idx_prey_sessions_subject ON prey_sessions(subject);
    CREATE INDEX IF NOT EXISTS idx_prey_links_to ON prey_links(to_session);
    CREATE INDEX IF NOT EXISTS idx_prey_links_from ON prey_links(from_session);
"""


def _migrate_v4_prey_team(conn: sqlite3.Connection) -> None:
    conn.executescript(_PREY_TEAM_SQL)


def _migrate_v3_tarantula_hardening(conn: sqlite3.Connection) -> None:
    fts_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'fts_files'"
    ).fetchone()
    if fts_row is not None and "porter" not in str(fts_row["sql"] or "").lower():
        conn.executescript(
            """
            DROP TABLE IF EXISTS fts_files;
            CREATE VIRTUAL TABLE fts_files USING fts5(
                path, summary, keywords, themes, tokenize='porter unicode61'
            );
            INSERT INTO fts_files(rowid, path, summary, keywords, themes)
            SELECT
                f.id,
                f.path,
                f.summary,
                COALESCE(
                    (
                        SELECT group_concat(k.term, ' ')
                        FROM file_keywords fk
                        JOIN keywords k ON k.id = fk.keyword_id
                        WHERE fk.file_id = f.id
                    ),
                    ''
                ),
                COALESCE(
                    (
                        SELECT group_concat(t.slug, ' ')
                        FROM file_themes ft
                        JOIN themes t ON t.id = ft.theme_id
                        WHERE ft.file_id = f.id
                    ),
                    ''
                )
            FROM files f;
            """
        )

    prey_cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(prey_nodes)").fetchall()
    }
    if prey_cols and "last_error_sig" not in prey_cols:
        conn.execute(
            "ALTER TABLE prey_nodes ADD COLUMN last_error_sig TEXT NOT NULL DEFAULT ''"
        )

    prof_cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(model_profiles)").fetchall()
    }
    if prof_cols:
        if "difficulty_signals" not in prof_cols:
            conn.execute(
                "ALTER TABLE model_profiles ADD COLUMN difficulty_signals INTEGER NOT NULL DEFAULT 0"
            )
        if "verified_tool_turns" not in prof_cols:
            conn.execute(
                "ALTER TABLE model_profiles ADD COLUMN verified_tool_turns INTEGER NOT NULL DEFAULT 0"
            )


SCHEMA_VERSION = 4
_MIGRATIONS: tuple[tuple[int, Any], ...] = (
    (2, _migrate_v2_tarantula_tables),
    (3, _migrate_v3_tarantula_hardening),
    (4, _migrate_v4_prey_team),
)


class SchemaTooNewError(ValueError):
    """The graph database was written by a newer version of the tool."""


# Function words (English and French) and the `.py` suffix: they match almost every file, so a request
# written in plain sentences turned unrelated files into "direct matches" and used up the 14 terms.
_FTS_STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could did do does for from had has have how i if in into is it
    its me my no not of on or our should so than that the their them then there these they this to too
    was we were what when where which who why will with would you your
    au aux avec ce ces cette dans de des du elle en est et il ils je la le les leur lui mais mes mon ne
    nous on ou où par pas pour qu que qui sa se ses son sont sur ta te tes ton tu un une vos votre vous
    py
    """.split()
)


def safe_fts_query(raw: str) -> str:
    """Convert arbitrary user or traceback text into a safe FTS5 OR query (function words dropped)."""
    low = (raw or "").lower()
    tokens = re.findall(r"[\w]+", low, flags=re.UNICODE)
    seen: set[str] = set()
    ordered: list[str] = []
    for m_hyph in re.finditer(r"\b[a-z0-9]+(?:-[a-z0-9]+)+\b", low):
        collapsed = m_hyph.group(0).replace("-", "")
        if len(collapsed) >= 3 and collapsed not in seen:
            seen.add(collapsed)
            ordered.append(collapsed)
    for tok in tokens:
        is_http_code = tok.isdigit() and len(tok) == 3 and 400 <= int(tok) <= 599
        if len(tok) < 2 or (tok.isdigit() and not is_http_code) or tok in seen:
            continue
        seen.add(tok)
        ordered.append(tok)
    content = [tok for tok in ordered if tok not in _FTS_STOPWORDS]
    # A request made only of function words keeps them: a weak query is better than none.
    return " OR ".join(f'"{tok}"' for tok in (content or ordered)[:14])


class SpiderDB:
    """SQLite database storing indexed files, keywords, themes, edges, turns, MCP cache, and tool calls."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;")
        try:
            self.init_schema()
        except Exception:
            self.conn.close()
            raise

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> SpiderDB:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def init_schema(self) -> None:
        cur = self.conn.cursor()
        found = int(cur.execute("PRAGMA user_version").fetchone()[0])
        if found > SCHEMA_VERSION:
            raise SchemaTooNewError(
                f"{self.db_path} has schema version {found}, newer than this tool ({SCHEMA_VERSION}). "
                "Upgrade spider-harness, or delete that file and run `spider sync` to rebuild it."
            )
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                keyword_file TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                lang TEXT NOT NULL,
                summary TEXT NOT NULL,
                keyword_origin TEXT NOT NULL DEFAULT 'ai',
                loc INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS keywords (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                term TEXT NOT NULL UNIQUE,
                doc_freq INTEGER NOT NULL DEFAULT 1,
                idf REAL NOT NULL DEFAULT 1.0
            );

            CREATE TABLE IF NOT EXISTS file_keywords (
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                keyword_id INTEGER NOT NULL REFERENCES keywords(id) ON DELETE CASCADE,
                weight REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (file_id, keyword_id)
            );

            CREATE TABLE IF NOT EXISTS themes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                theme_file TEXT NOT NULL,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                seed_keywords_json TEXT NOT NULL DEFAULT '[]',
                related_themes_json TEXT NOT NULL DEFAULT '[]',
                method_md TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS file_themes (
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                theme_id INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
                weight REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (file_id, theme_id)
            );

            CREATE TABLE IF NOT EXISTS theme_errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                theme_id INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                signature TEXT NOT NULL,
                cause TEXT NOT NULL,
                fix TEXT NOT NULL,
                prevention TEXT NOT NULL,
                occurrences INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active',
                last_seen TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                src_type TEXT NOT NULL,
                src_id INTEGER NOT NULL,
                dst_type TEXT NOT NULL,
                dst_id INTEGER NOT NULL,
                rel_type TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1.0,
                UNIQUE (src_type, src_id, dst_type, dst_id, rel_type)
            );

            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                turn_number INTEGER NOT NULL UNIQUE,
                request_summary TEXT NOT NULL,
                criteria_json TEXT NOT NULL,
                done_summary TEXT NOT NULL,
                remaining TEXT NOT NULL DEFAULT '',
                blockers_json TEXT NOT NULL DEFAULT '[]',
                files_touched_json TEXT NOT NULL,
                themes_json TEXT NOT NULL,
                log_file TEXT NOT NULL,
                summary_file TEXT NOT NULL,
                tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0,
                tokens_saved_est INTEGER NOT NULL DEFAULT 0,
                compacted_global INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mcp_tools (
                server TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                description TEXT NOT NULL,
                schema_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (server, tool_name)
            );

            CREATE TABLE IF NOT EXISTS tool_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                call_uuid TEXT NOT NULL UNIQUE,
                turn_number INTEGER NOT NULL,
                step_number INTEGER NOT NULL,
                provider_call_id TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL,
                args_hash TEXT NOT NULL,
                state_epoch INTEGER NOT NULL DEFAULT 0,
                launched INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                duplicate_of_uuid TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS web_cache (
                cache_key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                source_path TEXT NOT NULL,
                index_file TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                summary TEXT NOT NULL,
                sections_json TEXT NOT NULL DEFAULT '[]',
                keyword_origin TEXT NOT NULL DEFAULT 'ai',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS skill_keywords (
                skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
                keyword_id INTEGER NOT NULL REFERENCES keywords(id) ON DELETE CASCADE,
                weight REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (skill_id, keyword_id)
            );

            CREATE TABLE IF NOT EXISTS skill_themes (
                skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
                theme_id INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
                weight REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (skill_id, theme_id)
            );

            CREATE TABLE IF NOT EXISTS prey_nodes (
                id TEXT PRIMARY KEY,
                turn_number INTEGER NOT NULL,
                parent_id TEXT,
                depth INTEGER NOT NULL DEFAULT 0,
                goal TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                verify_command TEXT NOT NULL DEFAULT '',
                strategy_level INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_error_sig TEXT NOT NULL DEFAULT '',
                workaround_note TEXT NOT NULL DEFAULT '',
                resources_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_profiles (
                model_key TEXT PRIMARY KEY,
                current_tier TEXT NOT NULL DEFAULT 'standard',
                total_turns INTEGER NOT NULL DEFAULT 0,
                clean_streak INTEGER NOT NULL DEFAULT 0,
                discipline_error_streak INTEGER NOT NULL DEFAULT 0,
                total_discipline_errors INTEGER NOT NULL DEFAULT 0,
                difficulty_signals INTEGER NOT NULL DEFAULT 0,
                verified_tool_turns INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS fts_files USING fts5(
                path, summary, keywords, themes, tokenize='porter unicode61'
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS fts_themes USING fts5(
                slug, aliases, seed_keywords, method_md
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS fts_errors USING fts5(
                code, theme_slug, title, signature, cause, fix, prevention
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS fts_mcp USING fts5(
                server, tool_name, description
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS fts_skills USING fts5(
                slug, name, summary, keywords, themes
            );
            """
        )
        cols = {
            str(r["name"])
            for r in self.conn.execute("PRAGMA table_info(turns)").fetchall()
        }
        if "remaining" not in cols:
            self.conn.execute(
                "ALTER TABLE turns ADD COLUMN remaining TEXT NOT NULL DEFAULT ''"
            )
        if "blockers_json" not in cols:
            self.conn.execute(
                "ALTER TABLE turns ADD COLUMN blockers_json TEXT NOT NULL DEFAULT '[]'"
            )
        # A database from before versions existed (0) has the same tables as version 1.
        for version, migrate in _MIGRATIONS:
            if max(found, 1) < version <= SCHEMA_VERSION:
                migrate(self.conn)
        if found != SCHEMA_VERSION:
            self.conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
        self.conn.commit()

    def get_file_row(self, rel_path: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM files WHERE path = ?", (rel_path,)).fetchone()

    def list_all_files(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM files ORDER BY path").fetchall()

    def delete_missing_files(self, existing_paths: set[str]) -> int:
        rows = self.conn.execute("SELECT id, path FROM files").fetchall()
        removed = 0
        for row in rows:
            if row["path"] not in existing_paths:
                self.conn.execute("DELETE FROM files WHERE id = ?", (row["id"],))
                self.conn.execute("DELETE FROM fts_files WHERE rowid = ?", (row["id"],))
                removed += 1
        if removed:
            self.conn.commit()
        return removed

    def upsert_file_card(
        self,
        card: FileCard,
        keyword_file_rel: str,
        loc: int = 0,
        symbol_tokens: str = "",
    ) -> int:
        cur = self.conn.cursor()
        existing = cur.execute("SELECT id FROM files WHERE path = ?", (card.source,)).fetchone()
        now = card.updated_at or utc_now_iso()
        if existing:
            file_id = int(existing["id"])
            cur.execute(
                """
                UPDATE files
                SET keyword_file = ?, sha256 = ?, lang = ?, summary = ?,
                    keyword_origin = ?, loc = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    keyword_file_rel,
                    card.sha256,
                    card.lang,
                    card.summary,
                    card.keyword_origin,
                    loc,
                    now,
                    file_id,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO files (path, keyword_file, sha256, lang, summary, keyword_origin, loc, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card.source,
                    keyword_file_rel,
                    card.sha256,
                    card.lang,
                    card.summary,
                    card.keyword_origin,
                    loc,
                    now,
                ),
            )
            file_id = int(cur.lastrowid)

        cur.execute("DELETE FROM file_keywords WHERE file_id = ?", (file_id,))
        for kw in dict.fromkeys(k.strip().lower() for k in card.keywords if k.strip()):
            cur.execute("INSERT OR IGNORE INTO keywords (term) VALUES (?)", (kw,))
            kw_row = cur.execute("SELECT id FROM keywords WHERE term = ?", (kw,)).fetchone()
            if kw_row:
                cur.execute(
                    "INSERT OR REPLACE INTO file_keywords (file_id, keyword_id, weight) VALUES (?, ?, 1.0)",
                    (file_id, int(kw_row["id"])),
                )

        cur.execute("DELETE FROM file_themes WHERE file_id = ?", (file_id,))
        for slug in dict.fromkeys(t.strip().lower() for t in card.themes if t.strip()):
            t_row = cur.execute("SELECT id FROM themes WHERE slug = ?", (slug,)).fetchone()
            if t_row:
                cur.execute(
                    "INSERT OR REPLACE INTO file_themes (file_id, theme_id, weight) VALUES (?, ?, 1.0)",
                    (file_id, int(t_row["id"])),
                )

        fts_kw = " ".join(part for part in (" ".join(card.keywords), symbol_tokens.strip()) if part)
        cur.execute("DELETE FROM fts_files WHERE rowid = ?", (file_id,))
        cur.execute(
            "INSERT INTO fts_files (rowid, path, summary, keywords, themes) VALUES (?, ?, ?, ?, ?)",
            (
                file_id,
                card.source,
                card.summary,
                fts_kw,
                " ".join(card.themes),
            ),
        )
        self.conn.commit()
        return file_id

    def upsert_theme_card(self, card: ThemeCard, theme_file_rel: str) -> int:
        cur = self.conn.cursor()
        existing = cur.execute("SELECT id FROM themes WHERE slug = ?", (card.theme,)).fetchone()
        now = card.updated_at or utc_now_iso()
        aliases_json = json.dumps(card.aliases, ensure_ascii=False)
        seeds_json = json.dumps(card.seed_keywords, ensure_ascii=False)
        related_json = json.dumps(card.related_themes, ensure_ascii=False)

        if existing:
            theme_id = int(existing["id"])
            cur.execute(
                """
                UPDATE themes
                SET theme_file = ?, aliases_json = ?, seed_keywords_json = ?,
                    related_themes_json = ?, method_md = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    theme_file_rel,
                    aliases_json,
                    seeds_json,
                    related_json,
                    card.method_md,
                    now,
                    theme_id,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO themes (slug, theme_file, aliases_json, seed_keywords_json, related_themes_json, method_md, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card.theme,
                    theme_file_rel,
                    aliases_json,
                    seeds_json,
                    related_json,
                    card.method_md,
                    now,
                ),
            )
            theme_id = int(cur.lastrowid)

        old_err_ids = [
            int(r["id"])
            for r in cur.execute(
                "SELECT id FROM theme_errors WHERE theme_id = ?", (theme_id,)
            ).fetchall()
        ]
        for eid in old_err_ids:
            cur.execute("DELETE FROM fts_errors WHERE rowid = ?", (eid,))
        cur.execute("DELETE FROM theme_errors WHERE theme_id = ?", (theme_id,))

        for err in card.errors:
            cur.execute(
                """
                INSERT INTO theme_errors
                    (code, theme_id, title, signature, cause, fix, prevention, occurrences, status, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    err.code,
                    theme_id,
                    err.title,
                    err.signature,
                    err.cause,
                    err.fix,
                    err.prevention,
                    err.occurrences,
                    err.status,
                    err.last_seen,
                ),
            )
            err_id = int(cur.lastrowid)
            cur.execute(
                """
                INSERT INTO fts_errors (rowid, code, theme_slug, title, signature, cause, fix, prevention)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    err_id,
                    err.code,
                    card.theme,
                    err.title,
                    err.signature,
                    err.cause,
                    err.fix,
                    err.prevention,
                ),
            )

        cur.execute("DELETE FROM fts_themes WHERE rowid = ?", (theme_id,))
        cur.execute(
            "INSERT INTO fts_themes (rowid, slug, aliases, seed_keywords, method_md) VALUES (?, ?, ?, ?, ?)",
            (
                theme_id,
                card.theme,
                " ".join(card.aliases),
                " ".join(card.seed_keywords),
                card.method_md,
            ),
        )
        self.conn.commit()
        return theme_id

    def rebuild_idf_and_edges(
        self,
        file_imports_map: dict[str, list[str]],
        file_themes_map: dict[str, list[str]],
        coedits: dict[tuple[str, str], float] | None = None,
    ) -> int:
        """Recompute keyword IDF scores and rebuild all graph edges."""
        cur = self.conn.cursor()

        file_id_by_path = {
            r["path"]: int(r["id"]) for r in cur.execute("SELECT id, path FROM files").fetchall()
        }
        theme_id_by_slug = {
            r["slug"]: int(r["id"]) for r in cur.execute("SELECT id, slug FROM themes").fetchall()
        }

        cur.execute("DELETE FROM file_themes")
        for path, themes in file_themes_map.items():
            fid = file_id_by_path.get(path)
            if fid is None:
                continue
            for slug in themes:
                tid = theme_id_by_slug.get(slug)
                if tid is not None:
                    cur.execute(
                        "INSERT OR IGNORE INTO file_themes (file_id, theme_id, weight) VALUES (?, ?, 1.0)",
                        (fid, tid),
                    )

        cur.execute(
            """
            DELETE FROM keywords
            WHERE id NOT IN (SELECT keyword_id FROM file_keywords)
              AND id NOT IN (SELECT keyword_id FROM skill_keywords)
            """
        )
        total_files = max(1, len(file_id_by_path))
        kw_counts = cur.execute(
            "SELECT keyword_id, COUNT(*) AS df FROM file_keywords GROUP BY keyword_id"
        ).fetchall()
        for row in kw_counts:
            df = int(row["df"])
            idf = math.log((total_files + 1.0) / (df + 0.5)) + 1.0
            cur.execute(
                "UPDATE keywords SET doc_freq = ?, idf = ? WHERE id = ?",
                (df, round(idf, 4), int(row["keyword_id"])),
            )

        cur.execute("DELETE FROM edges WHERE src_type != 'skill'")

        def add_edge(src_type: str, src_id: int, dst_type: str, dst_id: int, rel: str, w: float) -> None:
            cur.execute(
                """
                INSERT INTO edges (src_type, src_id, dst_type, dst_id, rel_type, weight)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(src_type, src_id, dst_type, dst_id, rel_type)
                DO UPDATE SET weight = MAX(weight, excluded.weight)
                """,
                (src_type, src_id, dst_type, dst_id, rel, round(w, 4)),
            )

        for src_path, imports in file_imports_map.items():
            src_id = file_id_by_path.get(src_path)
            if src_id is None:
                continue
            for imp in imports:
                dst_id = file_id_by_path.get(imp)
                if dst_id is not None and dst_id != src_id:
                    add_edge("file", src_id, "file", dst_id, "IMPORTS", 1.0)
                    add_edge("file", dst_id, "file", src_id, "IMPORTS", 0.85)

        by_kw = cur.execute(
            """
            SELECT fk.keyword_id, fk.file_id, k.idf
            FROM file_keywords fk
            JOIN keywords k ON k.id = fk.keyword_id
            """
        ).fetchall()
        grouped: dict[int, tuple[float, list[int]]] = {}
        for row in by_kw:
            kid = int(row["keyword_id"])
            fid = int(row["file_id"])
            idf = float(row["idf"])
            if kid not in grouped:
                grouped[kid] = (idf, [])
            grouped[kid][1].append(fid)

        pair_weights: dict[tuple[int, int], float] = {}
        for idf, fids in grouped.values():
            if len(fids) < 2 or len(fids) > 25:
                continue
            fids_sorted = sorted(set(fids))
            for i in range(len(fids_sorted)):
                for j in range(i + 1, len(fids_sorted)):
                    pair = (fids_sorted[i], fids_sorted[j])
                    pair_weights[pair] = pair_weights.get(pair, 0.0) + idf

        for (f1, f2), raw_w in pair_weights.items():
            norm_w = min(1.0, raw_w / 4.0)
            if norm_w >= 0.15:
                add_edge("file", f1, "file", f2, "SHARES_KEYWORD", norm_w)
                add_edge("file", f2, "file", f1, "SHARES_KEYWORD", norm_w)

        ft_rows = cur.execute("SELECT file_id, theme_id FROM file_themes").fetchall()
        files_per_theme: dict[int, list[int]] = {}
        for row in ft_rows:
            fid = int(row["file_id"])
            tid = int(row["theme_id"])
            add_edge("file", fid, "theme", tid, "BELONGS_TO_THEME", 1.0)
            files_per_theme.setdefault(tid, []).append(fid)

        for fids in files_per_theme.values():
            fids_sorted = sorted(set(fids))
            if len(fids_sorted) > 60:
                # A theme this broad says little about any pair of its files, and pairwise edges grow with
                # the square of its size (200 files -> ~80,000 rows). BELONGS_TO_THEME edges remain.
                continue
            for i in range(len(fids_sorted)):
                for j in range(i + 1, len(fids_sorted)):
                    add_edge("file", fids_sorted[i], "file", fids_sorted[j], "SAME_THEME", 0.55)
                    add_edge("file", fids_sorted[j], "file", fids_sorted[i], "SAME_THEME", 0.55)

        if coedits:
            for (p1, p2), w in coedits.items():
                id1 = file_id_by_path.get(p1)
                id2 = file_id_by_path.get(p2)
                if id1 is not None and id2 is not None and id1 != id2:
                    add_edge("file", id1, "file", id2, "CO_EDITED", w)
                    add_edge("file", id2, "file", id1, "CO_EDITED", w)

        for t_row in cur.execute("SELECT id, related_themes_json FROM themes").fetchall():
            src_tid = int(t_row["id"])
            for rel_slug in json.loads(t_row["related_themes_json"]):
                dst_tid = theme_id_by_slug.get(rel_slug)
                if dst_tid is not None and dst_tid != src_tid:
                    add_edge("theme", src_tid, "theme", dst_tid, "THEME_LINK", 0.7)
                    add_edge("theme", dst_tid, "theme", src_tid, "THEME_LINK", 0.7)

        self.conn.commit()
        row = cur.execute("SELECT COUNT(*) AS c FROM edges").fetchone()
        return int(row["c"]) if row else 0

    def search_files(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        fts_q = safe_fts_query(query)
        if not fts_q:
            return []
        rows = self.conn.execute(
            """
            SELECT f.*, bm25(fts_files, 3.0, 2.5, 2.0, 0.8) AS rank
            FROM fts_files
            JOIN files f ON f.id = fts_files.rowid
            WHERE fts_files MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, limit),
        ).fetchall()
        found = [dict(r) for r in rows]
        # bm25() is negative, lower is better. `strength` compares each hit with the best one (1.0),
        # so the caller can tell a real match from a file that merely shares one common word.
        best = min((float(r["rank"]) for r in found), default=0.0)
        for r in found:
            r["strength"] = float(r["rank"]) / best if best < 0 else 1.0
        return found

    def search_themes(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        fts_q = safe_fts_query(query)
        if not fts_q:
            return []
        rows = self.conn.execute(
            """
            SELECT t.*, bm25(fts_themes) AS rank
            FROM fts_themes
            JOIN themes t ON t.id = fts_themes.rowid
            WHERE fts_themes MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_errors(
        self, query: str, theme_slugs: list[str] | None = None, limit: int = 6
    ) -> list[dict[str, Any]]:
        fts_q = safe_fts_query(query)
        if not fts_q:
            if theme_slugs:
                placeholders = ",".join("?" for _ in theme_slugs)
                rows = self.conn.execute(
                    f"""
                    SELECT te.*, t.slug AS theme_slug
                    FROM theme_errors te
                    JOIN themes t ON t.id = te.theme_id
                    WHERE t.slug IN ({placeholders})
                    ORDER BY te.occurrences DESC, te.last_seen DESC
                    LIMIT ?
                    """,
                    (*theme_slugs, limit),
                ).fetchall()
                return [dict(r) for r in rows]
            return []

        rows = self.conn.execute(
            """
            SELECT te.*, t.slug AS theme_slug, bm25(fts_errors) AS rank
            FROM fts_errors
            JOIN theme_errors te ON te.id = fts_errors.rowid
            JOIN themes t ON t.id = te.theme_id
            WHERE fts_errors MATCH ?
            ORDER BY rank, te.occurrences DESC
            LIMIT ?
            """,
            (fts_q, limit * 2),
        ).fetchall()
        results = [dict(r) for r in rows]
        if theme_slugs:
            preferred = set(theme_slugs)
            results.sort(
                key=lambda r: (0 if r["theme_slug"] in preferred else 1, -int(r["occurrences"]))
            )
        return results[:limit]

    def get_file_keywords(self, file_id: int) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT k.term
            FROM file_keywords fk
            JOIN keywords k ON k.id = fk.keyword_id
            WHERE fk.file_id = ?
            ORDER BY k.idf DESC, k.term
            """,
            (file_id,),
        ).fetchall()
        return [str(r["term"]) for r in rows]

    def get_file_themes(self, file_id: int) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT t.slug
            FROM file_themes ft
            JOIN themes t ON t.id = ft.theme_id
            WHERE ft.file_id = ?
            ORDER BY t.slug
            """,
            (file_id,),
        ).fetchall()
        return [str(r["slug"]) for r in rows]

    def get_file_neighbors(self, file_id: int, limit: int = 12) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT f.id, f.path, f.summary, f.keyword_file, e.rel_type, e.weight
            FROM edges e
            JOIN files f ON f.id = e.dst_id
            WHERE e.src_type = 'file' AND e.src_id = ? AND e.dst_type = 'file'
            ORDER BY e.weight DESC, f.path
            LIMIT ?
            """,
            (file_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_theme_bundle(self, slug: str) -> dict[str, Any] | None:
        t_row = self.conn.execute("SELECT * FROM themes WHERE slug = ?", (slug,)).fetchone()
        if not t_row:
            return None
        tid = int(t_row["id"])
        errs = self.conn.execute(
            """
            SELECT * FROM theme_errors
            WHERE theme_id = ?
            ORDER BY occurrences DESC, last_seen DESC
            """,
            (tid,),
        ).fetchall()
        files = self.conn.execute(
            """
            SELECT f.path, f.summary
            FROM file_themes ft
            JOIN files f ON f.id = ft.file_id
            WHERE ft.theme_id = ?
            ORDER BY f.path
            """,
            (tid,),
        ).fetchall()
        data = dict(t_row)
        data["errors"] = [dict(e) for e in errs]
        data["files"] = [dict(f) for f in files]
        return data

    def list_themes(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT t.*,
                   (SELECT COUNT(*) FROM file_themes ft WHERE ft.theme_id = t.id) AS file_count,
                   (SELECT COUNT(*) FROM theme_errors te WHERE te.theme_id = t.id) AS error_count,
                   (SELECT COUNT(*) FROM theme_errors te WHERE te.theme_id = t.id AND te.status = 'promoted') AS promoted_count
            FROM themes t
            ORDER BY t.slug
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_turn(self, card: TurnSummaryCard, summary_file_rel: str) -> None:
        self.conn.execute(
            """
            INSERT INTO turns (
                turn_number, request_summary, criteria_json, done_summary,
                remaining, blockers_json,
                files_touched_json, themes_json, log_file, summary_file,
                tokens_in, tokens_out, tokens_saved_est, compacted_global, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(turn_number) DO UPDATE SET
                request_summary = excluded.request_summary,
                criteria_json = excluded.criteria_json,
                done_summary = excluded.done_summary,
                remaining = excluded.remaining,
                blockers_json = excluded.blockers_json,
                files_touched_json = excluded.files_touched_json,
                themes_json = excluded.themes_json,
                log_file = excluded.log_file,
                summary_file = excluded.summary_file,
                tokens_in = excluded.tokens_in,
                tokens_out = excluded.tokens_out,
                tokens_saved_est = excluded.tokens_saved_est
            """,
            (
                card.turn_number,
                card.request_summary,
                json.dumps(card.criteria, ensure_ascii=False),
                card.done_summary,
                card.remaining,
                json.dumps(card.blockers, ensure_ascii=False),
                json.dumps(card.files_touched, ensure_ascii=False),
                json.dumps(card.themes, ensure_ascii=False),
                card.log_file,
                summary_file_rel,
                card.tokens_in,
                card.tokens_out,
                card.tokens_saved_est,
                card.created_at,
            ),
        )
        self.conn.commit()

    def get_next_turn_number(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(turn_number), 0) AS m FROM turns").fetchone()
        return int(row["m"]) + 1 if row else 1

    def get_recent_turns(self, limit: int = 3) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM turns ORDER BY turn_number DESC LIMIT ?",
            (limit,),
        ).fetchall()
        result = [dict(r) for r in rows]
        result.reverse()
        return result

    def mark_turns_compacted(self, up_to_turn_exclusive: int) -> None:
        self.conn.execute(
            "UPDATE turns SET compacted_global = 1 WHERE turn_number < ?",
            (up_to_turn_exclusive,),
        )
        self.conn.commit()

    def record_tool_call(self, rec: ToolExecutionRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO tool_calls (
                call_uuid, turn_number, step_number, provider_call_id,
                tool_name, args_hash, state_epoch, launched, status,
                duplicate_of_uuid, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.call_uuid,
                rec.turn_number,
                rec.step_number,
                rec.provider_call_id,
                rec.tool_name,
                rec.args_hash,
                rec.state_epoch,
                1 if rec.launched else 0,
                rec.status,
                rec.duplicate_of_uuid,
                rec.created_at,
            ),
        )
        self.conn.commit()

    def get_tool_call(self, call_uuid: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM tool_calls WHERE call_uuid = ?",
            (call_uuid,),
        ).fetchone()
        return dict(row) if row else None

    def list_turn_tool_calls(self, turn_number: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tool_calls WHERE turn_number = ? ORDER BY id ASC",
            (turn_number,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, utc_now_iso()),
        )
        self.conn.commit()

    def delete_state(self, key: str) -> None:
        self.conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
        self.conn.commit()

    def get_web_cache(self, cache_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT payload FROM web_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return str(row["payload"]) if row else None

    def set_web_cache(self, cache_key: str, kind: str, payload: str) -> None:
        self.conn.execute(
            """
            INSERT INTO web_cache (cache_key, kind, payload, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET payload = excluded.payload, created_at = excluded.created_at
            """,
            (cache_key, kind, payload, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_mcp_tools(self, server: str, tools: list[dict[str, Any]]) -> None:
        now = utc_now_iso()
        cur = self.conn.cursor()
        old_ids = [
            int(r["rowid"])
            for r in cur.execute("SELECT rowid FROM fts_mcp WHERE server = ?", (server,)).fetchall()
        ]
        for rid in old_ids:
            cur.execute("DELETE FROM fts_mcp WHERE rowid = ?", (rid,))
        cur.execute("DELETE FROM mcp_tools WHERE server = ?", (server,))

        for tool in tools:
            name = str(tool.get("name", "")).strip()
            if not name:
                continue
            desc = str(tool.get("description", "")).strip()
            schema_json = json.dumps(tool.get("inputSchema", {}), ensure_ascii=False)
            cur.execute(
                """
                INSERT INTO mcp_tools (server, tool_name, description, schema_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (server, name, desc, schema_json, now),
            )
            cur.execute(
                "INSERT INTO fts_mcp (server, tool_name, description) VALUES (?, ?, ?)",
                (server, name, desc),
            )
        self.conn.commit()

    def list_mcp_summary(self, server: str | None = None) -> list[dict[str, Any]]:
        if server:
            rows = self.conn.execute(
                "SELECT server, tool_name, description FROM mcp_tools WHERE server = ? ORDER BY tool_name",
                (server,),
            ).fetchall()
            return [dict(r) for r in rows]
        rows = self.conn.execute(
            """
            SELECT server, COUNT(*) AS tool_count
            FROM mcp_tools
            GROUP BY server
            ORDER BY server
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_mcp_tool(self, server: str, tool_name: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM mcp_tools WHERE server = ? AND tool_name = ?",
            (server, tool_name),
        ).fetchone()
        return dict(row) if row else None

    def find_mcp_tools_by_name(self, tool_name: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT server, tool_name, description, schema_json FROM mcp_tools WHERE LOWER(tool_name) = LOWER(?) ORDER BY server",
            (tool_name.strip(),),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_mcp_tools(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        fts_q = safe_fts_query(query)
        if not fts_q:
            rows = self.conn.execute(
                "SELECT server, tool_name, description, schema_json FROM mcp_tools ORDER BY server, tool_name LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        rows = self.conn.execute(
            """
            SELECT m.server, m.tool_name, m.description, m.schema_json, bm25(fts_mcp) AS rank
            FROM fts_mcp
            JOIN mcp_tools m ON m.server = fts_mcp.server AND m.tool_name = fts_mcp.tool_name
            WHERE fts_mcp MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_all_mcp_schemas(self) -> list[str]:
        rows = self.conn.execute("SELECT schema_json FROM mcp_tools").fetchall()
        return [str(r["schema_json"]) for r in rows]

    def get_skill_row(self, slug: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM skills WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None

    def list_all_skills(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM skills ORDER BY slug").fetchall()
        return [dict(r) for r in rows]

    def delete_missing_skills(self, existing_slugs: set[str]) -> int:
        rows = self.conn.execute("SELECT id, slug FROM skills").fetchall()
        removed = 0
        for r in rows:
            if r["slug"] not in existing_slugs:
                self.conn.execute("DELETE FROM skills WHERE id = ?", (r["id"],))
                self.conn.execute("DELETE FROM fts_skills WHERE rowid = ?", (r["id"],))
                removed += 1
        if removed:
            self.conn.commit()
        return removed

    def get_skill_keywords(self, skill_id: int) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT k.term
            FROM skill_keywords sk
            JOIN keywords k ON k.id = sk.keyword_id
            WHERE sk.skill_id = ?
            ORDER BY sk.weight DESC, k.term
            """,
            (skill_id,),
        ).fetchall()
        return [str(r["term"]) for r in rows]

    def get_skill_themes(self, skill_id: int) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT t.slug
            FROM skill_themes st
            JOIN themes t ON t.id = st.theme_id
            WHERE st.skill_id = ?
            ORDER BY st.weight DESC, t.slug
            """,
            (skill_id,),
        ).fetchall()
        return [str(r["slug"]) for r in rows]

    def upsert_skill(
        self,
        *,
        slug: str,
        name: str,
        source_path: str,
        index_file: str,
        sha256: str,
        summary: str,
        keywords: list[str],
        themes: list[str],
        sections: list[str],
        keyword_origin: str = "ai",
        updated_at: str | None = None,
    ) -> int:
        cur = self.conn.cursor()
        now = updated_at or utc_now_iso()
        existing = cur.execute("SELECT id FROM skills WHERE slug = ?", (slug,)).fetchone()
        sections_json = json.dumps(sections, ensure_ascii=False)
        if existing:
            skill_id = int(existing["id"])
            cur.execute(
                """
                UPDATE skills
                SET name = ?, source_path = ?, index_file = ?, sha256 = ?,
                    summary = ?, sections_json = ?, keyword_origin = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, source_path, index_file, sha256, summary, sections_json, keyword_origin, now, skill_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO skills (
                    slug, name, source_path, index_file, sha256,
                    summary, sections_json, keyword_origin, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (slug, name, source_path, index_file, sha256, summary, sections_json, keyword_origin, now),
            )
            skill_id = int(cur.lastrowid)

        cur.execute("DELETE FROM skill_keywords WHERE skill_id = ?", (skill_id,))
        clean_kws: list[str] = []
        for idx, raw_kw in enumerate(keywords):
            term = raw_kw.strip().lower()
            if not term or term in clean_kws:
                continue
            clean_kws.append(term)
            cur.execute("INSERT OR IGNORE INTO keywords(term) VALUES (?)", (term,))
            kw_id = int(cur.execute("SELECT id FROM keywords WHERE term = ?", (term,)).fetchone()["id"])
            weight = max(0.3, 1.0 - idx * 0.05)
            cur.execute(
                "INSERT OR REPLACE INTO skill_keywords(skill_id, keyword_id, weight) VALUES (?, ?, ?)",
                (skill_id, kw_id, weight),
            )

        cur.execute("DELETE FROM skill_themes WHERE skill_id = ?", (skill_id,))
        cur.execute("DELETE FROM edges WHERE src_type = 'skill' AND src_id = ?", (skill_id,))
        clean_themes: list[str] = []
        for tslug in themes:
            ts = tslug.strip().lower()
            if not ts or ts in clean_themes:
                continue
            clean_themes.append(ts)
            trow = cur.execute("SELECT id FROM themes WHERE slug = ?", (ts,)).fetchone()
            if trow:
                tid = int(trow["id"])
                cur.execute(
                    "INSERT OR REPLACE INTO skill_themes(skill_id, theme_id, weight) VALUES (?, ?, 1.0)",
                    (skill_id, tid),
                )
                cur.execute(
                    """
                    INSERT OR REPLACE INTO edges(src_type, src_id, dst_type, dst_id, rel_type, weight)
                    VALUES ('skill', ?, 'theme', ?, 'SKILL_THEME', 1.0)
                    """,
                    (skill_id, tid),
                )

        cur.execute("DELETE FROM fts_skills WHERE rowid = ?", (skill_id,))
        cur.execute(
            "INSERT INTO fts_skills(rowid, slug, name, summary, keywords, themes) VALUES (?, ?, ?, ?, ?, ?)",
            (skill_id, slug, name, summary, " ".join(clean_kws), " ".join(clean_themes)),
        )
        self.conn.commit()
        return skill_id

    def upsert_prey_node(self, node: dict[str, Any]) -> None:
        now = str(node.get("updated_at") or utc_now_iso())
        created = str(node.get("created_at") or now)
        res_val = node.get("resources_json")
        if isinstance(res_val, list):
            res_json = json.dumps(res_val, ensure_ascii=False)
        else:
            res_json = str(res_val or "[]")
        self.conn.execute(
            """
            INSERT OR REPLACE INTO prey_nodes (
                id, turn_number, parent_id, depth, goal, status, verify_command,
                strategy_level, attempts, last_error, last_error_sig, workaround_note,
                resources_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(node["id"]),
                int(node.get("turn_number", 0)),
                node.get("parent_id"),
                int(node.get("depth", 0)),
                str(node.get("goal") or ""),
                str(node.get("status") or "open"),
                str(node.get("verify_command") or ""),
                int(node.get("strategy_level", 0)),
                int(node.get("attempts", 0)),
                str(node.get("last_error") or ""),
                str(node.get("last_error_sig") or ""),
                str(node.get("workaround_note") or ""),
                res_json,
                created,
                now,
            ),
        )
        self.conn.commit()

    def list_prey_nodes(
        self,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = self.conn.execute(
                f"SELECT * FROM prey_nodes WHERE status IN ({placeholders}) ORDER BY turn_number, depth, created_at, id",
                tuple(statuses),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM prey_nodes ORDER BY turn_number, depth, created_at, id"
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_prey_nodes(
        self,
        all_nodes: bool = False,
        deferred: bool = False,
        stale: bool = False,
    ) -> int:
        if all_nodes:
            cur = self.conn.execute("DELETE FROM prey_nodes")
        else:
            statuses = ["solved"]
            if deferred:
                statuses.append("deferred")
            if stale:
                statuses.append("stale")
            placeholders = ",".join("?" for _ in statuses)
            cur = self.conn.execute(
                f"DELETE FROM prey_nodes WHERE status IN ({placeholders})",
                tuple(statuses),
            )
        self.conn.commit()
        return int(cur.rowcount or 0)

    # ---- Prey team: role sessions and the links between them -------------------------------------

    def create_prey_session(
        self,
        turn_number: int,
        role: str,
        *,
        subject: str = "",
        enforcement: str = "",
        write_paths: list[str] | None = None,
        status: str = "running",
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO prey_sessions (turn_number, role, subject, status, enforcement, write_paths_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(turn_number),
                str(role),
                str(subject),
                str(status),
                str(enforcement),
                json.dumps(list(write_paths or []), ensure_ascii=False),
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    _PREY_SESSION_FIELDS = (
        "status", "enforcement", "steps", "tool_calls", "denied", "tokens_in", "tokens_out", "report", "transcript",
    )

    def finish_prey_session(self, session_id: int, **fields: Any) -> None:
        """Close a session: only the known columns can be set, and `ended_at` is stamped."""
        cols = [k for k in fields if k in self._PREY_SESSION_FIELDS]
        sets = ", ".join(f"{k} = ?" for k in cols)
        params: list[Any] = [fields[k] for k in cols]
        self.conn.execute(
            f"UPDATE prey_sessions SET {sets + ', ' if sets else ''}ended_at = ? WHERE id = ?",
            (*params, utc_now_iso(), int(session_id)),
        )
        self.conn.commit()

    def add_prey_link(self, from_session: int, to_session: int, kind: str, payload: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO prey_links (from_session, to_session, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(from_session), int(to_session), str(kind), str(payload), utc_now_iso()),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def get_prey_session(self, session_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM prey_sessions WHERE id = ?", (int(session_id),)).fetchone()
        return dict(row) if row is not None else None

    def list_prey_sessions(self, turn_number: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if turn_number is None:
            rows = self.conn.execute(
                "SELECT * FROM (SELECT * FROM prey_sessions ORDER BY id DESC LIMIT ?) ORDER BY id", (int(limit),)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM prey_sessions WHERE turn_number = ? ORDER BY id LIMIT ?", (int(turn_number), int(limit))
            ).fetchall()
        return [dict(r) for r in rows]

    def list_prey_links(
        self,
        *,
        to_session: int | None = None,
        from_session: int | None = None,
        turn_number: int | None = None,
    ) -> list[dict[str, Any]]:
        """Links in the order they were written; filter by either end, or by the turn of the receiving session."""
        where, params = [], []
        if to_session is not None:
            where.append("l.to_session = ?")
            params.append(int(to_session))
        if from_session is not None:
            where.append("l.from_session = ?")
            params.append(int(from_session))
        if turn_number is not None:
            where.append("s.turn_number = ?")
            params.append(int(turn_number))
        sql = "SELECT l.* FROM prey_links l JOIN prey_sessions s ON s.id = l.to_session"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self.conn.execute(sql + " ORDER BY l.id", tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def earlier_prey_leads(self, subject: str, before_turn: int, limit: int = 2) -> list[dict[str, Any]]:
        """Closed lead sessions of earlier turns that hunted the same failing check, most recent first."""
        if not subject:
            return []
        rows = self.conn.execute(
            """
            SELECT * FROM prey_sessions
            WHERE role = 'lead' AND subject = ? AND turn_number < ? AND status != 'running' AND report != ''
            ORDER BY id DESC LIMIT ?
            """,
            (str(subject), int(before_turn), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def clear_prey_sessions(self) -> int:
        self.conn.execute("DELETE FROM prey_links")
        cur = self.conn.execute("DELETE FROM prey_sessions")
        self.conn.commit()
        return int(cur.rowcount or 0)

    def get_model_profile(self, model_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM model_profiles WHERE model_key = ?",
            (model_key,),
        ).fetchone()
        return dict(row) if row is not None else None

    def upsert_model_profile(self, profile: dict[str, Any]) -> None:
        now = str(profile.get("updated_at") or utc_now_iso())
        self.conn.execute(
            """
            INSERT OR REPLACE INTO model_profiles (
                model_key, current_tier, total_turns, clean_streak,
                discipline_error_streak, total_discipline_errors,
                difficulty_signals, verified_tool_turns, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(profile["model_key"]),
                str(profile.get("current_tier") or "standard"),
                int(profile.get("total_turns", 0)),
                int(profile.get("clean_streak", 0)),
                int(profile.get("discipline_error_streak", 0)),
                int(profile.get("total_discipline_errors", 0)),
                int(profile.get("difficulty_signals", 0)),
                int(profile.get("verified_tool_turns", 0)),
                now,
            ),
        )
        self.conn.commit()

    def clear_model_profiles(self) -> int:
        cur = self.conn.execute("DELETE FROM model_profiles")
        self.conn.commit()
        return int(cur.rowcount or 0)

    def list_model_profiles(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM model_profiles ORDER BY model_key"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        cur = self.conn.cursor()
        files_c = cur.execute("SELECT COUNT(*) AS c FROM files").fetchone()["c"]
        ai_files_c = cur.execute(
            "SELECT COUNT(*) AS c FROM files WHERE keyword_origin = 'ai'"
        ).fetchone()["c"]
        kw_c = cur.execute("SELECT COUNT(*) AS c FROM keywords").fetchone()["c"]
        themes_c = cur.execute("SELECT COUNT(*) AS c FROM themes").fetchone()["c"]
        skills_c = cur.execute("SELECT COUNT(*) AS c FROM skills").fetchone()["c"]
        errors_c = cur.execute("SELECT COUNT(*) AS c FROM theme_errors").fetchone()["c"]
        promoted_c = cur.execute(
            "SELECT COUNT(*) AS c FROM theme_errors WHERE status = 'promoted'"
        ).fetchone()["c"]
        edges_c = cur.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
        turns_row = cur.execute(
            """
            SELECT COUNT(*) AS c,
                   COALESCE(SUM(tokens_in), 0) AS tin,
                   COALESCE(SUM(tokens_out), 0) AS tout,
                   COALESCE(SUM(tokens_saved_est), 0) AS tsaved
            FROM turns
            """
        ).fetchone()
        mcp_c = cur.execute("SELECT COUNT(*) AS c FROM mcp_tools").fetchone()["c"]
        tc_launched = cur.execute(
            "SELECT COUNT(*) AS c FROM tool_calls WHERE launched = 1"
        ).fetchone()["c"]
        tc_dups = cur.execute(
            "SELECT COUNT(*) AS c FROM tool_calls WHERE status = 'duplicate_blocked'"
        ).fetchone()["c"]
        prey_open_c = cur.execute(
            "SELECT COUNT(*) AS c FROM prey_nodes WHERE status IN ('open', 'active')"
        ).fetchone()["c"]
        prey_def_c = cur.execute(
            "SELECT COUNT(*) AS c FROM prey_nodes WHERE status = 'deferred'"
        ).fetchone()["c"]
        return {
            "files": int(files_c),
            "files_ai": int(ai_files_c),
            "keywords": int(kw_c),
            "themes": int(themes_c),
            "skills": int(skills_c),
            "theme_errors": int(errors_c),
            "promoted_rules": int(promoted_c),
            "edges": int(edges_c),
            "turns": int(turns_row["c"]),
            "tokens_in": int(turns_row["tin"]),
            "tokens_out": int(turns_row["tout"]),
            "tokens_saved_est": int(turns_row["tsaved"]),
            "mcp_tools_cached": int(mcp_c),
            "tool_calls_launched": int(tc_launched),
            "tool_calls_duplicates_blocked": int(tc_dups),
            "open_prey_nodes": int(prey_open_c),
            "deferred_prey_nodes": int(prey_def_c),
        }
