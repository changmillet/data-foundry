#!/usr/bin/env python3
"""Stage A1: Read-only live catalog check, full USLCI snapshot, public closure,
public lciamethods, provenance audit (post-2026-06-29), and cross-account flow index.

Strictly read-only (BEGIN TRANSACTION READ ONLY + SHOW transaction_read_only = 'on',
workers <= 3). Asserts PASS_ZERO_USLCI_MUTATIONS between start and end audit anchors.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import random
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


def _iter_refs(obj: Any) -> list[tuple[str, str, str]]:
    """Collect (@type, @refObjectId, @version) tuples from any TIDAS JSON."""
    out: list[tuple[str, str, str]] = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            rid = cur.get("@refObjectId")
            if isinstance(rid, str) and rid.strip():
                rtype = str(cur.get("@type") or "").strip().lower()
                ver = str(cur.get("@version") or "").strip()
                out.append((rtype, rid.strip(), ver))
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return out


REF_TYPE_TO_TABLE = {
    "process data set": "processes",
    "flow data set": "flows",
    "source data set": "sources",
    "contact data set": "contacts",
    "flow property data set": "flowproperties",
    "unit group data set": "unitgroups",
    "lcia method data set": "lciamethods",
    "life cycle model data set": "lifecyclemodels",
}


def keyset_export_owner_table(
    pool: Any,
    table: str,
    owner_uid: str,
    out_path: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Export all rows for owner_uid (all state_codes) with md5, modified_at, rv, derivatives."""
    cnt_rows = pool.query(
        f"SELECT count(*)::bigint FROM public.{table} WHERE user_id = %s::uuid",
        (owner_uid,),
    )
    expected = int(cnt_rows[0][0])

    # Discover derivative columns and their data types on this table
    col_rows = pool.query(
        """
        SELECT column_name::text, data_type::text
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        """,
        (table,),
    )
    cols = {r[0]: r[1] for r in col_rows}
    has_rv = "rule_verification" in cols
    has_ext = "extracted_md" in cols
    has_emb = "embedding_ft" in cols
    has_stxt = "search_text" in cols
    stxt_expr = (
        "(search_text IS NOT NULL AND cardinality(search_text) > 0)"
        if cols.get("search_text") == "ARRAY"
        else "(search_text IS NOT NULL AND length(search_text::text) > 0)"
    )

    if out_path.is_file() and not force:
        n = 0
        with gzip.open(out_path, "rt", encoding="utf-8") as fh:
            for _ in fh:
                n += 1
        if n == expected:
            return {"table": table, "rows": n, "cached": True}

    sel_parts = [
        "id::text",
        "btrim(version::text) AS version",
        "state_code::int",
        "user_id::text",
        "modified_at::text",
        "md5(json_ordered::text) AS json_ordered_md5",
        "(json::jsonb = json_ordered::jsonb) AS json_eq_ordered",
        "rule_verification" if has_rv else "NULL::boolean AS rule_verification",
        "(extracted_md IS NOT NULL AND length(extracted_md) > 0)" if has_ext else "NULL::boolean",
        "(embedding_ft IS NOT NULL)" if has_emb else "NULL::boolean",
        stxt_expr if has_stxt else "NULL::boolean",
        "json_ordered::text",
    ]
    sel_sql = ", ".join(sel_parts)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    last_id = ""
    last_ver = ""
    written = 0
    with gzip.open(tmp_path, "wt", encoding="utf-8") as fh:
        while True:
            rows = pool.query(
                f"""
                SELECT {sel_sql}
                FROM public.{table}
                WHERE user_id = %s::uuid
                  AND (id::text, btrim(version::text)) > (%s, %s)
                ORDER BY id::text, btrim(version::text)
                LIMIT 250
                """,
                (owner_uid, last_id, last_ver),
            )
            if not rows:
                break
            for r in rows:
                (
                    rid,
                    ver,
                    sc,
                    uid,
                    mod_at,
                    md5_hex,
                    eq_ord,
                    rv,
                    has_md,
                    has_e,
                    has_s,
                    jtxt,
                ) = r
                rec = {
                    "id": rid,
                    "version": ver,
                    "state_code": int(sc),
                    "user_id": uid,
                    "modified_at": mod_at,
                    "json_ordered_md5": md5_hex,
                    "json_eq_ordered": bool(eq_ord) if eq_ord is not None else None,
                    "rule_verification": rv,
                    "has_extracted_md": has_md,
                    "has_embedding_ft": has_e,
                    "has_search_text": has_s,
                    "json_ordered": json.loads(jtxt) if jtxt else None,
                }
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written += 1
                last_id, last_ver = rid, ver
    tmp_path.replace(out_path)
    if written != expected:
        raise RuntimeError(f"Row count mismatch for {table}: expected {expected}, wrote {written}")
    return {"table": table, "rows": written, "cached": False}


def fetch_catalog_and_health(pool: Any, owner_uid: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    # 1. Counts by table & state_code
    counts: dict[str, dict[str, int]] = {}
    for tbl in _common.ALL_DATASET_TABLES:
        rows = pool.query(
            f"SELECT state_code::int, count(*)::bigint FROM public.{tbl} WHERE user_id = %s::uuid GROUP BY 1 ORDER BY 1",
            (owner_uid,),
        )
        counts[tbl] = {str(r[0]): int(r[1]) for r in rows}
    out["owner_counts_by_state"] = counts

    # 2. Live pg_trigger states on dataset tables
    trig_rows = pool.query(
        """
        SELECT c.relname::text, t.tgname::text, t.tgenabled::text, p.proname::text
        FROM pg_trigger t
        JOIN pg_class c ON t.tgrelid = c.oid
        JOIN pg_namespace n ON c.relnamespace = n.oid
        JOIN pg_proc p ON t.tgfoid = p.oid
        WHERE n.nspname = 'public'
          AND NOT t.tgisinternal
          AND c.relname = ANY(%s)
        ORDER BY c.relname, t.tgname
        """,
        (list(_common.ALL_DATASET_TABLES),),
    )
    out["triggers"] = [
        {"table": r[0], "trigger": r[1], "tgenabled": r[2], "function": r[3]}
        for r in trig_rows
    ]

    # 3. Active fences in util.dataset_flow_identity_scopes
    try:
        fence_rows = pool.query(
            """
            SELECT status::text, count(*)::bigint
            FROM util.dataset_flow_identity_scopes
            GROUP BY 1 ORDER BY 1
            """
        )
        out["fences"] = {str(r[0]): int(r[1]) for r in fence_rows}
    except Exception as exc:
        out["fences_error"] = str(exc)

    # 4. pgmq queues
    queues: dict[str, Any] = {}
    for q in ("q_dataset_extraction_jobs", "q_embedding_jobs"):
        try:
            qr = pool.query(f"SELECT count(*)::bigint FROM pgmq.{q}")
            queues[q] = int(qr[0][0])
        except Exception as exc:
            queues[q] = f"error: {exc}"
    out["pgmq_queues"] = queues

    # 5. Derivative coverage for USLCI owner st=0
    deriv: dict[str, Any] = {}
    for tbl in _common.DATASET_TABLES:
        col_rows = pool.query(
            "SELECT column_name::text, data_type::text FROM information_schema.columns WHERE table_schema='public' AND table_name=%s",
            (tbl,),
        )
        cols = {r[0]: r[1] for r in col_rows}
        d: dict[str, Any] = {}
        for c in ("extracted_md", "embedding_ft", "search_text", "rule_verification"):
            if c not in cols:
                continue
            if c == "rule_verification":
                r = pool.query(
                    f"SELECT count(*) FILTER (WHERE rule_verification IS TRUE), count(*) FILTER (WHERE rule_verification IS FALSE), count(*) FILTER (WHERE rule_verification IS NULL) FROM public.{tbl} WHERE user_id=%s::uuid AND state_code=0",
                    (owner_uid,),
                )
                d[c] = {"true": int(r[0][0]), "false": int(r[0][1]), "null": int(r[0][2])}
            elif c == "embedding_ft":
                r = pool.query(
                    f"SELECT count(*) FILTER (WHERE embedding_ft IS NOT NULL), count(*) FILTER (WHERE embedding_ft IS NULL) FROM public.{tbl} WHERE user_id=%s::uuid AND state_code=0",
                    (owner_uid,),
                )
                d[c] = {"present": int(r[0][0]), "missing": int(r[0][1])}
            elif cols[c] == "ARRAY":
                r = pool.query(
                    f"SELECT count(*) FILTER (WHERE {c} IS NOT NULL AND cardinality({c})>0), count(*) FILTER (WHERE {c} IS NULL OR cardinality({c})=0) FROM public.{tbl} WHERE user_id=%s::uuid AND state_code=0",
                    (owner_uid,),
                )
                d[c] = {"present": int(r[0][0]), "missing": int(r[0][1])}
            else:
                r = pool.query(
                    f"SELECT count(*) FILTER (WHERE {c} IS NOT NULL AND length({c}::text)>0), count(*) FILTER (WHERE {c} IS NULL OR length({c}::text)=0) FROM public.{tbl} WHERE user_id=%s::uuid AND state_code=0",
                    (owner_uid,),
                )
                d[c] = {"present": int(r[0][0]), "missing": int(r[0][1])}
        deriv[tbl] = d
    out["derivative_coverage_st0"] = deriv
    return out


def fetch_post_import_provenance(pool: Any, owner_uid: str) -> dict[str, Any]:
    """Audit all rows modified after USLCI initial import cutoff (2026-06-29T08:00Z)."""
    cutoff = _common.USLCI_BASELINE_IMPORT_CUTOFF_UTC
    modified_rows: dict[str, list[dict[str, Any]]] = {}
    for tbl in _common.DATASET_TABLES:
        rows = pool.query(
            f"""
            SELECT id::text, btrim(version::text), state_code::int, modified_at::text,
                   md5(json_ordered::text)
            FROM public.{tbl}
            WHERE user_id = %s::uuid AND modified_at > %s::timestamptz
            ORDER BY modified_at, id::text
            """,
            (owner_uid, cutoff),
        )
        modified_rows[tbl] = [
            {
                "id": r[0],
                "version": r[1],
                "state_code": int(r[2]),
                "modified_at": r[3],
                "md5": r[4],
            }
            for r in rows
        ]

    # Audit log entries targeting any USLCI-owned dataset ID after cutoff
    audit_by_table: dict[str, list[dict[str, Any]]] = {}
    for tbl in _common.DATASET_TABLES:
        ids = list({x["id"] for x in modified_rows[tbl]})
        if not ids:
            audit_by_table[tbl] = []
            continue
        arows = pool.query(
            """
            SELECT id::bigint, created_at::text, command::text, actor_user_id::text,
                   target_id::text, target_version::text,
                   CASE WHEN payload IS NOT NULL THEN jsonb_object_keys_or_null ELSE NULL END
            FROM (
              SELECT id, created_at, command, actor_user_id, target_id, target_version, payload,
                     (SELECT string_agg(k, ',') FROM jsonb_object_keys(payload::jsonb) k) AS jsonb_object_keys_or_null
              FROM private.command_audit_log
              WHERE target_table = %s AND target_id = ANY(%s) AND created_at > %s::timestamptz
            ) sub
            ORDER BY id
            """,
            (tbl, ids, cutoff),
        )
        audit_by_table[tbl] = [
            {
                "audit_id": int(r[0]),
                "created_at": r[1],
                "command": r[2],
                "actor_user_id": r[3],
                "target_id": r[4],
                "target_version": r[5],
                "payload_keys": r[6],
            }
            for r in arows
        ]

    # Also summarize audit commands by actor = owner_uid after cutoff
    actor_summary = pool.query(
        """
        SELECT command::text, target_table::text, count(*)::bigint,
               min(created_at)::text, max(created_at)::text
        FROM private.command_audit_log
        WHERE actor_user_id = %s::uuid AND created_at > %s::timestamptz
        GROUP BY 1, 2 ORDER BY 3 DESC
        """,
        (owner_uid, cutoff),
    )
    return {
        "cutoff_utc": cutoff,
        "post_cutoff_modified_counts": {k: len(v) for k, v in modified_rows.items()},
        "post_cutoff_modified_rows": modified_rows,
        "matching_audit_logs": audit_by_table,
        "owner_actor_post_cutoff_commands": [
            {
                "command": r[0],
                "target_table": r[1],
                "count": int(r[2]),
                "first": r[3],
                "last": r[4],
            }
            for r in actor_summary
        ],
    }


def export_referenced_closure(
    pool: Any,
    snap_dir: Path,
    owner_uid: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Scan owner snapshot JSONs for @refObjectId, fetch referenced non-owner / st=100 rows."""
    owned_keys: dict[str, set[tuple[str, str]]] = defaultdict(set)
    refs_by_table: dict[str, set[tuple[str, str]]] = defaultdict(set)

    for tbl in _common.DATASET_TABLES:
        p = snap_dir / f"uslci_{tbl}.jsonl.gz"
        if not p.is_file():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                owned_keys[tbl].add((rec["id"], rec["version"]))
                for rtype, rid, ver in _iter_refs(rec["json_ordered"]):
                    t = REF_TYPE_TO_TABLE.get(rtype)
                    if t:
                        refs_by_table[t].add((rid, ver))

    # Iteratively expand referenced support closure (2 hops: processes -> flows -> fp -> ug, sources, contacts)
    closure_summary: dict[str, Any] = {}
    fetched_keys: dict[str, set[tuple[str, str]]] = defaultdict(set)

    for hop in range(3):
        new_any = False
        for tbl in _common.DATASET_TABLES:
            needed_ids = sorted(
                {
                    rid
                    for (rid, ver) in refs_by_table.get(tbl, set())
                    if (rid, ver) not in owned_keys[tbl] and (rid, ver) not in fetched_keys[tbl]
                }
            )
            if not needed_ids:
                continue
            out_path = snap_dir / f"ref_closure_{tbl}.jsonl.gz"
            if hop == 0 and out_path.is_file() and not force:
                # Read existing cached closure to populate fetched_keys & refs
                with gzip.open(out_path, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        rec = json.loads(line)
                        fetched_keys[tbl].add((rec["id"], rec["version"]))
                        for rtype, rid, ver in _iter_refs(rec["json_ordered"]):
                            t = REF_TYPE_TO_TABLE.get(rtype)
                            if t:
                                refs_by_table[t].add((rid, ver))
                closure_summary[tbl] = {"rows": len(fetched_keys[tbl]), "cached": True}
                continue

            # Fetch in chunks of 300 UUIDs (all versions of referenced UUIDs)
            rows_fetched: list[dict[str, Any]] = []
            if out_path.is_file() and hop > 0:
                with gzip.open(out_path, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        rows_fetched.append(json.loads(line))
            existing_pairs = {(r["id"], r["version"]) for r in rows_fetched}
            for i in range(0, len(needed_ids), 300):
                chunk = needed_ids[i : i + 300]
                qrows = pool.query(
                    f"""
                    SELECT id::text, btrim(version::text), state_code::int, user_id::text,
                           modified_at::text, md5(json_ordered::text), json_ordered::text
                    FROM public.{tbl}
                    WHERE id::text = ANY(%s)
                    ORDER BY id::text, btrim(version::text)
                    """,
                    (chunk,),
                )
                for r in qrows:
                    pair = (r[0], r[1])
                    if pair in existing_pairs:
                        continue
                    existing_pairs.add(pair)
                    obj = json.loads(r[6]) if r[6] else None
                    rec = {
                        "id": r[0],
                        "version": r[1],
                        "state_code": int(r[2]),
                        "user_id": r[3],
                        "modified_at": r[4],
                        "json_ordered_md5": r[5],
                        "json_ordered": obj,
                    }
                    rows_fetched.append(rec)
                    fetched_keys[tbl].add(pair)
                    new_any = True
                    for rtype, rid, ver in _iter_refs(obj):
                        t = REF_TYPE_TO_TABLE.get(rtype)
                        if t:
                            refs_by_table[t].add((rid, ver))
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                for rec in rows_fetched:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            tmp.replace(out_path)
            closure_summary[tbl] = {"rows": len(rows_fetched), "cached": False}
        if not new_any:
            break
    return closure_summary


def export_public_lciamethods(pool: Any, snap_dir: Path, *, force: bool = False) -> dict[str, Any]:
    out_path = snap_dir / "public_lciamethods_st100.jsonl.gz"
    cnt = int(pool.query("SELECT count(*)::bigint FROM public.lciamethods WHERE state_code=100")[0][0])
    if out_path.is_file() and not force:
        n = sum(1 for _ in gzip.open(out_path, "rt", encoding="utf-8"))
        if n == cnt:
            return {"rows": n, "cached": True}
    rows = pool.query(
        """
        SELECT id::text, btrim(version::text), state_code::int, user_id::text,
               modified_at::text, json_ordered::text
        FROM public.lciamethods
        WHERE state_code = 100
        ORDER BY id::text, btrim(version::text)
        """
    )
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(
                json.dumps(
                    {
                        "id": r[0],
                        "version": r[1],
                        "state_code": int(r[2]),
                        "user_id": r[3],
                        "modified_at": r[4],
                        "json_ordered": json.loads(r[5]) if r[5] else None,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    tmp.replace(out_path)
    return {"rows": len(rows), "cached": False}


def export_flow_catalog_indexes(
    pool: Any,
    snap_dir: Path,
    owner_uid: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Export lightweight metadata of:
    1. Public st=100 flows (for D3 canonical candidate rematching).
    2. Other-owner st=0 flows (for A8 cross-account duplicate analysis).
    """
    summary: dict[str, Any] = {}
    for label, where_sql, params in (
        ("public_st100_flows_meta", "state_code = 100", ()),
        ("other_owner_st0_flows_meta", "state_code = 0 AND user_id != %s::uuid", (owner_uid,)),
    ):
        out_path = snap_dir / f"{label}.jsonl.gz"
        cnt = int(pool.query(f"SELECT count(*)::bigint FROM public.flows WHERE {where_sql}", params)[0][0])
        if out_path.is_file() and not force:
            n = sum(1 for _ in gzip.open(out_path, "rt", encoding="utf-8"))
            if n == cnt:
                summary[label] = {"rows": n, "cached": True}
                continue
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        last_id, last_ver = "", ""
        written = 0
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            while True:
                rows = pool.query(
                    f"""
                    SELECT id::text, btrim(version::text), user_id::text, state_code::int,
                           json::jsonb#>>'{{flowDataSet,modellingAndValidation,LCIMethod,typeOfDataSet}}' AS ftype,
                           json::jsonb#> '{{flowDataSet,flowInformation,dataSetInformation,name,baseName}}' AS base_name,
                           json::jsonb#>>'{{flowDataSet,flowInformation,dataSetInformation,CASNumber}}' AS cas,
                           json::jsonb#> '{{flowDataSet,flowInformation,dataSetInformation,classificationInformation}}' AS cls,
                           json::jsonb#> '{{flowDataSet,flowInformation,quantitativeReference}}' AS qref,
                           json::jsonb#> '{{flowDataSet,flowProperties,flowProperty}}' AS fps
                    FROM public.flows
                    WHERE {where_sql}
                      AND (id::text, btrim(version::text)) > (%s, %s)
                    ORDER BY id::text, btrim(version::text)
                    LIMIT 2000
                    """,
                    params + (last_id, last_ver),
                )
                if not rows:
                    break
                for r in rows:
                    fh.write(
                        json.dumps(
                            {
                                "id": r[0],
                                "version": r[1],
                                "user_id": r[2],
                                "state_code": int(r[3]),
                                "flow_type": r[4],
                                "base_name": r[5],
                                "cas": r[6],
                                "classification": r[7],
                                "qref": r[8],
                                "flow_properties": r[9],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    written += 1
                    last_id, last_ver = r[0], r[1]
        tmp.replace(out_path)
        summary[label] = {"rows": written, "cached": False}
    return summary


def spot_verify_md5(pool: Any, snap_dir: Path, owner_uid: str) -> dict[str, Any]:
    """Randomly re-read 30 processes and 30 flows from live DB and verify exact MD5 match."""
    rng = random.Random(20261205)
    out: dict[str, Any] = {}
    for tbl in ("processes", "flows"):
        rows: list[tuple[str, str, str]] = []
        with gzip.open(snap_dir / f"uslci_{tbl}.jsonl.gz", "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                rows.append((r["id"], r["version"], r["json_ordered_md5"]))
        sample = rng.sample(rows, min(30, len(rows)))
        ids = [s[0] for s in sample]
        live = {
            (r[0], r[1]): r[2]
            for r in pool.query(
                f"SELECT id::text, btrim(version::text), md5(json_ordered::text) FROM public.{tbl} WHERE user_id=%s::uuid AND id::text = ANY(%s)",
                (owner_uid, ids),
            )
        }
        mismatches = [
            {"id": sid, "version": ver, "snap": smd5, "live": live.get((sid, ver))}
            for sid, ver, smd5 in sample
            if live.get((sid, ver)) != smd5
        ]
        out[tbl] = {"sampled": len(sample), "mismatches": len(mismatches), "details": mismatches}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner-user-id", default=None)
    ap.add_argument("--force-snapshot", action="store_true")
    ap.add_argument("--stage-tag", default="stage_a_03")
    args = ap.parse_args()

    owner_uid = _common.resolve_owner_user_id(args.owner_user_id)
    ws = _common.resolve_workspace_dir()
    snap_dir = ws / f"snapshot_{args.stage_tag}"
    snap_dir.mkdir(parents=True, exist_ok=True)

    pool, _ = _common.open_readonly_pool(workers=3, statement_timeout_ms=180_000)
    proof_before = _common.collect_readonly_proof(pool)
    print(f"[A1] Read-only proof before: tx_ro={proof_before['transaction_read_only']} max_audit={proof_before['max_command_audit_log_id']}", flush=True)

    catalog = fetch_catalog_and_health(pool, owner_uid)
    _common.write_json_atomic(ws / f"{args.stage_tag}_catalog_check.json", catalog)
    print(f"[A1] Catalog counts: {catalog['owner_counts_by_state']}", flush=True)

    owner_export: dict[str, Any] = {}
    for tbl in _common.ALL_DATASET_TABLES:
        res = keyset_export_owner_table(
            pool, tbl, owner_uid, snap_dir / f"uslci_{tbl}.jsonl.gz", force=args.force_snapshot
        )
        owner_export[tbl] = res
        print(f"[A1] Exported {tbl}: {res}", flush=True)

    closure = export_referenced_closure(pool, snap_dir, owner_uid, force=args.force_snapshot)
    print(f"[A1] Reference closure: {closure}", flush=True)

    lcia = export_public_lciamethods(pool, snap_dir, force=args.force_snapshot)
    print(f"[A1] Public lciamethods: {lcia}", flush=True)

    provenance = fetch_post_import_provenance(pool, owner_uid)
    _common.write_json_atomic(ws / f"{args.stage_tag}_provenance.json", provenance)
    print(f"[A1] Post-cutoff modified: {provenance['post_cutoff_modified_counts']}", flush=True)

    flow_meta = export_flow_catalog_indexes(pool, snap_dir, owner_uid, force=args.force_snapshot)
    print(f"[A1] Flow catalog indexes: {flow_meta}", flush=True)

    md5_check = spot_verify_md5(pool, snap_dir, owner_uid)
    print(f"[A1] Spot MD5 verification: {md5_check}", flush=True)

    proof_after = _common.collect_readonly_proof(pool)
    zero_mut = _common.verify_zero_uslci_mutations(
        pool,
        before_audit_id=proof_before["max_command_audit_log_id"],
        after_audit_id=proof_after["max_command_audit_log_id"],
        owner_uid=owner_uid,
    )
    print(f"[A1] Zero-mutation proof: {zero_mut['status']} (global delta={zero_mut['global_audit_delta']})", flush=True)
    if zero_mut["status"] != "PASS_ZERO_USLCI_MUTATIONS":
        raise RuntimeError(f"Unexpected USLCI mutation during read-only snapshot: {zero_mut}")

    manifest = {
        "stage_tag": args.stage_tag,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "owner_user_id": owner_uid,
        "proof_before": proof_before,
        "proof_after": proof_after,
        "zero_mutation_audit": zero_mut,
        "owner_export": owner_export,
        "reference_closure": closure,
        "public_lciamethods": lcia,
        "flow_catalog_indexes": flow_meta,
        "spot_md5_verification": md5_check,
    }
    _common.write_json_atomic(ws / f"{args.stage_tag}_snapshot_manifest.json", manifest)
    print(f"[A1] DONE -> {ws / f'{args.stage_tag}_snapshot_manifest.json'}", flush=True)


if __name__ == "__main__":
    main()
