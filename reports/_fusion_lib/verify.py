"""Strictly read-only stratified readback verification and report rendering helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import random
from typing import Any
import uuid

from .db import ALL_DATASET_TABLES, validate_sql_identifier

DEFAULT_READBACK_QUOTAS: tuple[tuple[str, int], ...] = (
    ("processes", 60),
    ("flows", 40),
    ("sources", 10),
    ("contacts", 10),
)


def canon_sha(obj: Any) -> str:
    """Compute canonical JSON SHA-256 (sorted keys, UTF-8, compact separators)."""
    encoded = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_stratified_sample_plan(
    entries_by_table: Mapping[str, Sequence[Any]],
    *,
    quotas: Sequence[tuple[str, int]] = DEFAULT_READBACK_QUOTAS,
    seed: int = 20261206,
) -> dict[str, list[Any]]:
    """Deterministically sample up to each table's quota (default 120 rows total)."""
    rng = random.Random(seed)
    plan: dict[str, list[Any]] = {}
    for table, quota in quotas:
        if quota < 0:
            raise ValueError(f"Quota for {table!r} must be >= 0, got {quota}")
        items = list(entries_by_table.get(table, ()))
        rng.shuffle(items)
        plan[table] = items[: min(quota, len(items))]
    return plan


def verify_stratified_readback(
    pool: Any,
    *,
    owner_uid: str,
    entries_by_table: Mapping[str, Sequence[Mapping[str, Any]]],
    load_local_doc: Callable[[str, Mapping[str, Any]], Any],
    state_code: int = 0,
    quotas: Sequence[tuple[str, int]] = DEFAULT_READBACK_QUOTAS,
    seed: int = 20261206,
    max_diff_samples: int = 25,
) -> dict[str, Any]:
    """Run a strictly read-only stratified bit-exact readback against live `json_ordered`."""
    norm_owner = str(uuid.UUID(owner_uid.strip())).lower()
    sample_plan = build_stratified_sample_plan(entries_by_table, quotas=quotas, seed=seed)

    checked = 0
    matched = 0
    diffs: list[dict[str, Any]] = []
    per_table: dict[str, dict[str, int]] = {}

    for table, picked in sample_plan.items():
        safe_table = validate_sql_identifier(table, allowlist=ALL_DATASET_TABLES)
        if not picked:
            per_table[safe_table] = {"checked": 0, "matched": 0, "diffs": 0}
            continue

        ids = sorted({str(entry["id"]).strip().lower() for entry in picked})
        rows = pool.query(
            f"""
            SELECT id::text, btrim(version::text), json_ordered
            FROM public.{safe_table}
            WHERE user_id = %s::uuid AND state_code = %s AND id::text = ANY(%s)
            """,
            (norm_owner, int(state_code), ids),
        )
        db_map: dict[tuple[str, str], Any] = {
            (str(r[0]).strip().lower(), str(r[1]).strip()): r[2] for r in rows
        }

        tbl_checked = 0
        tbl_matched = 0
        tbl_diffs = 0
        for entry in picked:
            checked += 1
            tbl_checked += 1
            key = (str(entry["id"]).strip().lower(), str(entry["version"]).strip())
            local_doc = load_local_doc(safe_table, entry)
            live_doc = db_map.get(key)
            if live_doc is None:
                tbl_diffs += 1
                diffs.append(
                    {
                        "table": safe_table,
                        "id": key[0],
                        "version": key[1],
                        "reason": "missing_in_db",
                    }
                )
                continue
            local_sha = canon_sha(local_doc)
            live_sha = canon_sha(live_doc)
            if local_sha != live_sha:
                tbl_diffs += 1
                diffs.append(
                    {
                        "table": safe_table,
                        "id": key[0],
                        "version": key[1],
                        "reason": "sha_mismatch",
                        "local_sha256": local_sha,
                        "live_sha256": live_sha,
                    }
                )
            else:
                matched += 1
                tbl_matched += 1

        per_table[safe_table] = {
            "checked": tbl_checked,
            "matched": tbl_matched,
            "diffs": tbl_diffs,
        }

    return {
        "status": "PASS" if len(diffs) == 0 else "FAIL",
        "owner_user_id": norm_owner,
        "state_code": int(state_code),
        "seed": seed,
        "checked": checked,
        "matched": matched,
        "diffs_count": len(diffs),
        "per_table": per_table,
        "sample_diffs": diffs[:max_diff_samples],
    }


def _escape_md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def render_markdown_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    alignments: Sequence[str] | None = None,
) -> str:
    """Render a GFM Markdown table with optional column alignments (`left|center|right`)."""
    if not headers:
        raise ValueError("Markdown table requires at least one header column.")
    sep_cells: list[str] = []
    for idx in range(len(headers)):
        align = alignments[idx].strip().lower() if alignments and idx < len(alignments) else "left"
        if align == "right":
            sep_cells.append("---:")
        elif align == "center":
            sep_cells.append(":---:")
        else:
            sep_cells.append("---")

    lines = [
        "| " + " | ".join(_escape_md_cell(h) for h in headers) + " |",
        "| " + " | ".join(sep_cells) + " |",
    ]
    for row in rows:
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        lines.append("| " + " | ".join(_escape_md_cell(c) for c in padded[: len(headers)]) + " |")
    return "\n".join(lines)


def render_report_skeleton(
    title: str,
    *,
    metadata: Mapping[str, Any],
    sections: Sequence[tuple[str, str]],
) -> str:
    """Render a deterministic Markdown report skeleton with metadata table and named sections."""
    parts: list[str] = [f"# {title.strip()}", ""]
    if metadata:
        meta_rows = [(k, v) for k, v in metadata.items()]
        parts.append(render_markdown_table(["Field", "Value"], meta_rows))
        parts.append("")
    for heading, body in sections:
        parts.append(f"## {heading.strip()}")
        parts.append("")
        parts.append(body.strip())
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"
