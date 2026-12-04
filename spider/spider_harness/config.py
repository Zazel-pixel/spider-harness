"""Configuration, workspace paths, and secret scrubbing for spider-harness."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

DEFAULT_IGNORE_DIRS: tuple[str, ...] = (
    ".git",
    ".spider",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "target",
)

DEFAULT_IGNORE_EXTS: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".bin",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".xz",
    ".7z",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".woff",
    ".woff2",
    ".ttf",
    ".mp3",
    ".mp4",
    ".wav",
)

def norm_rel(path: str) -> str:
    """Workspace-relative POSIX path. Keeps dotfiles intact (`.env`, `.github/...`)."""
    p = (path or "").replace("\\", "/").strip()
    if not p:
        return ""
    p = posixpath.normpath(p)
    return "" if p == "." else p


DEFAULT_SENSITIVE_GLOBS: tuple[str, ...] = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", ".htpasswd",
    "credentials", "credentials.*", "secrets.*", "*.tfvars", "*.tfstate",
)
_SENSITIVE_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"})
_SENSITIVE_EXEMPT: tuple[str, ...] = ("*.example", "*.sample", "*.template", "*.dist")


def is_sensitive_path(rel_path: str) -> bool:
    """True for files that usually hold secrets: never indexed, never shown to a model by default."""
    parts = norm_rel(rel_path).split("/")
    if any(part in _SENSITIVE_DIRS for part in parts[:-1]):
        return True
    name = parts[-1].lower()
    if any(fnmatch.fnmatchcase(name, pat) for pat in _SENSITIVE_EXEMPT):
        return False
    return any(fnmatch.fnmatchcase(name, pat) for pat in DEFAULT_SENSITIVE_GLOBS)


_BASE_CHILD_ENV: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "VIRTUAL_ENV",
)
# `PYTHONPATH` is not passed any more: when it points at another checkout that has a `tests` package,
# that package hides the project's own tests. A project that needs it lists it in `env_passthrough`.


def build_child_env(passthrough: Iterable[str] = ()) -> dict[str, str]:
    """Environment for `exec` and MCP children: a small allowlist plus explicit pass-through names."""
    keep = set(_BASE_CHILD_ENV) | {name for name in passthrough if name}
    env = {k: v for k, v in os.environ.items() if k in keep}
    # An edit followed by a re-run within the same second can otherwise load a stale .pyc
    # (CPython validates bytecode by mtime in seconds + size) and hide the fix from the test.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}\b", re.IGNORECASE),
)


@dataclass(slots=True)
class SpiderPaths:
    """Resolved filesystem paths inside a project's `.spider/` directory."""

    root: Path
    spider_dir: Path
    config_file: Path
    db_file: Path
    project_file: Path
    files_dir: Path
    themes_dir: Path
    skills_index_dir: Path
    turns_dir: Path
    logs_dir: Path
    runs_dir: Path
    global_dir: Path

    @classmethod
    def from_root(cls, root: Path | str) -> SpiderPaths:
        resolved_root = Path(root).resolve()
        spider_dir = resolved_root / ".spider"
        env_home = os.environ.get("SPIDER_HOME", "").strip()
        global_dir = Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".spider")
        return cls(
            root=resolved_root,
            spider_dir=spider_dir,
            config_file=spider_dir / "config.toml",
            db_file=spider_dir / "graph.db",
            project_file=spider_dir / "PROJECT.md",
            files_dir=spider_dir / "files",
            themes_dir=spider_dir / "themes",
            skills_index_dir=spider_dir / "skills_index",
            turns_dir=spider_dir / "turns",
            logs_dir=spider_dir / "logs",
            runs_dir=spider_dir / "runs",
            global_dir=global_dir,
        )


@dataclass(slots=True)
class ProviderConfig:
    """Configuration for an LLM provider (local Ollama or API via env var)."""

    kind: str = "ollama"
    model: str = "qwen3:8b"
    base_url: str = "http://localhost:11434"
    api_key_env: str = ""
    timeout_seconds: int = 120
    think: bool = False
    max_output_tokens: int = 4096  # upper bound of one reply (sent to APIs that require it)
    num_ctx: int = 0  # Ollama context window; 0 = leave the server default
    # "auto": redact unless this is a plain local Ollama; "always"; "never" (a local proxy may forward anywhere).
    redact: str = "auto"
    # Anthropic only. `prompt_cache`: mark the stable start of the prompt so that the tool loop re-reads
    # it at the cached price. `effort`: "" leaves the model default; else low | medium | high | xhigh | max.
    prompt_cache: bool = True
    effort: str = ""


@dataclass(slots=True)
class MCPServerConfig:
    """Configuration for a single MCP server managed by the bridge."""

    name: str
    transport: str = "stdio"  # "stdio" or "http"
    command: list[str] = field(default_factory=list)
    cwd: str = ""
    env_passthrough: list[str] = field(default_factory=list)
    url: str = ""
    auth_env: str = ""
    timeout_seconds: int = 30


@dataclass(slots=True)
class BudgetConfig:
    """Token, compaction, and execution budgets."""

    context_pack_tokens: int = 1500
    tool_output_tokens: int = 1200
    search_timeout_seconds: int = 5  # a regex from the model must not hang the turn
    # Tool results stay readable in the loop until they add up to this; older ones are summarised first.
    history_tool_tokens: int = 4000
    # Leave the tool-loop history untouched below this size (0 = trim at every step, as before).
    history_compact_trigger_tokens: int = 12000
    # Rule 8 of the system prompt: carry the task through and install a missing tool.
    persist_rule: bool = True
    # One call to the model per indexed file. Off by default: measured, it brings no extra success
    # and costs a quarter of a run's tokens; the index is built from the code itself instead.
    ai_index: bool = False
    # When the final answer itself says that work remains, ask once to carry on.
    continue_on_unfinished: bool = True
    # A few lines in the context pack: which common tools exist where commands run, and what the
    # project folder holds. Computed by the harness, no model call.
    environment_card: bool = True
    # Wording of the system prompt. True: the request is turned into a check that decides when the
    # work is done, many similar changes are scripted, and a failed attempt is no reason to stop.
    # False: the wording of R7 and before.
    work_rules: bool = True
    # `fs.read` on a picture attaches it for providers that read images (Anthropic today).
    read_images: bool = True
    # The previous reply is kept verbatim (cut to this size) so a follow-up like "do option 2" has a referent.
    keep_last_reply_chars: int = 1200
    global_compact_tokens: int = 6000
    global_compact_every_turns: int = 6
    keep_recent_summaries: int = 3
    max_steps: int = 12
    auto_promote_threshold: int = 2
    max_file_bytes_for_sync: int = 150_000
    # One model call per file: bound what a single sync may spend (the rest is indexed without AI, upgraded later).
    max_ai_index_files_per_sync: int = 200
    # True = an edit is refused until a plan exists. False (default) = the plan is optional: the
    # harness works out the check to run from the workspace.
    require_plan: bool = False
    require_verify_after_edit: bool = True
    llm_error_learning: bool = False
    # With model-written lessons on: let the model's own `critical` flag promote a rule at the first
    # incident. Off by default: promotion then needs a recurrence or `spider theme promote`.
    trust_model_critical: bool = False


@dataclass(slots=True)
class PrivacyConfig:
    """Automatic PII redaction policy for non-local LLM APIs."""

    redact_pii_for_remote_apis: bool = True
    restore_pii_in_responses: bool = True
    # Strings shaped like an API key or token are replaced by `[REDACTED]` in what the model reads.
    # The values of the harness's own key variables are always replaced, whatever this says.
    mask_secret_patterns: bool = True
    custom_terms: list[str] = field(default_factory=list)
    allowlist: list[str] = field(default_factory=list)
    allow_sensitive_files: bool = False
    # Categories left in clear on purpose (see `pii.CATEGORIES`), e.g. ["IP"] for log analysis.
    skip_categories: list[str] = field(default_factory=list)
    # Learn names, addresses and birth dates from the columns of the project's SQLite and CSV files.
    learn_from_project_data: bool = True
    learn_max_values: int = 5000
    # Tell the model, in one short paragraph, that placeholders stand for real values.
    explain_placeholders: bool = True


DEFAULT_BLOCKED_EXEC_PATTERNS: tuple[str, ...] = (
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\*)",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:",
    r"\bgit\s+push\s+.*(--force|-f)\b",
    r"\bgit\s+reset\s+--hard\b",
    r"\bchmod\s+-R\s+777\s+/",
    r"\b(curl|wget)\b[^|]*\|\s*(ba)?sh\b",
)


@dataclass(slots=True)
class ExecPolicyConfig:
    """Execution guardrails for the shell `exec` tool."""

    block_destructive: bool = True
    # `exec` with `background` and `keep` may leave a service running after the turn. Off by default,
    # and never read from a configuration file: `--allow-kept-processes` or the open profile only.
    allow_kept_processes: bool = False
    # Look at the project's files before and after each command, to know whether it changed them.
    watch_workspace: bool = True
    # "auto": commands run with bash when it is installed (models write bash), else with sh. "sh": always sh.
    shell: str = "auto"
    # Seconds a command may run when the model gives no `timeout`.
    default_timeout: int = 120
    # Set by the "open" permissions profile only (command line or SPIDER_PERMISSIONS), never read
    # from a configuration file: a cloned repository must not be able to switch it on.
    fs_outside_root: bool = False
    blocked_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_EXEC_PATTERNS))
    env_passthrough: list[str] = field(default_factory=list)
    # "auto": run commands inside bubblewrap when it works here; "required": refuse to run without it; "off".
    sandbox: str = "auto"
    sandbox_network: bool = False
    # Read-only tool directories put back inside the (otherwise hidden) home directory.
    sandbox_ro_paths: list[str] = field(
        default_factory=lambda: ["~/.local", "~/.cargo", "~/.rustup", "~/.nvm", "~/.pyenv"]
    )
    # Ask a human before each command that is not a known check or matched by `auto_allow`.
    confirm: bool = False
    auto_allow: list[str] = field(default_factory=list)


DEFAULT_VERIFY_PATTERNS: tuple[str, ...] = (
    r"^\s*(?:\S*python[\d.]*|py)\s+(?:-\S+\s+)*-m\s+(?:unittest|pytest|doctest)\b",
    r"^\s*(?:\S*/)?pytest\b",
    r"^\s*(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|lint|typecheck|check|build)\b",
    r"^\s*(?:npx\s+)?(?:vitest|jest|tsc|eslint)\b",
    r"^\s*go\s+(?:test|vet|build)\b",
    r"^\s*cargo\s+(?:test|check|clippy|build)\b",
    r"^\s*(?:make|just)\s+(?:test|check|lint|verify)\b",
    r"^\s*(?:tox|nox|ruff|mypy|pyright|flake8)\b",
    r"^\s*dotnet\s+(?:test|build)\b",
    r"^\s*(?:mvn|gradle|\./gradlew)\s+(?:test|check|verify|build)\b",
)


@dataclass(slots=True)
class VerifyConfig:
    """Which shell commands count as a real check of an edit (anything else is just a command)."""

    patterns: list[str] = field(default_factory=lambda: list(DEFAULT_VERIFY_PATTERNS))
    # A check that failed stays open until that same check passes, and a check whose existing tests
    # were rewritten during the turn does not anchor (false = any passing check closes everything).
    strict: bool = True
    # `pytest | tail`, `pytest; echo ok`, `pytest || true`: the exit code is not the check's. The
    # harness then runs the check alone, without a call to the model, and uses its real result.
    rerun_hidden_checks: bool = True
    # Before accepting a final answer, the harness runs the known check itself when no passing run
    # of it vouches for the files as they are (instead of asking the model to run it).
    final_check: bool = True
    # One reminder at most before a final answer is accepted, when the answer says work remains, asks
    # a question nobody will answer (non-interactive run), or nothing has checked what was changed.
    before_finish: bool = True
    # In a one-shot run, how many times an answer that says the work is not done (or whose check
    # still fails) is sent back before it is accepted. A conversation keeps one: the user is there.
    send_backs: int = 3


@dataclass(slots=True)
class WebConfig:
    """Configuration for token-efficient web search and page extraction."""

    enabled: bool = True
    max_searches_per_turn: int = 2
    max_reads_per_turn: int = 2
    max_output_tokens: int = 600
    timeout_seconds: int = 12
    search_backend: str = "duckduckgo"  # "duckduckgo" or "searxng"
    searxng_url: str = ""
    # A URL that neither a search result nor the user supplied may not carry more than this in its
    # query string + fragment (a long one can carry workspace data out). Strict mode refuses any such URL.
    max_url_payload_chars: int = 256
    restrict_reads_to_known_urls: bool = False


@dataclass(slots=True)
class SkillsConfig:
    """Configuration for read-only skill discovery, isolated weaving, and keyword gating."""

    enabled: bool = True
    dirs: list[str] = field(default_factory=lambda: [".spider/skills"])
    auto_load_min_keywords: int = 3
    propose_min_keywords: int = 2
    max_skill_tokens: int = 450


@dataclass(slots=True)
class SpiderConfig:
    """Root harness configuration loaded from `.spider/config.toml`."""

    default_provider: str = "ollama"
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    budgets: BudgetConfig = field(default_factory=BudgetConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    exec_policy: ExecPolicyConfig = field(default_factory=ExecPolicyConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    web: WebConfig = field(default_factory=WebConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    ignore_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_DIRS))
    ignore_exts: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_EXTS))
    mcp_servers: dict[str, MCPServerConfig] = field(default_factory=dict)

    def configured_secret_env_vars(self) -> list[str]:
        names: list[str] = []
        for p in self.providers.values():
            if p.api_key_env:
                names.append(p.api_key_env)
        for s in self.mcp_servers.values():
            if s.auth_env:
                names.append(s.auth_env)
            for v in s.env_passthrough:
                if v:
                    names.append(v)
        return sorted(set(names))


def default_providers() -> dict[str, ProviderConfig]:
    """Return safe default provider presets without any hardcoded secrets."""
    return {
        "ollama": ProviderConfig(
            kind="ollama",
            model="qwen3:8b",
            base_url="http://localhost:11434",
            api_key_env="",
            timeout_seconds=120,
            think=False,
        ),
        "openai": ProviderConfig(
            kind="openai_compat",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            timeout_seconds=90,
        ),
        "anthropic": ProviderConfig(
            kind="anthropic",
            model="claude-sonnet-5-5",
            base_url="https://api.anthropic.com/v1",
            api_key_env="ANTHROPIC_API_KEY",
            timeout_seconds=90,
        ),
        "gemini": ProviderConfig(
            kind="gemini",
            model="gemini-2.5-flash",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key_env="GEMINI_API_KEY",
            timeout_seconds=90,
        ),
    }


def default_config(
    default_provider: str = "ollama",
    model_override: str | None = None,
) -> SpiderConfig:
    providers = default_providers()
    if model_override and default_provider in providers:
        providers[default_provider].model = model_override
    return SpiderConfig(
        default_provider=default_provider,
        providers=providers,
        budgets=BudgetConfig(),
    )


def ensure_spider_dirs(paths: SpiderPaths) -> None:
    """Create `.spider/` and all required subdirectories."""
    for directory in (
        paths.spider_dir,
        paths.files_dir,
        paths.themes_dir,
        paths.skills_index_dir,
        paths.turns_dir,
        paths.logs_dir,
        paths.runs_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)


def _toml_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _toml_list(values: Iterable[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def write_default_config(paths: SpiderPaths, config: SpiderConfig | None = None) -> Path:
    """Serialize configuration to `.spider/config.toml`."""
    ensure_spider_dirs(paths)
    cfg = config or default_config()
    lines: list[str] = [
        "# spider-harness configuration",
        "# Never put plaintext API keys here: only reference environment variable names.",
        '# For API providers, launch via: skm run <profile> -- spider run "..."',
        f"default_provider = {_toml_str(cfg.default_provider)}",
        "",
        "[budgets]",
        f"context_pack_tokens = {cfg.budgets.context_pack_tokens}",
        f"tool_output_tokens = {cfg.budgets.tool_output_tokens}",
        f"search_timeout_seconds = {cfg.budgets.search_timeout_seconds}",
        f"history_tool_tokens = {cfg.budgets.history_tool_tokens}",
        f"history_compact_trigger_tokens = {cfg.budgets.history_compact_trigger_tokens}",
        f"persist_rule = {'true' if cfg.budgets.persist_rule else 'false'}",
        f"ai_index = {'true' if cfg.budgets.ai_index else 'false'}",
        f"continue_on_unfinished = {'true' if cfg.budgets.continue_on_unfinished else 'false'}",
        f"environment_card = {'true' if cfg.budgets.environment_card else 'false'}",
        f"work_rules = {'true' if cfg.budgets.work_rules else 'false'}",
        f"read_images = {'true' if cfg.budgets.read_images else 'false'}",
        f"keep_last_reply_chars = {cfg.budgets.keep_last_reply_chars}",
        f"global_compact_tokens = {cfg.budgets.global_compact_tokens}",
        f"global_compact_every_turns = {cfg.budgets.global_compact_every_turns}",
        f"keep_recent_summaries = {cfg.budgets.keep_recent_summaries}",
        f"max_steps = {cfg.budgets.max_steps}",
        f"auto_promote_threshold = {cfg.budgets.auto_promote_threshold}",
        f"max_file_bytes_for_sync = {cfg.budgets.max_file_bytes_for_sync}",
        f"max_ai_index_files_per_sync = {cfg.budgets.max_ai_index_files_per_sync}",
        f"require_plan = {'true' if cfg.budgets.require_plan else 'false'}",
        f"require_verify_after_edit = {'true' if cfg.budgets.require_verify_after_edit else 'false'}",
        f"llm_error_learning = {'true' if cfg.budgets.llm_error_learning else 'false'}",
        f"trust_model_critical = {'true' if cfg.budgets.trust_model_critical else 'false'}",
        "",
        "[indexer]",
        f"ignore_dirs = {_toml_list(cfg.ignore_dirs)}",
        f"ignore_exts = {_toml_list(cfg.ignore_exts)}",
        "",
        "[privacy]",
        f"redact_pii_for_remote_apis = {'true' if cfg.privacy.redact_pii_for_remote_apis else 'false'}",
        f"mask_secret_patterns = {'true' if cfg.privacy.mask_secret_patterns else 'false'}",
        f"restore_pii_in_responses = {'true' if cfg.privacy.restore_pii_in_responses else 'false'}",
        f"custom_terms = {_toml_list(cfg.privacy.custom_terms)}",
        f"allowlist = {_toml_list(cfg.privacy.allowlist)}",
        f"allow_sensitive_files = {'true' if cfg.privacy.allow_sensitive_files else 'false'}",
        f"skip_categories = {_toml_list(cfg.privacy.skip_categories)}",
        f"learn_from_project_data = {'true' if cfg.privacy.learn_from_project_data else 'false'}",
        f"learn_max_values = {cfg.privacy.learn_max_values}",
        f"explain_placeholders = {'true' if cfg.privacy.explain_placeholders else 'false'}",
        "",
        "[exec]",
        f"block_destructive = {'true' if cfg.exec_policy.block_destructive else 'false'}",
        f"watch_workspace = {'true' if cfg.exec_policy.watch_workspace else 'false'}",
        f"shell = {_toml_str(cfg.exec_policy.shell)}",
        f"default_timeout = {cfg.exec_policy.default_timeout}",
        f"blocked_patterns = {_toml_list(cfg.exec_policy.blocked_patterns)}",
        f"env_passthrough = {_toml_list(cfg.exec_policy.env_passthrough)}",
        f"sandbox = {_toml_str(cfg.exec_policy.sandbox)}",
        f"sandbox_network = {'true' if cfg.exec_policy.sandbox_network else 'false'}",
        f"sandbox_ro_paths = {_toml_list(cfg.exec_policy.sandbox_ro_paths)}",
        f"confirm = {'true' if cfg.exec_policy.confirm else 'false'}",
        f"auto_allow = {_toml_list(cfg.exec_policy.auto_allow)}",
        "",
        "[verify]",
        f"patterns = {_toml_list(cfg.verify.patterns)}",
        f"strict = {'true' if cfg.verify.strict else 'false'}",
        f"rerun_hidden_checks = {'true' if cfg.verify.rerun_hidden_checks else 'false'}",
        f"final_check = {'true' if cfg.verify.final_check else 'false'}",
        f"before_finish = {'true' if cfg.verify.before_finish else 'false'}",
        f"send_backs = {cfg.verify.send_backs}",
        "",
        "[web]",
        f"enabled = {'true' if cfg.web.enabled else 'false'}",
        f"max_searches_per_turn = {cfg.web.max_searches_per_turn}",
        f"max_reads_per_turn = {cfg.web.max_reads_per_turn}",
        f"max_output_tokens = {cfg.web.max_output_tokens}",
        f"timeout_seconds = {cfg.web.timeout_seconds}",
        f"search_backend = {_toml_str(cfg.web.search_backend)}",
        f"searxng_url = {_toml_str(cfg.web.searxng_url)}",
        f"max_url_payload_chars = {cfg.web.max_url_payload_chars}",
        f"restrict_reads_to_known_urls = {'true' if cfg.web.restrict_reads_to_known_urls else 'false'}",
        "",
        "[skills]",
        f"enabled = {'true' if cfg.skills.enabled else 'false'}",
        f"dirs = {_toml_list(cfg.skills.dirs)}",
        f"auto_load_min_keywords = {cfg.skills.auto_load_min_keywords}",
        f"propose_min_keywords = {cfg.skills.propose_min_keywords}",
        f"max_skill_tokens = {cfg.skills.max_skill_tokens}",
        "",
    ]

    for name, prov in cfg.providers.items():
        lines.extend(
            [
                f"[providers.{name}]",
                f"kind = {_toml_str(prov.kind)}",
                f"model = {_toml_str(prov.model)}",
                f"base_url = {_toml_str(prov.base_url)}",
                f"api_key_env = {_toml_str(prov.api_key_env)}",
                f"timeout_seconds = {prov.timeout_seconds}",
                f"think = {'true' if prov.think else 'false'}",
                f"max_output_tokens = {prov.max_output_tokens}",
                f"num_ctx = {prov.num_ctx}",
                f"redact = {_toml_str(prov.redact)}",
                f"prompt_cache = {'true' if prov.prompt_cache else 'false'}",
                f"effort = {_toml_str(prov.effort)}",
                "",
            ]
        )

    for name, srv in cfg.mcp_servers.items():
        lines.extend(
            [
                f"[mcp_servers.{name}]",
                f"transport = {_toml_str(srv.transport)}",
                f"command = {_toml_list(srv.command)}",
                f"cwd = {_toml_str(srv.cwd)}",
                f"env_passthrough = {_toml_list(srv.env_passthrough)}",
                f"url = {_toml_str(srv.url)}",
                f"auth_env = {_toml_str(srv.auth_env)}",
                f"timeout_seconds = {srv.timeout_seconds}",
                "",
            ]
        )

    paths.config_file.write_text("\n".join(lines), encoding="utf-8")
    return paths.config_file


def load_config(paths: SpiderPaths) -> SpiderConfig:
    """Load `.spider/config.toml`, merging defaults when optional sections are omitted."""
    cfg = default_config()
    if paths.config_file.exists():
        raw = tomllib.loads(paths.config_file.read_text(encoding="utf-8"))
        if isinstance(raw.get("default_provider"), str):
            cfg.default_provider = raw["default_provider"]

        budgets_raw = raw.get("budgets")
        if isinstance(budgets_raw, dict):
            b = cfg.budgets
            b.context_pack_tokens = int(budgets_raw.get("context_pack_tokens", b.context_pack_tokens))
            b.tool_output_tokens = int(budgets_raw.get("tool_output_tokens", b.tool_output_tokens))
            b.search_timeout_seconds = int(
                budgets_raw.get("search_timeout_seconds", b.search_timeout_seconds)
            )
            b.history_tool_tokens = int(budgets_raw.get("history_tool_tokens", b.history_tool_tokens))
            b.history_compact_trigger_tokens = int(
                budgets_raw.get("history_compact_trigger_tokens", b.history_compact_trigger_tokens)
            )
            b.keep_last_reply_chars = int(budgets_raw.get("keep_last_reply_chars", b.keep_last_reply_chars))
            b.global_compact_tokens = int(
                budgets_raw.get("global_compact_tokens", b.global_compact_tokens)
            )
            b.global_compact_every_turns = int(
                budgets_raw.get("global_compact_every_turns", b.global_compact_every_turns)
            )
            b.keep_recent_summaries = int(
                budgets_raw.get("keep_recent_summaries", b.keep_recent_summaries)
            )
            b.max_steps = int(budgets_raw.get("max_steps", b.max_steps))
            b.auto_promote_threshold = int(
                budgets_raw.get("auto_promote_threshold", b.auto_promote_threshold)
            )
            b.max_file_bytes_for_sync = int(
                budgets_raw.get("max_file_bytes_for_sync", b.max_file_bytes_for_sync)
            )
            b.max_ai_index_files_per_sync = int(
                budgets_raw.get("max_ai_index_files_per_sync", b.max_ai_index_files_per_sync)
            )
            if "persist_rule" in budgets_raw:
                b.persist_rule = bool(budgets_raw["persist_rule"])
            if "ai_index" in budgets_raw:
                b.ai_index = bool(budgets_raw["ai_index"])
            if "continue_on_unfinished" in budgets_raw:
                b.continue_on_unfinished = bool(budgets_raw["continue_on_unfinished"])
            if "environment_card" in budgets_raw:
                b.environment_card = bool(budgets_raw["environment_card"])
            if "work_rules" in budgets_raw:
                b.work_rules = bool(budgets_raw["work_rules"])
            if "read_images" in budgets_raw:
                b.read_images = bool(budgets_raw["read_images"])
            if "require_plan" in budgets_raw:
                b.require_plan = bool(budgets_raw["require_plan"])
            if "require_verify_after_edit" in budgets_raw:
                b.require_verify_after_edit = bool(budgets_raw["require_verify_after_edit"])
            if "llm_error_learning" in budgets_raw:
                b.llm_error_learning = bool(budgets_raw["llm_error_learning"])
            if "trust_model_critical" in budgets_raw:
                b.trust_model_critical = bool(budgets_raw["trust_model_critical"])

        indexer_raw = raw.get("indexer")
        if isinstance(indexer_raw, dict):
            if isinstance(indexer_raw.get("ignore_dirs"), list):
                cfg.ignore_dirs = [str(x) for x in indexer_raw["ignore_dirs"]]
            if isinstance(indexer_raw.get("ignore_exts"), list):
                cfg.ignore_exts = [str(x) for x in indexer_raw["ignore_exts"]]

        privacy_raw = raw.get("privacy")
        if isinstance(privacy_raw, dict):
            p = cfg.privacy
            if "redact_pii_for_remote_apis" in privacy_raw:
                p.redact_pii_for_remote_apis = bool(privacy_raw["redact_pii_for_remote_apis"])
            if "mask_secret_patterns" in privacy_raw:
                p.mask_secret_patterns = bool(privacy_raw["mask_secret_patterns"])
            if "restore_pii_in_responses" in privacy_raw:
                p.restore_pii_in_responses = bool(privacy_raw["restore_pii_in_responses"])
            if isinstance(privacy_raw.get("custom_terms"), list):
                p.custom_terms = [str(x) for x in privacy_raw["custom_terms"]]
            if isinstance(privacy_raw.get("allowlist"), list):
                p.allowlist = [str(x) for x in privacy_raw["allowlist"]]
            if "allow_sensitive_files" in privacy_raw:
                p.allow_sensitive_files = bool(privacy_raw["allow_sensitive_files"])
            if isinstance(privacy_raw.get("skip_categories"), list):
                p.skip_categories = [str(x) for x in privacy_raw["skip_categories"]]
            if "learn_from_project_data" in privacy_raw:
                p.learn_from_project_data = bool(privacy_raw["learn_from_project_data"])
            if "learn_max_values" in privacy_raw:
                p.learn_max_values = int(privacy_raw["learn_max_values"])
            if "explain_placeholders" in privacy_raw:
                p.explain_placeholders = bool(privacy_raw["explain_placeholders"])

        exec_raw = raw.get("exec")
        if isinstance(exec_raw, dict):
            ep = cfg.exec_policy
            if "block_destructive" in exec_raw:
                ep.block_destructive = bool(exec_raw["block_destructive"])
            if isinstance(exec_raw.get("blocked_patterns"), list):
                ep.blocked_patterns = [str(x) for x in exec_raw["blocked_patterns"]]
            if isinstance(exec_raw.get("env_passthrough"), list):
                ep.env_passthrough = [str(x) for x in exec_raw["env_passthrough"]]
            if isinstance(exec_raw.get("sandbox"), str):
                ep.sandbox = exec_raw["sandbox"]
            if "sandbox_network" in exec_raw:
                ep.sandbox_network = bool(exec_raw["sandbox_network"])
            if "watch_workspace" in exec_raw:
                ep.watch_workspace = bool(exec_raw["watch_workspace"])
            if exec_raw.get("shell") in ("auto", "sh"):
                ep.shell = exec_raw["shell"]
            if isinstance(exec_raw.get("default_timeout"), int) and exec_raw["default_timeout"] > 0:
                ep.default_timeout = min(900, exec_raw["default_timeout"])
            if isinstance(exec_raw.get("sandbox_ro_paths"), list):
                ep.sandbox_ro_paths = [str(x) for x in exec_raw["sandbox_ro_paths"]]
            if "confirm" in exec_raw:
                ep.confirm = bool(exec_raw["confirm"])
            if isinstance(exec_raw.get("auto_allow"), list):
                ep.auto_allow = [str(x) for x in exec_raw["auto_allow"]]

        verify_raw = raw.get("verify")
        if isinstance(verify_raw, dict) and isinstance(verify_raw.get("patterns"), list):
            cfg.verify.patterns = [str(x) for x in verify_raw["patterns"]]
        if isinstance(verify_raw, dict) and "strict" in verify_raw:
            cfg.verify.strict = bool(verify_raw["strict"])
        if isinstance(verify_raw, dict) and "rerun_hidden_checks" in verify_raw:
            cfg.verify.rerun_hidden_checks = bool(verify_raw["rerun_hidden_checks"])
        if isinstance(verify_raw, dict) and "final_check" in verify_raw:
            cfg.verify.final_check = bool(verify_raw["final_check"])
        if isinstance(verify_raw, dict) and "before_finish" in verify_raw:
            cfg.verify.before_finish = bool(verify_raw["before_finish"])
        if isinstance(verify_raw, dict) and isinstance(verify_raw.get("send_backs"), int):
            cfg.verify.send_backs = max(0, min(10, verify_raw["send_backs"]))

        web_raw = raw.get("web")
        if isinstance(web_raw, dict):
            w = cfg.web
            if "enabled" in web_raw:
                w.enabled = bool(web_raw["enabled"])
            w.max_searches_per_turn = int(
                web_raw.get("max_searches_per_turn", w.max_searches_per_turn)
            )
            w.max_reads_per_turn = int(web_raw.get("max_reads_per_turn", w.max_reads_per_turn))
            w.max_output_tokens = int(web_raw.get("max_output_tokens", w.max_output_tokens))
            w.timeout_seconds = int(web_raw.get("timeout_seconds", w.timeout_seconds))
            if isinstance(web_raw.get("search_backend"), str):
                w.search_backend = web_raw["search_backend"]
            if isinstance(web_raw.get("searxng_url"), str):
                w.searxng_url = web_raw["searxng_url"]
            w.max_url_payload_chars = int(web_raw.get("max_url_payload_chars", w.max_url_payload_chars))
            if "restrict_reads_to_known_urls" in web_raw:
                w.restrict_reads_to_known_urls = bool(web_raw["restrict_reads_to_known_urls"])

        skills_raw = raw.get("skills")
        if isinstance(skills_raw, dict):
            sk = cfg.skills
            if "enabled" in skills_raw:
                sk.enabled = bool(skills_raw["enabled"])
            if isinstance(skills_raw.get("dirs"), list):
                sk.dirs = [str(x) for x in skills_raw["dirs"]]
            sk.auto_load_min_keywords = int(
                skills_raw.get("auto_load_min_keywords", sk.auto_load_min_keywords)
            )
            sk.propose_min_keywords = int(
                skills_raw.get("propose_min_keywords", sk.propose_min_keywords)
            )
            sk.max_skill_tokens = int(skills_raw.get("max_skill_tokens", sk.max_skill_tokens))

        providers_raw = raw.get("providers")
        if isinstance(providers_raw, dict):
            for name, pdata in providers_raw.items():
                if not isinstance(pdata, dict):
                    continue
                existing = cfg.providers.get(name, ProviderConfig())
                cfg.providers[name] = ProviderConfig(
                    kind=str(pdata.get("kind", existing.kind)),
                    model=str(pdata.get("model", existing.model)),
                    base_url=str(pdata.get("base_url", existing.base_url)),
                    api_key_env=str(pdata.get("api_key_env", existing.api_key_env)),
                    timeout_seconds=int(pdata.get("timeout_seconds", existing.timeout_seconds)),
                    think=bool(pdata.get("think", existing.think)),
                    max_output_tokens=int(pdata.get("max_output_tokens", existing.max_output_tokens)),
                    num_ctx=int(pdata.get("num_ctx", existing.num_ctx)),
                    redact=str(pdata.get("redact", existing.redact)),
                    prompt_cache=bool(pdata.get("prompt_cache", existing.prompt_cache)),
                    effort=str(pdata.get("effort", existing.effort)),
                )

        mcp_raw = raw.get("mcp_servers")
        if isinstance(mcp_raw, dict):
            for name, sdata in mcp_raw.items():
                if not isinstance(sdata, dict):
                    continue
                cfg.mcp_servers[name] = MCPServerConfig(
                    name=name,
                    transport=str(sdata.get("transport", "stdio")),
                    command=[str(x) for x in sdata.get("command", [])],
                    cwd=str(sdata.get("cwd", "")),
                    env_passthrough=[str(x) for x in sdata.get("env_passthrough", [])],
                    url=str(sdata.get("url", "")),
                    auth_env=str(sdata.get("auth_env", "")),
                    timeout_seconds=int(sdata.get("timeout_seconds", 30)),
                )

    # Merge optional global privacy terms from $SPIDER_HOME/privacy.toml (or ~/.spider/privacy.toml)
    global_privacy = paths.global_dir / "privacy.toml"
    if global_privacy.exists():
        g_raw = tomllib.loads(global_privacy.read_text(encoding="utf-8"))
        g_priv = g_raw.get("privacy") if isinstance(g_raw.get("privacy"), dict) else g_raw
        if isinstance(g_priv, dict):
            if isinstance(g_priv.get("custom_terms"), list):
                merged_terms = list(cfg.privacy.custom_terms)
                for item in g_priv["custom_terms"]:
                    s = str(item)
                    if s and s not in merged_terms:
                        merged_terms.append(s)
                cfg.privacy.custom_terms = merged_terms
            if isinstance(g_priv.get("allowlist"), list):
                merged_allow = list(cfg.privacy.allowlist)
                for item in g_priv["allowlist"]:
                    s = str(item)
                    if s and s not in merged_allow:
                        merged_allow.append(s)
                cfg.privacy.allowlist = merged_allow

    return cfg


_MASK_SECRET_PATTERNS = True


def set_secret_pattern_masking(enabled: bool) -> None:
    """Switch the masking of key-shaped strings (`[privacy] mask_secret_patterns`). The values of
    the configured key variables are replaced whatever this says."""
    global _MASK_SECRET_PATTERNS
    _MASK_SECRET_PATTERNS = bool(enabled)


def scrub_secrets(text: str, extra_env_vars: Iterable[str] = ()) -> str:
    """Redact common API key patterns and values of configured secret env vars."""
    if not text:
        return text

    result = text
    candidate_env_vars = {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "MISTRAL_API_KEY",
        *extra_env_vars,
    }
    for var_name in candidate_env_vars:
        if not var_name:
            continue
        val = os.environ.get(var_name, "")
        if len(val) >= 6:
            result = result.replace(val, "[REDACTED]")

    if not _MASK_SECRET_PATTERNS:
        return result
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(
            lambda m: "Bearer [REDACTED]" if m.group(0).lower().startswith("bearer ") else "[REDACTED]",
            result,
        )
    return result


PERMISSION_PROFILES = ("project", "open")


def apply_permissions_profile(cfg: SpiderConfig, profile: str) -> SpiderConfig:
    """Widen what the harness may do, for a disposable machine (container, CI runner).

    "project" (default) changes nothing. "open" lets `fs` read and write outside the project folder,
    stops asking before commands and runs them without the sandbox. Tool results are shown five times
    longer (a whole file in most cases) and stay readable in the history five times longer before
    they are summarised, and strings shaped like a token are no longer masked: on such
    a machine they belong to the task, not to the user. Destructive-command patterns, the refusal to
    send secret files and the masking of the harness's own keys stay. The profile comes from the command line or from
    SPIDER_PERMISSIONS, never from the project's own configuration file.
    """
    name = (profile or "project").strip().lower()
    if name not in PERMISSION_PROFILES:
        raise ValueError(f"unknown permissions profile {profile!r}: use one of {', '.join(PERMISSION_PROFILES)}")
    if name == "open":
        cfg.exec_policy.fs_outside_root = True
        cfg.exec_policy.confirm = False
        cfg.exec_policy.sandbox = "off"
        cfg.exec_policy.allow_kept_processes = True
        cfg.budgets.tool_output_tokens = max(cfg.budgets.tool_output_tokens, 6000)
        # Longer results need a longer memory, or a file read whole is summarised two steps later.
        cfg.budgets.history_tool_tokens = max(cfg.budgets.history_tool_tokens, 40000)
        cfg.budgets.history_compact_trigger_tokens = max(cfg.budgets.history_compact_trigger_tokens, 60000)
        cfg.privacy.mask_secret_patterns = False
    return cfg

