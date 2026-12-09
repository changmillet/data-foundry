#!/usr/bin/env python3
"""Shared read-only DB, workspace, and safety utilities for USLCI upgrade & fusion analysis.

Parameterized by owner UUID (fail-closed if USLCI_OWNER_USER_ID is missing or mismatched).
Imports ReadOnlyPool at runtime from $LCA_DATA_CONSOLE_ROOT without copying console code
or storing credentials in Foundry. Every query executes inside BEGIN TRANSACTION READ ONLY
with explicit SHOW transaction_read_only = 'on'.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any
import uuid

USLCI_EXPECTED_OWNER_USER_ID = "5c784552-09a5-43dc-b704-b96ed3239ecd"
USLCI_TARGET_STATE_CODE = 0
USLCI_BASELINE_IMPORT_CUTOFF_UTC = "2026-06-29T08:00:00+00:00"

DATASET_TABLES: tuple[str, ...] = (
    "processes",
    "flows",
    "sources",
    "contacts",
    "flowproperties",
    "unitgroups",
)

ALL_DATASET_TABLES: tuple[str, ...] = DATASET_TABLES + ("lifecyclemodels",)


def resolve_owner_user_id(explicit: str | None = None) -> str:
    """Resolve and strictly validate the target USLCI owner user_id."""
    raw = (explicit if explicit is not None else os.environ.get("USLCI_OWNER_USER_ID", "")).strip()
    if not raw:
        raise RuntimeError(
            "FAIL-CLOSED: USLCI_OWNER_USER_ID must be explicitly provided via environment or CLI argument."
        )
    try:
        parsed = str(uuid.UUID(raw)).lower()
    except ValueError as exc:
        raise RuntimeError(f"FAIL-CLOSED: invalid UUID for USLCI_OWNER_USER_ID: {raw!r}") from exc
    if parsed != USLCI_EXPECTED_OWNER_USER_ID:
        raise RuntimeError(
            f"FAIL-CLOSED: owner UUID mismatch (got {parsed!r}, expected USLCI owner {USLCI_EXPECTED_OWNER_USER_ID!r})."
        )
    return parsed


def resolve_foundry_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_workspace_root() -> Path:
    reports_dir = str(Path(__file__).resolve().parents[1])
    if reports_dir not in sys.path:
        sys.path.insert(0, reports_dir)
    from _fusion_lib import env as fusion_env

    return fusion_env.resolve_workspace_root(foundry_root=resolve_foundry_root())


def resolve_console_root() -> Path:
    raw = (os.environ.get("LCA_DATA_CONSOLE_ROOT") or "").strip()
    if not raw:
        raise RuntimeError("LCA_DATA_CONSOLE_ROOT environment variable is required")
    root = Path(raw).expanduser().resolve()
    if not (root / "workflows/database-change/adapters/layer0_cache.py").is_file():
        raise RuntimeError(f"Invalid LCA_DATA_CONSOLE_ROOT: {root}")
    return root


def resolve_workspace_dir(subdir: str | None = None) -> Path:
    raw = (os.environ.get("USLCI_FUSION_WORKSPACE") or "").strip()
    if raw:
        base = Path(raw).expanduser().resolve()
    else:
        base = resolve_foundry_root() / ".foundry/workspaces/uslci-fusion-20261205"
    target = base / subdir if subdir else base
    target.mkdir(parents=True, exist_ok=True)
    return target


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


def verify_zero_uslci_mutations(
    pool: Any,
    *,
    before_audit_id: int,
    after_audit_id: int,
    owner_uid: str,
) -> dict[str, Any]:
    """Prove zero USLCI actor or target mutations in [before_audit_id, after_audit_id]."""
    actor_rows = pool.query(
        """
        SELECT count(*)::bigint
        FROM private.command_audit_log
        WHERE id > %s AND id <= %s AND actor_user_id = %s::uuid
        """,
        (before_audit_id, after_audit_id, owner_uid),
    )
    actor_count = int(actor_rows[0][0]) if actor_rows else 0

    target_hits: dict[str, int] = {}
    for tbl in DATASET_TABLES:
        r = pool.query(
            f"""
            SELECT count(*)::bigint
            FROM private.command_audit_log l
            JOIN public.{tbl} d
              ON l.target_table = %s AND l.target_id::text = d.id::text
            WHERE l.id > %s AND l.id <= %s AND d.user_id = %s::uuid
            """,
            (tbl, before_audit_id, after_audit_id, owner_uid),
        )
        target_hits[tbl] = int(r[0][0]) if r else 0

    total_target_hits = sum(target_hits.values())
    passed = actor_count == 0 and total_target_hits == 0
    return {
        "status": "PASS_ZERO_USLCI_MUTATIONS" if passed else "FAIL_USLCI_MUTATIONS_DETECTED",
        "before_audit_id": before_audit_id,
        "after_audit_id": after_audit_id,
        "global_audit_delta": after_audit_id - before_audit_id,
        "uslci_actor_audit_rows": actor_count,
        "uslci_target_audit_rows_by_table": target_hits,
        "uslci_target_audit_rows_total": total_target_hits,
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
