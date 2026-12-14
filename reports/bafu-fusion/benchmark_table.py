"""Shared reader for the identity-bearing P1 benchmark CSV."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
from uuid import UUID


def load_benchmark(directory: Path) -> tuple[dict[str, dict[str, str]], int]:
    """Count every workbook row, but never collapse two claims on a process."""
    data = (directory / "benchmark-bafu2025-lcia.csv").read_bytes()
    rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    if not {"xlsx_row_index", "process_uuid", "match_method", "match_ambiguous_count"}.issubset(rows.fieldnames or []):
        raise ValueError("Missing benchmark identity columns")
    seen = set()
    matched = {}
    for row in rows:
        if None in row or None in row.values():
            raise ValueError("Malformed benchmark row")
        index = int(row["xlsx_row_index"])
        if index < 3 or index in seen:
            raise ValueError(f"Invalid or duplicate workbook row {index}")
        seen.add(index)
        raw = row["process_uuid"].strip()
        if not raw:
            continue
        uid = str(UUID(raw))
        if uid in matched:
            raise ValueError(f"Duplicate benchmark process {uid}")
        if (row["match_ambiguous_count"] != "1" or not row["match_method"].strip()
                or "ambiguous" in row["match_method"] or row["match_method"] == "unmatched"):
            raise ValueError(f"Unresolved benchmark identity at row {index}")
        matched[uid] = row
    if not matched:
        raise ValueError("No matched benchmark rows")

    # Standalone analysis can also consume a frozen CSV without a P1 receipt.
    # If a receipt is present it must refer to precisely these bytes and counts.
    path = directory / "benchmark-bafu2025-match-report.json"
    if path.is_file():
        report = json.loads(path.read_text(encoding="utf-8"))
        checks = {
            "output_csv_sha256": hashlib.sha256(data).hexdigest(),
            "total_xlsx_rows": len(seen),
            "matched_rows": len(matched),
            "unique_matched_uuids": len(matched),
            "unmatched_rows": len(seen) - len(matched),
        }
        if any(report.get(k) != v for k, v in checks.items()):
            raise ValueError("Benchmark CSV and P1 match report disagree")
    return matched, len(seen)
