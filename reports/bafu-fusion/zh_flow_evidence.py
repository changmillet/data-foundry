"""Exact revisions for the BAFU localization snapshot and translation cache."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import sqlite3
from typing import Any

Key = tuple[str, str]


def revision(identifier: Any, version: Any) -> Key:
    if not all(isinstance(s, str) and s and s == s.strip() for s in (identifier, version)):
        raise ValueError("Expected a non-empty exact ID and version")
    return identifier, version


def flow_key(ref: dict[str, Any]) -> Key:
    if not isinstance(ref, dict):
        raise ValueError("Missing flow reference")
    return revision(ref.get("@refObjectId"), ref.get("@version"))


def reference_flow(process: dict[str, Any]) -> Key:
    body = process["json_ordered"]["processDataSet"]
    iid = body["processInformation"]["quantitativeReference"]["referenceToReferenceFlow"]
    if isinstance(iid, list):
        if len(iid) != 1:
            raise ValueError("Expected one quantitative reference")
        iid = iid[0]
    entries = body["exchanges"]["exchange"]
    items = entries if isinstance(entries, list) else [entries]
    matches = [
        e for e in items if isinstance(e, dict) and "@dataSetInternalID" in e
        and str(e["@dataSetInternalID"]).strip() == str(iid).strip()
    ]
    if iid is None or not str(iid).strip() or len(matches) != 1:
        raise ValueError("Expected one quantitative reference exchange")
    return flow_key(matches[0].get("referenceToFlowDataSet"))


def index_flows(rows: list[dict[str, Any]]) -> dict[Key, dict[str, Any]]:
    result = {}
    for row in rows:
        key = revision(row["id"], row["version"])
        if key in result:
            raise ValueError(f"Duplicate flow evidence for {key}")
        result[key] = row
    return result


def unique_replies(items: list[Any]) -> dict[Key, dict[str, Any]]:
    """Leave missing, unversioned and repeated keys to the existing retry path."""
    result = {}
    repeated = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            key = revision(item.get("id"), item.get("version"))
        except ValueError:
            continue
        if key in result:
            repeated.add(key)
        result[key] = item
    return {key: value for key, value in result.items() if key not in repeated}


def paired_revisions(conn: sqlite3.Connection, prior: Path) -> dict[Key, Key]:
    """Old cache rows recorded the flow ID only. Recover their version from
    the previously assembled process, never from the incoming replacement.
    """
    columns = {r[1] for r in conn.execute("PRAGMA table_info(proc_core_zh)")}
    column = "ref_flow_version" if "ref_flow_version" in columns else "NULL"
    found = {}
    legacy = {}
    for pid, version, fid, fv in conn.execute(
        f"SELECT proc_id, version, ref_flow_id, {column} FROM proc_core_zh"
    ):
        if fv is None:
            legacy[pid, version] = fid
        else:
            found[pid, version] = revision(fid, fv)
    if legacy and prior.is_file():
        with gzip.open(prior, "rt", encoding="utf-8") as src:
            for line in src:
                row = json.loads(line)
                key = (row["id"], row["version"])
                if key not in legacy:
                    continue
                ref = reference_flow(row)
                if key in found or legacy[key] != ref[0]:
                    raise ValueError(f"Ambiguous legacy flow binding for process {key}")
                found[key] = ref
    return found


def cached_label(cache: dict[Key, tuple[str, str]], key: Key, source: str) -> str | None:
    if key not in cache:
        return None
    original, translation = cache[key]
    if original != source:
        raise ValueError(f"Changed source text for cached flow {key}")
    return translation


def paired_labels(
    processes: list[dict[str, Any]],
    cache: dict[Key, dict[str, str]],
    bindings: dict[Key, Key],
) -> dict[Key, str]:
    labels: dict[Key, str] = {}
    for row in sorted(processes, key=lambda r: (r["id"], r["version"])):
        key = (row["id"], row["version"])
        ref = reference_flow(row)
        if bindings.get(key) != ref:
            raise ValueError(f"Missing or stale cached flow binding for process {key}")
        labels.setdefault(ref, cache[key]["f_baseName"])
    return labels
