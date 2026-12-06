#!/usr/bin/env python3
"""Strictly READ-ONLY `.foundry/workspaces` inventory and retention report generator.

Policy invariant (`docs/workspace-retention-policy.md`):
- NEVER deletes, renames, truncates, or modifies any workspace directory or file.
- Never infers disposability from age or stopped state alone.
- Groups directories by size bucket, age bucket, and task-id family, checks active
  locks and `tasks/active/` references, and emits a human-reviewable Markdown or JSON report.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

if __package__ in (None, ""):
    _reports_dir = str(Path(__file__).resolve().parents[1])
    if _reports_dir not in sys.path:
        sys.path.insert(0, _reports_dir)
    from _fusion_lib.env import resolve_foundry_root
    from _fusion_lib.verify import render_markdown_table, render_report_skeleton
else:
    from .env import resolve_foundry_root
    from .verify import render_markdown_table, render_report_skeleton

READ_ONLY_AUDIT = True

_LOCK_FILENAMES = frozenset(
    {
        "lock.json",
        "run-lock.json",
        "batch-run.lock",
        ".lock",
        "apply_checkpoint.sqlite-wal",
        "apply_checkpoint.sqlite-shm",
    }
)
_EVIDENCE_PATTERNS = (
    re.compile(r"\.(?:md|xlsx|csv)$", re.IGNORECASE),
    re.compile(r"(?:report|proof|manifest|receipt|verification|ledger|audit).*\.json$", re.IGNORECASE),
)
_DATE_SUFFIX_RE = re.compile(r"-\d{8}(?:-[a-z0-9]+)?$", re.IGNORECASE)


def _size_bucket(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return ">=1GB"
    if size_bytes >= 100 * 1024 * 1024:
        return "100MB-1GB"
    if size_bytes >= 10 * 1024 * 1024:
        return "10MB-100MB"
    return "<10MB"


def _age_bucket(age_days: float) -> str:
    if age_days <= 7.0:
        return "<=7d"
    if age_days <= 30.0:
        return "8-30d"
    return ">30d"


def _task_family(dir_name: str) -> str:
    stripped = _DATE_SUFFIX_RE.sub("", dir_name)
    return stripped or dir_name


def _discover_active_task_ids(repo_root: Path | None) -> set[str]:
    if repo_root is None:
        return set()
    active_dir = repo_root / "tasks" / "active"
    if not active_dir.is_dir():
        return set()
    active: set[str] = set()
    for entry in active_dir.iterdir():
        if entry.is_file() and entry.suffix.lower() == ".md":
            active.add(entry.stem)
            try:
                text = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for match in re.findall(r"\.foundry/workspaces/([A-Za-z0-9._-]+)", text):
                active.add(match)
    return active


def _scan_workspace_dir(
    entry: Path,
    *,
    now_ts: float,
    active_ids: set[str],
    stale_days: int,
) -> dict[str, Any]:
    total_bytes = 0
    file_count = 0
    latest_mtime = entry.stat().st_mtime
    lock_files: list[str] = []
    evidence_files: list[str] = []

    for dirpath, _dirnames, filenames in os.walk(entry, followlinks=False):
        dp = Path(dirpath)
        try:
            dir_mtime = dp.stat().st_mtime
            if dir_mtime > latest_mtime:
                latest_mtime = dir_mtime
        except OSError:
            pass
        for fname in filenames:
            fpath = dp / fname
            try:
                st = fpath.lstat()
            except OSError:
                continue
            file_count += 1
            total_bytes += st.st_size
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
            rel = fpath.relative_to(entry).as_posix()
            if fname in _LOCK_FILENAMES or fname.endswith(".lock"):
                lock_files.append(rel)
            if any(pat.search(fname) for pat in _EVIDENCE_PATTERNS) and len(evidence_files) < 20:
                evidence_files.append(rel)

    age_days = max(0.0, (now_ts - latest_mtime) / 86400.0)
    task_id = entry.name
    family = _task_family(task_id)
    has_active_lock = len(lock_files) > 0
    is_active_task = task_id in active_ids or family in active_ids

    if has_active_lock:
        disposition = "retain_active_lock"
    elif is_active_task:
        disposition = "retain_active_task"
    elif age_days >= float(stale_days):
        disposition = "manual_review_preserve_evidence_first"
    else:
        disposition = "retain_recent_activity"

    return {
        "name": entry.name,
        "task_id": task_id,
        "task_family": family,
        "size_bytes": total_bytes,
        "size_mb": round(total_bytes / (1024.0 * 1024.0), 2),
        "size_bucket": _size_bucket(total_bytes),
        "file_count": file_count,
        "latest_mtime_utc": datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat(),
        "age_days": round(age_days, 2),
        "age_bucket": _age_bucket(age_days),
        "has_active_lock": has_active_lock,
        "lock_files": sorted(lock_files),
        "is_active_task": is_active_task,
        "evidence_sample": sorted(evidence_files),
        "disposition_hint": disposition,
    }


def inventory_workspaces(
    workspaces_root: Path,
    *,
    repo_root: Path | None = None,
    now: datetime | None = None,
    active_task_ids: Collection[str] | None = None,
    stale_days: int = 14,
) -> dict[str, Any]:
    """Generate a strictly read-only inventory report of `.foundry/workspaces/`."""
    now_dt = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    now_ts = now_dt.timestamp()
    root = workspaces_root.expanduser().resolve()

    active_ids = set(_discover_active_task_ids(repo_root))
    if active_task_ids:
        active_ids.update(str(x).strip() for x in active_task_ids if str(x).strip())

    directories: list[dict[str, Any]] = []
    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.is_symlink():
                directories.append(
                    _scan_workspace_dir(
                        child,
                        now_ts=now_ts,
                        active_ids=active_ids,
                        stale_days=stale_days,
                    )
                )

    directories.sort(key=lambda item: (-int(item["size_bytes"]), str(item["name"])))

    by_size: dict[str, list[str]] = defaultdict(list)
    by_age: dict[str, list[str]] = defaultdict(list)
    by_task: dict[str, list[str]] = defaultdict(list)
    for item in directories:
        by_size[str(item["size_bucket"])].append(str(item["name"]))
        by_age[str(item["age_bucket"])].append(str(item["name"]))
        by_task[str(item["task_family"])].append(str(item["name"]))

    total_bytes = sum(int(item["size_bytes"]) for item in directories)
    active_count = sum(
        1 for item in directories if item["has_active_lock"] or item["is_active_task"]
    )
    review_count = sum(
        1
        for item in directories
        if item["disposition_hint"] == "manual_review_preserve_evidence_first"
    )

    return {
        "schema_version": "foundry.workspace_retention_inventory.v1",
        "read_only": True,
        "actions_taken": [],
        "generated_at_utc": now_dt.isoformat(),
        "workspaces_root": str(root),
        "workspaces_root_exists": root.is_dir(),
        "stale_threshold_days": int(stale_days),
        "directory_count": len(directories),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024.0 * 1024.0), 2),
        "active_protected_count": active_count,
        "manual_review_candidate_count": review_count,
        "groups": {
            "by_size_bucket": dict(by_size),
            "by_age_bucket": dict(by_age),
            "by_task_family": dict(sorted(by_task.items())),
        },
        "directories": directories,
    }


def render_retention_markdown(report: Mapping[str, Any]) -> str:
    """Render a human-readable Markdown retention report from `inventory_workspaces`."""
    dirs = list(report.get("directories") or [])
    dir_rows = [
        [
            d["name"],
            d["task_family"],
            f"{d['size_mb']:.2f}",
            d["size_bucket"],
            f"{d['age_days']:.1f}",
            d["age_bucket"],
            "yes" if d["has_active_lock"] else "no",
            "yes" if d["is_active_task"] else "no",
            d["disposition_hint"],
        ]
        for d in dirs
    ]
    dir_table = (
        render_markdown_table(
            [
                "Directory",
                "Task Family",
                "Size (MB)",
                "Size Bucket",
                "Age (d)",
                "Age Bucket",
                "Active Lock",
                "Active Task",
                "Disposition Hint",
            ],
            dir_rows,
            alignments=["left", "left", "right", "left", "right", "left", "center", "center", "left"],
        )
        if dir_rows
        else "_No workspace directories found._"
    )

    groups = report.get("groups") or {}
    size_rows = [
        [bucket, len(names), ", ".join(names)]
        for bucket, names in (groups.get("by_size_bucket") or {}).items()
    ]
    age_rows = [
        [bucket, len(names), ", ".join(names)]
        for bucket, names in (groups.get("by_age_bucket") or {}).items()
    ]
    group_body = "\n\n".join(
        [
            "### By Size Bucket",
            render_markdown_table(["Bucket", "Count", "Directories"], size_rows)
            if size_rows
            else "_None_",
            "### By Age Bucket",
            render_markdown_table(["Bucket", "Count", "Directories"], age_rows)
            if age_rows
            else "_None_",
        ]
    )

    policy_note = (
        "This inventory is **strictly read-only** (`actions_taken: []`). "
        "Never infer disposability from directory age or stopped state alone: "
        "confirm task ownership, preserve required evidence/receipts before any manual cleanup, "
        "and follow `docs/workspace-retention-policy.md`."
    )

    return render_report_skeleton(
        "Foundry Workspace Retention Inventory (Read-Only)",
        metadata={
            "Generated At (UTC)": report.get("generated_at_utc", ""),
            "Workspaces Root": report.get("workspaces_root", ""),
            "Directories": report.get("directory_count", 0),
            "Total Size (MB)": report.get("total_mb", 0.0),
            "Active Protected": report.get("active_protected_count", 0),
            "Manual Review Candidates": report.get("manual_review_candidate_count", 0),
            "Read-Only Mode": "true (zero deletions)",
        },
        sections=[
            ("Policy Notice", policy_note),
            ("Summary Groups", group_body),
            ("Workspace Directories", dir_table),
        ],
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only inventory and retention report for .foundry/workspaces."
    )
    parser.add_argument(
        "--workspaces-dir",
        default="",
        help="Path to .foundry/workspaces (defaults to <foundry_root>/.foundry/workspaces).",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=14,
        help="Age threshold in days for manual-review tagging (default: 14).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--active-task-id",
        action="append",
        default=[],
        help="Additional active task ID to mark protected (repeatable).",
    )
    args = parser.parse_args(argv)

    foundry_root = resolve_foundry_root()
    ws_root = (
        Path(args.workspaces_dir).expanduser().resolve()
        if args.workspaces_dir
        else foundry_root / ".foundry" / "workspaces"
    )
    report = inventory_workspaces(
        ws_root,
        repo_root=foundry_root,
        active_task_ids=args.active_task_id,
        stale_days=args.stale_days,
    )
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_retention_markdown(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
