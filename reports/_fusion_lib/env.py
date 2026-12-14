"""Environment, path, and owner-identity helpers for read-only Foundry fusion scripts.

Strictly read-only with respect to remote databases and credentials:
- Never hardcodes production owner UUIDs.
- Never echoes or prints secret values from `.env.main.local`.
- Fails closed when required owner UUIDs or console roots are missing or invalid.
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
import uuid

_CONSOLE_SENTINEL = Path("workflows/database-change/adapters/layer0_cache.py")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_KEY_RE = re.compile(
    r"(?:PASSWORD|SECRET|TOKEN|API_KEY|APIKEY|JWT|DB_URL|DATABASE_URL|READONLY_URL)$",
    re.IGNORECASE,
)
_LLM_LOCALE_KEY_RE = re.compile(r"^LC_[A-Z0-9_]+$")

LLM_SUBPROCESS_BASE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TERM",
        "NO_COLOR",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "TZ",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_DATA_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SYSTEMROOT",
        "SystemRoot",
        "WINDIR",
        "PATHEXT",
        "COMSPEC",
        "ComSpec",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
    }
)

LLM_PROVIDER_ENV_ALLOWLIST: Mapping[str, frozenset[str]] = {
    "codex": frozenset(
        {
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "OPENAI_API_BASE",
            "OPENAI_ORG_ID",
            "OPENAI_ORGANIZATION",
            "OPENAI_PROJECT",
            "CODEX_API_KEY",
            "CODEX_HOME",
        }
    ),
    "claude": frozenset(
        {
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_MODEL",
            "CLAUDE_CONFIG_DIR",
        }
    ),
    "deepseek": frozenset(
        {
            "DEEPSEEK_API_KEY",
            "DEEPSEEK_BASE_URL",
        }
    ),
}


def resolve_foundry_root(start: Path | None = None) -> Path:
    """Resolve the Foundry repository root directory."""
    if start is not None:
        cur = start.expanduser().resolve()
        if cur.is_file():
            cur = cur.parent
        for candidate in (cur, *cur.parents):
            if (candidate / "package.json").is_file() and (candidate / "reports").is_dir():
                return candidate
    env_root = (os.environ.get("FOUNDRY_ROOT") or "").strip()
    if env_root:
        candidate = Path(env_root).expanduser().resolve()
        if (candidate / "package.json").is_file():
            return candidate
    return Path(__file__).resolve().parents[2]


def resolve_workspace_root(
    foundry_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Auto-detect the multi-repo workspace root containing Foundry and sibling repos."""
    active_env = os.environ if env is None else env
    for key in ("LCA_WORKSPACE_ROOT", "FOUNDRY_LCA_WORKSPACE_ROOT"):
        raw = (active_env.get(key) or "").strip()
        if raw:
            candidate = Path(raw).expanduser().resolve()
            if candidate.is_dir():
                return candidate
            raise RuntimeError(f"Configured {key} is not an existing directory: {candidate}")

    root = resolve_foundry_root() if foundry_root is None else foundry_root.expanduser().resolve()
    parent = root.parent
    if (parent / ".gitmodules").is_file():
        return parent

    # Handle linked git worktrees whose `.git` file points into `<workspace>/.git/modules/...`.
    dot_git = root / ".git"
    if dot_git.is_file():
        text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            gitdir = Path(text.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (root / gitdir).resolve()
            for ancestor in gitdir.parents:
                if (ancestor / ".gitmodules").is_file():
                    return ancestor

    return root


def resolve_console_root(
    *,
    workspace_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Auto-detect or validate `$LCA_DATA_CONSOLE_ROOT` containing `layer0_cache.py`."""
    active_env = os.environ if env is None else env
    raw = (active_env.get("LCA_DATA_CONSOLE_ROOT") or "").strip()
    if raw:
        candidate = Path(raw).expanduser().resolve()
        if (candidate / _CONSOLE_SENTINEL).is_file():
            return candidate
        raise RuntimeError(
            f"Invalid LCA_DATA_CONSOLE_ROOT (missing {_CONSOLE_SENTINEL}): {candidate}"
        )

    ws_root = (
        resolve_workspace_root(env=active_env)
        if workspace_root is None
        else workspace_root.expanduser().resolve()
    )
    candidates = [
        ws_root / "tiangong-lca-data-console",
        ws_root.parent / "tiangong-lca-data-console",
        ws_root / "utilities",
    ]
    for candidate in candidates:
        if (candidate / _CONSOLE_SENTINEL).is_file():
            return candidate.resolve()

    raise RuntimeError(
        "LCA_DATA_CONSOLE_ROOT could not be auto-detected. "
        "Set LCA_DATA_CONSOLE_ROOT to the checkout containing "
        f"{_CONSOLE_SENTINEL}."
    )


def parse_dotenv_file(env_file: Path) -> dict[str, str]:
    """Parse a `.env` file into key/value pairs without mutating process env or echoing secrets."""
    if not env_file.is_file() or env_file.is_symlink():
        raise FileNotFoundError(
            f"Refusing to read missing or symlinked env file: {env_file}"
        )
    parsed: dict[str, str] = {}
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = (
                    val.replace("\\n", "\n")
                    .replace("\\r", "\r")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        parsed[key] = val
    return parsed


def load_console_env(
    console_root: Path | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    env_filename: str = ".env.main.local",
    override_existing: bool = False,
    require_db_url: bool = True,
) -> dict[str, str]:
    """Load `$LCA_DATA_CONSOLE_ROOT/.env.main.local` cleanly into a copy of the environment.

    Never prints or logs secret values. Existing environment variables take precedence
    unless `override_existing=True`. Explicitly cleared connection settings remain
    cleared. A writer-only environment cannot borrow a reader from the default file.
    `require_db_url` requires the read URL; offline callers can disable that check.
    """
    active_base = dict(os.environ if base_env is None else base_env)
    resolved_console = (
        resolve_console_root(env=active_base)
        if console_root is None
        else console_root.expanduser().resolve()
    )
    env_file = resolved_console / env_filename
    merged = dict(active_base)
    reader_key = "SUPABASE_DB_READONLY_URL"
    connection_keys = {reader_key, "SUPABASE_DB_URL"}
    if "SUPABASE_DB_URL" in merged:
        merged.setdefault(reader_key, "")
    if env_file.exists():
        loaded = parse_dotenv_file(env_file)
        for key, value in loaded.items():
            if key in connection_keys and key in merged and not merged[key].strip():
                continue
            if override_existing or not merged.get(key):
                merged[key] = value

    # Preserve absence through another consumer's environment merge as well.
    merged.setdefault(reader_key, "")
    if require_db_url and not merged[reader_key].strip():
        raise RuntimeError(
            "Missing SUPABASE_DB_READONLY_URL after loading "
            f"{env_filename} from {resolved_console}. Configure a read-only connection "
            "URL before running database reads."
        )
    return merged


def redact_env_summary(env: Mapping[str, str], keys: tuple[str, ...]) -> dict[str, str]:
    """Return a safe presence/redaction summary for diagnostics without leaking values."""
    summary: dict[str, str] = {}
    for key in keys:
        val = env.get(key)
        if not val:
            summary[key] = "<unset>"
        elif _SECRET_KEY_RE.search(key):
            summary[key] = "<redacted>"
        else:
            summary[key] = val
    return summary


def require_owner_user_id(
    env_var: str,
    cli_value: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    expected_uuid: str | None = None,
) -> str:
    """Resolve and strictly validate a target owner user_id UUID (fail-closed).

    Never falls back to a hardcoded production UUID. Callers must pass an explicit
    CLI flag or set `env_var`.
    """
    if not env_var or not _ENV_KEY_RE.match(env_var):
        raise ValueError(f"Invalid owner env variable name: {env_var!r}")
    active_env = os.environ if env is None else env
    raw = (cli_value if cli_value is not None else active_env.get(env_var, "")).strip()
    if not raw:
        raise RuntimeError(
            f"FAIL-CLOSED: {env_var} must be explicitly provided via CLI argument or environment."
        )
    try:
        parsed = str(uuid.UUID(raw)).lower()
    except ValueError as exc:
        raise RuntimeError(
            f"FAIL-CLOSED: invalid RFC-4122 UUID for {env_var}: {raw!r}"
        ) from exc

    if expected_uuid is not None:
        try:
            expected_norm = str(uuid.UUID(expected_uuid.strip())).lower()
        except ValueError as exc:
            raise ValueError(f"Invalid expected_uuid: {expected_uuid!r}") from exc
        if parsed != expected_norm:
            raise RuntimeError(
                f"FAIL-CLOSED: owner UUID mismatch for {env_var} "
                f"(got {parsed!r}, expected {expected_norm!r})."
            )
    return parsed


def resolve_task_workspace_dir(
    task_id: str,
    subdir: str | None = None,
    *,
    foundry_root: Path | None = None,
    env_override_var: str | None = None,
    env: Mapping[str, str] | None = None,
    create: bool = False,
) -> Path:
    """Resolve `.foundry/workspaces/<task_id>[/<subdir>]` while rejecting path traversal."""
    if not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    active_env = os.environ if env is None else env
    override = (active_env.get(env_override_var) or "").strip() if env_override_var else ""
    if override:
        base = Path(override).expanduser().resolve()
    else:
        root = resolve_foundry_root() if foundry_root is None else foundry_root.expanduser().resolve()
        base = (root / ".foundry" / "workspaces" / task_id).resolve()

    target = base
    if subdir:
        candidate = (base / subdir).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise ValueError(f"subdir escapes task workspace: {subdir!r}") from exc
        target = candidate

    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def build_llm_subprocess_env(
    source_env: Mapping[str, str] | None = None,
    *,
    provider: str | tuple[str, ...] | None = None,
) -> dict[str, str]:
    """Build a strict minimal allowlist environment for external LLM CLI subprocesses.

    Forwards only base OS/locale/proxy variables and explicit credentials for the
    requested model provider(s). All database URLs, Supabase/TianGong/GitHub/AWS tokens,
    and arbitrary caller secrets are excluded by default.
    """
    active_env = os.environ if source_env is None else source_env
    allowed: set[str] = set(LLM_SUBPROCESS_BASE_ALLOWLIST)
    if provider is not None:
        providers = (provider,) if isinstance(provider, str) else tuple(provider)
        for name in providers:
            key = name.strip().lower()
            provider_keys = LLM_PROVIDER_ENV_ALLOWLIST.get(key)
            if provider_keys is None:
                raise ValueError(f"Unsupported LLM provider allowlist: {name!r}")
            allowed.update(provider_keys)
    return {
        k: v
        for k, v in active_env.items()
        if isinstance(k, str)
        and isinstance(v, str)
        and (k in allowed or bool(_LLM_LOCALE_KEY_RE.match(k)))
    }
