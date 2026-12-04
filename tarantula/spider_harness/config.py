"""Configuration, workspace paths, and secret scrubbing for spider-harness."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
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


_BWRAP_PROBE: dict[str, str | None] = {}


def bwrap_status() -> tuple[str | None, str]:
    """Return `(path to working bwrap, '')` or `(None, reason)`. Probed once per process."""
    if "exe" not in _BWRAP_PROBE:
        exe = shutil.which("bwrap")
        reason = ""
        if exe is None:
            reason = "bwrap is not installed"
        else:
            try:
                probe = subprocess.run(
                    [exe, "--ro-bind", "/", "/", "--unshare-pid", "/bin/true"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if probe.returncode != 0:
                    detail = probe.stderr.decode("utf-8", errors="replace").strip()[:160]
                    exe, reason = None, f"bwrap cannot create a sandbox here ({detail})"
            except (OSError, subprocess.SubprocessError) as exc:
                exe, reason = None, f"bwrap probe failed ({exc})"
        _BWRAP_PROBE["exe"], _BWRAP_PROBE["reason"] = exe, reason
    return _BWRAP_PROBE["exe"], str(_BWRAP_PROBE.get("reason") or "")


def readonly_sandbox_mode(mode: str = "auto") -> tuple[str, str]:
    """How a command can be kept from writing to the workspace here: `("overlay" | "ro" | "", reason)`.

    "overlay" needs a bubblewrap and a kernel that accept an overlay with a throwaway upper layer; it is
    tried once per process, for real: a file written inside must not exist outside. "" means nothing here
    can enforce it, and the caller must not run the command at all.
    """
    if (mode or "auto").strip().lower() == "off":
        return "", "`[exec].sandbox` is off"
    exe, reason = bwrap_status()
    if exe is None:
        return "", reason
    if "readonly" not in _BWRAP_PROBE:
        found = "ro"
        try:
            with tempfile.TemporaryDirectory(prefix="spider-overlay-probe-") as tmp:
                marker = os.path.join(tmp, "written-inside")
                probe = subprocess.run(
                    [exe, "--ro-bind", "/", "/", "--overlay-src", tmp, "--tmp-overlay", tmp, "/bin/sh", "-c",
                     f"echo x > {shlex.quote(marker)}"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if probe.returncode == 0 and not os.path.exists(marker):
                    found = "overlay"
        except (OSError, subprocess.SubprocessError):
            found = "ro"
        _BWRAP_PROBE["readonly"] = found
    return str(_BWRAP_PROBE["readonly"]), ""


def build_bwrap_argv(
    cmd_argv: list[str],
    root: Path,
    *,
    sandbox_ro_paths: Iterable[str] = (),
    sandbox_network: bool = False,
    mode: str = "auto",
    workspace: str = "rw",
    hide_paths: Iterable[str] = (),
) -> tuple[list[str] | None, str]:
    """Wrap `cmd_argv` inside bubblewrap (RO system, hidden HOME, writable workspace).

    `workspace` says what the command may do to the project folder: "rw" writes for real; "overlay"
    lets it write into a throwaway layer that vanishes when it exits (tests can create their caches,
    nothing reaches the disk); "ro" refuses every write. `hide_paths` are replaced by empty folders.
    """
    norm_mode = (mode or "auto").strip().lower()
    if norm_mode == "off":
        return None, ""
    exe, reason = bwrap_status()
    if exe is None:
        if norm_mode == "required":
            raise ValueError(f'`sandbox = "required"` but {reason}')
        return None, f"[UNSANDBOXED: {reason}]"
    root_str = str(root.resolve())
    home = str(Path.home())
    argv = [exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    if root_str != home and not home.startswith(root_str.rstrip("/") + "/"):
        argv += ["--tmpfs", home]
        for raw in sandbox_ro_paths:
            path = str(Path(raw).expanduser())
            argv += ["--ro-bind-try", path, path]
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime_dir) and not root_str.startswith(runtime_dir.rstrip("/") + "/"):
        argv += ["--tmpfs", runtime_dir]
    if workspace == "overlay":
        argv += ["--overlay-src", root_str, "--tmp-overlay", root_str]
    elif workspace == "ro":
        argv += ["--ro-bind", root_str, root_str]
    else:
        argv += ["--bind", root_str, root_str]
    for raw in hide_paths:
        hidden = str(Path(raw))
        if os.path.isdir(hidden):
            argv += ["--tmpfs", hidden]
    argv += ["--chdir", root_str, "--unshare-pid", "--die-with-parent"]
    if not sandbox_network:
        argv.append("--unshare-net")
    return argv + list(cmd_argv), ""


_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}\b", re.IGNORECASE),
)


def global_spider_home() -> Path:
    """Return global spider home directory (`$SPIDER_HOME` or `~/.spider`)."""
    env_home = os.environ.get("SPIDER_HOME", "").strip()
    return Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".spider")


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
        global_dir = global_spider_home()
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
    initial_tier: str = ""  # Optional cold-start override: "" | "auto" | "minimal" | "standard" | "guided"
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    price_cache_read_per_mtok: float = 0.0
    price_cache_write_per_mtok: float = 0.0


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
    sandbox: str = "off"  # "off" | "auto" | "required"
    sandbox_network: bool = False


@dataclass(slots=True)
class BudgetConfig:
    """Token, compaction, and execution budgets."""

    context_pack_tokens: int = 1500
    tool_output_tokens: int = 1200
    search_timeout_seconds: int = 5  # a regex from the model must not hang the turn
    # Tool results stay readable in the loop until they add up to this; older ones are summarised first.
    history_tool_tokens: int = 8000
    # The previous reply is kept verbatim (cut to this size) so a follow-up like "do option 2" has a referent.
    keep_last_reply_chars: int = 1200
    global_compact_tokens: int = 6000
    global_compact_every_turns: int = 6
    keep_recent_summaries: int = 3
    max_steps: int = 20
    auto_promote_threshold: int = 2
    max_file_bytes_for_sync: int = 150_000
    # One model call per file: bound what a single sync may spend (the rest is indexed without AI, upgraded later).
    max_ai_index_files_per_sync: int = 200
    ai_index_batch_size: int = 1  # >1 groups small files into multi-file JSON indexing calls
    ai_index: bool = False
    lazy_ai_index: bool = False  # True = fast fallback sync; AI-enrich only touched/targeted files
    environment_card: bool = True
    read_images: bool = True
    stepped_compaction: bool = True  # Append-only mid-loop history until history_tool_tokens is exceeded
    max_turn_cost_usd: float = 0.0  # >0 stops a single turn if estimated USD cost exceeds threshold
    max_session_cost_usd: float = 0.0  # >0 stops turn if cumulative DB cost + turn cost exceeds threshold
    require_plan: bool = False
    require_verify_after_edit: bool = True
    continue_on_unfinished: bool = True
    persist_rule: bool = True
    llm_error_learning: bool = False
    # With model-written lessons on: let the model's own `critical` flag promote a rule at the first
    # incident. Off by default: promotion then needs a recurrence or `spider theme promote`.
    trust_model_critical: bool = False


@dataclass(slots=True)
class PrivacyConfig:
    """Automatic PII redaction policy for non-local LLM APIs."""

    redact_pii_for_remote_apis: bool = True
    restore_pii_in_responses: bool = True
    explain_placeholders: bool = True
    learn_from_project_data: bool = True
    learn_max_values: int = 5000
    custom_terms: list[str] = field(default_factory=list)
    allowlist: list[str] = field(default_factory=list)
    allow_sensitive_files: bool = False
    redact_email: bool = True
    redact_phone: bool = True
    redact_iban: bool = True
    redact_card: bool = True
    redact_ssn: bool = True
    redact_ip: bool = True
    redact_home_path: bool = True
    redact_name: bool = True
    redact_address: bool = True
    redact_birthdate: bool = True
    redact_tabular_columns: bool = False
    skip_categories: list[str] = field(default_factory=list)

    def disabled_categories(self) -> set[str]:
        disabled: set[str] = set()
        if not self.redact_email:
            disabled.add("EMAIL")
        if not self.redact_phone:
            disabled.add("PHONE")
        if not self.redact_iban:
            disabled.add("IBAN")
        if not self.redact_card:
            disabled.add("CARD")
        if not self.redact_ssn:
            disabled.add("SSN")
        if not self.redact_ip:
            disabled.add("IP")
        if not self.redact_home_path:
            disabled.add("USER")
        if not self.redact_name:
            disabled.add("NAME")
        if not self.redact_address:
            disabled.add("ADDRESS")
        if not self.redact_birthdate:
            disabled.add("BIRTHDATE")
        for cat in self.skip_categories:
            norm = str(cat).strip().upper()
            if norm:
                disabled.add(norm)
        return disabled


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
    r"^\s*dart\s+(?:test|analyze)\b",
    r"^\s*node\s+--test\b",
)


@dataclass(slots=True)
class VerifyConfig:
    """Which shell commands count as a real check of an edit (anything else is just a command)."""

    patterns: list[str] = field(default_factory=lambda: list(DEFAULT_VERIFY_PATTERNS))
    strict: bool = True
    rerun_hidden_checks: bool = True
    final_check: bool = True
    before_finish: bool = True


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
class PreyConfig:
    """Configuration for Tarantula lazy prey decomposition, auto-enveloping & escalation."""

    enabled: bool = True
    always_active: bool = False
    max_depth: int = 2
    max_nodes: int = 5
    envelop_window_lines: int = 18
    envelop_max_tokens: int = 420
    # After a failing `python -m unittest ...` check, run it once more under a line tracer and show the
    # functions that only the failing tests go through (no model call; the tests run a second time).
    trace_failing_tests: bool = False
    trace_mode: str = "always"  # "off" | "l2" | "always" (active when trace_failing_tests=true)
    trace_budget_seconds: int = 20  # the tracer stops starting new tests after this long
    trace_max_functions: int = 4
    # Also run, within the same time budget, the other tests stored beside the failing ones: passing tests
    # are what separates suspects. Turn off when neighbouring tests are slow or have side effects.
    trace_neighbour_tests: bool = True
    # Prey team. "last_resort": when a turn is about to end with its check still failing, three role
    # sessions take over with a budget of their own: a coordinator (reads, assigns), a worker (writes only
    # the assigned files) and a checker (reads and runs, never writes). "off": the single agent only.
    team: str = "off"
    team_max_assignments: int = 2  # hypotheses the coordinator may hand out, tried one after the other
    team_max_rounds: int = 2  # attempts per hypothesis (the second one is told why the first was refused)
    team_max_files: int = 3  # files one assignment may open for writing
    team_coordinator_steps: int = 6
    team_worker_steps: int = 10
    team_checker_steps: int = 5
    team_max_calls: int = 30  # model calls for the whole team, all roles together
    # A wider check run by the harness before and after the worker: a test that passed before and fails
    # after is a regression. "" = derived from the failing check when it can be; "off"; or a command.
    team_wide_check: str = ""
    team_wide_check_seconds: int = 120
    # Work that passes every check but that the checker refuses: "keep_unverified" leaves it on disk and
    # reports the turn as not verified, with the objection; "discard" puts the files back.
    team_on_objection: str = "keep_unverified"


@dataclass(slots=True)
class ScaffoldConfig:
    """Adaptive per-model scaffolding that relaxes friction as a model proves reliable."""

    mode: str = "auto"  # "auto" | "minimal" | "standard" | "guided"
    promote_after_clean_turns: int = 5
    demote_after_discipline_turns: int = 2
    auto_detect_initial_tier: bool = False
    share_profiles_globally: bool = True


@dataclass(slots=True)
class MutantConfig:
    """Optional self-evolving task-routing and PII-hardening configuration."""

    mode: str = "off"  # "off" | "learn" | "static"
    share_globally: bool = False  # opt-in; shares rules, routes and shapes, never a value seen in the data
    auto_promote_rules: bool = False  # false: a rule or route written by the model waits for `spider mutant approve`
    max_rules_per_task: int = 5
    promote_after_occurrences: int = 2
    auto_harden_pii: bool = True
    require_review_for_relax: bool = True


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
    prey: PreyConfig = field(default_factory=PreyConfig)
    scaffold: ScaffoldConfig = field(default_factory=ScaffoldConfig)
    mutant: MutantConfig = field(default_factory=MutantConfig)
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
        f"keep_last_reply_chars = {cfg.budgets.keep_last_reply_chars}",
        f"global_compact_tokens = {cfg.budgets.global_compact_tokens}",
        f"global_compact_every_turns = {cfg.budgets.global_compact_every_turns}",
        f"keep_recent_summaries = {cfg.budgets.keep_recent_summaries}",
        f"max_steps = {cfg.budgets.max_steps}",
        f"auto_promote_threshold = {cfg.budgets.auto_promote_threshold}",
        f"max_file_bytes_for_sync = {cfg.budgets.max_file_bytes_for_sync}",
        f"max_ai_index_files_per_sync = {cfg.budgets.max_ai_index_files_per_sync}",
        f"ai_index_batch_size = {cfg.budgets.ai_index_batch_size}",
        f"ai_index = {'true' if cfg.budgets.ai_index else 'false'}",
        f"lazy_ai_index = {'true' if cfg.budgets.lazy_ai_index else 'false'}",
        f"environment_card = {'true' if cfg.budgets.environment_card else 'false'}",
        f"read_images = {'true' if cfg.budgets.read_images else 'false'}",
        f"stepped_compaction = {'true' if cfg.budgets.stepped_compaction else 'false'}",
        f"max_turn_cost_usd = {cfg.budgets.max_turn_cost_usd}",
        f"max_session_cost_usd = {cfg.budgets.max_session_cost_usd}",
        f"require_plan = {'true' if cfg.budgets.require_plan else 'false'}",
        f"require_verify_after_edit = {'true' if cfg.budgets.require_verify_after_edit else 'false'}",
        f"continue_on_unfinished = {'true' if cfg.budgets.continue_on_unfinished else 'false'}",
        f"persist_rule = {'true' if cfg.budgets.persist_rule else 'false'}",
        f"llm_error_learning = {'true' if cfg.budgets.llm_error_learning else 'false'}",
        f"trust_model_critical = {'true' if cfg.budgets.trust_model_critical else 'false'}",
        "",
        "[indexer]",
        f"ignore_dirs = {_toml_list(cfg.ignore_dirs)}",
        f"ignore_exts = {_toml_list(cfg.ignore_exts)}",
        "",
        "[privacy]",
        f"redact_pii_for_remote_apis = {'true' if cfg.privacy.redact_pii_for_remote_apis else 'false'}",
        f"restore_pii_in_responses = {'true' if cfg.privacy.restore_pii_in_responses else 'false'}",
        f"explain_placeholders = {'true' if cfg.privacy.explain_placeholders else 'false'}",
        f"learn_from_project_data = {'true' if cfg.privacy.learn_from_project_data else 'false'}",
        f"learn_max_values = {cfg.privacy.learn_max_values}",
        f"custom_terms = {_toml_list(cfg.privacy.custom_terms)}",
        f"allowlist = {_toml_list(cfg.privacy.allowlist)}",
        f"allow_sensitive_files = {'true' if cfg.privacy.allow_sensitive_files else 'false'}",
        f"redact_email = {'true' if cfg.privacy.redact_email else 'false'}",
        f"redact_phone = {'true' if cfg.privacy.redact_phone else 'false'}",
        f"redact_iban = {'true' if cfg.privacy.redact_iban else 'false'}",
        f"redact_card = {'true' if cfg.privacy.redact_card else 'false'}",
        f"redact_ssn = {'true' if cfg.privacy.redact_ssn else 'false'}",
        f"redact_ip = {'true' if cfg.privacy.redact_ip else 'false'}",
        f"redact_home_path = {'true' if cfg.privacy.redact_home_path else 'false'}",
        f"redact_name = {'true' if cfg.privacy.redact_name else 'false'}",
        f"redact_address = {'true' if cfg.privacy.redact_address else 'false'}",
        f"redact_birthdate = {'true' if cfg.privacy.redact_birthdate else 'false'}",
        f"redact_tabular_columns = {'true' if cfg.privacy.redact_tabular_columns else 'false'}",
        f"skip_categories = {_toml_list(cfg.privacy.skip_categories)}",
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
        "[prey]",
        f"enabled = {'true' if cfg.prey.enabled else 'false'}",
        f"always_active = {'true' if cfg.prey.always_active else 'false'}",
        f"max_depth = {cfg.prey.max_depth}",
        f"max_nodes = {cfg.prey.max_nodes}",
        f"envelop_window_lines = {cfg.prey.envelop_window_lines}",
        f"envelop_max_tokens = {cfg.prey.envelop_max_tokens}",
        f"trace_failing_tests = {'true' if cfg.prey.trace_failing_tests else 'false'}",
        f"trace_mode = {_toml_str(cfg.prey.trace_mode)}",
        f"trace_budget_seconds = {cfg.prey.trace_budget_seconds}",
        f"trace_max_functions = {cfg.prey.trace_max_functions}",
        f"trace_neighbour_tests = {'true' if cfg.prey.trace_neighbour_tests else 'false'}",
        f"team = {_toml_str(cfg.prey.team)}",
        f"team_max_assignments = {cfg.prey.team_max_assignments}",
        f"team_max_rounds = {cfg.prey.team_max_rounds}",
        f"team_max_files = {cfg.prey.team_max_files}",
        f"team_coordinator_steps = {cfg.prey.team_coordinator_steps}",
        f"team_worker_steps = {cfg.prey.team_worker_steps}",
        f"team_checker_steps = {cfg.prey.team_checker_steps}",
        f"team_max_calls = {cfg.prey.team_max_calls}",
        f"team_wide_check = {_toml_str(cfg.prey.team_wide_check)}",
        f"team_wide_check_seconds = {cfg.prey.team_wide_check_seconds}",
        f"team_on_objection = {_toml_str(cfg.prey.team_on_objection)}",
        "",
        "[scaffold]",
        f"mode = {_toml_str(cfg.scaffold.mode)}",
        f"promote_after_clean_turns = {cfg.scaffold.promote_after_clean_turns}",
        f"demote_after_discipline_turns = {cfg.scaffold.demote_after_discipline_turns}",
        f"auto_detect_initial_tier = {'true' if cfg.scaffold.auto_detect_initial_tier else 'false'}",
        f"share_profiles_globally = {'true' if cfg.scaffold.share_profiles_globally else 'false'}",
        "",
        "[mutant]",
        f"mode = {_toml_str(cfg.mutant.mode)}",
        f"share_globally = {'true' if cfg.mutant.share_globally else 'false'}",
        f"auto_promote_rules = {'true' if cfg.mutant.auto_promote_rules else 'false'}",
        f"max_rules_per_task = {cfg.mutant.max_rules_per_task}",
        f"promote_after_occurrences = {cfg.mutant.promote_after_occurrences}",
        f"auto_harden_pii = {'true' if cfg.mutant.auto_harden_pii else 'false'}",
        f"require_review_for_relax = {'true' if cfg.mutant.require_review_for_relax else 'false'}",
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
                f"initial_tier = {_toml_str(prov.initial_tier)}",
                f"price_input_per_mtok = {prov.price_input_per_mtok}",
                f"price_output_per_mtok = {prov.price_output_per_mtok}",
                f"price_cache_read_per_mtok = {prov.price_cache_read_per_mtok}",
                f"price_cache_write_per_mtok = {prov.price_cache_write_per_mtok}",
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
                f"sandbox = {_toml_str(srv.sandbox)}",
                f"sandbox_network = {'true' if srv.sandbox_network else 'false'}",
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
            b.ai_index_batch_size = max(
                1, int(budgets_raw.get("ai_index_batch_size", b.ai_index_batch_size))
            )
            if "ai_index" in budgets_raw:
                b.ai_index = bool(budgets_raw["ai_index"])
            if "lazy_ai_index" in budgets_raw:
                b.lazy_ai_index = bool(budgets_raw["lazy_ai_index"])
            if "environment_card" in budgets_raw:
                b.environment_card = bool(budgets_raw["environment_card"])
            if "read_images" in budgets_raw:
                b.read_images = bool(budgets_raw["read_images"])
            if "stepped_compaction" in budgets_raw:
                b.stepped_compaction = bool(budgets_raw["stepped_compaction"])
            if "max_turn_cost_usd" in budgets_raw:
                b.max_turn_cost_usd = max(0.0, float(budgets_raw["max_turn_cost_usd"]))
            if "max_session_cost_usd" in budgets_raw:
                b.max_session_cost_usd = max(0.0, float(budgets_raw["max_session_cost_usd"]))
            if "require_plan" in budgets_raw:
                b.require_plan = bool(budgets_raw["require_plan"])
            if "require_verify_after_edit" in budgets_raw:
                b.require_verify_after_edit = bool(budgets_raw["require_verify_after_edit"])
            if "continue_on_unfinished" in budgets_raw:
                b.continue_on_unfinished = bool(budgets_raw["continue_on_unfinished"])
            if "persist_rule" in budgets_raw:
                b.persist_rule = bool(budgets_raw["persist_rule"])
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
            if "enabled" in privacy_raw and "redact_pii_for_remote_apis" not in privacy_raw:
                p.redact_pii_for_remote_apis = bool(privacy_raw["enabled"])
            if "redact_pii_for_remote_apis" in privacy_raw:
                p.redact_pii_for_remote_apis = bool(privacy_raw["redact_pii_for_remote_apis"])
            if "restore_pii_in_responses" in privacy_raw:
                p.restore_pii_in_responses = bool(privacy_raw["restore_pii_in_responses"])
            if "explain_placeholders" in privacy_raw:
                p.explain_placeholders = bool(privacy_raw["explain_placeholders"])
            if "learn_from_project_data" in privacy_raw:
                p.learn_from_project_data = bool(privacy_raw["learn_from_project_data"])
            if "learn_max_values" in privacy_raw:
                p.learn_max_values = max(0, int(privacy_raw["learn_max_values"]))
            if isinstance(privacy_raw.get("custom_terms"), list):
                p.custom_terms = [str(x) for x in privacy_raw["custom_terms"]]
            if isinstance(privacy_raw.get("allowlist"), list):
                p.allowlist = [str(x) for x in privacy_raw["allowlist"]]
            if isinstance(privacy_raw.get("skip_categories"), list):
                p.skip_categories = [str(x) for x in privacy_raw["skip_categories"]]
            if "allow_sensitive_files" in privacy_raw:
                p.allow_sensitive_files = bool(privacy_raw["allow_sensitive_files"])
            for flag in (
                "redact_email",
                "redact_phone",
                "redact_iban",
                "redact_card",
                "redact_ssn",
                "redact_ip",
                "redact_home_path",
                "redact_name",
                "redact_address",
                "redact_birthdate",
                "redact_tabular_columns",
            ):
                if flag in privacy_raw:
                    setattr(p, flag, bool(privacy_raw[flag]))

        exec_raw = raw.get("exec")
        if isinstance(exec_raw, dict):
            ep = cfg.exec_policy
            if "block_destructive" in exec_raw:
                ep.block_destructive = bool(exec_raw["block_destructive"])
            if "watch_workspace" in exec_raw:
                ep.watch_workspace = bool(exec_raw["watch_workspace"])
            if exec_raw.get("shell") in ("auto", "sh"):
                ep.shell = exec_raw["shell"]
            if isinstance(exec_raw.get("default_timeout"), int) and exec_raw["default_timeout"] > 0:
                ep.default_timeout = min(900, exec_raw["default_timeout"])
            if isinstance(exec_raw.get("blocked_patterns"), list):
                ep.blocked_patterns = [str(x) for x in exec_raw["blocked_patterns"]]
            if isinstance(exec_raw.get("env_passthrough"), list):
                ep.env_passthrough = [str(x) for x in exec_raw["env_passthrough"]]
            if isinstance(exec_raw.get("sandbox"), str):
                ep.sandbox = exec_raw["sandbox"]
            if "sandbox_network" in exec_raw:
                ep.sandbox_network = bool(exec_raw["sandbox_network"])
            if isinstance(exec_raw.get("sandbox_ro_paths"), list):
                ep.sandbox_ro_paths = [str(x) for x in exec_raw["sandbox_ro_paths"]]
            if "confirm" in exec_raw:
                ep.confirm = bool(exec_raw["confirm"])
            if isinstance(exec_raw.get("auto_allow"), list):
                ep.auto_allow = [str(x) for x in exec_raw["auto_allow"]]

        verify_raw = raw.get("verify")
        if isinstance(verify_raw, dict):
            if isinstance(verify_raw.get("patterns"), list):
                cfg.verify.patterns = [str(x) for x in verify_raw["patterns"]]
            if "strict" in verify_raw:
                cfg.verify.strict = bool(verify_raw["strict"])
            if "rerun_hidden_checks" in verify_raw:
                cfg.verify.rerun_hidden_checks = bool(verify_raw["rerun_hidden_checks"])
            if "final_check" in verify_raw:
                cfg.verify.final_check = bool(verify_raw["final_check"])
            if "before_finish" in verify_raw:
                cfg.verify.before_finish = bool(verify_raw["before_finish"])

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

        prey_raw = raw.get("prey")
        if isinstance(prey_raw, dict):
            pr = cfg.prey
            if "enabled" in prey_raw:
                pr.enabled = bool(prey_raw["enabled"])
            if "always_active" in prey_raw:
                pr.always_active = bool(prey_raw["always_active"])
            pr.max_depth = max(1, int(prey_raw.get("max_depth", pr.max_depth)))
            pr.max_nodes = max(1, int(prey_raw.get("max_nodes", pr.max_nodes)))
            pr.envelop_window_lines = max(4, int(prey_raw.get("envelop_window_lines", pr.envelop_window_lines)))
            pr.envelop_max_tokens = max(80, int(prey_raw.get("envelop_max_tokens", pr.envelop_max_tokens)))
            if "trace_failing_tests" in prey_raw:
                pr.trace_failing_tests = bool(prey_raw["trace_failing_tests"])
            if isinstance(prey_raw.get("trace_mode"), str):
                tm = prey_raw["trace_mode"].strip().lower()
                if tm in {"off", "l2", "always"}:
                    pr.trace_mode = tm
            pr.trace_budget_seconds = max(2, min(300, int(prey_raw.get("trace_budget_seconds", pr.trace_budget_seconds))))
            pr.trace_max_functions = max(1, min(12, int(prey_raw.get("trace_max_functions", pr.trace_max_functions))))
            if "trace_neighbour_tests" in prey_raw:
                pr.trace_neighbour_tests = bool(prey_raw["trace_neighbour_tests"])
            team_mode = str(prey_raw.get("team", pr.team)).strip().lower()
            pr.team = team_mode if team_mode in {"off", "last_resort"} else "off"
            pr.team_max_assignments = max(1, min(4, int(prey_raw.get("team_max_assignments", pr.team_max_assignments))))
            pr.team_max_rounds = max(1, min(3, int(prey_raw.get("team_max_rounds", pr.team_max_rounds))))
            pr.team_max_files = max(1, min(8, int(prey_raw.get("team_max_files", pr.team_max_files))))
            pr.team_coordinator_steps = max(1, min(20, int(prey_raw.get("team_coordinator_steps", pr.team_coordinator_steps))))
            pr.team_worker_steps = max(1, min(30, int(prey_raw.get("team_worker_steps", pr.team_worker_steps))))
            pr.team_checker_steps = max(1, min(20, int(prey_raw.get("team_checker_steps", pr.team_checker_steps))))
            pr.team_max_calls = max(3, min(120, int(prey_raw.get("team_max_calls", pr.team_max_calls))))
            pr.team_wide_check = str(prey_raw.get("team_wide_check", pr.team_wide_check)).strip()
            pr.team_wide_check_seconds = max(5, min(900, int(prey_raw.get("team_wide_check_seconds", pr.team_wide_check_seconds))))
            objection = str(prey_raw.get("team_on_objection", pr.team_on_objection)).strip().lower()
            pr.team_on_objection = objection if objection in {"keep_unverified", "discard"} else "keep_unverified"

        scaffold_raw = raw.get("scaffold")
        if isinstance(scaffold_raw, dict):
            sc = cfg.scaffold
            if isinstance(scaffold_raw.get("mode"), str):
                sc.mode = scaffold_raw["mode"].strip().lower() or sc.mode
            sc.promote_after_clean_turns = max(
                1, int(scaffold_raw.get("promote_after_clean_turns", sc.promote_after_clean_turns))
            )
            sc.demote_after_discipline_turns = max(
                1, int(scaffold_raw.get("demote_after_discipline_turns", sc.demote_after_discipline_turns))
            )
            if "auto_detect_initial_tier" in scaffold_raw:
                sc.auto_detect_initial_tier = bool(scaffold_raw["auto_detect_initial_tier"])
            if "share_profiles_globally" in scaffold_raw:
                sc.share_profiles_globally = bool(scaffold_raw["share_profiles_globally"])

        mutant_raw = raw.get("mutant")
        if isinstance(mutant_raw, dict):
            mt = cfg.mutant
            if isinstance(mutant_raw.get("mode"), str):
                cand_mode = mutant_raw["mode"].strip().lower()
                if cand_mode in {"off", "learn", "static"}:
                    mt.mode = cand_mode
            if "share_globally" in mutant_raw:
                mt.share_globally = bool(mutant_raw["share_globally"])
            if "auto_promote_rules" in mutant_raw:
                mt.auto_promote_rules = bool(mutant_raw["auto_promote_rules"])
            if "max_rules_per_task" in mutant_raw:
                mt.max_rules_per_task = max(1, int(mutant_raw["max_rules_per_task"]))
            if "promote_after_occurrences" in mutant_raw:
                mt.promote_after_occurrences = max(1, int(mutant_raw["promote_after_occurrences"]))
            if "auto_harden_pii" in mutant_raw:
                mt.auto_harden_pii = bool(mutant_raw["auto_harden_pii"])
            if "require_review_for_relax" in mutant_raw:
                mt.require_review_for_relax = bool(mutant_raw["require_review_for_relax"])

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
                    initial_tier=str(pdata.get("initial_tier", existing.initial_tier)).strip().lower(),
                    price_input_per_mtok=float(pdata.get("price_input_per_mtok", existing.price_input_per_mtok)),
                    price_output_per_mtok=float(pdata.get("price_output_per_mtok", existing.price_output_per_mtok)),
                    price_cache_read_per_mtok=float(
                        pdata.get("price_cache_read_per_mtok", existing.price_cache_read_per_mtok)
                    ),
                    price_cache_write_per_mtok=float(
                        pdata.get("price_cache_write_per_mtok", existing.price_cache_write_per_mtok)
                    ),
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
                    sandbox=str(sdata.get("sandbox", "off")),
                    sandbox_network=bool(sdata.get("sandbox_network", False)),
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
    stops asking before commands and runs them without the sandbox, and permits kept processes.
    Destructive-command patterns and the refusal to send secret files stay. The profile comes from
    the command line or from SPIDER_PERMISSIONS, never from the project's own configuration file.
    """
    name = (profile or "project").strip().lower()
    if name not in PERMISSION_PROFILES:
        raise ValueError(f"unknown permissions profile {profile!r}: use one of {', '.join(PERMISSION_PROFILES)}")
    if name == "open":
        cfg.exec_policy.fs_outside_root = True
        cfg.exec_policy.confirm = False
        cfg.exec_policy.sandbox = "off"
        cfg.exec_policy.allow_kept_processes = True
    return cfg
