"""Command-line interface for spider-harness (`spider` / `python3 -m spider_harness`)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .agent import SpiderAgent
from .config import (
    SpiderPaths,
    apply_permissions_profile,
    default_config,
    ensure_spider_dirs,
    load_config,
    write_default_config,
)
from .db import SpiderDB
from .graph import ContextPacker, render_graph
from .indexer import SpiderIndexer
from .llm import LLMProviderError, build_provider
from .markdown_store import (
    DEFAULT_PROJECT_TEMPLATE,
    ThemeCard,
    slugify,
    write_project_file,
    write_theme_card,
)
from .mcp_bridge import MCPBridge, MCPBridgeError
from .memory import CompactionManager, ThemeMemoryManager
from .skills import SkillWeaver, select_skill_sections_bm25
from .tokens import read_run_slice
from .web_search import WebTool, WebToolError


def _parse_lines_arg(raw: str) -> tuple[int, int]:
    if "-" in raw:
        a, b = raw.split("-", 1)
        return max(1, int(a)), max(1, int(b))
    val = max(1, int(raw))
    return val, val + 79


def _cmd_init(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = default_config(default_provider=args.provider, model_override=args.model)
    write_default_config(paths, cfg)
    if not paths.project_file.exists():
        write_project_file(paths.project_file, DEFAULT_PROJECT_TEMPLATE)
    ignore_file = paths.spider_dir / ".gitignore"
    if not ignore_file.exists():
        # Logs and run outputs hold file contents and command output: keep them out of commits by default.
        ignore_file.write_text("graph.db*\nruns/\nlogs/\n", encoding="utf-8")
    with SpiderDB(paths.db_file):
        pass
    print(f"spider-harness initialized in {paths.spider_dir}")
    print(f"- Config: {paths.config_file}")
    print(f"- Project memory: {paths.project_file}")
    print(f"- Graph database: {paths.db_file}")
    return 0


def _cmd_sync(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    provider = None
    if not args.no_ai and (args.ai or cfg.budgets.ai_index):
        try:
            provider = build_provider(cfg, provider_name=args.provider, model_override=args.model)
        except LLMProviderError as exc:
            print(f"[warning] Indexing without AI ({exc})", file=sys.stderr)

    with SpiderDB(paths.db_file) as db:
        rep = SpiderIndexer().sync(paths, db, cfg, provider=provider, full=args.full)

    print(
        f"Sync complete: {rep.scanned_files} file(s) scanned | "
        f"AI={rep.ai_updated} | fallback={rep.fallback_updated} | "
        f"unchanged={rep.unchanged} | removed={rep.removed} | edges={rep.edges_count}"
    )
    if rep.themes_created:
        print(f"Themes created: {', '.join(rep.themes_created)}")
    for line in rep.errors[:10]:
        print(f"[warning] structure not extracted for {line}", file=sys.stderr)
    return 0


def _cmd_ctx(paths: SpiderPaths, args: argparse.Namespace) -> int:
    cfg = load_config(paths)
    budget = args.budget or cfg.budgets.context_pack_tokens
    with SpiderDB(paths.db_file) as db:
        pack = ContextPacker().build_context_pack(
            db,
            query=args.query,
            focus_files=args.file,
            budget_tokens=budget,
            project_root=paths.root,
            skills_config=cfg.skills,
            requested_skill=args.skill,
        )
    print(pack.text)
    print(
        f"\n[Context Pack: ~{pack.token_count} tokens | themes={pack.active_themes} | files={len(pack.selected_files)}]"
    )
    return 0


def _cmd_skills(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    sub = args.skills_cmd
    if sub == "weave":
        provider = None
        if not args.no_ai:
            try:
                provider = build_provider(cfg, provider_name=args.provider, model_override=args.model)
            except LLMProviderError as exc:
                print(f"[warning] Weaving without AI ({exc})", file=sys.stderr)
        with SpiderDB(paths.db_file) as db:
            rep = SkillWeaver().weave(paths, db, cfg.skills, provider=provider, full=args.full)
        print(
            f"Skill weave complete: {rep.scanned} scanned | AI={rep.ai_woven} | "
            f"fallback={rep.fallback_woven} | unchanged={rep.unchanged} | removed={rep.removed}"
        )
        return 0

    with SpiderDB(paths.db_file) as db:
        if sub == "list":
            rows = db.list_all_skills()
            if not rows:
                print("No woven skills recorded. Run `spider skills weave`.")
                return 0
            for r in rows:
                kws = ", ".join(db.get_skill_keywords(int(r["id"]))[:6])
                print(f"- {r['slug']} ({r['keyword_origin']}): {r['summary']} [kw: {kws}]")
            return 0

        if sub == "show":
            row = db.get_skill_row(slugify(args.slug))
            if row is None:
                print(f"Skill not found: {args.slug}", file=sys.stderr)
                return 1
            print(f"Skill: {row['name']} ({row['slug']})")
            print(f"Source (read-only): {row['source_path']}")
            print(f"Summary: {row['summary']}")
            print(f"Keywords: {', '.join(db.get_skill_keywords(int(row['id'])))}")
            if args.query:
                print("\n--- BM25 Excerpt ---")
                print(select_skill_sections_bm25(Path(str(row["source_path"])), args.query, max_tokens=cfg.skills.max_skill_tokens))
            return 0

    return 1


def _cmd_graph(paths: SpiderPaths, args: argparse.Namespace) -> int:
    with SpiderDB(paths.db_file) as db:
        print(render_graph(db, target=args.target, fmt=args.format))
    return 0


def _cmd_theme(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    sub = args.theme_cmd
    with SpiderDB(paths.db_file) as db:
        if sub == "list":
            rows = db.list_themes()
            if not rows:
                print("No themes recorded.")
                return 0
            for r in rows:
                print(
                    f"- {r['slug']} (files={r['file_count']}, errors={r['error_count']}, promoted={r['promoted_count']})"
                )
            return 0

        if sub == "show":
            slug = slugify(args.slug)
            tpath = paths.themes_dir / f"{slug}.md"
            if not tpath.exists():
                print(f"Theme not found: {slug}", file=sys.stderr)
                return 1
            print(tpath.read_text(encoding="utf-8"))
            err_path = paths.themes_dir / f"{slug}.errors.md"
            if err_path.exists():
                print(err_path.read_text(encoding="utf-8"))
            return 0

        if sub == "create":
            slug = slugify(args.slug)
            tpath = paths.themes_dir / f"{slug}.md"
            method = args.method or (
                f"1. Review documentation and known errors for `{slug}`.\n"
                f"2. Test changes before finalizing."
            )
            card = ThemeCard(theme=slug, aliases=[slug], method_md=method)
            write_theme_card(tpath, card)
            db.upsert_theme_card(card, f".spider/themes/{slug}.md")
            print(f"Theme created: {tpath}")
            return 0

        if sub == "promote":
            err = ThemeMemoryManager().promote_error_rule(paths, db, args.slug, args.code)
            if err is None:
                print(f"Error {args.code} not found in theme {args.slug}.", file=sys.stderr)
                return 1
            print(f"Rule `{err.code}` promoted into working method of `{slugify(args.slug)}`.")
            return 0

    return 1


def _cmd_mcp(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    with SpiderDB(paths.db_file) as db:
        bridge = MCPBridge(paths, db, cfg)
        try:
            out = bridge.execute(
                action=args.mcp_cmd,
                target=getattr(args, "target", None),
                query=getattr(args, "query", None),
                arguments=getattr(args, "json", None),
            )
            print(out)
            return 0
        except MCPBridgeError as exc:
            print(f"MCP error: {exc}", file=sys.stderr)
            return 1
        finally:
            bridge.close()


def _cmd_web(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    with SpiderDB(paths.db_file) as db:
        tool = WebTool(paths, db, cfg)
        try:
            out = tool.execute(
                action=args.web_cmd,
                query=getattr(args, "query", None),
                url=getattr(args, "url", None),
            )
            print(out)
            return 0
        except WebToolError as exc:
            print(f"Web error: {exc}", file=sys.stderr)
            return 1


def _cmd_compact(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    provider = None
    if not args.no_ai:
        try:
            provider = build_provider(cfg, provider_name=args.provider, model_override=args.model)
        except LLMProviderError as exc:
            print(f"[warning] Deterministic compaction without AI ({exc})", file=sys.stderr)

    with SpiderDB(paths.db_file) as db:
        res = CompactionManager().global_compact(
            paths=paths,
            db=db,
            provider=provider,
            keep_last=args.keep,
        )
    print(
        f"Global compaction complete: PROJECT.md {res.project_before_tokens} -> {res.project_after_tokens} tokens | "
        f"backup={res.backup_file} | kept_turns={res.kept_turn_numbers}"
    )
    print("\n--- Rebuilt Active Context ---")
    print(res.active_memory_block)
    return 0


def _ask_confirmation(cmd: str) -> bool:
    """Used with `--confirm-exec`: nothing runs unless a person at a terminal says yes."""
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(f"\n[exec] {cmd}\n  run it? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in {"y", "yes", "o", "oui"}


def _print_event(event: dict) -> None:
    """One line per tool call on stderr, so a long turn is not silent."""
    args = event.get("args") or {}
    detail = args.get("command") or args.get("path") or args.get("query") or args.get("target") or args.get("url") or ""
    action = f".{args['action']}" if args.get("action") else ""
    print(f"  · {event.get('tool')}{action} {str(detail)[:80]} -> {event.get('status')}", file=sys.stderr, flush=True)


def _turn_exit_code(res: object) -> int:
    """0 = done and checked; 2 = edits left unverified, last check still failing, or step limit reached.

    Usable in scripts and CI. A turn that only reports a failing test also returns 2: the code says
    what state the workspace is in, not whether the model obeyed.
    """
    reply = str(getattr(res, "reply", ""))
    if not getattr(res, "verified", True) or reply.startswith("Maximum step limit reached"):
        return 2
    return 0


def _cmd_run(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    apply_permissions_profile(cfg, args.permissions or os.environ.get("SPIDER_PERMISSIONS") or "project")
    if getattr(args, "allow_kept_processes", False):
        cfg.exec_policy.allow_kept_processes = True
    provider = build_provider(cfg, provider_name=args.provider, model_override=args.model)
    try:
        with SpiderDB(paths.db_file) as db:
            if args.confirm_exec:
                cfg.exec_policy.confirm = True
            agent = SpiderAgent(
                paths,
                db,
                cfg,
                provider,
                auto_sync_before_turn=not args.no_sync,
                confirm_exec=_ask_confirmation if args.confirm_exec else None,
                on_event=None if args.quiet else _print_event,
                interactive=False,
            )
            res = agent.run_turn(args.task, max_steps=args.max_steps)

        print(res.reply)
        if res.unverified_files:
            print(f"[UNVERIFIED edits, no passing check ran after them: {', '.join(res.unverified_files)}]")
        if res.failing_check:
            print(f"[CHECK STILL FAILING at the end of the turn: {res.failing_check}]")
        if res.tests_changed:
            print(f"[EXISTING TESTS CHANGED in this turn, not asked for: {', '.join(res.tests_changed)}]")
        if res.processes_kept:
            print(f"[LEFT RUNNING on purpose (kept threads): pid {', '.join(str(p) for p in res.processes_kept)}]")
        launched_c = sum(1 for r in res.tool_executions if r.launched)
        blocked_c = sum(1 for r in res.tool_executions if not r.launched)
        print(
            f"\n[Turn {res.turn_number:04d} | tokens in={res.tokens_in} out={res.tokens_out} | "
            f"est_saved={res.tokens_saved_est} | tools launched={launched_c} blocked={blocked_c} | "
            f"log={res.summary_card.log_file}]"
        )
        if res.learned_errors:
            print(f"[Self-improvement: {', '.join(res.learned_errors)}]")
        if res.pii_redacted_count > 0:
            print(f"[PII redacted before remote API: {res.pii_redacted_count}]")
        if res.global_compacted is not None:
            print(
                f"[Auto global compaction: PROJECT.md {res.global_compacted.project_before_tokens}->"
                f"{res.global_compacted.project_after_tokens} tokens | last {cfg.budgets.keep_recent_summaries} summaries kept]"
            )
        return _turn_exit_code(res)
    finally:
        close_fn = getattr(provider, "close", None)
        if callable(close_fn):
            close_fn()


def _cmd_chat(paths: SpiderPaths, args: argparse.Namespace) -> int:
    ensure_spider_dirs(paths)
    cfg = load_config(paths)
    apply_permissions_profile(cfg, args.permissions or os.environ.get("SPIDER_PERMISSIONS") or "project")
    provider = build_provider(cfg, provider_name=args.provider, model_override=args.model)
    print(
        f"spider-harness session ({provider.name}/{provider.model}). "
        "Type `/exit` to quit, `/compact` for global compaction."
    )
    try:
        with SpiderDB(paths.db_file) as db:
            if args.confirm_exec:
                cfg.exec_policy.confirm = True
            agent = SpiderAgent(
                paths,
                db,
                cfg,
                provider,
                auto_sync_before_turn=not args.no_sync,
                confirm_exec=_ask_confirmation if args.confirm_exec else None,
                on_event=None if args.quiet else _print_event,
            )
            while True:
                try:
                    user_input = input("\nyou> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not user_input:
                    continue
                if user_input in {"/exit", "/quit"}:
                    break
                if user_input == "/compact":
                    res = agent.compaction.global_compact(
                        paths, db, provider, keep_last=cfg.budgets.keep_recent_summaries
                    )
                    print(
                        f"[Global compaction: {res.project_before_tokens}->{res.project_after_tokens} tokens, "
                        f"kept_turns={res.kept_turn_numbers}]"
                    )
                    continue

                try:
                    res = agent.run_turn(user_input, max_steps=args.max_steps)
                except KeyboardInterrupt:
                    # Ctrl-C stops the turn, not the session (tracked processes are reaped by run_turn).
                    print("\n[turn interrupted; files edited so far are left as they are]")
                    continue
                print(f"\nspider> {res.reply}")
                if res.unverified_files:
                    print(f"[UNVERIFIED edits: {', '.join(res.unverified_files)}]")
                if res.failing_check:
                    print(f"[CHECK STILL FAILING: {res.failing_check}]")
                if res.tests_changed:
                    print(f"[EXISTING TESTS CHANGED, not asked for: {', '.join(res.tests_changed)}]")
                if res.processes_kept:
                    print(f"[LEFT RUNNING on purpose: pid {', '.join(str(p) for p in res.processes_kept)}]")
                print(
                    f"[turn {res.turn_number:04d} | in={res.tokens_in} out={res.tokens_out} "
                    f"saved~={res.tokens_saved_est}]"
                )
                if res.learned_errors:
                    print(f"[self-improvement: {', '.join(res.learned_errors)}]")
                if res.pii_redacted_count > 0:
                    print(f"[PII redacted before remote API: {res.pii_redacted_count}]")
                if res.global_compacted is not None:
                    print("[automatic global compaction performed]")
        return 0
    finally:
        close_fn = getattr(provider, "close", None)
        if callable(close_fn):
            close_fn()


def _cmd_read_run(paths: SpiderPaths, args: argparse.Namespace) -> int:
    start, end = _parse_lines_arg(args.lines)
    print(read_run_slice(paths.runs_dir, args.file, start_line=start, end_line=end))
    return 0


def _cmd_call_status(paths: SpiderPaths, args: argparse.Namespace) -> int:
    if not paths.db_file.exists():
        print("Database `.spider/graph.db` not initialized. Run `spider init`.", file=sys.stderr)
        return 1
    with SpiderDB(paths.db_file) as db:
        row = db.get_tool_call(args.uuid.strip())
    if row is None:
        print(f"Tool call UUID not found: {args.uuid}", file=sys.stderr)
        return 1

    launched = bool(row["launched"])
    print(f"UUID: {row['call_uuid']}")
    print(f"Tool: {row['tool_name']}")
    print(f"Launched: {'yes' if launched else 'no'}")
    print(f"Status: {row['status']}")
    print(f"Turn/Step: {row['turn_number']}/{row['step_number']} (epoch={row['state_epoch']})")
    if row["duplicate_of_uuid"]:
        print(f"Duplicate of UUID: {row['duplicate_of_uuid']}")
    print(f"Timestamp: {row['created_at']}")
    return 0


def _cmd_stats(paths: SpiderPaths, _args: argparse.Namespace) -> int:
    if not paths.db_file.exists():
        print("Database `.spider/graph.db` not initialized. Run `spider init`.")
        return 1
    cfg = load_config(paths)
    with SpiderDB(paths.db_file) as db:
        st = db.get_stats()
        mcp_saved = MCPBridge(paths, db, cfg).estimate_schema_tokens_saved()
    print("spider-harness statistics:")
    print(f"- Indexed files: {st['files']} (AI={st['files_ai']})")
    print(f"- Distinct keywords: {st['keywords']}")
    print(f"- Themes: {st['themes']}")
    print(f"- Woven skills: {st.get('skills', 0)}")
    print(f"- Theme errors: {st['theme_errors']} (promoted to method: {st['promoted_rules']})")
    print(f"- Graph edges: {st['edges']}")
    print(f"- Recorded turns: {st['turns']}")
    print(
        f"- Tool calls launched: {st['tool_calls_launched']} "
        f"(duplicates blocked: {st['tool_calls_duplicates_blocked']})"
    )
    print(
        f"- Cumulative tokens: in={st['tokens_in']}, out={st['tokens_out']}, "
        f"estimated saved={st['tokens_saved_est']}"
    )
    print(f"- Cached MCP tools: {st['mcp_tools_cached']} (schema savings/turn ~{mcp_saved} tokens)")
    return 0


_NEEDS_INIT = frozenset({"sync", "ctx", "skills", "graph", "theme", "mcp", "web", "compact", "run", "chat"})


def _discover_root(start: Path) -> Path:
    """Like git: use the nearest parent that holds `.spider/config.toml`, else `start` itself."""
    for cand in (start, *start.parents):
        if (cand / ".spider" / "config.toml").exists():
            return cand
    return start


def _require_init(paths: SpiderPaths) -> None:
    if not paths.config_file.exists():
        raise ValueError(
            f"No `.spider/config.toml` in {paths.root}. Run `spider init` there first: "
            "spider never initialises or indexes a directory implicitly."
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spider",
        description="spider-harness: AI keyword graph, thematic memory, UUID tool tracking & single-command MCP.",
    )
    parser.add_argument("--root", default=".", help="Target project root (default: .)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .spider/ in the project")
    p_init.add_argument("--provider", default="ollama")
    p_init.add_argument("--model", default=None)

    p_sync = sub.add_parser("sync", help="Index files with AI and rebuild the graph")
    p_sync.add_argument("--full", action="store_true")
    p_sync.add_argument("--no-ai", action="store_true")
    p_sync.add_argument("--ai", action="store_true", help="one model call per file (off unless [budgets] ai_index = true)")
    p_sync.add_argument("--provider", default=None)
    p_sync.add_argument("--model", default=None)

    p_ctx = sub.add_parser("ctx", help="Show the Context Pack for a query")
    p_ctx.add_argument("query")
    p_ctx.add_argument("--file", action="append", default=[])
    p_ctx.add_argument("--skill", default=None)
    p_ctx.add_argument("--budget", type=int, default=None)

    p_skills = sub.add_parser("skills", help="Discover and weave read-only skills into keyword graph")
    sk_sub = p_skills.add_subparsers(dest="skills_cmd", required=True)
    p_sk_w = sk_sub.add_parser("weave", help="Weave configured skills via isolated fresh-context subagent")
    p_sk_w.add_argument("--full", action="store_true")
    p_sk_w.add_argument("--no-ai", action="store_true")
    p_sk_w.add_argument("--provider", default=None)
    p_sk_w.add_argument("--model", default=None)
    sk_sub.add_parser("list", help="List woven skills")
    p_sk_s = sk_sub.add_parser("show", help="Show a woven skill card and optional BM25 excerpt")
    p_sk_s.add_argument("slug")
    p_sk_s.add_argument("--query", default="")

    p_graph = sub.add_parser("graph", help="Render the relationship graph")
    p_graph.add_argument("target", nargs="?", default=None)
    p_graph.add_argument("--format", choices=["text", "mermaid"], default="text")

    p_theme = sub.add_parser("theme", help="Manage thematic nodes")
    th_sub = p_theme.add_subparsers(dest="theme_cmd", required=True)
    th_sub.add_parser("list", help="List themes")
    p_th_show = th_sub.add_parser("show", help="Show a theme card")
    p_th_show.add_argument("slug")
    p_th_create = th_sub.add_parser("create", help="Create a theme card")
    p_th_create.add_argument("slug")
    p_th_create.add_argument("--method", default="")
    p_th_prom = th_sub.add_parser("promote", help="Promote an error prevention rule into working method")
    p_th_prom.add_argument("slug")
    p_th_prom.add_argument("code")

    p_mcp = sub.add_parser("mcp", help="Single MCP bridge (list|refresh|find|schema|call)")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd", required=True)
    p_mcp_list = mcp_sub.add_parser("list")
    p_mcp_list.add_argument("target", nargs="?", default=None)
    p_mcp_ref = mcp_sub.add_parser("refresh")
    p_mcp_ref.add_argument("target", nargs="?", default=None)
    p_mcp_find = mcp_sub.add_parser("find")
    p_mcp_find.add_argument("query")
    p_mcp_sch = mcp_sub.add_parser("schema")
    p_mcp_sch.add_argument("target")
    p_mcp_call = mcp_sub.add_parser("call")
    p_mcp_call.add_argument("target")
    p_mcp_call.add_argument("--json", default="{}")

    p_web = sub.add_parser("web", help="Token-efficient web search and page reader")
    web_sub = p_web.add_subparsers(dest="web_cmd", required=True)
    p_web_search = web_sub.add_parser("search", help="Search the web (top 5 snippets)")
    p_web_search.add_argument("query")
    p_web_read = web_sub.add_parser("read", help="Read a page filtered to paragraphs & code ranked by BM25")
    p_web_read.add_argument("url")
    p_web_read.add_argument("--query", default="")

    p_comp = sub.add_parser("compact", help="Run global compaction")
    p_comp.add_argument("--keep", type=int, default=3)
    p_comp.add_argument("--no-ai", action="store_true")
    p_comp.add_argument("--provider", default=None)
    p_comp.add_argument("--model", default=None)

    p_run = sub.add_parser("run", help="Run one task with the tool loop and memory")
    p_run.add_argument("task")
    p_run.add_argument("--provider", default=None)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--max-steps", type=int, default=None)
    p_run.add_argument("--allow-kept-processes", action="store_true",
                       help="let the model leave a declared service running after the turn (`exec` with keep)")
    p_run.add_argument("--permissions", choices=["project", "open"], default=None,
                       help="open: for a disposable machine (container, CI): fs outside the project, no sandbox, "
                            "no confirmation. Also SPIDER_PERMISSIONS. Never read from the configuration file.")
    p_run.add_argument("--no-sync", action="store_true")
    p_run.add_argument("--confirm-exec", action="store_true", help="ask before each shell command that is not a known check")
    p_run.add_argument("--quiet", action="store_true", help="do not print one line per tool call on stderr")

    p_chat = sub.add_parser("chat", help="Interactive multi-turn session")
    p_chat.add_argument("--provider", default=None)
    p_chat.add_argument("--model", default=None)
    p_chat.add_argument("--max-steps", type=int, default=None)
    p_chat.add_argument("--permissions", choices=["project", "open"], default=None,
                        help="see `spider run --help`")
    p_chat.add_argument("--no-sync", action="store_true")
    p_chat.add_argument("--confirm-exec", action="store_true", help="ask before each shell command that is not a known check")
    p_chat.add_argument("--quiet", action="store_true", help="do not print one line per tool call on stderr")

    p_read = sub.add_parser("read-run", help="Read a line slice from .spider/runs/")
    p_read.add_argument("file")
    p_read.add_argument("--lines", default="1-80")

    p_status = sub.add_parser("call-status", help="Inspect launch and deduplication status for a tool UUID")
    p_status.add_argument("uuid")

    sub.add_parser("stats", help="Show harness metrics")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.command != "init" and args.root == ".":
        root = _discover_root(root)
    paths = SpiderPaths.from_root(root)

    try:
        if args.command == "init" and root in {Path.home().resolve(), Path(root.anchor)}:
            raise ValueError(f"Refusing to initialise spider in {root}: pick a project directory.")
        if args.command in _NEEDS_INIT:
            _require_init(paths)
        if args.command == "init":
            return _cmd_init(paths, args)
        if args.command == "sync":
            return _cmd_sync(paths, args)
        if args.command == "ctx":
            return _cmd_ctx(paths, args)
        if args.command == "skills":
            return _cmd_skills(paths, args)
        if args.command == "graph":
            return _cmd_graph(paths, args)
        if args.command == "theme":
            return _cmd_theme(paths, args)
        if args.command == "mcp":
            return _cmd_mcp(paths, args)
        if args.command == "web":
            return _cmd_web(paths, args)
        if args.command == "compact":
            return _cmd_compact(paths, args)
        if args.command == "run":
            return _cmd_run(paths, args)
        if args.command == "chat":
            return _cmd_chat(paths, args)
        if args.command == "read-run":
            return _cmd_read_run(paths, args)
        if args.command == "call-status":
            return _cmd_call_status(paths, args)
        if args.command == "stats":
            return _cmd_stats(paths, args)
    except (LLMProviderError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
