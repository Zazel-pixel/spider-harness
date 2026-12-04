"""Automatic AI keyword generator, file-to-keyword card linker, and graph builder."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import SpiderConfig, SpiderPaths, is_sensitive_path, norm_rel
from .db import SpiderDB
from .llm import LLMProvider, LLMProviderError, extract_json_object
from .markdown_store import (
    FileCard,
    ThemeCard,
    encode_keyword_filename,
    read_file_card,
    read_theme_card,
    slugify,
    utc_now_iso,
    write_file_card,
    write_theme_card,
)

_LANG_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".md": "markdown",
    ".toml": "toml",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".sql": "sql",
    ".sh": "shell",
    ".html": "html",
    ".css": "css",
    ".dart": "dart",
}

_STOPWORDS: set[str] = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "return",
    "import",
    "def",
    "class",
    "self",
    "none",
    "true",
    "false",
    "str",
    "int",
    "bool",
    "dict",
    "list",
    "any",
    "path",
    "data",
    "value",
    "args",
    "kwargs",
    "init",
}


@dataclass(slots=True)
class SyncReport:
    """Summary returned by `SpiderIndexer.sync`."""

    scanned_files: int = 0
    ai_updated: int = 0
    fallback_updated: int = 0
    unchanged: int = 0
    removed: int = 0
    themes_created: list[str] = field(default_factory=list)
    edges_count: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    errors: list[str] = field(default_factory=list)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_binary_bytes(raw: bytes) -> bool:
    return b"\x00" in raw[:4096]


def _resolve_python_import(src_rel: str, module: str, level: int, all_rel_paths: set[str]) -> str | None:
    src_parts = list(Path(src_rel).parts[:-1])
    if level > 0:
        anchor = src_parts[: max(0, len(src_parts) - (level - 1))]
        mod_parts = [p for p in module.split(".") if p] if module else []
        candidates_parts = anchor + mod_parts
    else:
        candidates_parts = [p for p in module.split(".") if p]

    if not candidates_parts:
        return None

    rel_base = "/".join(candidates_parts)
    for candidate in (f"{rel_base}.py", f"{rel_base}/__init__.py"):
        if candidate in all_rel_paths:
            return candidate
    return None


def _resolve_relative_import(src_rel: str, spec: str, all_rel_paths: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    base_dir = Path(src_rel).parent
    joined = (base_dir / spec).as_posix()
    parts: list[str] = []
    for p in joined.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if parts:
                parts.pop()
        else:
            parts.append(p)
    norm = "/".join(parts)
    for ext in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js", ".py"):
        cand = f"{norm}{ext}"
        if cand in all_rel_paths:
            return cand
    return None


def extract_static_structure(
    rel_path: str,
    text: str,
    all_rel_paths: set[str] | None = None,
) -> dict[str, Any]:
    """Extract language, LOC, symbols, and resolved local imports deterministically."""
    ext = Path(rel_path).suffix.lower()
    lang = _LANG_BY_EXT.get(ext, "text")
    lines = text.splitlines()
    loc = len(lines)
    symbols: list[str] = []
    imports: list[str] = []
    known = all_rel_paths or set()

    if lang == "python":
        try:
            tree = ast.parse(text)
            for top in tree.body:
                if isinstance(top, ast.AnnAssign) and isinstance(top.target, ast.Name):
                    if not top.target.id.startswith("_"):
                        symbols.append(top.target.id)
                elif isinstance(top, ast.Assign):
                    for tgt in top.targets:
                        if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                            symbols.append(tgt.id)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("_"):
                        symbols.append(node.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        resolved = _resolve_python_import(rel_path, alias.name, 0, known)
                        if resolved:
                            imports.append(resolved)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    resolved = _resolve_python_import(rel_path, mod, node.level, known)
                    if resolved:
                        imports.append(resolved)
                    # `from pkg import submodule` and `from . import submodule`
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub_mod = f"{mod}.{alias.name}" if mod else alias.name
                        r2 = _resolve_python_import(rel_path, sub_mod, node.level, known)
                        if r2:
                            imports.append(r2)
        except SyntaxError:
            pass
    elif lang in {"javascript", "typescript"}:
        for m in re.finditer(r"""(?:import|from)\s+['"]([^'"]+)['"]""", text):
            resolved = _resolve_relative_import(rel_path, m.group(1), known)
            if resolved:
                imports.append(resolved)
        for m in re.finditer(
            r"\b(?:export\s+)?(?:function|class|const|interface|type)\s+([A-Za-z_]\w*)", text
        ):
            symbols.append(m.group(1))
    elif lang == "go":
        for m in re.finditer(r"\bfunc\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)", text):
            symbols.append(m.group(1))
        for m in re.finditer(r"\btype\s+([A-Za-z_]\w*)\s+(?:struct|interface)", text):
            symbols.append(m.group(1))
    elif lang == "rust":
        for m in re.finditer(r"\b(?:pub\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)", text):
            symbols.append(m.group(1))
    elif lang == "dart":
        for m in re.finditer(
            r"\b(?:abstract\s+)?(?:class|mixin|enum|extension)\s+([A-Za-z_]\w*)", text
        ):
            symbols.append(m.group(1))
        for m in re.finditer(
            r"^[A-Za-z_][A-Za-z0-9_<>, ?]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:async\s*)?\{",
            text,
            re.MULTILINE,
        ):
            symbols.append(m.group(1))

    return {
        "lang": lang,
        "loc": loc,
        "symbols": list(dict.fromkeys(symbols))[:120],
        "imports": sorted(set(imports)),
    }


_SYMBOL_STOPWORDS: frozenset[str] = frozenset(_STOPWORDS) | frozenset({
    "test", "tests", "unittest", "pytest", "testcase", "assertequal",
    "asserttrue", "assertfalse", "assertraises", "setup", "teardown", "main",
})


def _symbol_search_tokens(symbols: list[str]) -> str:
    """Split symbol names into FTS5-searchable snake_case/camelCase tokens (0 LLM calls)."""
    toks: list[str] = []
    seen: set[str] = set()
    for sym in symbols:
        raw = sym.strip()
        if not raw:
            continue
        low = raw.lower()
        if len(low) >= 2 and low not in _SYMBOL_STOPWORDS and low not in seen:
            seen.add(low)
            toks.append(low)
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw)
        spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
        for part in re.split(r"[_\-\s]+", spaced.lower()):
            if len(part) >= 2 and part not in _SYMBOL_STOPWORDS and part not in seen:
                seen.add(part)
                toks.append(part)
    return " ".join(toks)


def extract_git_coedits(root: Path, max_commits: int = 100) -> dict[tuple[str, str], float]:
    """Compute normalized co-edit weights from recent `git log` commits (0 tokens)."""
    if not (root / ".git").exists():
        return {}
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{max_commits}", "--name-only", "--pretty=format:---COMMIT---"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}

    counts: dict[tuple[str, str], int] = {}
    current_files: list[str] = []

    def flush_commit() -> None:
        if 2 <= len(current_files) <= 15:
            uniq = sorted(set(current_files))
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    pair = (uniq[i], uniq[j])
                    counts[pair] = counts.get(pair, 0) + 1

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if line == "---COMMIT---":
            flush_commit()
            current_files = []
        elif line:
            current_files.append(line.replace("\\", "/"))
    flush_commit()

    if not counts:
        return {}
    max_c = max(counts.values())
    return {pair: round(min(1.0, c / max(2, max_c)), 4) for pair, c in counts.items()}


def extract_fts_search_tokens(rel_path: str, text: str, structure: dict[str, Any]) -> str:
    """Extract symbols (incl. internal helpers) + first-line docstrings into FTS5 tokens (0 LLM calls)."""
    lang = str(structure.get("lang") or "")
    if lang != "python":
        return _symbol_search_tokens(structure.get("symbols") or [])
    raw_terms: list[str] = list(structure.get("symbols") or [])
    doc_snippets: list[str] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _symbol_search_tokens(raw_terms)

    mod_doc = ast.get_docstring(tree)
    if mod_doc:
        first = mod_doc.strip().splitlines()[0].strip()[:140]
        if first:
            doc_snippets.append(first)
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            clean_name = node.name.strip("_")
            if clean_name and not (node.name.startswith("__") and node.name.endswith("__")):
                raw_terms.append(clean_name)
            if len(doc_snippets) < 60:
                ndoc = ast.get_docstring(node)
                if ndoc:
                    first = ndoc.strip().splitlines()[0].strip()[:140]
                    if first:
                        doc_snippets.append(first)

    sym_part = _symbol_search_tokens(raw_terms)
    doc_toks: list[str] = []
    seen = set(sym_part.split()) if sym_part else set()
    for snip in doc_snippets:
        for tok in re.findall(r"[A-Za-z]{2,}", snip.lower()):
            if tok not in _SYMBOL_STOPWORDS and tok not in seen:
                seen.add(tok)
                doc_toks.append(tok)
                if len(doc_toks) >= 260:
                    break
        if len(doc_toks) >= 260:
            break
    return " ".join(part for part in (sym_part, " ".join(doc_toks)) if part)


def _fallback_metadata(rel_path: str, text: str, structure: dict[str, Any]) -> dict[str, Any]:
    tokens: list[str] = []
    for part in Path(rel_path).with_suffix("").parts:
        for tok in re.split(r"[_\-\s]+", part.lower()):
            if len(tok) >= 3 and tok not in _STOPWORDS:
                tokens.append(tok)
    for sym in structure.get("symbols", []):
        for tok in re.findall(r"[a-z]{3,}", re.sub(r"([A-Z])", r" \1", sym).lower()):
            if tok not in _STOPWORDS:
                tokens.append(tok)
    for word in re.findall(r"[a-zA-Z]{4,}", text[:4000]):
        w = word.lower()
        if w not in _STOPWORDS:
            tokens.append(w)

    freq: dict[str, int] = {}
    for t in tokens:
        freq[t] = freq.get(t, 0) + 1
    top_kw = [k for k, _ in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
    if not top_kw:
        top_kw = [slugify(Path(rel_path).stem)]

    parent = Path(rel_path).parent.name
    theme = slugify(parent if parent and parent != "." else Path(rel_path).stem)
    summary = ""
    if structure.get("lang") == "python":
        try:
            doc = ast.get_docstring(ast.parse(text))
            if doc:
                summary = " ".join(doc.strip().splitlines()[0].split())[:160]
        except SyntaxError:
            pass
    if not summary:
        summary = f"{structure['lang']} file ({structure['loc']} lines) at {rel_path}."
    return {
        "summary": summary,
        "keywords": top_kw,
        "themes": [theme],
        "new_theme_methods": {},
        "origin": "fallback",
        "tokens_in": 0,
        "tokens_out": 0,
    }


def _normalize_keywords(raw_kws: Any, fallback_stem: str) -> list[str]:
    if not isinstance(raw_kws, list):
        return [fallback_stem]
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_kws:
        kw = re.sub(r"\s+", "-", str(item).strip().lower())
        kw = re.sub(r"[^a-z0-9_.\-]", "", kw)
        if len(kw) < 2 or kw in _STOPWORDS or kw in seen:
            continue
        seen.add(kw)
        cleaned.append(kw)
        if len(cleaned) >= 12:
            break
    return cleaned or [fallback_stem]


def generate_file_metadata_with_ai(
    provider: LLMProvider | None,
    rel_path: str,
    text: str,
    structure: dict[str, Any],
    existing_themes: list[str],
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Use AI to generate compact summary, keywords, and themes for a source file."""
    if provider is None:
        return _fallback_metadata(rel_path, text, structure)

    excerpt = text[:3600]
    if len(text) > 3600:
        excerpt += "\n... [truncated to save tokens] ..."

    prompt = (
        "Analyze this project file and output ONLY a valid JSON object with these keys:\n"
        '- "summary": concise sentence (<= 140 chars) describing the file role\n'
        '- "keywords": list of 4 to 10 lowercase technical keywords (domain + concepts + symbols)\n'
        '- "themes": list of 1 to 2 kebab-case theme slugs (reuse existing themes when relevant)\n'
        '- "new_theme_methods": object {slug: "short working method"} only for newly introduced themes\n\n'
        f"Existing themes: {json.dumps(existing_themes, ensure_ascii=False)}\n"
        f"File: {rel_path} (lang={structure['lang']}, loc={structure['loc']}, "
        f"symbols={structure['symbols'][:10]})\n"
        f"Content:\n```\n{excerpt}\n```"
    )
    messages = [
        {
            "role": "system",
            "content": "You are a concise code indexer. Respond strictly with valid JSON.",
        },
        {"role": "user", "content": prompt},
    ]

    try:
        resp = provider.chat(messages, json_mode=True, temperature=0.1)
    except LLMProviderError:
        if allow_fallback:
            fb = _fallback_metadata(rel_path, text, structure)
            fb["provider_error"] = True
            return fb
        raise

    parsed = extract_json_object(resp.content)
    if not parsed:
        if allow_fallback:
            fb = _fallback_metadata(rel_path, text, structure)
            fb["tokens_in"] = resp.tokens_in
            fb["tokens_out"] = resp.tokens_out
            return fb
        raise LLMProviderError(f"Invalid JSON response while indexing {rel_path}")

    summary = str(parsed.get("summary") or "").strip()
    if not summary:
        summary = f"{structure['lang']} file ({structure['loc']} lines): {rel_path}."
    summary = summary.replace("\n", " ")[:180]

    keywords = _normalize_keywords(parsed.get("keywords"), slugify(Path(rel_path).stem))
    raw_themes = parsed.get("themes")
    themes: list[str] = []
    if isinstance(raw_themes, list):
        for t in raw_themes:
            s = slugify(str(t))
            if s and s not in themes:
                themes.append(s)
            if len(themes) >= 3:
                break
    if not themes:
        themes = [slugify(Path(rel_path).parent.name or Path(rel_path).stem)]

    raw_methods = parsed.get("new_theme_methods")
    new_methods: dict[str, str] = {}
    if isinstance(raw_methods, dict):
        for k, v in raw_methods.items():
            slug = slugify(str(k))
            val = str(v).strip()
            if slug and val:
                new_methods[slug] = val

    return {
        "summary": summary,
        "keywords": keywords,
        "themes": themes,
        "new_theme_methods": new_methods,
        "origin": "ai",
        "tokens_in": resp.tokens_in,
        "tokens_out": resp.tokens_out,
    }


def _normalize_ai_meta_payload(
    parsed: dict[str, Any],
    rel_path: str,
    text: str,
    structure: dict[str, Any],
) -> dict[str, Any]:
    summary = str(parsed.get("summary") or "").strip()
    if not summary:
        summary = f"{structure['lang']} file ({structure['loc']} lines): {rel_path}."
    summary = summary.replace("\n", " ")[:180]
    keywords = _normalize_keywords(parsed.get("keywords"), slugify(Path(rel_path).stem))
    raw_themes = parsed.get("themes")
    themes: list[str] = []
    if isinstance(raw_themes, list):
        for t in raw_themes:
            s = slugify(str(t))
            if s and s not in themes:
                themes.append(s)
            if len(themes) >= 3:
                break
    if not themes:
        themes = [slugify(Path(rel_path).parent.name or Path(rel_path).stem)]
    raw_methods = parsed.get("new_theme_methods")
    new_methods: dict[str, str] = {}
    if isinstance(raw_methods, dict):
        for k, v in raw_methods.items():
            slug = slugify(str(k))
            val = str(v).strip()
            if slug and val:
                new_methods[slug] = val
    return {
        "summary": summary,
        "keywords": keywords,
        "themes": themes,
        "new_theme_methods": new_methods,
        "origin": "ai",
        "tokens_in": 0,
        "tokens_out": 0,
    }


def generate_batch_file_metadata_with_ai(
    provider: LLMProvider,
    batch_items: list[tuple[str, str, dict[str, Any]]],
    existing_themes: list[str],
) -> tuple[dict[str, dict[str, Any]], int, int, bool]:
    """Index multiple small source files in 1 JSON LLM call to cut indexing token overhead."""
    if not batch_items:
        return {}, 0, 0, False
    blocks: list[str] = []
    for rel_path, text, structure in batch_items:
        blocks.append(
            f"=== FILE: {rel_path} (lang={structure['lang']}, loc={structure['loc']}, "
            f"symbols={structure['symbols'][:8]}) ===\n```\n{text[:2200]}\n```"
        )
    prompt = (
        "Analyze these project files and output ONLY one valid JSON object with key `files` "
        "mapping each file path to `{summary, keywords, themes, new_theme_methods}`:\n"
        "- `summary`: <= 140 chars\n"
        "- `keywords`: 4-10 lowercase technical keywords\n"
        "- `themes`: 1-2 kebab-case theme slugs (reuse existing themes when relevant)\n"
        "- `new_theme_methods`: optional {slug: \"short method\"} for newly introduced themes\n\n"
        f"Existing themes: {json.dumps(existing_themes, ensure_ascii=False)}\n\n"
        + "\n\n".join(blocks)
    )
    messages = [
        {"role": "system", "content": "You are a concise batch code indexer. Respond strictly with valid JSON."},
        {"role": "user", "content": prompt},
    ]
    try:
        resp = provider.chat(messages, json_mode=True, temperature=0.1)
    except LLMProviderError:
        return {}, 0, 0, True

    parsed = extract_json_object(resp.content)
    files_obj = parsed.get("files") if isinstance(parsed, dict) and isinstance(parsed.get("files"), dict) else parsed
    out: dict[str, dict[str, Any]] = {}
    if isinstance(files_obj, dict):
        for idx, (rel_path, text, structure) in enumerate(batch_items):
            entry = files_obj.get(rel_path)
            if isinstance(entry, dict):
                meta = _normalize_ai_meta_payload(entry, rel_path, text, structure)
                if idx == 0:
                    meta["tokens_in"] = resp.tokens_in
                    meta["tokens_out"] = resp.tokens_out
                out[rel_path] = meta
    return out, resp.tokens_in, resp.tokens_out, False


def _git_visible_files(root: Path) -> set[str] | None:
    """Tracked + untracked-but-not-ignored files when `root` is the top of a git work tree, else None."""
    if not (root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return {p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p}


class SpiderIndexer:
    """Scans workspace files, generates AI keyword cards, and synchronizes the SQLite graph."""

    def _collect_project_files(self, paths: SpiderPaths, config: SpiderConfig) -> list[Path]:
        ignore_dirs = set(config.ignore_dirs)
        ignore_exts = {e.lower() for e in config.ignore_exts}
        collected: list[Path] = []
        git_files = _git_visible_files(paths.root)  # honours .gitignore when available
        for dirpath, dirnames, filenames in os.walk(paths.root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in ignore_dirs and not d.startswith(".spider")
            )
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.suffix.lower() in ignore_exts:
                    continue
                rel = fpath.relative_to(paths.root).as_posix()
                if is_sensitive_path(rel) or (git_files is not None and rel not in git_files):
                    continue
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                if size == 0 or size > config.budgets.max_file_bytes_for_sync:
                    continue
                try:
                    with fpath.open("rb") as fh:
                        head = fh.read(4096)
                except OSError:
                    continue
                if _is_binary_bytes(head) or b"PRIVATE KEY-----" in head:
                    continue
                collected.append(fpath)
        return collected

    def sync(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        config: SpiderConfig,
        provider: LLMProvider | None = None,
        full: bool = False,
        target_files: list[str] | None = None,
        batch_size: int | None = None,
    ) -> SyncReport:
        report = SyncReport()
        all_paths = self._collect_project_files(paths, config)
        all_rel_set = {p.relative_to(paths.root).as_posix() for p in all_paths}
        report.scanned_files = len(all_paths)

        existing_themes_map: dict[str, ThemeCard] = {}
        theme_file_map: dict[str, str] = {}
        if paths.themes_dir.exists():
            for tfile in sorted(paths.themes_dir.glob("*.md")):
                if tfile.name.endswith(".errors.md"):
                    continue
                tcard = read_theme_card(tfile)
                slug = slugify(tcard.theme or tfile.stem)
                tcard.theme = slug
                existing_themes_map[slug] = tcard
                theme_file_map[slug] = f".spider/themes/{slug}.md"

        global_themes_dir = paths.global_dir / "themes"
        if global_themes_dir.exists():
            for tfile in sorted(global_themes_dir.glob("*.md")):
                if tfile.name.endswith(".errors.md"):
                    continue
                tcard = read_theme_card(tfile)
                slug = slugify(tcard.theme or tfile.stem)
                tcard.theme = slug
                if slug not in existing_themes_map:
                    existing_themes_map[slug] = tcard
                    theme_file_map[slug] = str(tfile)

        target_set = (
            {norm_rel(t) for t in target_files}
            if target_files is not None
            else None
        )

        existing_cards_by_rel: dict[str, tuple[Path, FileCard]] = {}
        if paths.files_dir.exists():
            for fcard_path in sorted(paths.files_dir.glob("*.md")):
                fc = read_file_card(fcard_path)
                if fc.source:
                    existing_cards_by_rel[fc.source] = (fcard_path, fc)

        if config.budgets.lazy_ai_index and not full and target_files is None:
            provider = None

        file_imports_map: dict[str, list[str]] = {}
        file_themes_map: dict[str, list[str]] = {}
        provider_errors_in_a_row = 0
        ai_calls_left = max(0, int(config.budgets.max_ai_index_files_per_sync))
        batch_size = max(1, int(batch_size if batch_size is not None else config.budgets.ai_index_batch_size))

        staged: list[tuple[str, str, str, dict[str, Any], FileCard | None, bool]] = []
        for abs_path in all_paths:
            rel = abs_path.relative_to(paths.root).as_posix()
            text = abs_path.read_text(encoding="utf-8", errors="replace")
            sha = _sha256_text(text)
            try:
                structure = extract_static_structure(rel, text, all_rel_set)
            except Exception as exc:  # noqa: BLE001 - one bad file must not abort the whole sync
                report.errors.append(f"{rel}: {type(exc).__name__}: {exc}")
                structure = {
                    "lang": _LANG_BY_EXT.get(Path(rel).suffix.lower(), "text"),
                    "loc": len(text.splitlines()),
                    "symbols": [],
                    "imports": [],
                }
            prev_entry = existing_cards_by_rel.get(rel)
            prev_card = prev_entry[1] if prev_entry else None
            if target_set is not None and rel not in target_set and prev_card is not None:
                needs_regen = False
            else:
                needs_regen = (
                    full
                    or prev_card is None
                    or prev_card.sha256 != sha
                    or (provider is not None and prev_card.keyword_origin != "ai")
                )
            staged.append((rel, text, sha, structure, prev_card, needs_regen))

        precomputed_meta: dict[str, dict[str, Any]] = {}
        if provider is not None and batch_size > 1:
            candidates = [
                (rel, text, structure)
                for rel, text, _sha, structure, prev_card, needs_regen in staged
                if (target_set is None or rel in target_set or prev_card is None)
                and needs_regen
                and structure["loc"] <= 80
                and len(text) <= 2200
            ]
            for pos in range(0, len(candidates), batch_size) if len(candidates) >= 2 else ():
                if ai_calls_left <= 0 or provider is None:
                    break
                chunk = candidates[pos : pos + min(batch_size, ai_calls_left)]
                b_res, _bt_in, _bt_out, b_err = generate_batch_file_metadata_with_ai(
                    provider, chunk, sorted(existing_themes_map.keys())
                )
                if b_err:
                    provider_errors_in_a_row += 1
                    if provider_errors_in_a_row >= 3:
                        provider = None
                        report.errors.append("AI indexing switched off after 3 provider errors in a row (fallback used)")
                        break
                else:
                    provider_errors_in_a_row = 0
                for rel_k, meta_v in b_res.items():
                    precomputed_meta[rel_k] = meta_v
                    ai_calls_left = max(0, ai_calls_left - 1)
                    if not meta_v.get("tokens_in") and _bt_in:
                        pass  # token totals already attributed cleanly to the first batch item

        for rel, text, sha, structure, prev_card, needs_regen in staged:
            kw_filename = encode_keyword_filename(rel)
            kw_path = paths.files_dir / kw_filename

            if target_set is not None and rel not in target_set and prev_card is not None:
                file_imports_map[rel] = prev_card.imports
                file_themes_map[rel] = prev_card.themes
                report.unchanged += 1
                continue

            if not needs_regen and prev_card is not None:
                card = prev_card
                if card.imports != structure["imports"]:
                    card.imports = structure["imports"]
                    write_file_card(kw_path, card)
                report.unchanged += 1
            elif provider is None and rel not in precomputed_meta and not full and prev_card is not None and prev_card.keyword_origin == "ai":
                # Keep existing AI keywords/themes intact while refreshing sha256 & imports at 0 tokens
                card = FileCard(
                    source=rel,
                    sha256=sha,
                    lang=structure["lang"],
                    summary=prev_card.summary,
                    keyword_origin="ai",
                    keywords=prev_card.keywords,
                    themes=prev_card.themes,
                    imports=structure["imports"],
                    updated_at=utc_now_iso(),
                    notes_md=prev_card.notes_md,
                )
                write_file_card(kw_path, card)
                report.unchanged += 1
            else:
                if rel in precomputed_meta:
                    meta = precomputed_meta[rel]
                else:
                    if provider is not None and ai_calls_left <= 0:
                        provider = None
                        report.errors.append(
                            "AI indexing cap reached (`[budgets].max_ai_index_files_per_sync`): remaining files use the "
                            "fallback and are upgraded by the next sync"
                        )
                    if provider is not None:
                        ai_calls_left -= 1
                    meta = generate_file_metadata_with_ai(
                        provider=provider,
                        rel_path=rel,
                        text=text,
                        structure=structure,
                        existing_themes=sorted(existing_themes_map.keys()),
                        allow_fallback=True,
                    )
                    if meta.get("provider_error"):
                        provider_errors_in_a_row += 1
                        if provider_errors_in_a_row >= 3 and provider is not None:
                            # Do not hammer (or wait on) a provider that is down for every remaining file.
                            provider = None
                            report.errors.append("AI indexing switched off after 3 provider errors in a row (fallback used)")
                    else:
                        provider_errors_in_a_row = 0
                report.tokens_in += int(meta.get("tokens_in", 0))
                report.tokens_out += int(meta.get("tokens_out", 0))
                origin = str(meta["origin"])
                if origin == "ai":
                    report.ai_updated += 1
                else:
                    report.fallback_updated += 1

                card = FileCard(
                    source=rel,
                    sha256=sha,
                    lang=structure["lang"],
                    summary=meta["summary"],
                    keyword_origin=origin,
                    keywords=meta["keywords"],
                    themes=meta["themes"],
                    imports=structure["imports"],
                    updated_at=utc_now_iso(),
                    notes_md=prev_card.notes_md if prev_card else "",
                )
                write_file_card(kw_path, card)

                for tslug in card.themes:
                    if tslug not in existing_themes_map:
                        method = meta.get("new_theme_methods", {}).get(tslug, "")
                        if not method:
                            method = (
                                f"1. Inspect files linked to `{tslug}` and review known theme errors.\n"
                                f"2. Run targeted tests for `{tslug}` before finalizing edits."
                            )
                        tcard = ThemeCard(
                            theme=tslug,
                            aliases=[tslug],
                            seed_keywords=card.keywords[:6],
                            related_themes=[o for o in card.themes if o != tslug],
                            updated_at=utc_now_iso(),
                            method_md=method,
                            errors=[],
                        )
                        tpath = paths.themes_dir / f"{tslug}.md"
                        write_theme_card(tpath, tcard)
                        existing_themes_map[tslug] = tcard
                        theme_file_map[tslug] = f".spider/themes/{tslug}.md"
                        report.themes_created.append(tslug)

            file_imports_map[rel] = card.imports
            file_themes_map[rel] = card.themes
            sym_tokens = extract_fts_search_tokens(rel, text, structure)
            db.upsert_file_card(card, f".spider/files/{kw_filename}", loc=structure["loc"], symbol_tokens=sym_tokens)

        for stale_rel, (stale_path, _) in list(existing_cards_by_rel.items()):
            if stale_rel not in all_rel_set:
                try:
                    stale_path.unlink(missing_ok=True)
                except OSError:
                    pass
        report.removed = db.delete_missing_files(all_rel_set)

        for slug, tcard in sorted(existing_themes_map.items()):
            db.upsert_theme_card(tcard, theme_file_map.get(slug, f".spider/themes/{slug}.md"))

        coedits = extract_git_coedits(paths.root)
        report.edges_count = db.rebuild_idf_and_edges(
            file_imports_map=file_imports_map,
            file_themes_map=file_themes_map,
            coedits=coedits,
        )
        return report
