"""Prepare or compare BAFU localization review inputs offline. Never execute changes."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

from decision_evidence import check_correspondence, digest, entity_row, write_pending

TABLES = ("unitgroups", "flowproperties", "sources", "flows", "processes")
READ_ONLY = {
    "a6db11f5-1cb4-579a-b503-bd17c361b8c2",
    "16938856-0a35-5654-8aff-56c17e61da4d",
    "82bc2e49-63fc-500f-b52f-69867cd8c91a",
}


def identity(row: dict[str, Any]) -> tuple[str, str]:
    uid, version = row["id"], row["version"]
    if not uid or not version or uid.lower() in READ_ONLY:
        raise ValueError("Unexpected or protected localization identity")
    return uid, version


def proposals(root: Path) -> list[dict[str, str]]:
    report = json.loads((root / "qa/p3_verification_report.json").read_bytes())
    if report.get("total_gate_failures") != 0:
        raise ValueError("Localization checks failed or missing")
    hashes = {}
    result = []
    for table in TABLES:
        source = {}
        with gzip.open(root / f"snapshot/bafu_{table}.jsonl.gz") as stream:
            for raw in stream:
                row = json.loads(raw)
                key = identity(row)
                if key in source:
                    raise ValueError("Duplicate source identity")
                source[key] = digest(row["json_ordered"])
        expected = report["tables"][table]["rows"]
        if not source or len(source) != expected:
            raise ValueError(f"Source count mismatch for {table}")
        fingerprint = hashlib.sha256()
        with gzip.open(root / f"assembled/{table}_zh.jsonl.gz") as stream:
            for number, raw in enumerate(stream, 1):
                fingerprint.update(raw)
                row = json.loads(raw)
                before = source.pop(identity(row), None)
                if before is None:
                    raise ValueError("Unmatched or repeated localization target")
                result.append(entity_row(f"ZH-{table.upper()}-{number:05d}", table, row, before))
        if source:
            raise ValueError("Incomplete localization assembly")
        hashes[table] = fingerprint.hexdigest()
    if len(result) != report.get("total_records") or digest(hashes) != report.get("assembly_sha256"):
        raise ValueError("Stale or unbound assembly report. Re-run offline P3 verification.")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="Local zh_localization directory")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--check", action="store_true", help="Compare review inputs only")
    args = parser.parse_args()
    rows = proposals(args.workspace)
    if args.check:
        check_correspondence(args.manifest, rows)
        print(f"Input correspondence only for {len(rows)} rows. No approval or execution.")
    else:
        write_pending(args.manifest, rows)
        print(f"Prepared {len(rows)} pending rows. No approval or execution.")


if __name__ == "__main__":
    main()
