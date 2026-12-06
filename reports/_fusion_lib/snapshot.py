"""Shared snapshot, JSONL/gzip, TIDAS reference traversal, and atomic file helpers."""

from __future__ import annotations

from collections.abc import Iterator
import gzip
import hashlib
import json
import os
from pathlib import Path
from typing import Any

REF_TYPE_TO_TABLE: dict[str, str] = {
    "process data set": "processes",
    "flow data set": "flows",
    "source data set": "sources",
    "contact data set": "contacts",
    "flow property data set": "flowproperties",
    "unit group data set": "unitgroups",
    "lcia method data set": "lciamethods",
    "life cycle model data set": "lifecyclemodels",
}


def ensure_list(value: Any) -> list[Any]:
    """Normalize a TIDAS single-or-list XML-JSON node to a Python list."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def get_lang_text(value: Any, lang: str = "en", *, fallback_any: bool = True) -> str:
    """Extract text for `lang` from a TIDAS multilingual node (`str`, `dict`, or `list`)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    target = lang.strip().lower()
    items = ensure_list(value)
    for item in items:
        if isinstance(item, dict) and str(item.get("@xml:lang") or "").strip().lower() == target:
            text = str(item.get("#text") or "").strip()
            if text:
                return text
    if fallback_any:
        for item in items:
            if isinstance(item, dict):
                text = str(item.get("#text") or "").strip()
                if text:
                    return text
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return ""


def load_jsonl_gz(path: Path, *, missing_ok: bool = True) -> list[dict[str, Any]]:
    """Load a `.jsonl.gz` snapshot file into a list of parsed JSON objects."""
    if not path.is_file():
        if missing_ok:
            return []
        raise FileNotFoundError(f"Snapshot file not found: {path}")
    out: list[dict[str, Any]] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                out.append(json.loads(stripped))
    return out


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Compute lowercase hexadecimal SHA-256 of a file using bounded streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def write_json_atomic(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> None:
    """Atomically write UTF-8 JSON with fsync and same-directory replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=indent, sort_keys=sort_keys)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def iter_tidas_refs(obj: Any) -> Iterator[tuple[str, str, str]]:
    """Yield `(ref_type_lower, ref_object_id_lower, version)` for every TIDAS reference node.

    Uses iterative pre-order traversal so deeply nested JSON documents cannot hit
    Python's recursion limit and output order is deterministic.
    """
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            rid = cur.get("@refObjectId")
            if isinstance(rid, str) and rid.strip():
                rtype = str(cur.get("@type") or "").strip().lower()
                ver = str(cur.get("@version") or "").strip()
                yield (rtype, rid.strip().lower(), ver)
            children = [v for v in cur.values() if isinstance(v, (dict, list))]
            for child in reversed(children):
                stack.append(child)
        elif isinstance(cur, list):
            for item in reversed(cur):
                if isinstance(item, (dict, list)):
                    stack.append(item)
