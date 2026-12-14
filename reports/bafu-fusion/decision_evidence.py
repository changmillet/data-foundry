"""Offline BAFU review artifacts. No verdict is an execution capability here."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from typing import Any

COLUMNS = (
    "decision_id", "scope_type", "tier", "action", "entity_key", "exchange_iid",
    "from_key", "to_key", "max_procs", "max_edges", "external_deps",
    "before_raw", "after_raw", "evidence_quote", "auto_risk_flags",
    "matched_rule", "next_route", "human_verdict", "human_note",
)


def digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def pending_csv(rows: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=COLUMNS)
    writer.writeheader()
    seen = set()
    for row in rows:
        decision = row["decision_id"]
        if not decision or decision in seen:
            raise ValueError("Missing or duplicate decision ID")
        if row.get("human_verdict") != "PENDING" or row.get("human_note") != "":
            raise ValueError("A generated manifest must contain only unsigned pending rows")
        seen.add(decision)
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def write_pending(path: Path, rows: list[dict[str, Any]]) -> str:
    """Publish complete bytes with no replacement. Identical reruns are read-only."""
    data = pending_csv(rows)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
                raise FileExistsError(f"Keep existing review evidence intact: {path.name}") from None
    return hashlib.sha256(data).hexdigest()


def check_correspondence(path: Path, expected: list[dict[str, Any]]) -> str:
    """Compare the complete decision inputs. Only Console can verify human decisions."""
    if not expected or path.is_symlink() or not path.is_file():
        raise ValueError("Missing manifest or empty review scope")
    current = path.read_bytes()

    def index(data: bytes) -> dict[str, dict[str, str]]:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if reader.fieldnames != list(COLUMNS):
            raise ValueError("Unexpected decision columns")
        result = {}
        for row in reader:
            if None in row or None in row.values():
                raise ValueError("Malformed decision row")
            key = row["decision_id"]
            if key in result:
                raise ValueError("Duplicate decision row")
            result[key] = {k: v for k, v in row.items() if k not in ("human_verdict", "human_note")}
        return result

    if index(current) != index(pending_csv(expected)):
        raise ValueError("Manifest does not match the exact proposed scope and evidence")
    return hashlib.sha256(current).hexdigest()


def entity_row(
    decision_id: str, table: str, row: dict[str, Any], before: str, *,
    changes: list[dict[str, Any]] | None = None, orphan: bool = False,
) -> dict[str, str]:
    """Bind an offline proposal to the exact revision and both content digests."""
    if table not in ("processes", "flows", "sources", "unitgroups", "flowproperties"):
        raise ValueError("Unexpected BAFU entity type")
    if orphan and table != "flows":
        raise ValueError("Only a flow can be an orphan candidate")
    action = "DELETE_BAFU_ORPHAN" if orphan else "ENTITY_SURGERY"
    detail = "Separate deletion review and live all-owner zero-inbound proof required." if orphan else (
        "Compare the exact before and proposed documents. No live validation implied."
    )
    if changes is not None:
        detail += " Change ledger sha256=" + digest(changes)
    return {
        "decision_id": decision_id,
        "scope_type": "ENTITY",
        "tier": "T2" if orphan else "T1",
        "action": action,
        "entity_key": f"{table}:{row['id']}@{row['version']}",
        "exchange_iid": "",
        "from_key": "",
        "to_key": "",
        "max_procs": "1" if table == "processes" or orphan else "0",
        "max_edges": str(len(changes or [])) if not orphan else "",
        "external_deps": "" if orphan else "0",
        "before_raw": f"Source document sha256={before}",
        "after_raw": "Proposed removal only" if orphan else "Proposed document sha256=" + digest(row["json_ordered"]),
        "evidence_quote": detail,
        "auto_risk_flags": "NON_DBCF_OWNER" + ("|REQUIRES_ZERO_INBOUND_CHECK" if orphan else ""),
        "matched_rule": "R13" if orphan else "R4" if changes is not None else "R1",
        "next_route": "ROUTE_BAFU_OWNER_DRAFT_SQL",
        "human_verdict": "PENDING",
        "human_note": "",
    }


def round2_rows(state: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Keep the process changes and separately reviewable orphan set disjoint."""
    processes = []
    orphans = []
    for n, uid in enumerate(sorted(state["r2_proc_changes"]), 1):
        row = state["cleaned_procs"][uid]
        changes = state["r2_proc_changes"][uid]
        if row["id"] != uid or not changes:
            raise ValueError("Invalid process change identity")
        processes.append(entity_row(
            f"R2-PROC-{n:05d}", "processes", row, state["r2_preimages"][uid], changes=changes
        ))
    for n, uid in enumerate(sorted(state["r2_retired_flows"]), 1):
        row = state["r2_orphan_candidates"][uid]
        if row["id"] != uid:
            raise ValueError("Invalid orphan identity")
        orphans.append(entity_row(
            f"R2-DELFLOW-{n:04d}", "flows", row, digest(row["json_ordered"]), orphan=True
        ))
    return processes, orphans


def compare_pilot(rows: list[dict[str, Any]], intent: Any) -> dict[str, Any]:
    """Compare pending input to Console-extracted writes, without issuing a verdict."""
    pending_csv(rows)
    expected = {(r["decision_id"], r["entity_key"], r["action"]) for r in rows}
    observed = {(w.item_id, w.entity_key, w.action) for w in intent.entity_writes}
    if (
        not expected or expected != observed or len(observed) != len(intent.entity_writes)
        or intent.unreconciled_writes or intent.edge_rewrites or intent.rewire_proc_keys
        or intent.mutates_flow_type or intent.mutates_elementary_flow_type
        or intent.model_updates_json_ordered or intent.model_updates_json_tg
    ):
        raise ValueError("Pending pilot inputs do not match Console-extracted entity writes")
    return {"pending_entities": len(observed), "approval_reconciled": False}
