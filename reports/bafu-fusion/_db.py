#!/usr/bin/env python3
"""Read-only database helper for BAFU fusion quality analysis.

Imports ReadOnlyPool at runtime from $LCA_DATA_CONSOLE_ROOT without copying
console code or storing credentials in Foundry. Every query executes inside
BEGIN TRANSACTION READ ONLY with explicit SHOW transaction_read_only = on.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

BAFU_USER_ID = "dab05739-1a42-421b-8170-3b77146d1d64"
BAFU_STATE_CODE = 0
BASELINE_DELIVERY_TS_UTC = "2026-07-25T05:30:00+00:00"

DATASET_TABLES: tuple[str, ...] = (
    "processes",
    "flows",
    "sources",
    "contacts",
    "flowproperties",
    "unitgroups",
)


def resolve_console_root() -> Path:
    raw = (os.environ.get("LCA_DATA_CONSOLE_ROOT") or "").strip()
    if not raw:
        raise RuntimeError("LCA_DATA_CONSOLE_ROOT environment variable is required")
    root = Path(raw).expanduser().resolve()
    if not (root / "workflows/database-change/adapters/layer0_cache.py").is_file():
        raise RuntimeError(f"Invalid LCA_DATA_CONSOLE_ROOT: {root}")
    return root


def resolve_workspace_dir() -> Path:
    foundry_root = Path(__file__).resolve().parents[2]
    out = foundry_root / ".foundry/workspaces/bafu-fusion-20261204"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _import_console_modules(console_root: Path) -> tuple[Any, Any]:
    adapters_dir = str(console_root / "workflows/database-change/adapters")
    recipes_dir = str(
        console_root
        / "workflows/database-change/recipes/unified-parallel-governance-20261119"
    )
    for path_str in (adapters_dir, recipes_dir):
        if path_str not in sys.path:
            sys.path.insert(0, path_str)
    import layer0_cache  # type: ignore[import-not-found]
    import run_sql_pack  # type: ignore[import-not-found]

    return layer0_cache, run_sql_pack


def load_console_env(console_root: Path) -> dict[str, str]:
    _, run_sql_pack = _import_console_modules(console_root)
    env = dict(run_sql_pack.load_env(console_root))
    # Never print or log env values; caller should source .env.main.local in shell.
    if not (env.get("SUPABASE_DB_READONLY_URL") or env.get("SUPABASE_DB_URL")):
        raise RuntimeError(
            "Missing SUPABASE_DB_READONLY_URL / SUPABASE_DB_URL in environment. "
            "Source $LCA_DATA_CONSOLE_ROOT/.env.main.local before running."
        )
    return env


def open_readonly_pool(
    *,
    workers: int = 3,
    statement_timeout_ms: int = 90_000,
    max_retries: int = 5,
) -> tuple[Any, Path]:
    if workers < 1 or workers > 3:
        raise ValueError(f"Remote DB workers must be in 1..3, got {workers}")
    console_root = resolve_console_root()
    layer0_cache, _ = _import_console_modules(console_root)
    env = load_console_env(console_root)
    pool = layer0_cache.ReadOnlyPool(
        env=env,
        repo_root=console_root,
        workers=workers,
        statement_timeout_ms=statement_timeout_ms,
        max_retries=max_retries,
    )
    return pool, console_root


def collect_readonly_proof(pool: Any) -> dict[str, Any]:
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
        raise RuntimeError("Empty result from read-only proof query")
    db_name, role_name, default_ro, tx_ro, max_audit_id = rows[0]
    if str(tx_ro).lower() != "on":
        raise RuntimeError(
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


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
