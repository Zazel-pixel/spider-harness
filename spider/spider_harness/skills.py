"""Read-only skill discovery, isolated fresh-context weaving, BM25 section loading & keyword gating."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .config import SkillsConfig, SpiderPaths
from .db import SpiderDB
from .llm import LLMProvider, LLMProviderError, extract_json_object
from .markdown_store import (
    _as_str_list,
    parse_frontmatter,
    render_frontmatter,
    slugify,
    utc_now_iso,
)
from .tokens import estimate_tokens

_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{2,}")
_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "into", "your", "when", "only",
    "have", "will", "not", "are", "was", "were", "use", "using", "file", "files", "code",
    "test", "tests", "run", "fix", "update", "make", "check", "set", "get", "can", "all",
    "how", "what", "why", "where", "does", "should", "need", "then", "also", "more",
}


def _tokenize_terms(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in _TOKEN_RE.finditer((text or "").lower()):
        tok = m.group(0).strip("._-")
        if len(tok) < 2 or tok.isdigit() or tok in _STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(slots=True)
class SkillCard:
    """Woven index card stored in `.spider/skills_index/<slug>.md` (source SKILL.md stays read-only)."""

    slug: str
    name: str
    source_path: str
    sha256: str
    summary: str
    keywords: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)
    keyword_origin: str = "ai"
    updated_at: str = field(default_factory=utc_now_iso)


def write_skill_index_card(path: Path, card: SkillCard) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "slug": card.slug,
        "name": card.name,
        "source_path": card.source_path,
        "sha256": card.sha256,
        "summary": card.summary,
        "keyword_origin": card.keyword_origin,
        "keywords": card.keywords,
        "themes": card.themes,
        "sections": card.sections,
        "updated_at": card.updated_at or utc_now_iso(),
    }
    body = "## Sections\n\n" + "\n".join(f"- {s}" for s in card.sections) if card.sections else ""
    path.write_text(render_frontmatter(meta, body), encoding="utf-8")
    return path


def read_skill_index_card(path: Path) -> SkillCard:
    meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    return SkillCard(
        slug=str(meta.get("slug", path.stem)),
        name=str(meta.get("name", path.stem)),
        source_path=str(meta.get("source_path", "")),
        sha256=str(meta.get("sha256", "")),
        summary=str(meta.get("summary", "")),
        keywords=_as_str_list(meta.get("keywords")),
        themes=_as_str_list(meta.get("themes")),
        sections=_as_str_list(meta.get("sections")),
        keyword_origin=str(meta.get("keyword_origin", "ai")),
        updated_at=str(meta.get("updated_at", utc_now_iso())),
    )


def parse_skill_sections(raw_text: str) -> list[tuple[str, str]]:
    """Split a `SKILL.md` body into `(heading, markdown_section)` pairs."""
    _, body = parse_frontmatter(raw_text)
    sections: list[tuple[str, str]] = []
    cur_heading = "Overview"
    cur_lines: list[str] = []

    for line in body.splitlines():
        if line.startswith("## "):
            txt = "\n".join(cur_lines).strip()
            if txt:
                sections.append((cur_heading, txt))
            cur_heading = line[3:].strip() or "Section"
            cur_lines = [line]
        else:
            cur_lines.append(line)

    tail = "\n".join(cur_lines).strip()
    if tail:
        sections.append((cur_heading, tail))
    return sections


def select_skill_sections_bm25(
    skill_path: Path,
    query: str,
    max_tokens: int = 450,
) -> str:
    """Read `skill_path` read-only and extract highest-BM25 sections strictly within `max_tokens`."""
    try:
        raw = skill_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    sections = parse_skill_sections(raw)
    if not sections:
        return ""

    q_terms = _tokenize_terms(query)
    if not q_terms or len(sections) <= 1:
        ranked = [(1.0 if i == 0 else 0.5, i, sec) for i, sec in enumerate(sections)]
    else:
        doc_tokens = [re.findall(r"[a-z0-9_]{2,}", f"{h} {b}".lower()) for h, b in sections]
        avgdl = max(1.0, sum(len(d) for d in doc_tokens) / max(1, len(doc_tokens)))
        df: dict[str, int] = {}
        for qt in set(q_terms):
            df[qt] = sum(1 for d in doc_tokens if qt in d)
        n_docs = len(doc_tokens)
        k1 = 1.4
        b_coef = 0.75
        scored: list[tuple[float, int, tuple[str, str]]] = []
        for idx, (sec, toks) in enumerate(zip(sections, doc_tokens)):
            dl = max(1, len(toks))
            tf_map: dict[str, int] = {}
            for t in toks:
                tf_map[t] = tf_map.get(t, 0) + 1
            score = 0.0
            for qt in set(q_terms):
                tf = tf_map.get(qt, 0)
                if tf == 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
                score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b_coef + b_coef * dl / avgdl))
            if idx == 0 and score > 0:
                score += 0.15
            scored.append((score, idx, sec))
        if max(s[0] for s in scored) <= 0.0:
            ranked = [(1.0 if i == 0 else 0.5, i, sec) for i, sec in enumerate(sections)]
        else:
            ranked = sorted(
                (item for item in scored if item[0] > 0.0),
                key=lambda item: (-item[0], item[1]),
            )

    chosen: list[str] = []
    used = 0
    for _score, _idx, (_heading, text) in ranked:
        toks = estimate_tokens(text)
        if not chosen and toks > max_tokens:
            chosen.append(text[: max(120, max_tokens * 3)].rstrip())
            break
        if used + toks <= max_tokens:
            chosen.append(text)
            used += toks
        if used >= max_tokens:
            break
    return "\n\n".join(chosen).strip()


def _skill_slug_from_file(path: Path, raw_text: str) -> tuple[str, str]:
    meta, _ = parse_frontmatter(raw_text)
    raw_name = str(meta.get("name") or "").strip()
    if raw_name:
        return slugify(raw_name), raw_name
    stem = path.parent.name if path.name.lower() == "skill.md" else path.name.replace(".skill.md", "")
    return slugify(stem or "skill"), stem or "skill"


def discover_skill_files(paths: SpiderPaths, config: SkillsConfig) -> list[tuple[str, str, Path]]:
    """Discover read-only `SKILL.md` / `*.skill.md` files from configured and global skill directories."""
    if not config.enabled:
        return []

    roots: list[Path] = []
    for raw_dir in config.dirs:
        p = Path(raw_dir).expanduser()
        if not p.is_absolute():
            p = paths.root / p
        roots.append(p.resolve())
    global_skills = (paths.global_dir / "skills").resolve()
    if global_skills not in roots:
        roots.append(global_skills)

    discovered: dict[str, tuple[str, str, Path]] = {}
    for base in roots:
        if not base.exists() or not base.is_dir():
            continue
        candidates: list[Path] = []
        for pattern in ("SKILL.md", "*/SKILL.md", "*/*/SKILL.md", "*.skill.md", "*/*.skill.md"):
            candidates.extend(sorted(base.glob(pattern)))
        for fp in candidates:
            if not fp.is_file():
                continue
            try:
                raw = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            slug, name = _skill_slug_from_file(fp, raw)
            if slug not in discovered:
                discovered[slug] = (slug, name, fp.resolve())
    return [discovered[k] for k in sorted(discovered.keys())]


def _fallback_skill_metadata(
    name: str,
    slug: str,
    raw_text: str,
    sections: list[tuple[str, str]],
) -> tuple[str, list[str], list[str]]:
    meta, body = parse_frontmatter(raw_text)
    desc = str(meta.get("description") or "").strip()
    if not desc:
        for ln in body.splitlines():
            s = ln.strip()
            if s and not s.startswith("#"):
                desc = s[:140]
                break
    summary = (desc or f"Skill guidance for {name}.")[:160]
    counts: dict[str, int] = {}
    for tok in _tokenize_terms(f"{name} {slug} {desc} " + " ".join(h for h, _ in sections) + " " + body[:1500]):
        counts[tok] = counts.get(tok, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    kws = [k for k, _ in ranked[:12]]
    return summary, kws, [slug]


def _weave_one_skill_subagent(
    provider: LLMProvider,
    name: str,
    slug: str,
    raw_text: str,
    existing_themes: list[str],
) -> tuple[str, list[str], list[str], int, int]:
    """Isolated fresh-context subagent call (zero main-session history) to weave skill keywords."""
    sections = parse_skill_sections(raw_text)
    sec_headings = [h for h, _ in sections[:12]]
    prompt = (
        "You are a fresh-context Skill Weaver subagent. Read this skill and output ONLY a JSON object:\n"
        '- "summary": concise 1-sentence description (<= 140 chars)\n'
        '- "keywords": list of 6 to 14 lowercase technical trigger keywords/terms\n'
        '- "themes": list of 1 to 2 kebab-case theme slugs (reuse existing themes when relevant)\n\n'
        f"Existing project themes: {existing_themes}\n"
        f"Skill name: {name} (slug={slug})\n"
        f"Section headings: {sec_headings}\n"
        f"Skill excerpt:\n```\n{raw_text[:3500]}\n```"
    )
    resp = provider.chat(
        [
            {"role": "system", "content": "You weave skills to concise keyword graphs. JSON only."},
            {"role": "user", "content": prompt},
        ],
        json_mode=True,
        temperature=0.1,
    )
    parsed = extract_json_object(resp.content)
    if not parsed:
        summary, kws, ths = _fallback_skill_metadata(name, slug, raw_text, sections)
        return summary, kws, ths, resp.tokens_in, resp.tokens_out
    summary = str(parsed.get("summary") or f"Skill guidance for {name}.").strip()[:180]
    raw_kw = parsed.get("keywords")
    kws = [str(k).strip().lower() for k in raw_kw if str(k).strip()][:14] if isinstance(raw_kw, list) else []
    raw_th = parsed.get("themes")
    ths = [slugify(str(t)) for t in raw_th if str(t).strip()][:2] if isinstance(raw_th, list) else []
    if not kws:
        _, kws, _ = _fallback_skill_metadata(name, slug, raw_text, sections)
    return summary, kws, (ths or [slug]), resp.tokens_in, resp.tokens_out


@dataclass(slots=True)
class SkillWeaveReport:
    """Statistics from a `SkillWeaver.weave()` pass."""

    scanned: int = 0
    ai_woven: int = 0
    fallback_woven: int = 0
    unchanged: int = 0
    removed: int = 0
    tokens_in: int = 0
    tokens_out: int = 0


class SkillWeaver:
    """Weaves read-only `SKILL.md` files into `.spider/skills_index/` + SQLite via isolated subagent calls."""

    def weave(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        config: SkillsConfig,
        provider: LLMProvider | None = None,
        full: bool = False,
    ) -> SkillWeaveReport:
        report = SkillWeaveReport()
        if not config.enabled:
            return report

        discovered = discover_skill_files(paths, config)
        report.scanned = len(discovered)
        seen_slugs = {slug for slug, _, _ in discovered}
        report.removed = db.delete_missing_skills(seen_slugs)

        existing_themes = [str(r["slug"]) for r in db.list_themes()]
        for slug, name, src_path in discovered:
            raw_bytes = src_path.read_bytes()
            sha = _sha256_bytes(raw_bytes)
            existing = db.get_skill_row(slug)
            idx_path = paths.skills_index_dir / f"{slug}.md"
            idx_rel = f".spider/skills_index/{slug}.md"

            if not full and existing is not None and existing["sha256"] == sha and idx_path.exists():
                report.unchanged += 1
                continue

            raw_text = raw_bytes.decode("utf-8", errors="replace")
            sections = parse_skill_sections(raw_text)
            sec_names = [h for h, _ in sections]

            origin = "fallback"
            if provider is not None:
                try:
                    summary, kws, themes, tin, tout = _weave_one_skill_subagent(
                        provider, name=name, slug=slug, raw_text=raw_text, existing_themes=existing_themes
                    )
                    report.tokens_in += tin
                    report.tokens_out += tout
                    origin = "ai"
                    report.ai_woven += 1
                except LLMProviderError:
                    summary, kws, themes = _fallback_skill_metadata(name, slug, raw_text, sections)
                    report.fallback_woven += 1
            else:
                summary, kws, themes = _fallback_skill_metadata(name, slug, raw_text, sections)
                report.fallback_woven += 1

            card = SkillCard(
                slug=slug,
                name=name,
                source_path=str(src_path),
                sha256=sha,
                summary=summary,
                keywords=kws,
                themes=themes,
                sections=sec_names,
                keyword_origin=origin,
            )
            write_skill_index_card(idx_path, card)
            db.upsert_skill(
                slug=slug,
                name=name,
                source_path=str(src_path),
                index_file=idx_rel,
                sha256=sha,
                summary=summary,
                keywords=kws,
                themes=themes,
                sections=sec_names,
                keyword_origin=origin,
                updated_at=card.updated_at,
            )

        return report


def match_skills_for_context(
    db: SpiderDB,
    query: str,
    extra_keywords: Iterable[str],
    config: SkillsConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Gate skills by keyword overlap: <propose ignored (0 tok), propose_min proposed, auto_load_min auto-loaded."""
    if not config.enabled:
        return [], []
    all_skills = db.list_all_skills()
    if not all_skills:
        return [], []

    q_lower = (query or "").lower()
    q_terms = set(_tokenize_terms(query))
    for ek in extra_keywords:
        tok = ek.strip().lower()
        if tok:
            q_terms.add(tok)

    auto_load: list[dict[str, Any]] = []
    proposed: list[dict[str, Any]] = []
    for row in all_skills:
        sk_id = int(row["id"])
        sk_kws = {k.strip().lower() for k in db.get_skill_keywords(sk_id) if k.strip()}
        shared = sorted(q_terms & sk_kws)
        overlap = len(shared)
        slug_l = str(row["slug"]).lower()
        name_l = str(row["name"]).lower()
        exact_mention = (slug_l in q_lower) or (name_l in q_lower)

        enriched = {**row, "overlap": overlap, "shared_keywords": shared}
        if exact_mention or overlap >= config.auto_load_min_keywords:
            auto_load.append(enriched)
        elif overlap >= config.propose_min_keywords:
            proposed.append(enriched)

    auto_load.sort(key=lambda r: (-int(r["overlap"]), str(r["slug"])))
    proposed.sort(key=lambda r: (-int(r["overlap"]), str(r["slug"])))
    return auto_load[:2], proposed[:3]
