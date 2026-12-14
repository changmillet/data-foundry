"""Offline evidence for the versioned BAFU semantic sample."""
from __future__ import annotations

from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any


def digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def assembly_digest(folder: Path) -> str:
    # Ignore gzip metadata, but include record order and the full unabridged documents.
    hashes = {}
    for table in ("processes", "flows", "sources", "flowproperties", "unitgroups"):
        with gzip.open(folder / f"{table}_zh.jsonl.gz") as stream:
            hashes[table] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest(hashes)


def identity(item: dict[str, Any]) -> tuple[str, str, str]:
    fields = item["kind"], item["id"], item["version"]
    if not all(isinstance(f, str) and f and f.strip() == f for f in fields):
        raise ValueError("Review requires kind, ID and version")
    return fields


def check_replies(cards: list[dict[str, Any]], reviews: list[dict[str, Any]]) -> None:
    expected = {identity(c) for c in cards}
    if not cards or len(expected) != len(cards) or not isinstance(reviews, list) or len(reviews) != len(cards):
        raise ValueError("Missing or duplicate semantic review")
    for row in reviews:
        if not isinstance(row, dict) or identity(row) not in expected:
            raise ValueError("Unexpected or repeated review revision")
        expected.remove(identity(row))
        if row.get("verdict") not in ("PASS", "MINOR_POLISH", "DEFECT"):
            raise ValueError("Invalid semantic verdict")
        for field in ("naturalness", "accuracy"):
            score = row.get(field)
            if type(score) not in (int, float) or not 1 <= score <= 5:
                raise ValueError(f"Invalid {field} score")


def summarize(cards: list[dict[str, Any]], reviews: list[dict[str, Any]], assembly: str) -> dict[str, Any]:
    check_replies(cards, reviews)
    ordered = sorted(reviews, key=identity)
    verdicts = Counter(r["verdict"] for r in ordered)
    return {
        "assembly_sha256": assembly,
        "sample_sha256": digest(cards),
        "reviews_sha256": digest(ordered),
        "sample_size": len(cards),
        "reviewed_count": len(ordered),
        "verdict_counts": dict(verdicts),
        "avg_naturalness_1_to_5": round(sum(r["naturalness"] for r in ordered) / len(ordered), 3),
        "avg_accuracy_1_to_5": round(sum(r["accuracy"] for r in ordered) / len(ordered), 3),
        "defect_count": verdicts["DEFECT"],
    }


def verified_summary(report: dict[str, Any], cards: list[dict[str, Any]], assembly: str) -> dict[str, Any]:
    if not report:
        return {"evidence": "MISSING"}
    try:
        current = summarize(cards, report["reviews"], assembly)
    except (KeyError, ValueError, TypeError):
        return {"evidence": "UNVERIFIED"}
    if any(report.get(k) != v for k, v in current.items()):
        return {"evidence": "UNVERIFIED"}
    return {"evidence": "MATCHED", **current}
