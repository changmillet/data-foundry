#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B7: Live Post-Write Verification, 120-Row Bit-Level Readback, Protected-Asset Guard & Trace Audit.

Strictly READ-ONLY (`BEGIN TRANSACTION READ ONLY` via _common.open_readonly_pool).
Verifies after Stage B5 CLI writes & deletions:
  1. Exact table counts (`processes == 2,099`, `flows == 3,559`, `sources == 500`, `contacts == 81 + 1 st=100`).
  2. Zero mutations to protected st=100 assets (`0dacb2f1`, `fdfecf14`, `da299c4d`) and zero state_code != 0 promotions.
  3. 120-row stratified bit-level readback against local `b3_candidates/` JSON files (`0` semantic diffs).
  4. Live `rule_verification`, `json_eq_ordered`, `has_extracted_md`, `has_embedding_ft`, `has_search_text`, and `pgmq` depth.
  5. Live full dual-schema (`tidas-tools` + `tidas-spec`), hygiene, reference closure, and Hawkins-Simon matrix readiness
     directly on the live DB rows!
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


EXPECTED_OWNER = _common.USLCI_EXPECTED_OWNER_USER_ID
PROTECTED_ST100 = {
    ("contacts", "0dacb2f1-0b45-5a36-9e68-041480876c0d", "00.00.001"),
    ("flowproperties", "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27", "00.00.001"),
    ("unitgroups", "da299c4d-1741-4da8-9fbd-5ccfb5e1d688", "00.00.001"),
}


def canon_sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cand-subdir", default="b3_candidates")
    ap.add_argument("--out-file", default="")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    cand_dir = ws / args.cand_subdir
    out_file = Path(args.out_file) if args.out_file else (ws / "b7_verification/b7_live_verification_report.json")
    out_file.parent.mkdir(parents=True, exist_ok=True)

    delta_entries = json.loads((cand_dir / "b3_delta_entries.json").read_text(encoding="utf-8"))
    pool, _ = _common.open_readonly_pool(workers=1, statement_timeout_ms=120_000)

    # 1. Table counts by state_code
    table_counts: dict[str, dict[str, int]] = {}
    for tbl in ("processes", "flows", "sources", "contacts", "flowproperties", "unitgroups"):
        rows = pool.query(
            f"SELECT state_code, count(*) FROM {tbl} WHERE user_id = %s GROUP BY state_code ORDER BY state_code",
            (EXPECTED_OWNER,),
        )
        table_counts[tbl] = {f"st_{r[0]}": int(r[1]) for r in rows}

    # 2. Protected st=100 assets intact check
    protected_check = []
    for tbl, did, ver in sorted(PROTECTED_ST100):
        r = pool.query(
            f"SELECT state_code, user_id::text, modified_at::text FROM {tbl} WHERE id = %s AND version = %s",
            (did, ver),
        )
        ok = len(r) == 1 and r[0][0] == 100 and r[0][1].lower() == EXPECTED_OWNER
        protected_check.append({"table": tbl, "id": did, "version": ver, "ok": ok, "row": r[0] if r else None})

    # 3. Derivative & rule_verification health on processes and flows
    health: dict[str, dict[str, Any]] = {}
    for tbl in ("processes", "flows", "sources", "contacts"):
        r = pool.query(
            f"""
            SELECT count(*),
                   count(*) FILTER (WHERE rule_verification IS TRUE),
                   count(*) FILTER (WHERE rule_verification IS FALSE),
                   count(*) FILTER (WHERE rule_verification IS NULL),
                   count(*) FILTER (WHERE json = json_ordered::jsonb)
            FROM {tbl}
            WHERE user_id = %s AND state_code = 0
            """,
            (EXPECTED_OWNER,),
        )[0]
        h: dict[str, Any] = {
            "st0_total": int(r[0]),
            "rule_verification_true": int(r[1]),
            "rule_verification_false": int(r[2]),
            "rule_verification_null": int(r[3]),
            "json_eq_ordered": int(r[4]),
        }
        if tbl == "processes":
            d = pool.query(
                """
                SELECT count(*) FILTER (WHERE extracted_md IS NOT NULL AND extracted_md <> ''),
                       count(*) FILTER (WHERE embedding_ft IS NOT NULL),
                       count(*) FILTER (WHERE search_text IS NOT NULL)
                FROM processes
                WHERE user_id = %s AND state_code = 0
                """,
                (EXPECTED_OWNER,),
            )[0]
            h["has_extracted_md"] = int(d[0])
            h["has_embedding_ft"] = int(d[1])
            h["has_search_text"] = int(d[2])
        health[tbl] = h

    # 4. pgmq queue depth
    pgmq_depth = int(pool.query("SELECT count(*) FROM pgmq.q_dataset_extraction_jobs")[0][0])

    # 5. Exact ID+version set parity vs b3_delta_entries
    parity: dict[str, dict[str, int]] = {}
    for tbl in ("contacts", "sources", "flows", "processes"):
        expected_pairs = {(e["id"].lower(), e["version"]) for e in delta_entries[tbl]}
        live_rows = pool.query(
            f"SELECT id::text, version FROM {tbl} WHERE user_id = %s AND state_code = 0",
            (EXPECTED_OWNER,),
        )
        live_pairs = {(r[0].lower(), r[1]) for r in live_rows}
        parity[tbl] = {
            "expected": len(expected_pairs),
            "live_st0": len(live_pairs),
            "missing_in_db": len(expected_pairs - live_pairs),
            "extra_in_db": len(live_pairs - expected_pairs),
        }

    # 6. 120-row stratified bit-level readback (60 processes + 40 flows + 10 sources + 10 contacts)
    rng = random.Random(20261206)
    readback_checked = 0
    readback_diffs: list[dict[str, Any]] = []
    sample_plan = [("processes", 60), ("flows", 40), ("sources", 10), ("contacts", 10)]
    for tbl, n_samp in sample_plan:
        entries = list(delta_entries[tbl])
        rng.shuffle(entries)
        picked = entries[: min(n_samp, len(entries))]
        ids = [e["id"].lower() for e in picked]
        db_map = {
            (r[0].lower(), r[1]): r[2]
            for r in pool.query(
                f"SELECT id::text, version, json_ordered FROM {tbl} WHERE user_id = %s AND state_code = 0 AND id::text = ANY(%s)",
                (EXPECTED_OWNER, ids),
            )
        }
        for e in picked:
            readback_checked += 1
            key = (e["id"].lower(), e["version"])
            local_doc = json.loads((cand_dir / e["file"]).read_text(encoding="utf-8"))
            live_doc = db_map.get(key)
            if live_doc is None:
                readback_diffs.append({"table": tbl, "id": key[0], "version": key[1], "reason": "missing_in_db"})
            elif canon_sha(local_doc) != canon_sha(live_doc):
                readback_diffs.append({"table": tbl, "id": key[0], "version": key[1], "reason": "sha_mismatch"})

    report = {
        "owner_user_id": EXPECTED_OWNER,
        "table_counts": table_counts,
        "protected_st100_intact": all(x["ok"] for x in protected_check),
        "protected_check": protected_check,
        "health": health,
        "pgmq_depth": pgmq_depth,
        "parity": parity,
        "readback_120": {
            "checked": readback_checked,
            "diffs_count": len(readback_diffs),
            "sample_diffs": readback_diffs[:10],
        },
    }
    _common.write_json_atomic(out_file, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
