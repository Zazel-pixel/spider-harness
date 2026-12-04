"""Graph traversal, Context Packer under strict token budget, and graph rendering."""

from __future__ import annotations

import ast
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import SkillsConfig, norm_rel, scrub_secrets
from .db import SpiderDB
from .mcp_bridge import format_compact_mcp_signature
from .skills import match_skills_for_context, select_skill_sections_bm25
from .tokens import estimate_tokens

_EXPLICIT_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\-])([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_./\-])"
)


def _find_explicit_files(
    query: str,
    db: SpiderDB,
    project_root: Path | None,
) -> list[str]:
    """Return up to 3 valid workspace file paths explicitly referenced in `query`."""
    found: list[str] = []
    root_res = project_root.resolve() if project_root is not None else None
    for m in _EXPLICIT_FILE_RE.finditer(query or ""):
        cand = norm_rel(m.group(1).strip("\"'`()[]{}").rstrip(".,:;"))
        if not cand or cand.startswith("/") or cand.startswith(".spider") or ".." in Path(cand).parts:
            continue
        if cand in found:
            continue
        is_valid = db.get_file_row(cand) is not None
        if not is_valid and root_res is not None:
            fp = (root_res / cand).resolve()
            if root_res in fp.parents and fp.is_file():
                is_valid = True
        if is_valid:
            found.append(cand)
            if len(found) >= 3:
                break
    return found


_SAFE_TEST_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")


def suggest_verify_command(
    db: SpiderDB,
    project_root: Path | None,
    target_paths: list[str],
) -> str | None:
    """Zero-token discovery of the best `unittest` verification command from the 3D import graph."""
    if not target_paths:
        return None

    candidate_tests: list[str] = []
    for raw in target_paths:
        norm = norm_rel(raw)
        fname = Path(norm).name
        if fname.startswith("test_") and norm.endswith(".py"):
            if norm not in candidate_tests:
                candidate_tests.append(norm)
            continue

        row = db.get_file_row(norm)
        if row is not None:
            fid = int(row["id"])
            for nb in db.get_file_neighbors(fid, limit=12):
                nb_path = str(nb["path"])
                if Path(nb_path).name.startswith("test_") and nb_path.endswith(".py"):
                    if nb_path not in candidate_tests:
                        candidate_tests.append(nb_path)

        if not candidate_tests and project_root is not None and norm.endswith(".py"):
            p = Path(norm)
            stem = p.stem
            parent = p.parent.name if p.parent.name and p.parent.name != "." else ""
            guesses = [f"tests/test_{stem}.py", f"test_{stem}.py"]
            if parent:
                guesses.insert(0, f"tests/test_{parent}_{stem}.py")
            root_res = project_root.resolve()
            for g in guesses:
                gp = (root_res / g).resolve()
                if root_res in gp.parents and gp.is_file():
                    candidate_tests.append(g)
                    break

    # The name comes from the repository, and the harness may run this command by itself: a name
    # that is not plain path characters is never put in a command line.
    candidate_tests = [c for c in candidate_tests if _SAFE_TEST_PATH_RE.fullmatch(c)]
    if not candidate_tests:
        return None
    return f"python3 -m unittest {shlex.quote(candidate_tests[0])}"


def _extract_file_skeleton(root: Path, rel_path: str) -> str:
    """Extract compact 0-token symbol + line-number skeleton for top-level Python declarations."""
    fpath = root / rel_path
    if fpath.suffix.lower() != ".py" or not fpath.is_file():
        return ""
    try:
        src = fpath.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return ""

    items: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            items.append(f"L{node.lineno} class {node.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            items.append(f"L{node.lineno} def {node.name}")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            items.append(f"L{node.lineno} {node.target.id}")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    items.append(f"L{node.lineno} {tgt.id}")
        if len(items) >= 8:
            break
    return "; ".join(items)


_FTS_STRONG_RATIO = 0.5  # share of the best full-text score a hit needs to count as a direct match


@dataclass(slots=True)
class ContextPack:
    """Compact context bundle generated from the file/theme graph."""

    text: str
    active_themes: list[str] = field(default_factory=list)
    selected_files: list[str] = field(default_factory=list)
    token_count: int = 0


class ContextPacker:
    """Builds token-bounded context from FTS5 seeds + 1-2 hop graph neighbors."""

    def build_context_pack(
        self,
        db: SpiderDB,
        query: str,
        focus_files: list[str] | None = None,
        budget_tokens: int = 1500,
        project_root: Path | None = None,
        skills_config: SkillsConfig | None = None,
        requested_skill: str | None = None,
    ) -> ContextPack:
        budget = max(250, budget_tokens)
        file_scores: dict[int, float] = {}
        file_rows: dict[int, dict[str, Any]] = {}
        file_rels: dict[int, set[str]] = {}
        theme_scores: dict[str, float] = {}

        for fpath in focus_files or []:
            norm = norm_rel(fpath)
            row = db.get_file_row(norm)
            if row:
                d = dict(row)
                fid = int(d["id"])
                file_rows[fid] = d
                file_scores[fid] = max(file_scores.get(fid, 0.0), 3.0)
                file_rels.setdefault(fid, set()).add("focus")

        explicit_files = _find_explicit_files(query, db, project_root)
        for epath in explicit_files:
            row = db.get_file_row(epath)
            if row:
                d = dict(row)
                fid = int(d["id"])
                file_rows[fid] = d
                file_scores[fid] = max(file_scores.get(fid, 0.0), 3.5)
                file_rels.setdefault(fid, set()).add("explicit")

        for idx, frow in enumerate(db.search_files(query, limit=6)):
            fid = int(frow["id"])
            file_rows[fid] = frow
            # A hit far below the best one shares a common word, nothing more: it stays a candidate
            # but is not a "direct match" (it no longer outranks the neighbours of a real match).
            strong = float(frow.get("strength", 1.0)) >= _FTS_STRONG_RATIO
            score = max(0.8, 2.5 - idx * 0.25) if strong else 0.6
            file_scores[fid] = max(file_scores.get(fid, 0.0), score)
            file_rels.setdefault(fid, set()).add("fts" if strong else "fts_weak")

        for idx, trow in enumerate(db.search_themes(query, limit=4)):
            slug = str(trow["slug"])
            theme_scores[slug] = max(theme_scores.get(slug, 0.0), 2.5 - idx * 0.3)

        if not file_rows:
            for row in db.list_all_files()[:6]:
                d = dict(row)
                fid = int(d["id"])
                file_rows[fid] = d
                file_scores[fid] = 0.5

        frontier = list(file_scores.keys())
        for hop in range(2):
            decay = 0.65 if hop == 0 else 0.35
            next_frontier: list[int] = []
            for src_fid in frontier:
                base_score = file_scores.get(src_fid, 1.0)
                for nb in db.get_file_neighbors(src_fid, limit=8):
                    nb_id = int(nb["id"])
                    prop = base_score * float(nb["weight"]) * decay
                    if nb_id not in file_rows:
                        file_rows[nb_id] = nb
                        next_frontier.append(nb_id)
                    file_scores[nb_id] = file_scores.get(nb_id, 0.0) + prop
                    file_rels.setdefault(nb_id, set()).add(str(nb["rel_type"]).lower())
            frontier = next_frontier

        # Direct matches (focus / explicit / full-text) always outrank files reached only through the graph.
        seed_ids = {fid for fid, rels in file_rels.items() if rels & {"focus", "explicit", "fts"}}
        ranked_files = sorted(
            file_rows.values(),
            key=lambda r: (
                0 if int(r["id"]) in seed_ids else 1,
                -file_scores.get(int(r["id"]), 0.0),
                str(r["path"]),
            ),
        )

        for frow in ranked_files[:6]:
            fid = int(frow["id"])
            f_score = file_scores.get(fid, 0.5)
            for slug in db.get_file_themes(fid):
                theme_scores[slug] = theme_scores.get(slug, 0.0) + f_score * 0.7

        active_themes = [
            slug
            for slug, _ in sorted(theme_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
        ]

        excerpt_section = ""
        excerpt_tokens = 0
        excerpt_paths: list[str] = list(explicit_files)
        for frow in ranked_files:
            cand_p = str(frow["path"])
            if cand_p not in excerpt_paths and not Path(cand_p).name.startswith("test_") and cand_p.endswith(".py"):
                excerpt_paths.append(cand_p)
                break

        if project_root is not None and excerpt_paths:
            excerpt_budget = min(480, int(budget * 0.38))
            ex_lines: list[str] = ["### Focused File Excerpts (ready to edit)"]
            added_ex = 0
            root_res = project_root.resolve()
            for rel in excerpt_paths:
                if added_ex >= 2:
                    break
                is_explicit = rel in explicit_files
                max_ex_lines = 60 if is_explicit else 40
                fp = (root_res / rel).resolve()
                if not (fp.is_file() and root_res in fp.parents):
                    continue
                try:
                    lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                if not (1 <= len(lines) <= max_ex_lines):
                    continue
                # Same masking as a file read through `fs`: an excerpt must not show what a read would hide.
                numbered = scrub_secrets("\n".join(f"{i}: {ln}" for i, ln in enumerate(lines, start=1)))
                block = f"#### `{rel}` (COMPLETE FILE, {len(lines)}/{len(lines)} lines — already loaded, skip fs.read)\n```text\n{numbered}\n```"
                cand_ex = "\n".join(ex_lines + [block])
                if estimate_tokens(cand_ex) <= excerpt_budget:
                    ex_lines.append(block)
                    added_ex += 1
            if added_ex > 0:
                excerpt_section = "\n".join(ex_lines)
                excerpt_tokens = estimate_tokens(excerpt_section)

        remaining_budget = max(200, budget - excerpt_tokens)
        mcp_summary = db.list_mcp_summary()
        matched_mcp = db.search_mcp_tools(query, limit=2) if mcp_summary else []
        theme_budget = int(remaining_budget * 0.42)
        if mcp_summary:
            mcp_budget = max(90 if matched_mcp else 60, int(remaining_budget * (0.15 if matched_mcp else 0.10)))
        else:
            mcp_budget = 0
        file_budget = max(100, remaining_budget - theme_budget - mcp_budget)

        sections: list[str] = []
        selected_files: list[str] = []

        theme_lines: list[str] = ["### Active Themes (Working Methods & Known Errors)"]
        if not active_themes:
            theme_lines.append("- No specific theme activated.")
        else:
            for slug in active_themes:
                bundle = db.get_theme_bundle(slug)
                if not bundle:
                    continue
                method = str(bundle.get("method_md") or "").strip()
                errs = bundle.get("errors") or []
                is_default_boilerplate = (
                    not errs
                    and "Inspect files linked to" in method
                    and "Run targeted tests for" in method
                )
                if is_default_boilerplate:
                    compact_theme = f"- `{slug}` (no recorded errors)"
                    if estimate_tokens("\n".join(theme_lines) + "\n" + compact_theme) <= theme_budget:
                        theme_lines.append(compact_theme)
                    continue

                cand_lines = [f"#### Theme `{slug}`"]
                if method:
                    cand_lines.append("Working method:")
                    m_lines = [ml for ml in method.splitlines() if ml.strip()]
                    learned = [ml for ml in m_lines if ml.lstrip().startswith("- [Learned rule")]
                    base = [ml for ml in m_lines if ml not in learned]
                    # Learned rules are appended at the END of the card: never let the cap hide them.
                    for ml in base[:4] + learned[-4:]:
                        cand_lines.append(f"  {ml}")
                if errs:
                    cand_lines.append("Known errors:")
                    for err in errs[:3]:
                        detail = (
                            f"cause: {err['cause']}"
                            if err["status"] == "open"
                            else f"fix: {err['fix']}"
                        )
                        cand_lines.append(
                            f"  - [{err['code']}] {err['title']} (occ={err['occurrences']}, {err['status']}) "
                            f"| sig=`{err['signature']}` | {detail}"
                        )
                candidate_block = "\n".join(cand_lines)
                if estimate_tokens("\n".join(theme_lines) + "\n" + candidate_block) <= theme_budget:
                    theme_lines.append(candidate_block)
                else:
                    compact_line = f"- `{slug}`: {len(errs)} known error(s)"
                    if estimate_tokens("\n".join(theme_lines) + "\n" + compact_line) <= theme_budget:
                        theme_lines.append(compact_line)
        sections.append("\n".join(theme_lines))

        file_lines: list[str] = ["### Linked Files Map (targeted reading via `fs`)"]
        if not ranked_files:
            file_lines.append("- No indexed files (`spider sync` required).")
        else:
            top_score = max(
                (file_scores.get(int(r["id"]), 0.0) for r in ranked_files),
                default=0.0,
            )
            for idx, frow in enumerate(ranked_files):
                if len(selected_files) >= 8:
                    break
                fid = int(frow["id"])
                rels = sorted(file_rels.get(fid, {"graph"}))
                f_score = file_scores.get(fid, 0.0)
                is_only_same_theme = set(rels) == {"same_theme"}
                if len(selected_files) >= 2 and is_only_same_theme and f_score < 0.45 * top_score:
                    continue
                kws = db.get_file_keywords(fid)[:5]
                fthemes = db.get_file_themes(fid)
                skel = (
                    _extract_file_skeleton(project_root, str(frow["path"]))
                    if project_root is not None and idx < 3
                    else ""
                )
                skel_part = f" | symbols: {skel}" if skel else ""
                line = (
                    f"- `{frow['path']}` ({', '.join(rels)}) — {frow['summary']} "
                    f"[keywords: {', '.join(kws)}; themes: {', '.join(fthemes) or '-'}{skel_part}]"
                )
                if estimate_tokens("\n".join(file_lines) + "\n" + line) <= file_budget:
                    file_lines.append(line)
                    selected_files.append(str(frow["path"]))
                elif len(selected_files) == 0:
                    file_lines.append(line[: max(80, file_budget * 3)])
                    selected_files.append(str(frow["path"]))
                    break
                else:
                    break
        sections.append("\n".join(file_lines))

        if excerpt_section:
            ex_targets = list(explicit_files) or [p for p in selected_files[:1]]
            if ex_targets and not any(Path(p).name.startswith("test_") for p in ex_targets):
                suggested = suggest_verify_command(db, project_root, ex_targets)
                if suggested:
                    excerpt_section += f"\n- Edit+verify in 1 call: pass `verify_command=\"{suggested}\"` to `fs`"
            sections.append(excerpt_section)

        if mcp_summary:
            mcp_lines: list[str] = ["### MCP Index (single `mcp` tool)"]
            srv_str = ", ".join(f"{r['server']} ({r['tool_count']})" for r in mcp_summary)
            cand_mcp = f"- Servers: {srv_str}. Single-pass: `mcp(action='call', target='tool', arguments={{...}})`."
            if estimate_tokens(cand_mcp) <= mcp_budget:
                mcp_lines.append(cand_mcp)
            else:
                mcp_lines.append(f"- Servers: {srv_str[: max(60, mcp_budget * 3)]}")
            for mr in matched_mcp:
                sig = format_compact_mcp_signature(
                    str(mr["server"]), str(mr["tool_name"]), str(mr.get("schema_json") or "{}")
                )
                hint = f"- Matched: `{sig}` — {str(mr['description'])[:90]}"
                if estimate_tokens("\n".join(mcp_lines + [hint])) <= mcp_budget:
                    mcp_lines.append(hint)
            sections.append("\n".join(mcp_lines))

        sk_cfg = skills_config or SkillsConfig()
        if sk_cfg.enabled:
            extra_sk_kws: list[str] = list(active_themes)
            for frow in ranked_files[:4]:
                extra_sk_kws.extend(db.get_file_keywords(int(frow["id"])))
            auto_skills, prop_skills = match_skills_for_context(db, query, extra_sk_kws, sk_cfg)
            if requested_skill:
                req_row = db.get_skill_row(requested_skill.strip().lower())
                if req_row is not None and all(r["slug"] != req_row["slug"] for r in auto_skills):
                    auto_skills.insert(0, {**req_row, "overlap": 99, "shared_keywords": []})
                    prop_skills = [p for p in prop_skills if p["slug"] != req_row["slug"]]

            if auto_skills or prop_skills:
                used_so_far = estimate_tokens("\n\n".join(sections))
                avail_skill_budget = max(0, budget - used_so_far - 15)
                skill_cap = min(sk_cfg.max_skill_tokens, avail_skill_budget)
                if requested_skill and auto_skills:
                    skill_cap = max(skill_cap, min(sk_cfg.max_skill_tokens, budget // 2))
                sk_lines: list[str] = ["### Relevant Skills"]
                for sk in auto_skills:
                    if skill_cap < 40:
                        break
                    src_p = Path(str(sk["source_path"]))
                    excerpt = select_skill_sections_bm25(src_p, query=query, max_tokens=min(skill_cap, sk_cfg.max_skill_tokens))
                    if excerpt:
                        block = f"#### Skill `{sk['name']}` ({sk['overlap']} shared kw)\n{excerpt}"
                    else:
                        block = f"- Skill `{sk['name']}`: {sk['summary']}"
                    blk_toks = estimate_tokens(block)
                    if blk_toks <= skill_cap:
                        sk_lines.append(block)
                        skill_cap -= blk_toks
                for sk in prop_skills:
                    hint = (
                        f"- Available skill `{sk['name']}` ({sk['overlap']} shared kw): "
                        f"{sk['summary']} — load via `ctx(query='...', skill='{sk['slug']}')`"
                    )
                    h_toks = estimate_tokens(hint)
                    if h_toks <= max(skill_cap, 35):
                        sk_lines.append(hint)
                        skill_cap = max(0, skill_cap - h_toks)
                if len(sk_lines) > 1:
                    sections.append("\n".join(sk_lines))

        full_text = "\n\n".join(sections).strip()
        if estimate_tokens(full_text) > budget:
            lo = 0
            hi = len(full_text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if estimate_tokens(full_text[:mid]) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            full_text = full_text[:lo].rstrip()
        return ContextPack(
            text=full_text,
            active_themes=active_themes,
            selected_files=selected_files,
            token_count=estimate_tokens(full_text),
        )


def render_graph(db: SpiderDB, target: str | None = None, fmt: str = "text") -> str:
    """Render the file/theme relationship graph in compact text or Mermaid."""
    files = {int(r["id"]): dict(r) for r in db.list_all_files()}
    themes = {int(r["id"]): dict(r) for r in db.list_themes()}

    if target:
        norm = norm_rel(target)
        frow = db.get_file_row(norm)
        t_bundle = db.get_theme_bundle(norm)
        if frow:
            fid = int(frow["id"])
            nbs = db.get_file_neighbors(fid, limit=20)
            fthemes = db.get_file_themes(fid)
            kws = db.get_file_keywords(fid)
            if fmt == "mermaid":
                lines = ["flowchart LR", f'  F{fid}["{frow["path"]}"]']
                for t in fthemes:
                    lines.append(f'  T_{t}(("{t}"))')
                    lines.append(f"  F{fid} -->|THEME| T_{t}")
                for nb in nbs:
                    lines.append(f'  F{nb["id"]}["{nb["path"]}"]')
                    lines.append(f'  F{fid} -->|{nb["rel_type"]} {nb["weight"]:.2f}| F{nb["id"]}')
                return "\n".join(lines)
            lines = [
                f"File: {frow['path']}",
                f"Keyword card: {frow['keyword_file']}",
                f"Keywords: {', '.join(kws)}",
                f"Themes: {', '.join(fthemes) or '-'}",
                "Neighbors:",
            ]
            for nb in nbs:
                lines.append(f"  - [{nb['rel_type']} {nb['weight']:.2f}] {nb['path']} — {nb['summary']}")
            return "\n".join(lines)

        if t_bundle:
            if fmt == "mermaid":
                tid = int(t_bundle["id"])
                lines = ["flowchart LR", f'  T{tid}(("{t_bundle["slug"]}"))']
                for f in t_bundle["files"]:
                    lines.append(f'  F_{abs(hash(f["path"])) % 10000}["{f["path"]}"] --> T{tid}')
                return "\n".join(lines)
            lines = [
                f"Theme: {t_bundle['slug']} ({t_bundle['theme_file']})",
                f"Files ({len(t_bundle['files'])}):",
            ]
            for f in t_bundle["files"]:
                lines.append(f"  - {f['path']}: {f['summary']}")
            lines.append(f"Errors ({len(t_bundle['errors'])}):")
            for e in t_bundle["errors"]:
                lines.append(f"  - {e['code']} [{e['status']}] {e['title']} (occ={e['occurrences']})")
            return "\n".join(lines)

        return f"Target not found in graph: {target}"

    edges = db.conn.execute(
        "SELECT src_type, src_id, dst_type, dst_id, rel_type, weight FROM edges ORDER BY weight DESC LIMIT 60"
    ).fetchall()
    if fmt == "mermaid":
        lines = ["flowchart LR"]
        for e in edges:
            st, sid, dt, did = e["src_type"], int(e["src_id"]), e["dst_type"], int(e["dst_id"])
            if st == "file" and sid in files:
                s_lbl = files[sid]["path"]
                s_node = f'F{sid}["{s_lbl}"]'
            elif st == "theme" and sid in themes:
                s_lbl = themes[sid]["slug"]
                s_node = f'T{sid}(("{s_lbl}"))'
            else:
                continue
            if dt == "file" and did in files:
                d_lbl = files[did]["path"]
                d_node = f'F{did}["{d_lbl}"]'
            elif dt == "theme" and did in themes:
                d_lbl = themes[did]["slug"]
                d_node = f'T{did}(("{d_lbl}"))'
            else:
                continue
            lines.append(f"  {s_node} -->|{e['rel_type']}| {d_node}")
        return "\n".join(lines)

    lines = [
        f"spider-harness graph: {len(files)} file(s), {len(themes)} theme(s), {len(edges)} edge(s) shown"
    ]
    for e in edges[:30]:
        st, sid, dt, did = e["src_type"], int(e["src_id"]), e["dst_type"], int(e["dst_id"])
        s_name = files[sid]["path"] if st == "file" and sid in files else themes.get(sid, {}).get("slug", "?")
        d_name = files[did]["path"] if dt == "file" and did in files else themes.get(did, {}).get("slug", "?")
        lines.append(f"  - {s_name} --[{e['rel_type']} {float(e['weight']):.2f}]--> {d_name}")
    return "\n".join(lines)
