"""Strictly READ-ONLY database helpers for Foundry fusion audit scripts.

Boundary invariant (`docs/capability-ownership-policy.md`):
- Zero DB write capability and zero DML/DDL helpers.
- Imports `ReadOnlyPool` at runtime from `$LCA_DATA_CONSOLE_ROOT` without copying
  console code or embedding credentials in Foundry.
- Enforces client-side read-only statement validation plus server-side
  `BEGIN TRANSACTION READ ONLY` / `transaction_read_only = 'on'` proof.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
from typing import Any
import uuid

from .env import load_console_env, resolve_console_root

DATASET_TABLES: tuple[str, ...] = (
    "processes",
    "flows",
    "sources",
    "contacts",
    "flowproperties",
    "unitgroups",
)

ALL_DATASET_TABLES: tuple[str, ...] = DATASET_TABLES + (
    "lifecyclemodels",
    "lciamethods",
)

_ALLOWED_READONLY_HEADS = frozenset({"SELECT", "WITH", "SHOW", "EXPLAIN", "VALUES"})
_FORBIDDEN_WRITE_TOKEN_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|MERGE|UPSERT|TRUNCATE|DROP|ALTER|CREATE|REPLACE|"
    r"GRANT|REVOKE|COPY|CALL|DO|VACUUM|ANALYZE|REINDEX|CLUSTER|LOCK|REFRESH|"
    r"COMMENT|SECURITY|SET\s+TRANSACTION\s+READ\s+WRITE)\b",
    re.IGNORECASE,
)
_SQL_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


class ReadOnlyViolationError(RuntimeError):
    """Raised when a query or session violates the strictly read-only contract."""


def _strip_sql_comments_and_literals(sql: str) -> str:
    """Single-pass left-to-right SQL lexer stripping literals and comments safely."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Postgres escape string literal: E'...' / e'...'
        if (
            ch in ("e", "E")
            and i + 1 < n
            and sql[i + 1] == "'"
            and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in ("_", "$")))
        ):
            i += 2
            closed = False
            while i < n:
                if sql[i] == "\\":
                    i += 2
                elif sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ReadOnlyViolationError("Unterminated escape string literal in SQL.")
            out.append("''")
            continue

        # Standard single-quoted string literal: '...'
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ReadOnlyViolationError("Unterminated string literal in SQL.")
            out.append("''")
            continue

        # Double-quoted identifier: "..."
        if ch == '"':
            i += 1
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ReadOnlyViolationError("Unterminated quoted identifier in SQL.")
            out.append('""')
            continue

        # Dollar-quoted string literal: $$...$$ or $tag$...$tag$
        if ch == "$":
            tag_match = _DOLLAR_TAG_RE.match(sql, i)
            if tag_match:
                tag = tag_match.group(0)
                end = sql.find(tag, tag_match.end())
                if end == -1:
                    raise ReadOnlyViolationError("Unterminated dollar-quoted string literal in SQL.")
                i = end + len(tag)
                out.append("''")
                continue

        # Line comment: --...\n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            newline = sql.find("\n", i + 2)
            i = n if newline == -1 else newline + 1
            out.append(" ")
            continue

        # Block comment: /*...*/ (reject nested or unterminated comments)
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                raise ReadOnlyViolationError("Unterminated block comment in SQL.")
            if "/*" in sql[i + 2 : end]:
                raise ReadOnlyViolationError("Nested block comments are forbidden in read-only SQL.")
            i = end + 2
            out.append(" ")
            continue

        # Reject stray closing block comment delimiter.
        if ch == "*" and i + 1 < n and sql[i + 1] == "/":
            raise ReadOnlyViolationError("Unmatched block comment terminator in SQL.")

        out.append(ch)
        i += 1
    return "".join(out).strip()


def assert_readonly_sql(sql: str) -> str:
    """Reject non-read-only SQL before dispatching to the database pool."""
    if not isinstance(sql, str) or not sql.strip():
        raise ReadOnlyViolationError("Empty SQL statement is not allowed.")
    stripped = _strip_sql_comments_and_literals(sql)
    # Reject multi-statement batches (trailing semicolon allowed).
    without_trailing = stripped.rstrip().rstrip(";").strip()
    if ";" in without_trailing:
        raise ReadOnlyViolationError("Multiple SQL statements per query are forbidden.")
    tokens = without_trailing.split()
    if not tokens:
        raise ReadOnlyViolationError("SQL statement contains no executable tokens.")
    head = tokens[0].upper()
    if head not in _ALLOWED_READONLY_HEADS:
        raise ReadOnlyViolationError(
            f"Read-only pool only permits {sorted(_ALLOWED_READONLY_HEADS)}, got {head!r}."
        )
    match = _FORBIDDEN_WRITE_TOKEN_RE.search(without_trailing)
    if match:
        raise ReadOnlyViolationError(
            f"Forbidden mutating/DDL SQL keyword detected in read-only query: {match.group(0)!r}."
        )
    return sql


def validate_sql_identifier(name: str, *, allowlist: Iterable[str] | None = None) -> str:
    """Validate a safe lowercase Postgres identifier (optionally against an allowlist)."""
    if not isinstance(name, str) or not _SQL_IDENT_RE.match(name):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    if allowlist is not None and name not in set(allowlist):
        raise ValueError(f"SQL identifier {name!r} is not in allowlist {sorted(set(allowlist))}.")
    return name


def search_text_nonempty_sql(column_data_type: str, column_name: str = "search_text") -> str:
    """Build a Postgres-type-safe non-empty predicate for `search_text` columns.

    Handles both `text[]` (`information_schema.columns.data_type == 'ARRAY'`) using
    `cardinality(col) > 0` and scalar text columns using `length(col::text) > 0`,
    preventing runtime `function length(text[]) does not exist` failures.
    """
    col = validate_sql_identifier(column_name)
    norm_type = (column_data_type or "").strip().lower()
    if norm_type == "array" or norm_type.endswith("[]") or norm_type.startswith("_"):
        return f"({col} IS NOT NULL AND cardinality({col}) > 0)"
    return f"({col} IS NOT NULL AND length({col}::text) > 0)"


def json_eq_ordered_sql(
    json_column: str = "json",
    ordered_column: str = "json_ordered",
) -> str:
    """Build a type-safe JSON equality predicate casting both sides to `jsonb`.

    Prevents Postgres `operator does not exist: jsonb = json` / `json = json` errors.
    """
    left = validate_sql_identifier(json_column)
    right = validate_sql_identifier(ordered_column)
    return f"({left}::jsonb = {right}::jsonb)"


def _import_console_layer0_cache(console_root: Path) -> Any:
    adapters_dir = str(console_root / "workflows/database-change/adapters")
    if adapters_dir not in sys.path:
        sys.path.insert(0, adapters_dir)
    import layer0_cache  # type: ignore[import-not-found]

    return layer0_cache


class ReadOnlyPool:
    """Strictly read-only wrapper around console `layer0_cache.ReadOnlyPool`.

    Provides:
    - Defense-in-depth SQL read-only guard on every `query()` call.
    - Context manager support (`with ReadOnlyPool(...) as pool:`).
    - Graceful `close()` / `close_all()` teardown regardless of underlying pool method name.
    """

    read_only: bool = True

    def __init__(
        self,
        backend_pool: Any,
        *,
        console_root: Path | None = None,
    ) -> None:
        if backend_pool is None or not callable(getattr(backend_pool, "query", None)):
            raise TypeError("backend_pool must expose a callable .query(sql, params=...) method.")
        self._pool = backend_pool
        self.console_root = console_root
        self._closed = False

    @classmethod
    def open(
        cls,
        *,
        workers: int = 3,
        statement_timeout_ms: int = 90_000,
        max_retries: int = 5,
        console_root: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[ReadOnlyPool, Path]:
        """Open a strictly read-only pool via `$LCA_DATA_CONSOLE_ROOT` (workers in 1..3)."""
        if workers < 1 or workers > 3:
            raise ValueError(f"Remote DB workers must be in 1..3, got {workers}")
        resolved_console = (
            resolve_console_root(env=env)
            if console_root is None
            else console_root.expanduser().resolve()
        )
        resolved_env = load_console_env(resolved_console, base_env=env, require_db_url=True)
        layer0_cache = _import_console_layer0_cache(resolved_console)
        raw_pool = layer0_cache.ReadOnlyPool(
            env=resolved_env,
            repo_root=resolved_console,
            workers=workers,
            statement_timeout_ms=statement_timeout_ms,
            max_retries=max_retries,
        )
        return cls(raw_pool, console_root=resolved_console), resolved_console

    def query(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None = None,
    ) -> list[tuple[Any, ...]]:
        """Execute a validated read-only query against the underlying read-only pool."""
        if self._closed:
            raise RuntimeError("ReadOnlyPool is already closed.")
        assert_readonly_sql(sql)
        if params is None:
            rows = self._pool.query(sql)
        else:
            rows = self._pool.query(sql, params)
        return list(rows)

    def close(self) -> None:
        """Gracefully close the wrapped pool using `close_all()` or `close()` if available."""
        if self._closed:
            return
        self._closed = True
        close_all = getattr(self._pool, "close_all", None)
        if callable(close_all):
            close_all()
            return
        close_fn = getattr(self._pool, "close", None)
        if callable(close_fn):
            close_fn()

    def close_all(self) -> None:
        """Alias for `close()` to preserve compatibility with console callers."""
        self.close()

    def __enter__(self) -> ReadOnlyPool:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def open_readonly_pool(
    *,
    workers: int = 3,
    statement_timeout_ms: int = 90_000,
    max_retries: int = 5,
    console_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ReadOnlyPool, Path]:
    """Convenience constructor matching `_common.open_readonly_pool` signature."""
    return ReadOnlyPool.open(
        workers=workers,
        statement_timeout_ms=statement_timeout_ms,
        max_retries=max_retries,
        console_root=console_root,
        env=env,
    )


def verify_connection_readonly_transaction(conn: Any) -> str:
    """Execute `BEGIN TRANSACTION READ ONLY` and `SHOW transaction_read_only` on a psycopg conn."""
    with conn.cursor() as cur:
        cur.execute("BEGIN TRANSACTION READ ONLY")
        cur.execute("SHOW transaction_read_only")
        row = cur.fetchone()
    value = str(row[0]).strip().lower() if row else ""
    if value != "on":
        raise ReadOnlyViolationError(
            f"FAIL-CLOSED: expected SHOW transaction_read_only = 'on', got {value!r}"
        )
    return value


def collect_readonly_proof(pool: Any) -> dict[str, Any]:
    """Assert `transaction_read_only = 'on'` and capture the audit-log high-water mark."""
    rows = pool.query(
        """
        SELECT
            current_database()::text,
            current_user::text,
            current_setting('default_transaction_read_only')::text,
            current_setting('transaction_read_only')::text,
            COALESCE((SELECT MAX(id) FROM private.command_audit_log), 0)::bigint
        """
    )
    if not rows:
        raise ReadOnlyViolationError("Empty result from read-only proof query.")
    db_name, role_name, default_ro, tx_ro, max_audit_id = rows[0]
    if str(tx_ro).strip().lower() != "on":
        raise ReadOnlyViolationError(
            f"FAIL-CLOSED: expected transaction_read_only='on', got {tx_ro!r}"
        )
    return {
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "current_database": str(db_name),
        "current_user": str(role_name),
        "default_transaction_read_only": str(default_ro),
        "transaction_read_only": str(tx_ro),
        "max_command_audit_log_id": int(max_audit_id),
    }


def discover_table_columns(pool: Any, table: str) -> dict[str, str]:
    """Return `{column_name: data_type}` from `information_schema.columns` for an allowlisted table."""
    safe_table = validate_sql_identifier(table, allowlist=ALL_DATASET_TABLES)
    rows = pool.query(
        """
        SELECT column_name::text, data_type::text
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        """,
        (safe_table,),
    )
    return {str(r[0]): str(r[1]) for r in rows}


def verify_zero_owner_mutations(
    pool: Any,
    *,
    before_audit_id: int,
    after_audit_id: int,
    owner_uid: str,
    tables: Sequence[str] = DATASET_TABLES,
) -> dict[str, Any]:
    """Prove zero actor or target mutations for `owner_uid` in `(before_audit_id, after_audit_id]`."""
    norm_owner = str(uuid.UUID(owner_uid.strip())).lower()
    if after_audit_id < before_audit_id:
        raise ValueError(
            f"after_audit_id ({after_audit_id}) must be >= before_audit_id ({before_audit_id})"
        )
    safe_tables = [validate_sql_identifier(t, allowlist=ALL_DATASET_TABLES) for t in tables]

    actor_rows = pool.query(
        """
        SELECT count(*)::bigint
        FROM private.command_audit_log
        WHERE id > %s AND id <= %s AND actor_user_id = %s::uuid
        """,
        (before_audit_id, after_audit_id, norm_owner),
    )
    actor_count = int(actor_rows[0][0]) if actor_rows else 0

    target_hits: dict[str, int] = {}
    for tbl in safe_tables:
        rows = pool.query(
            f"""
            SELECT count(*)::bigint
            FROM private.command_audit_log l
            JOIN public.{tbl} d
              ON l.target_table = %s AND l.target_id::text = d.id::text
            WHERE l.id > %s AND l.id <= %s AND d.user_id = %s::uuid
            """,
            (tbl, before_audit_id, after_audit_id, norm_owner),
        )
        target_hits[tbl] = int(rows[0][0]) if rows else 0

    total_target_hits = sum(target_hits.values())
    passed = actor_count == 0 and total_target_hits == 0
    return {
        "status": "PASS_ZERO_OWNER_MUTATIONS" if passed else "FAIL_OWNER_MUTATIONS_DETECTED",
        "owner_user_id": norm_owner,
        "before_audit_id": before_audit_id,
        "after_audit_id": after_audit_id,
        "global_audit_delta": after_audit_id - before_audit_id,
        "owner_actor_audit_rows": actor_count,
        "owner_target_audit_rows_by_table": target_hits,
        "owner_target_audit_rows_total": total_target_hits,
    }
