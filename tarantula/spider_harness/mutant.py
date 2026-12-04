"""Tarantula Mutant engine: optional self-evolving task-routing, theme rules, and asymmetric PII governance."""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

from .config import MutantConfig, SpiderPaths, global_spider_home
from .markdown_store import utc_now_iso
from .pii import compile_safe_template
from .prey import _TEST_GUARD_SKIP_DIRS

VALID_MUTANT_MODES = ("off", "learn", "static")
STATE_VERSION = 2  # 2: personal values never leave the project; rules and routes wait for review
MAX_AUTO_PII_PER_TURN = 10  # beyond this, further additions of one turn wait for review
TASK_TYPES = ("code", "tabular", "document", "ops", "general")
ALLOWED_PII_CATEGORIES = frozenset(
    {"NAME", "ADDRESS", "BIRTHDATE", "CUSTOM", "ID", "EMAIL", "PHONE", "IBAN", "SSN"}
)

_MUTANT_BLOCK_RE = re.compile(r"<tarantula_mutant>(.*?)</tarantula_mutant>", re.IGNORECASE | re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"<PII_[A-Z]+_\d+>")
_TEMPLATE_ARGS_RE = re.compile(
    r"prefix\s*=\s*([^\s|]+)\s+digits\s*=\s*(\d+)(?:\s*-\s*(\d+))?",
    re.IGNORECASE,
)

# A column is hardened at once only when its name says "personal data"; any other column waits for review.
_PERSONAL_COLUMN_TOKENS = frozenset(
    """
    name names fullname firstname lastname surname nom noms prenom prenoms
    address addresses adresse adresses street rue birth birthdate birthday naissance dob
    phone phones telephone tel mobile email emails mail courriel iban ssn nir secu
    matricule passport passeport patient patients
    """.split()
)
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_IDENTIFIER_SHAPE_RE = re.compile(r"_|[a-z][A-Z]")
_CODE_SCAN_EXTS = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".dart", ".java", ".c", ".cpp", ".h",
})

_CODE_WORD_DENYLIST = frozenset(
    """
    true false none null return class import from export const let var function async await
    error warning info debug value values index table column row rows string number int float
    bool list dict set tuple localhost admin user users test tests example sample data file
    """.split()
)

_EXT_TO_TASK: dict[str, str] = {
    ".py": "code", ".pyi": "code", ".ts": "code", ".tsx": "code", ".js": "code", ".jsx": "code",
    ".mjs": "code", ".cjs": "code", ".go": "code", ".rs": "code", ".dart": "code", ".java": "code",
    ".c": "code", ".cpp": "code", ".h": "code",
    ".xlsx": "tabular", ".xls": "tabular", ".xlsm": "tabular", ".ods": "tabular", ".csv": "tabular", ".tsv": "tabular",
    ".pdf": "document", ".docx": "document", ".doc": "document", ".odt": "document", ".rtf": "document",
    ".md": "document", ".txt": "document", ".html": "document",
    ".toml": "ops", ".yaml": "ops", ".yml": "ops", ".ini": "ops", ".service": "ops", ".sh": "ops",
    ".env": "ops",
}

_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "tabular": (
        "excel", "xlsx", "xls", "ods", "csv", "tsv", "spreadsheet", "workbook", "worksheet",
        "tableur", "classeur", "feuille", "colonne", "colonnes", "tableau", "formule", "pivot",
    ),
    "document": (
        "pdf", "docx", "odt", "rtf", "ocr", "page", "pages", "section", "paragraphe",
        "sommaire", "chapitre", "pagination", "document", "rapport", "contrat",
    ),
    "ops": (
        "docker", "dockerfile", "systemd", "nginx", "caddy", "yaml", "toml", "ansible",
        "systemd", "service", "deploy", "ci", "cron", "firewall", "bwrap", "nginx",
    ),
    "code": (
        "unittest", "pytest", "traceback", "refactor", "function", "method", "class",
        "compile", "bug", "test_", "assert", "import", "module",
    ),
}

_BUILTIN_PROFILE_GUIDANCE: dict[str, list[str]] = {
    "tabular": [
        "Verify encoding (UTF-8 / BOM), delimiter/sheet names, header types, formulas, and row count before/after editing.",
        "Preserve untouched columns/sheets and report exact row/cell changes clearly.",
    ],
    "document": [
        "Verify UTF-8 encoding, heading/table structure, and page/section fidelity rather than code unit tests.",
        "Quote only targeted excerpts from large documents and preserve existing formatting.",
    ],
    "ops": [
        "Validate config syntax (`tomllib`/JSON/YAML) or `--check`/`dry-run` before finishing.",
        "Never leak or hardcode secrets or widen permissions unnecessarily.",
    ],
}


def default_mutant_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "revision": 0,
        "task_profiles": {
            "code": {"rules": []},
            "tabular": {"rules": []},
            "document": {"rules": []},
            "ops": {"rules": []},
            "general": {"rules": []},
        },
        "theme_rules": {},
        "routing_overrides": [],
        "pii": {
            "learnt_terms": {},
            "learnt_columns": {},
            "safe_templates": [],
            "approved_allowlist": [],
            "approved_skip_categories": [],
        },
        "candidates": [],
        "pending_review": [],
        "audit_log": [],
        "next_review_seq": 1,
    }


def _merge_states(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(default_mutant_state())
    for src in (base, override):
        if not isinstance(src, dict):
            continue
        out["revision"] = max(int(out.get("revision", 0)), int(src.get("revision", 0)))
        out["next_review_seq"] = max(
            int(out.get("next_review_seq", 1)), int(src.get("next_review_seq", 1))
        )
        tp = src.get("task_profiles")
        if isinstance(tp, dict):
            for tname, tdata in tp.items():
                if tname in out["task_profiles"] and isinstance(tdata, dict):
                    rules = tdata.get("rules") or []
                    for r in rules:
                        rs = str(r).strip()
                        if rs and rs not in out["task_profiles"][tname]["rules"]:
                            out["task_profiles"][tname]["rules"].append(rs)
        tr = src.get("theme_rules")
        if isinstance(tr, dict):
            for slug, rlist in tr.items():
                dest = out["theme_rules"].setdefault(str(slug).strip().lower(), [])
                if isinstance(rlist, list):
                    for r in rlist:
                        rs = str(r).strip()
                        if rs and rs not in dest:
                            dest.append(rs)
        ro = src.get("routing_overrides")
        if isinstance(ro, list):
            seen_ro = {(x.get("keyword"), x.get("task_type")) for x in out["routing_overrides"]}
            for item in ro:
                if isinstance(item, dict) and item.get("keyword") and item.get("task_type"):
                    key = (str(item["keyword"]).lower(), str(item["task_type"]).lower())
                    if key not in seen_ro:
                        seen_ro.add(key)
                        out["routing_overrides"].append({"keyword": key[0], "task_type": key[1]})
        pii_src = src.get("pii")
        if isinstance(pii_src, dict):
            lt = pii_src.get("learnt_terms")
            if isinstance(lt, dict):
                for cat, vals in lt.items():
                    c_up = str(cat).strip().upper()
                    if c_up and isinstance(vals, list):
                        dest = out["pii"]["learnt_terms"].setdefault(c_up, [])
                        for v in vals:
                            vs = str(v).strip()
                            if vs and vs not in dest:
                                dest.append(vs)
            lc = pii_src.get("learnt_columns")
            if isinstance(lc, dict):
                for col, cat in lc.items():
                    if col and cat:
                        out["pii"]["learnt_columns"][str(col)] = str(cat).upper()
            st = pii_src.get("safe_templates")
            if isinstance(st, list):
                seen_st = {
                    (x.get("category"), x.get("prefix"), x.get("digits_min"), x.get("digits_max"))
                    for x in out["pii"]["safe_templates"]
                }
                for x in st:
                    if isinstance(x, dict):
                        key = (x.get("category"), x.get("prefix"), x.get("digits_min"), x.get("digits_max"))
                        if key not in seen_st:
                            seen_st.add(key)
                            out["pii"]["safe_templates"].append(dict(x))
            for list_key in ("approved_allowlist", "approved_skip_categories"):
                vals = pii_src.get(list_key)
                if isinstance(vals, list):
                    for v in vals:
                        vs = str(v).strip()
                        if vs and vs not in out["pii"][list_key]:
                            out["pii"][list_key].append(vs)
        for key in ("candidates", "pending_review", "audit_log"):
            if key in src and isinstance(src[key], list):
                out[key] = copy.deepcopy(src[key])
    return out


def _shareable(state: dict[str, Any]) -> dict[str, Any]:
    """What may leave a project: rules, routes, column names and shapes. Never a value seen in its data or PII relaxations."""
    out = _merge_states({}, state if isinstance(state, dict) else {})
    out["pii"]["learnt_terms"] = {}
    out["pii"]["approved_allowlist"] = []
    out["pii"]["approved_skip_categories"] = []
    out["candidates"] = []
    out["pending_review"] = []
    out["audit_log"] = []
    out["next_review_seq"] = 1
    return out


def _carries_values(raw: dict[str, Any]) -> bool:
    pii = raw.get("pii") if isinstance(raw.get("pii"), dict) else {}
    return bool(
        pii.get("learnt_terms") or pii.get("approved_allowlist")
        or pii.get("approved_skip_categories")
        or raw.get("pending_review") or raw.get("candidates") or raw.get("audit_log")
    )


def extract_tarantula_mutant(text: str) -> tuple[str, list[dict[str, str]]]:
    """Extract `<tarantula_mutant>` directives from model text and return `(clean_text, directives)`."""
    if not text:
        return text, []
    matches = list(_MUTANT_BLOCK_RE.finditer(text))
    if not matches:
        return text.strip(), []
    directives: list[dict[str, str]] = []
    for m in matches:
        for raw_line in m.group(1).splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            head, body = line.split(":", 1)
            op = head.strip().lower().replace("-", "_")
            val = body.strip()
            if not val:
                continue
            parts = [p.strip() for p in val.split("|")]
            if op == "pii_add" and len(parts) >= 2:
                directives.append({"op": "pii_add", "category": parts[0].upper(), "value": parts[1][:160]})
            elif op == "pii_col" and len(parts) >= 2:
                directives.append({"op": "pii_col", "column": parts[0][:64], "category": parts[1].upper()})
            elif op == "pii_template" and len(parts) >= 2:
                tm = _TEMPLATE_ARGS_RE.search(parts[1])
                if tm:
                    dmin = tm.group(2)
                    dmax = tm.group(3) or dmin
                    directives.append(
                        {
                            "op": "pii_template",
                            "category": parts[0].upper(),
                            "prefix": tm.group(1),
                            "digits_min": dmin,
                            "digits_max": dmax,
                        }
                    )
            elif op in {"pii_allow", "pii_remove", "pii_skip"}:
                directives.append(
                    {
                        "op": op,
                        "value": parts[0][:160],
                        "reason": (parts[1][:180] if len(parts) >= 2 else ""),
                    }
                )
            elif op == "task_type":
                t_val = parts[0].lower()
                kw = ""
                if len(parts) >= 2 and parts[1].lower().startswith("keyword:"):
                    kw = parts[1].split(":", 1)[1].strip().lower()[:60]
                directives.append({"op": "task_type", "task_type": t_val, "keyword": kw})
            elif op == "rule" and len(parts) >= 2:
                directives.append({"op": "rule", "scope": parts[0].lower(), "rule": parts[1][:220]})
            elif op == "harness_error":
                directives.append({"op": "harness_error", "detail": val[:220]})
    clean = _MUTANT_BLOCK_RE.sub("", text).strip()
    return clean, directives


def classify_task(
    user_request: str,
    selected_files: Iterable[str],
    state: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Deterministic 0-token task classifier (`code` | `tabular` | `document` | `ops` | `general`)."""
    req_low = (user_request or "").lower()
    st = state or {}

    # 1. Learnt routing overrides take precedence when exact keyword matches request
    for ov in st.get("routing_overrides") or ():
        kw = str(ov.get("keyword") or "").strip().lower()
        ttype = str(ov.get("task_type") or "").strip().lower()
        if kw and ttype in TASK_TYPES and re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", req_low):
            return ttype, f"override:{kw}"

    scores: dict[str, int] = {t: 0 for t in ("code", "tabular", "document", "ops")}

    # 2. Extensions mentioned in the user request carry highest weight (3)
    for m_ext in re.finditer(r"(?:\.[A-Za-z0-9]{1,6})\b", req_low):
        ext = m_ext.group(0)
        ttype = _EXT_TO_TASK.get(ext)
        if ttype:
            scores[ttype] += 3

    # 3. Domain keywords in request (weight 2)
    req_words = set(re.findall(r"[a-z0-9_]+", req_low))
    for ttype, kw_list in _DOMAIN_KEYWORDS.items():
        for kw in kw_list:
            if kw in req_words or (len(kw) >= 5 and kw in req_low):
                scores[ttype] += 2

    # 4. Selected workspace files from ContextPacker (weight 1)
    for rel in selected_files:
        name_low = Path(str(rel)).name.lower()
        if name_low == "dockerfile":
            scores["ops"] += 1
            continue
        ttype = _EXT_TO_TASK.get(Path(name_low).suffix.lower())
        if ttype:
            scores[ttype] += 1

    best_type = max(scores, key=lambda k: scores[k])
    if scores[best_type] <= 0:
        return "general", "default"
    return best_type, f"score:{scores[best_type]}"


class MutantEngine:
    """Manages optional declarative evolution (`off` | `learn` | `static`) with asymmetric PII safety."""

    def __init__(self, paths: SpiderPaths, config: MutantConfig, model_key: str = "") -> None:
        self.paths = paths
        self.config = config
        self.model_key = (model_key or "").strip().lower()
        self.local_file = self.paths.spider_dir / "mutant.json"
        self.history_dir = self.paths.spider_dir / "mutant_history"
        self.global_file = global_spider_home() / "mutant.json"
        # `state` is what THIS project learnt and the only thing written to its file. Shared knowledge is
        # read separately and never copied into the project: see `view()`.
        self.state = _merge_states({}, self._read_json(self.local_file))
        self._global: dict[str, Any] = self._load_global()
        self._code_blob: str | None = None

    def _should_use_global(self) -> bool:
        if not bool(getattr(self.config, "share_globally", True)):
            return False
        if os.environ.get("SPIDER_HOME", "").strip():
            return True
        return not self.model_key.startswith("mock:")

    @staticmethod
    def _read_json(fp: Path) -> dict[str, Any]:
        if not fp.is_file():
            return {}
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _load_global(self) -> dict[str, Any]:
        if not self._should_use_global():
            return {}
        raw = self._read_json(self.global_file)
        if not raw:
            return {}
        clean = _shareable(raw)
        if _carries_values(raw) or int(raw.get("version", 1)) < STATE_VERSION:
            # A file written by an older version may hold names in clear: clean it where it lies.
            try:
                self._atomic_write_json(self.global_file, clean)
            except OSError:
                pass
        return clean

    def view(self) -> dict[str, Any]:
        """Read-only merge of shared knowledge and this project's own state."""
        return _merge_states(self._global, self.state)

    def _ensure_private_ignore(self) -> None:
        """Keep learnt values out of version control: `.spider/.gitignore` lists the mutant files."""
        fp = self.paths.spider_dir / ".gitignore"
        wanted = ("mutant.json", "mutant_history/")
        try:
            lines = fp.read_text(encoding="utf-8").splitlines() if fp.is_file() else []
            missing = [w for w in wanted if w not in {ln.strip() for ln in lines}]
            if missing:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("\n".join([*lines, *missing]) + "\n", encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _atomic_write_json(fp: Path, data: dict[str, Any]) -> None:
        fp.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{fp.name}.", suffix=".tmp", dir=str(fp.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp_name, fp)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _save_state(self) -> None:
        self.history_dir.mkdir(parents=True, exist_ok=True)
        prev_data = self._read_json(self.local_file) if self.local_file.is_file() else default_mutant_state()
        prev_rev = int(prev_data.get("revision", int(self.state.get("revision", 0))))
        snap_file = self.history_dir / f"rev-{prev_rev:04d}.json"
        if not snap_file.exists():
            self._atomic_write_json(snap_file, prev_data)
        rev = int(self.state.get("revision", 0)) + 1
        self.state["revision"] = rev
        self.state["version"] = STATE_VERSION
        self._ensure_private_ignore()
        self._atomic_write_json(self.local_file, self.state)
        snaps = sorted(self.history_dir.glob("rev-*.json"))
        for old in snaps[:-20]:
            try:
                old.unlink()
            except OSError:
                pass
        if self._should_use_global():
            shared = _merge_states(_shareable(self._read_json(self.global_file)), _shareable(self.state))
            shared["version"] = STATE_VERSION
            self._atomic_write_json(self.global_file, shared)
            self._global = shared

    def classify_task(self, user_request: str, selected_files: Iterable[str]) -> tuple[str, str]:
        return classify_task(user_request, selected_files, state=self.view())

    def hydrate_redactor(self, redactor: Any) -> None:
        """Load learnt terms, columns, safe templates, and approved relaxations into `PIIRedactor`."""
        pii = self.view().get("pii") or {}
        if hasattr(redactor, "add_terms"):
            for cat, vals in (pii.get("learnt_terms") or {}).items():
                if isinstance(vals, list) and vals:
                    redactor.add_terms(str(cat).upper(), [str(v) for v in vals])
        if hasattr(redactor, "add_personal_column"):
            for col, cat in (pii.get("learnt_columns") or {}).items():
                redactor.add_personal_column(str(col), str(cat).upper())
        if hasattr(redactor, "add_safe_template"):
            for tpl in pii.get("safe_templates") or ():
                if isinstance(tpl, dict):
                    try:
                        redactor.add_safe_template(
                            str(tpl.get("category") or "ID"),
                            str(tpl.get("prefix") or ""),
                            int(tpl.get("digits_min") or 4),
                            int(tpl.get("digits_max") or 10),
                        )
                    except (TypeError, ValueError):
                        continue
        if hasattr(redactor, "add_allowlist_terms"):
            allow = pii.get("approved_allowlist") or []
            if allow:
                redactor.add_allowlist_terms(allow)
        if hasattr(redactor, "disable_categories"):
            skips = pii.get("approved_skip_categories") or []
            if skips:
                redactor.disable_categories(skips)

    def build_prompt_addon(
        self,
        *,
        task_type: str,
        active_themes: list[str],
        pii_active: bool,
    ) -> str:
        """Render ONLY relevant profile/theme rules; emit feedback tags ONLY in `learn` mode."""
        mode = (self.config.mode or "off").strip().lower()
        if mode not in {"learn", "static"}:
            return ""
        max_rules = max(1, int(getattr(self.config, "max_rules_per_task", 5)))
        lines: list[str] = []

        # Built-in guidance for non-code workflows + promoted learnt rules for this task profile
        view = self.view()
        builtin = _BUILTIN_PROFILE_GUIDANCE.get(task_type, [])
        learnt_task_rules = list(
            ((view.get("task_profiles") or {}).get(task_type) or {}).get("rules") or ()
        )[:max_rules]
        if builtin or learnt_task_rules:
            lines.append(f"[MUTANT PROFILE: {task_type}]")
            for r in builtin:
                lines.append(f"- {r}")
            for r in learnt_task_rules:
                lines.append(f"- [Learnt] {r}")

        # Theme-selective injection: only inject theme rules matching active themes (0 unused tokens)
        theme_rules_map = view.get("theme_rules") or {}
        matched_theme_rules: list[tuple[str, str]] = []
        for slug in active_themes:
            key = str(slug).strip().lower()
            for r in (theme_rules_map.get(key) or [])[:3]:
                matched_theme_rules.append((key, str(r)))
                if len(matched_theme_rules) >= max_rules:
                    break
            if len(matched_theme_rules) >= max_rules:
                break
        if matched_theme_rules:
            lines.append("[MUTANT THEME RULES]")
            for slug, r in matched_theme_rules:
                lines.append(f"- [{slug}] {r}")

        if mode == "learn":
            lines.append(
                "[MUTANT LEARN] If this task profile or harness rule caused an error, append inside `<tarantula_mutant>`:\n"
                "  task_type: <code|tabular|document|ops> | keyword: <trigger>\n"
                "  rule: <task_type|theme:slug> | <concise rule>\n"
                "  harness_error: <short issue>"
            )
            if pii_active:
                lines.append(
                    "If unmasked personal data appeared in tool results or files, report ONLY inside `<tarantula_mutant>`:\n"
                    "  pii_add: <NAME|ADDRESS|BIRTHDATE|ID|CUSTOM> | <exact string seen>\n"
                    "  pii_col: <column_name> | <CATEGORY>\n"
                    "  pii_template: <CATEGORY> | prefix=<PREFIX> digits=<min>-<max>\n"
                    "If a false-positive PII placeholder blocked work, suggest (for human review):\n"
                    "  pii_allow: <exact value> | <reason>"
                )
        return "\n".join(lines)

    def _next_review_id(self) -> str:
        seq = int(self.state.get("next_review_seq", 1))
        self.state["next_review_seq"] = seq + 1
        return f"mut-{seq:04d}"

    @staticmethod
    def _is_valid_auto_pii_value(value: str, observed_text: str) -> bool:
        val = (value or "").strip()
        if not (4 <= len(val) <= 160):
            return False
        if _PLACEHOLDER_RE.search(val):
            return False
        if val.lower() in _CODE_WORD_DENYLIST or val.isdigit():
            return False
        return val in (observed_text or "")

    def _project_code_text(self) -> str:
        """Bounded read of the project's source files, cached for the turn (identifier checks)."""
        if self._code_blob is not None:
            return self._code_blob
        chunks: list[str] = []
        budget, files_left = 3_000_000, 400
        for dirpath, dirnames, filenames in os.walk(self.paths.root):
            dirnames[:] = sorted(d for d in dirnames if d not in _TEST_GUARD_SKIP_DIRS)
            for name in sorted(filenames):
                if Path(name).suffix.lower() not in _CODE_SCAN_EXTS:
                    continue
                try:
                    text = (Path(dirpath) / name).read_text(encoding="utf-8", errors="replace")[:200_000]
                except OSError:
                    continue
                chunks.append(text)
                budget -= len(text)
                files_left -= 1
                if budget <= 0 or files_left <= 0:
                    break
            if budget <= 0 or files_left <= 0:
                break
        self._code_blob = "\n".join(chunks)
        return self._code_blob

    def _pii_add_review_reason(self, value: str) -> str:
        """Why a grounded value still needs a human: masking a word the code uses breaks the work."""
        val = value.strip()
        if not _IDENTIFIER_RE.fullmatch(val):
            # Several words or punctuation: usually a name, an address, an id. But a piece of source
            # (`self.value`, `return self`) is grounded too, and masking it would break the code sent out.
            if val in self._project_code_text():
                return "text found verbatim in the project's code"
            return ""
        if val.islower():
            return "single lowercase word: may be an ordinary word, not personal data"
        if _IDENTIFIER_SHAPE_RE.search(val):
            return "shaped like a code identifier"
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(val)}(?![A-Za-z0-9_])", self._project_code_text()):
            return "identifier found in the project's code"
        return ""

    @staticmethod
    def _is_personal_column_name(col: str) -> bool:
        return any(tok in _PERSONAL_COLUMN_TOKENS for tok in col.split("_") if tok)

    def _quarantine(self, item: dict[str, Any], turn_number: int, now: str) -> str | None:
        """Queue an item for human review once; return its id, or None when the same item already waits."""
        key = (item.get("op"), item.get("value"), item.get("category", ""), item.get("scope", ""))
        for other in self.state["pending_review"]:
            if other.get("status") == "pending" and (
                other.get("op"), other.get("value"), other.get("category", ""), other.get("scope", "")
            ) == key:
                return None
        rid = self._next_review_id()
        self.state["pending_review"].append({"id": rid, **item, "turn": turn_number, "status": "pending", "created_at": now})
        self.state["audit_log"].append({"turn": turn_number, "op": f"{item.get('op')}_quarantined", "id": rid, "at": now})
        return rid

    def _count_candidate(self, cand: dict[str, Any], turn_number: int) -> bool:
        """One turn is one occurrence, however many times the model repeats the line in it."""
        turns = [int(t) for t in cand.get("turns") or []]
        if turn_number in turns:
            return False
        turns.append(turn_number)
        cand["turns"] = turns[-20:]
        cand["occurrences"] = int(cand.get("occurrences", 0)) + 1
        return True

    def _apply_rule(self, scope: str, rule_txt: str, active_themes: list[str], max_rules: int) -> str | None:
        if scope.startswith("theme:"):
            slug = scope.split(":", 1)[1].strip().lower() or (active_themes[0] if active_themes else "general")
            dest = self.state.setdefault("theme_rules", {}).setdefault(slug, [])
            if rule_txt not in dest and len(dest) < max_rules:
                dest.append(rule_txt)
                return f"promoted_theme_rule:{slug}"
        elif scope in self.state.get("task_profiles", {}):
            dest = self.state["task_profiles"][scope]["rules"]
            if rule_txt not in dest and len(dest) < max_rules:
                dest.append(rule_txt)
                return f"promoted_rule:{scope}"
        return None

    def apply_feedback(
        self,
        directives: list[dict[str, str]],
        *,
        observed_text: str,
        active_themes: list[str],
        turn_number: int,
        redactor: Any = None,
    ) -> list[str]:
        """Apply only what cannot hurt, at once; everything else waits for a human in `pending_review`.

        Applied at once: a grounded personal value that does not look like a word the code uses, a column
        whose name says "personal data", a `<PREFIX><digits>` shape seen in this turn's data.
        Never applied without review: any relaxation of the masking, any free-text rule, any routing
        change, and any masking addition that could hide ordinary words or numbers.
        """
        if (self.config.mode or "off").strip().lower() != "learn" or not directives:
            return []
        events: list[str] = []
        mutated = False
        now = utc_now_iso()
        promote_n = max(1, int(getattr(self.config, "promote_after_occurrences", 2)))
        max_rules = max(1, int(getattr(self.config, "max_rules_per_task", 5)))
        auto_promote = bool(getattr(self.config, "auto_promote_rules", False))
        auto_harden = bool(getattr(self.config, "auto_harden_pii", True))
        pii_section = self.state.setdefault("pii", default_mutant_state()["pii"])
        auto_pii = 0

        for d in directives:
            op = d.get("op", "")
            if op == "pii_add":
                cat = str(d.get("category") or "CUSTOM").upper()
                val = str(d.get("value") or "").strip()
                if not auto_harden or cat not in ALLOWED_PII_CATEGORIES or not self._is_valid_auto_pii_value(val, observed_text):
                    self.state["audit_log"].append(
                        {"turn": turn_number, "op": "pii_add_rejected", "category": cat, "at": now}
                    )
                    mutated = True
                    continue
                if val in pii_section["learnt_terms"].get(cat, []):
                    continue
                reason = self._pii_add_review_reason(val)
                if not reason and auto_pii >= MAX_AUTO_PII_PER_TURN:
                    reason = f"more than {MAX_AUTO_PII_PER_TURN} additions in one turn"
                if reason:
                    rid = self._quarantine({"op": "pii_add", "category": cat, "value": val, "reason": reason}, turn_number, now)
                    if rid:
                        mutated = True
                        events.append(f"quarantined:pii_add:{rid}")
                    continue
                pii_section["learnt_terms"].setdefault(cat, []).append(val)
                mutated = True
                auto_pii += 1
                if redactor is not None and hasattr(redactor, "add_terms"):
                    redactor.add_terms(cat, [val])
                self.state["audit_log"].append(
                    {"turn": turn_number, "op": "pii_add", "category": cat, "at": now}
                )
                events.append(f"pii_add:{cat}")

            elif op == "pii_col":
                col = re.sub(r"[^a-z0-9_]+", "_", str(d.get("column") or "").strip().lower()).strip("_")
                cat = str(d.get("category") or "CUSTOM").upper()
                if not auto_harden or not re.fullmatch(r"[a-z0-9_]{2,48}", col) or cat not in ALLOWED_PII_CATEGORIES:
                    continue
                if pii_section["learnt_columns"].get(col) == cat:
                    continue
                if not self._is_personal_column_name(col):
                    rid = self._quarantine(
                        {"op": "pii_col", "category": cat, "value": col,
                         "reason": "column name does not say personal data: masking it could hide ordinary values"},
                        turn_number, now,
                    )
                    if rid:
                        mutated = True
                        events.append(f"quarantined:pii_col:{rid}")
                    continue
                pii_section["learnt_columns"][col] = cat
                mutated = True
                if redactor is not None and hasattr(redactor, "add_personal_column"):
                    redactor.add_personal_column(col, cat)
                    if hasattr(redactor, "learn_from_root"):
                        redactor.learn_from_root(self.paths.root)
                self.state["audit_log"].append(
                    {"turn": turn_number, "op": "pii_col", "column": col, "category": cat, "at": now}
                )
                events.append(f"pii_col:{col}->{cat}")

            elif op == "pii_template":
                cat = str(d.get("category") or "ID").upper()
                prefix = str(d.get("prefix") or "").strip()
                try:
                    dmin = int(d.get("digits_min") or 0)
                    dmax = int(d.get("digits_max") or 0)
                    rx = compile_safe_template(prefix, dmin, dmax)
                except (TypeError, ValueError):
                    self.state["audit_log"].append(
                        {"turn": turn_number, "op": "pii_template_rejected", "prefix": prefix[:20], "at": now}
                    )
                    mutated = True
                    continue
                if not auto_harden or cat not in ALLOWED_PII_CATEGORIES:
                    continue
                entry = {"category": cat, "prefix": prefix, "digits_min": dmin, "digits_max": dmax}
                if entry in pii_section["safe_templates"]:
                    continue
                reason = ""
                if len(prefix) < 3 or sum(ch.isalpha() for ch in prefix) < 2:
                    reason = "prefix too short: it could mask ordinary numbers, versions or ports"
                elif not rx.search(observed_text or ""):
                    reason = "no value of this shape was seen in this turn"
                elif rx.search(self._project_code_text()):
                    reason = "the project's code uses this shape (it would mask it too)"
                if reason:
                    rid = self._quarantine(
                        {"op": "pii_template", "category": cat, "value": prefix, "digits_min": dmin,
                         "digits_max": dmax, "reason": reason},
                        turn_number, now,
                    )
                    if rid:
                        mutated = True
                        events.append(f"quarantined:pii_template:{rid}")
                    continue
                pii_section["safe_templates"].append(entry)
                mutated = True
                if redactor is not None and hasattr(redactor, "add_safe_template"):
                    redactor.add_safe_template(cat, prefix, dmin, dmax)
                self.state["audit_log"].append(
                    {"turn": turn_number, "op": "pii_template", "category": cat, "prefix": prefix, "at": now}
                )
                events.append(f"pii_template:{cat}:{prefix}")

            elif op in {"pii_allow", "pii_remove", "pii_skip"}:
                # Asymmetric guardrail: NEVER auto-apply a relaxation from model/file text.
                val = str(d.get("value") or "").strip()
                if not val:
                    continue
                rid = self._quarantine({"op": op, "value": val, "reason": str(d.get("reason") or "")}, turn_number, now)
                if rid:
                    mutated = True
                    events.append(f"quarantined:{op}:{rid}")

            elif op == "task_type":
                ttype = str(d.get("task_type") or "").lower()
                kw = str(d.get("keyword") or "").lower().strip()
                if ttype not in TASK_TYPES or len(kw) < 3:
                    continue
                if {"keyword": kw, "task_type": ttype} in self.state["routing_overrides"]:
                    continue
                cand = next(
                    (
                        c for c in self.state["candidates"]
                        if c.get("op") == "task_type" and c.get("keyword") == kw and c.get("task_type") == ttype
                    ),
                    None,
                )
                if cand is None:
                    cand = {"op": "task_type", "keyword": kw, "task_type": ttype, "occurrences": 0, "turns": []}
                    self.state["candidates"].append(cand)
                if not self._count_candidate(cand, turn_number):
                    continue
                mutated = True
                if cand["occurrences"] < promote_n:
                    events.append(f"candidate_route:{kw}->{ttype}")
                elif auto_promote:
                    self.state["routing_overrides"].append({"keyword": kw, "task_type": ttype})
                    events.append(f"promoted_route:{kw}->{ttype}")
                elif not cand.get("review_id"):
                    rid = self._quarantine(
                        {"op": "task_type", "value": f"{kw} -> {ttype}", "keyword": kw, "task_type": ttype,
                         "reason": f"proposed by the model in {cand['occurrences']} turns"},
                        turn_number, now,
                    )
                    if rid:
                        cand["review_id"] = rid
                        events.append(f"review_route:{kw}->{ttype}:{rid}")

            elif op == "rule":
                scope = str(d.get("scope") or "").lower()
                rule_txt = " ".join(str(d.get("rule") or "").split())
                if not rule_txt or not (scope.startswith("theme:") or scope in self.state.get("task_profiles", {})):
                    continue
                cand = next(
                    (
                        c for c in self.state["candidates"]
                        if c.get("op") == "rule" and c.get("scope") == scope and c.get("rule") == rule_txt
                    ),
                    None,
                )
                if cand is None:
                    cand = {"op": "rule", "scope": scope, "rule": rule_txt, "occurrences": 0, "turns": []}
                    self.state["candidates"].append(cand)
                if not self._count_candidate(cand, turn_number):
                    continue
                mutated = True
                if cand["occurrences"] < promote_n:
                    events.append(f"candidate_rule:{scope}")
                elif auto_promote:
                    promoted = self._apply_rule(scope, rule_txt, active_themes, max_rules)
                    if promoted:
                        events.append(promoted)
                elif not cand.get("review_id"):
                    # Free text that would enter every later prompt: a human reads it first.
                    rid = self._quarantine(
                        {"op": "rule", "value": rule_txt, "scope": scope,
                         "reason": f"proposed by the model in {cand['occurrences']} turns"},
                        turn_number, now,
                    )
                    if rid:
                        cand["review_id"] = rid
                        events.append(f"review_rule:{scope}:{rid}")

            elif op == "harness_error":
                detail = str(d.get("detail") or "").strip()
                if detail:
                    rid = self._quarantine(
                        {"op": "harness_error", "value": detail, "reason": "reported by model in learn mode"},
                        turn_number, now,
                    )
                    if rid:
                        mutated = True
                        events.append(f"harness_error:{rid}")

        if mutated:
            self._save_state()
        return events

    def list_pending(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.state.get("pending_review", []) if item.get("status") == "pending"]

    def approve(self, item_id: str | None = None, *, approve_all: bool = False) -> list[str]:
        applied: list[str] = []
        pii_sec = self.state.setdefault("pii", default_mutant_state()["pii"])
        changed = False
        for item in self.state.get("pending_review", []):
            if item.get("status") != "pending":
                continue
            if not approve_all and item.get("id") != item_id:
                continue
            op = str(item.get("op") or "")
            val = str(item.get("value") or "").strip()
            if op == "pii_allow" and val:
                if val not in pii_sec["approved_allowlist"]:
                    pii_sec["approved_allowlist"].append(val)
            elif op == "pii_remove" and val:
                for vals in pii_sec.get("learnt_terms", {}).values():
                    if val in vals:
                        vals.remove(val)
                pii_sec.get("learnt_columns", {}).pop(val.lower(), None)
            elif op == "pii_skip" and val:
                cat = val.upper()
                if cat not in pii_sec["approved_skip_categories"]:
                    pii_sec["approved_skip_categories"].append(cat)
            elif op == "pii_add" and val:
                bucket = pii_sec["learnt_terms"].setdefault(str(item.get("category") or "CUSTOM").upper(), [])
                if val not in bucket:
                    bucket.append(val)
            elif op == "pii_col" and val:
                pii_sec["learnt_columns"][val.lower()] = str(item.get("category") or "CUSTOM").upper()
            elif op == "pii_template" and val:
                entry = {
                    "category": str(item.get("category") or "ID").upper(),
                    "prefix": val,
                    "digits_min": int(item.get("digits_min") or 3),
                    "digits_max": int(item.get("digits_max") or 10),
                }
                if entry not in pii_sec["safe_templates"]:
                    pii_sec["safe_templates"].append(entry)
            elif op == "rule" and val:
                max_rules = max(1, int(getattr(self.config, "max_rules_per_task", 5)))
                self._apply_rule(str(item.get("scope") or "").lower(), val, [], max_rules)
            elif op == "task_type":
                pair = {"keyword": str(item.get("keyword") or "").lower(), "task_type": str(item.get("task_type") or "").lower()}
                if pair["keyword"] and pair["task_type"] in TASK_TYPES and pair not in self.state["routing_overrides"]:
                    self.state["routing_overrides"].append(pair)
            item["status"] = "approved"
            applied.append(str(item.get("id")))
            changed = True
        if changed:
            self._save_state()
        return applied

    def reject(self, item_id: str | None = None, *, reject_all: bool = False) -> list[str]:
        rejected: list[str] = []
        changed = False
        for item in self.state.get("pending_review", []):
            if item.get("status") != "pending":
                continue
            if not reject_all and item.get("id") != item_id:
                continue
            item["status"] = "rejected"
            rejected.append(str(item.get("id")))
            changed = True
        if changed:
            self._save_state()
        return rejected

    def diff_revision(self, rev: int | None = None) -> str:
        snaps = sorted(self.history_dir.glob("rev-*.json"))
        if not snaps:
            return "(no previous mutant revision snapshots)"
        target_snap = (
            self.history_dir / f"rev-{int(rev):04d}.json"
            if rev is not None
            else snaps[-1]
        )
        if not target_snap.is_file():
            return f"(revision snapshot {target_snap.name} not found)"
        old_lines = target_snap.read_text(encoding="utf-8").splitlines(keepends=True)
        new_lines = json.dumps(self.state, indent=2, ensure_ascii=False).splitlines(keepends=True)
        diff = list(difflib.unified_diff(old_lines, new_lines, fromfile=target_snap.name, tofile="mutant.json"))
        return "".join(diff) or "(no differences)"

    def rollback(self, rev: int | None = None) -> int:
        snaps = sorted(self.history_dir.glob("rev-*.json"))
        if not snaps:
            raise FileNotFoundError("No mutant revision snapshot available to roll back to.")
        target_snap = (
            self.history_dir / f"rev-{int(rev):04d}.json"
            if rev is not None
            else snaps[-1]
        )
        if not target_snap.is_file():
            raise FileNotFoundError(f"Mutant snapshot not found: {target_snap.name}")
        restored = self._read_json(target_snap)
        self.state = _merge_states({}, restored)
        self.state["version"] = STATE_VERSION
        self._ensure_private_ignore()
        # Only this project goes back in time. The shared file is cleared with `reset --global`.
        self._atomic_write_json(self.local_file, self.state)
        return int(self.state.get("revision", 0))

    def reset(self, *, include_global: bool = False) -> None:
        self.state = default_mutant_state()
        if self.local_file.exists():
            self.local_file.unlink()
        if include_global and self.global_file.exists():
            self.global_file.unlink()
        if include_global:
            self._global = {}

    def status_summary(self) -> dict[str, Any]:
        view = self.view()
        pii = view.get("pii") or {}
        learnt_terms_count = sum(len(v) for v in (pii.get("learnt_terms") or {}).values())
        task_rules_count = sum(len(v.get("rules") or []) for v in (view.get("task_profiles") or {}).values())
        theme_rules_count = sum(len(v) for v in (view.get("theme_rules") or {}).values())
        return {
            "mode": self.config.mode,
            "revision": int(self.state.get("revision", 0)),
            "task_rules": task_rules_count,
            "theme_rules": theme_rules_count,
            "routing_overrides": len(view.get("routing_overrides") or []),
            "learnt_pii_terms": learnt_terms_count,
            "learnt_pii_columns": len(pii.get("learnt_columns") or {}),
            "safe_templates": len(pii.get("safe_templates") or []),
            "approved_allowlist": len(pii.get("approved_allowlist") or []),
            "pending_review": len(self.list_pending()),
        }
