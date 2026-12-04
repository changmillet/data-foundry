#!/usr/bin/env python3
"""P1.1 Read-only live catalog check for BAFU fusion quality analysis.

Checks:
1. information_schema table & column discovery across public, private, util.
2. Live pg_trigger states (tgenabled, function) on the 6 dataset tables.
3. private.command_audit_log max id (before & after).
4. BAFU row counts by state_code across the 6 dataset tables, plus modified_at
   distribution after 2026-07-25T05:30:00Z.
5. Active util.dataset_flow_identity_* fences and derivative/extraction queue
   counts related to BAFU (using only columns confirmed via information_schema).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _db import (  # noqa: E402
    BAFU_STATE_CODE,
    BAFU_USER_ID,
    BASELINE_DELIVERY_TS_UTC,
    DATASET_TABLES,
    collect_readonly_proof,
    open_readonly_pool,
    resolve_workspace_dir,
    write_json_atomic,
)


def main() -> int:
    ws_dir = resolve_workspace_dir()
    out_path = ws_dir / "p1_catalog_check.json"

    pool, _ = open_readonly_pool(workers=2, statement_timeout_ms=90_000)
    with pool:
        proof_before = collect_readonly_proof(pool)

        # 1. Discover tables & columns in public, private, util
        schema_rows = pool.query(
            """
            SELECT table_schema, table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema IN ('public', 'private', 'util')
            ORDER BY table_schema, table_name, ordinal_position
            """
        )
        schema_map: dict[str, dict[str, list[dict[str, str]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for sch, tbl, col, dtype in schema_rows:
            schema_map[str(sch)][str(tbl)].append(
                {"column": str(col), "data_type": str(dtype)}
            )

        dataset_columns = {
            t: [c["column"] for c in schema_map["public"].get(t, [])]
            for t in (*DATASET_TABLES, "lciamethods")
        }

        # 2. Live pg_trigger on the 6 dataset tables
        trig_rows = pool.query(
            """
            SELECT
                c.relname::text AS table_name,
                t.tgname::text AS trigger_name,
                t.tgenabled::text AS tgenabled,
                p.pronamespace::regnamespace::text || '.' || p.proname::text AS function_name,
                pg_get_triggerdef(t.oid)::text AS trigger_def
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal
              AND n.nspname = 'public'
              AND c.relname = ANY(%s::text[])
            ORDER BY c.relname, t.tgname
            """,
            (list(DATASET_TABLES),),
        )
        triggers_by_table: dict[str, list[dict[str, str]]] = defaultdict(list)
        disabled_or_replica_triggers: list[dict[str, str]] = []
        for tbl, tgname, tgenabled, fn_name, tgdef in trig_rows:
            entry = {
                "table": str(tbl),
                "trigger": str(tgname),
                "tgenabled": str(tgenabled),
                "function": str(fn_name),
                "definition": str(tgdef),
            }
            triggers_by_table[str(tbl)].append(entry)
            if str(tgenabled) != "O":
                disabled_or_replica_triggers.append(entry)

        # 3. BAFU row counts by state_code & post-2026-07-25 modified_at distribution
        bafu_counts: dict[str, Any] = {}
        post_baseline_modifications: dict[str, Any] = {}
        public_counts: dict[str, int] = {}

        for tbl in DATASET_TABLES:
            cols = set(dataset_columns.get(tbl, []))
            if "user_id" not in cols or "state_code" not in cols:
                bafu_counts[tbl] = {"error": "missing user_id or state_code"}
                continue

            rows = pool.query(
                f"""
                SELECT state_code, COUNT(*)::bigint,
                       MIN(modified_at)::text, MAX(modified_at)::text
                FROM public.{tbl}
                WHERE user_id = %s::uuid
                GROUP BY state_code
                ORDER BY state_code
                """,
                (BAFU_USER_ID,),
            )
            bafu_counts[tbl] = [
                {
                    "state_code": int(sc) if sc is not None else None,
                    "count": int(cnt),
                    "min_modified_at": min_m,
                    "max_modified_at": max_m,
                }
                for sc, cnt, min_m, max_m in rows
            ]

            pub_cnt = pool.query(
                f"SELECT COUNT(*)::bigint FROM public.{tbl} WHERE state_code = 100"
            )[0][0]
            public_counts[tbl] = int(pub_cnt)

            if "modified_at" in cols:
                post_rows = pool.query(
                    f"""
                    SELECT date_trunc('day', modified_at AT TIME ZONE 'UTC')::date::text AS mod_day,
                           COUNT(*)::bigint
                    FROM public.{tbl}
                    WHERE user_id = %s::uuid
                      AND state_code = %s
                      AND modified_at > %s::timestamptz
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC),
                )
                post_baseline_modifications[tbl] = {
                    "total_modified_after_baseline": sum(int(c) for _, c in post_rows),
                    "by_utc_day": [
                        {"utc_day": d, "count": int(c)} for d, c in post_rows
                    ],
                }

        # 3b. Quick BAFU process exchange count check (SQL-side sum of exchange array lengths)
        ex_count_row = pool.query(
            """
            SELECT
                COUNT(*)::bigint AS proc_count,
                COALESCE(SUM(
                    CASE jsonb_typeof(json->'processDataSet'->'exchanges'->'exchange')
                        WHEN 'array' THEN jsonb_array_length(json->'processDataSet'->'exchanges'->'exchange')
                        WHEN 'object' THEN 1
                        ELSE 0
                    END
                ), 0)::bigint AS total_exchanges,
                COUNT(*) FILTER (WHERE extracted_md IS NULL OR btrim(extracted_md) = '')::bigint AS missing_extracted_md,
                COUNT(*) FILTER (WHERE embedding_ft IS NULL)::bigint AS missing_embedding_ft,
                COUNT(*) FILTER (WHERE json_ordered IS NULL)::bigint AS missing_json_ordered,
                COUNT(*) FILTER (WHERE json_ordered IS NOT NULL AND json_ordered::jsonb IS DISTINCT FROM json)::bigint AS json_sync_mismatch,
                COUNT(*) FILTER (WHERE rule_verification IS TRUE)::bigint AS rule_verification_true,
                COUNT(*) FILTER (WHERE rule_verification IS FALSE)::bigint AS rule_verification_false,
                COUNT(*) FILTER (WHERE rule_verification IS NULL)::bigint AS rule_verification_null
            FROM public.processes
            WHERE user_id = %s::uuid AND state_code = %s
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE),
        )[0]
        bafu_process_quick_stats = {
            "proc_count": int(ex_count_row[0]),
            "total_exchanges": int(ex_count_row[1]),
            "missing_extracted_md": int(ex_count_row[2]),
            "missing_embedding_ft": int(ex_count_row[3]),
            "missing_json_ordered": int(ex_count_row[4]),
            "json_sync_mismatch": int(ex_count_row[5]),
            "rule_verification_true": int(ex_count_row[6]),
            "rule_verification_false": int(ex_count_row[7]),
            "rule_verification_null": int(ex_count_row[8]),
        }

        # Also quick flow stats for BAFU
        flow_quick_row = pool.query(
            """
            SELECT
                COUNT(*)::bigint AS flow_count,
                COUNT(*) FILTER (WHERE extracted_md IS NULL OR btrim(extracted_md) = '')::bigint AS missing_extracted_md,
                COUNT(*) FILTER (WHERE embedding_ft IS NULL)::bigint AS missing_embedding_ft,
                COUNT(*) FILTER (WHERE json_ordered IS NOT NULL AND json_ordered::jsonb IS DISTINCT FROM json)::bigint AS json_sync_mismatch,
                COUNT(*) FILTER (WHERE rule_verification IS TRUE)::bigint AS rv_true,
                COUNT(*) FILTER (WHERE rule_verification IS FALSE)::bigint AS rv_false,
                COUNT(*) FILTER (WHERE rule_verification IS NULL)::bigint AS rv_null
            FROM public.flows
            WHERE user_id = %s::uuid AND state_code = %s
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE),
        )[0]
        bafu_flow_quick_stats = {
            "flow_count": int(flow_quick_row[0]),
            "missing_extracted_md": int(flow_quick_row[1]),
            "missing_embedding_ft": int(flow_quick_row[2]),
            "json_sync_mismatch": int(flow_quick_row[3]),
            "rule_verification_true": int(flow_quick_row[4]),
            "rule_verification_false": int(flow_quick_row[5]),
            "rule_verification_null": int(flow_quick_row[6]),
        }

        # 4. Inspect util.* tables for fences and derivative/extraction queues
        util_tables = sorted(schema_map["util"].keys())
        util_table_inspections: dict[str, Any] = {}
        for utbl in util_tables:
            ucols = [c["column"] for c in schema_map["util"][utbl]]
            col_set = set(ucols)
            low = utbl.lower()
            if not any(
                k in low
                for k in ("identity", "fence", "extract", "embed", "deriv", "queue", "job", "scope")
            ):
                continue
            info: dict[str, Any] = {"columns": ucols}
            total_cnt = pool.query(f"SELECT COUNT(*)::bigint FROM util.{utbl}")[0][0]
            info["total_rows"] = int(total_cnt)
            if "status" in col_set:
                by_status = pool.query(
                    f"SELECT COALESCE(status::text, '<NULL>'), COUNT(*)::bigint FROM util.{utbl} GROUP BY 1 ORDER BY 2 DESC"
                )
                info["by_status"] = {str(s): int(c) for s, c in by_status}
            # Check BAFU actor/user_id column if present
            for ucol in ("actor_user_id", "user_id", "owner_user_id", "target_user_id"):
                if ucol in col_set:
                    if "status" in col_set:
                        b_rows = pool.query(
                            f"SELECT COALESCE(status::text, '<NULL>'), COUNT(*)::bigint FROM util.{utbl} WHERE {ucol} = %s::uuid GROUP BY 1 ORDER BY 2 DESC",
                            (BAFU_USER_ID,),
                        )
                        info[f"bafu_by_status_via_{ucol}"] = {
                            str(s): int(c) for s, c in b_rows
                        }
                    else:
                        b_cnt = pool.query(
                            f"SELECT COUNT(*)::bigint FROM util.{utbl} WHERE {ucol} = %s::uuid",
                            (BAFU_USER_ID,),
                        )[0][0]
                        info[f"bafu_rows_via_{ucol}"] = int(b_cnt)
            util_table_inspections[utbl] = info

        # Also inspect recent command_audit_log for BAFU after 2026-07-25
        audit_cols = {c["column"] for c in schema_map["private"].get("command_audit_log", [])}
        bafu_audit_post_baseline: Any = None
        if {"actor_user_id", "command", "created_at"}.issubset(audit_cols):
            arows = pool.query(
                """
                SELECT command::text, target_table::text, COUNT(*)::bigint,
                       MIN(created_at)::text, MAX(created_at)::text
                FROM private.command_audit_log
                WHERE actor_user_id = %s::uuid
                  AND created_at > %s::timestamptz
                GROUP BY 1, 2
                ORDER BY 3 DESC
                """,
                (BAFU_USER_ID, BASELINE_DELIVERY_TS_UTC),
            )
            bafu_audit_post_baseline = [
                {
                    "command": c,
                    "target_table": t,
                    "count": int(cnt),
                    "min_created_at": mn,
                    "max_created_at": mx,
                }
                for c, t, cnt, mn, mx in arows
            ]

        # lciamethods state_code counts
        lcia_counts = pool.query(
            "SELECT state_code, COUNT(*)::bigint FROM public.lciamethods GROUP BY 1 ORDER BY 1"
        )

        proof_after = collect_readonly_proof(pool)

    report = {
        "schema_version": "bafu.fusion_p1_catalog_check.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "bafu_user_id": BAFU_USER_ID,
        "bafu_state_code": BAFU_STATE_CODE,
        "baseline_delivery_ts_utc": BASELINE_DELIVERY_TS_UTC,
        "read_only_proof_before": proof_before,
        "read_only_proof_after": proof_after,
        "dataset_columns": dataset_columns,
        "triggers_by_table": dict(triggers_by_table),
        "non_origin_enabled_triggers": disabled_or_replica_triggers,
        "bafu_counts_by_table": bafu_counts,
        "public_st100_counts_by_table": public_counts,
        "lciamethods_counts_by_state": {
            str(sc): int(c) for sc, c in lcia_counts
        },
        "bafu_process_quick_stats": bafu_process_quick_stats,
        "bafu_flow_quick_stats": bafu_flow_quick_stats,
        "post_baseline_modifications": post_baseline_modifications,
        "bafu_audit_log_post_baseline": bafu_audit_post_baseline,
        "util_tables_discovered": util_tables,
        "util_table_inspections": util_table_inspections,
    }
    write_json_atomic(out_path, report)

    print(
        json.dumps(
            {
                "output": str(out_path),
                "read_only_proof_before": proof_before,
                "read_only_proof_after": proof_after,
                "bafu_counts_by_table": bafu_counts,
                "bafu_process_quick_stats": bafu_process_quick_stats,
                "bafu_flow_quick_stats": bafu_flow_quick_stats,
                "post_baseline_modifications": post_baseline_modifications,
                "non_origin_enabled_triggers": [
                    (t["table"], t["trigger"], t["tgenabled"])
                    for t in disabled_or_replica_triggers
                ],
                "lciamethods_counts_by_state": report["lciamethods_counts_by_state"],
                "util_table_inspections": util_table_inspections,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
