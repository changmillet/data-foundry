#!/usr/bin/env python3
"""P1.1b Read-only provenance audit for BAFU rows modified after 2026-07-25.

Investigates:
1. All private.command_audit_log rows targeting post-baseline modified BAFU processes & flows
   (regardless of actor_user_id), grouped by command & actor, plus payload key inspection.
2. Rows modified after 2026-07-25 with zero matching command_audit_log entries (specifically
   the 365 flows on 2026-11-23 and 2 processes on 2026-10-18) + nearby audit_id 362873 context.
3. The 7 processes with rule_verification = false (id, version, name, created_at, modified_at,
   audit commands).
4. The 1 flow with rule_verification IS NULL.
5. The 2 BAFU-owned state_code=100 sources and 1 BAFU-owned state_code=100 contact.
"""

from __future__ import annotations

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
    collect_readonly_proof,
    open_readonly_pool,
    resolve_workspace_dir,
    write_json_atomic,
)


def main() -> int:
    ws_dir = resolve_workspace_dir()
    out_path = ws_dir / "p1_post_baseline_provenance.json"

    pool, _ = open_readonly_pool(workers=2, statement_timeout_ms=90_000)
    with pool:
        proof_before = collect_readonly_proof(pool)

        # 1. Audit log entries targeting any BAFU st=0 process/flow modified after baseline (ANY actor)
        audit_proc_rows = pool.query(
            """
            WITH mod_p AS (
                SELECT id, version, modified_at
                FROM public.processes
                WHERE user_id = %s::uuid
                  AND state_code = %s
                  AND modified_at > %s::timestamptz
            )
            SELECT
                a.command::text,
                COALESCE(a.actor_user_id::text, '<NULL>') AS actor_id,
                COUNT(*)::bigint AS audit_rows,
                COUNT(DISTINCT a.target_id)::bigint AS distinct_targets,
                MIN(a.created_at)::text,
                MAX(a.created_at)::text,
                MIN(a.id)::bigint,
                MAX(a.id)::bigint
            FROM private.command_audit_log a
            JOIN mod_p p ON a.target_id = p.id
            WHERE a.target_table = 'processes'
              AND a.created_at > %s::timestamptz
            GROUP BY 1, 2
            ORDER BY 3 DESC
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC, BASELINE_DELIVERY_TS_UTC),
        )

        audit_flow_rows = pool.query(
            """
            WITH mod_f AS (
                SELECT id, version, modified_at
                FROM public.flows
                WHERE user_id = %s::uuid
                  AND state_code = %s
                  AND modified_at > %s::timestamptz
            )
            SELECT
                a.command::text,
                COALESCE(a.actor_user_id::text, '<NULL>') AS actor_id,
                COUNT(*)::bigint AS audit_rows,
                COUNT(DISTINCT a.target_id)::bigint AS distinct_targets,
                MIN(a.created_at)::text,
                MAX(a.created_at)::text,
                MIN(a.id)::bigint,
                MAX(a.id)::bigint
            FROM private.command_audit_log a
            JOIN mod_f f ON a.target_id = f.id
            WHERE a.target_table = 'flows'
              AND a.created_at > %s::timestamptz
            GROUP BY 1, 2
            ORDER BY 3 DESC
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC, BASELINE_DELIVERY_TS_UTC),
        )

        # Sample payload keys and sanitized operation/task labels per (command, target_table)
        payload_samples = pool.query(
            """
            WITH ranked AS (
                SELECT
                    a.id,
                    a.command::text,
                    COALESCE(a.target_table::text, '<NULL>') AS target_table,
                    COALESCE(a.actor_user_id::text, '<NULL>') AS actor_id,
                    a.created_at::text,
                    a.payload,
                    ROW_NUMBER() OVER (PARTITION BY a.command, a.target_table ORDER BY a.created_at DESC) AS rn
                FROM private.command_audit_log a
                WHERE a.created_at > %s::timestamptz
                  AND (
                    a.actor_user_id = %s::uuid
                    OR a.id BETWEEN 362865 AND 362885
                  )
            )
            SELECT id::bigint, command, target_table, actor_id, created_at, payload
            FROM ranked
            WHERE rn <= 2 OR id BETWEEN 362870 AND 362876
            ORDER BY id
            """,
            (BASELINE_DELIVERY_TS_UTC, BAFU_USER_ID),
        )

        # 2. Post-baseline modified processes/flows with ZERO matching post-baseline audit rows
        unaudited_procs = pool.query(
            """
            SELECT
                p.id::text,
                btrim(p.version::text),
                p.created_at::text,
                p.modified_at::text,
                p.rule_verification,
                p.json->'processDataSet'->'processInformation'->'dataSetInformation'->'name'->'baseName' AS base_name
            FROM public.processes p
            WHERE p.user_id = %s::uuid
              AND p.state_code = %s
              AND p.modified_at > %s::timestamptz
              AND NOT EXISTS (
                  SELECT 1 FROM private.command_audit_log a
                  WHERE a.target_table = 'processes'
                    AND a.target_id = p.id
                    AND a.created_at > %s::timestamptz
              )
            ORDER BY p.modified_at DESC
            LIMIT 100
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC, BASELINE_DELIVERY_TS_UTC),
        )

        unaudited_proc_total = pool.query(
            """
            SELECT COUNT(*)::bigint
            FROM public.processes p
            WHERE p.user_id = %s::uuid
              AND p.state_code = %s
              AND p.modified_at > %s::timestamptz
              AND NOT EXISTS (
                  SELECT 1 FROM private.command_audit_log a
                  WHERE a.target_table = 'processes'
                    AND a.target_id = p.id
                    AND a.created_at > %s::timestamptz
              )
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC, BASELINE_DELIVERY_TS_UTC),
        )[0][0]

        unaudited_flows_by_day = pool.query(
            """
            SELECT
                date_trunc('day', f.modified_at AT TIME ZONE 'UTC')::date::text AS mod_day,
                COUNT(*)::bigint AS cnt,
                MIN(f.modified_at)::text AS min_ts,
                MAX(f.modified_at)::text AS max_ts
            FROM public.flows f
            WHERE f.user_id = %s::uuid
              AND f.state_code = %s
              AND f.modified_at > %s::timestamptz
              AND NOT EXISTS (
                  SELECT 1 FROM private.command_audit_log a
                  WHERE a.target_table = 'flows'
                    AND a.target_id = f.id
                    AND a.created_at > %s::timestamptz
              )
            GROUP BY 1
            ORDER BY 1
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE, BASELINE_DELIVERY_TS_UTC, BASELINE_DELIVERY_TS_UTC),
        )

        # Check all command_audit_log entries around 2026-11-23 05:55..06:10 UTC and 2026-10-18
        audit_around_nov23 = pool.query(
            """
            SELECT id::bigint, command::text, target_table::text, target_id::text,
                   actor_user_id::text, created_at::text, payload
            FROM private.command_audit_log
            WHERE created_at BETWEEN '2026-11-23 05:45:00+00'::timestamptz
                                 AND '2026-11-23 06:15:00+00'::timestamptz
            ORDER BY id
            LIMIT 50
            """
        )

        # Check what flow properties the 2026-11-23 modified BAFU flows reference now
        nov23_flow_fp_check = pool.query(
            """
            SELECT
                f.json->'flowDataSet'->'flowProperties'->'flowProperty' AS fp_node,
                COUNT(*)::bigint
            FROM public.flows f
            WHERE f.user_id = %s::uuid
              AND f.state_code = %s
              AND f.modified_at >= '2026-11-23 00:00:00+00'::timestamptz
              AND f.modified_at < '2026-11-24 00:00:00+00'::timestamptz
            GROUP BY 1
            ORDER BY 2 DESC
            LIMIT 10
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE),
        )

        # Also inspect command_audit_log around 2026-10-18
        audit_around_oct18 = pool.query(
            """
            SELECT id::bigint, command::text, target_table::text, target_id::text,
                   actor_user_id::text, created_at::text, payload
            FROM private.command_audit_log
            WHERE created_at BETWEEN '2026-10-18 00:00:00+00'::timestamptz
                                 AND '2026-10-19 00:00:00+00'::timestamptz
            ORDER BY id
            LIMIT 30
            """
        )

        # Also check exact day-level breakdown for Sep 13-14 process edits in command_audit_log
        sep14_audit_summary = pool.query(
            """
            SELECT
                date_trunc('day', a.created_at AT TIME ZONE 'UTC')::date::text AS audit_day,
                a.command::text,
                COUNT(*)::bigint AS rows,
                COUNT(DISTINCT a.target_id)::bigint AS distinct_ids
            FROM private.command_audit_log a
            WHERE a.actor_user_id = %s::uuid
              AND a.target_table = 'processes'
              AND a.created_at > %s::timestamptz
            GROUP BY 1, 2
            ORDER BY 1, 2
            """,
            (BAFU_USER_ID, BASELINE_DELIVERY_TS_UTC),
        )

        # 3. The 7 processes with rule_verification = false (or IS NOT TRUE)
        rv_false_procs = pool.query(
            """
            SELECT
                p.id::text,
                btrim(p.version::text),
                p.created_at::text,
                p.modified_at::text,
                p.rule_verification,
                p.json->'processDataSet'->'processInformation'->'dataSetInformation'->'name'->'baseName' AS base_name,
                (
                    SELECT jsonb_agg(jsonb_build_object(
                        'id', a.id, 'command', a.command, 'created_at', a.created_at,
                        'actor_user_id', a.actor_user_id, 'payload_keys',
                        CASE WHEN jsonb_typeof(a.payload) = 'object'
                             THEN (SELECT jsonb_agg(k) FROM jsonb_object_keys(a.payload) k)
                             ELSE NULL END
                    ) ORDER BY a.id)
                    FROM private.command_audit_log a
                    WHERE a.target_table = 'processes' AND a.target_id = p.id
                ) AS audit_history
            FROM public.processes p
            WHERE p.user_id = %s::uuid
              AND p.state_code = %s
              AND p.rule_verification IS NOT TRUE
            ORDER BY p.created_at, p.id
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE),
        )

        # 4. The 1 flow with rule_verification IS NOT TRUE
        rv_null_flows = pool.query(
            """
            SELECT
                f.id::text,
                btrim(f.version::text),
                f.created_at::text,
                f.modified_at::text,
                f.rule_verification,
                f.json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name'->'baseName' AS base_name,
                f.json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' AS flow_type,
                (
                    SELECT jsonb_agg(jsonb_build_object(
                        'id', a.id, 'command', a.command, 'created_at', a.created_at,
                        'actor_user_id', a.actor_user_id
                    ) ORDER BY a.id)
                    FROM private.command_audit_log a
                    WHERE a.target_table = 'flows' AND a.target_id = f.id
                ) AS audit_history
            FROM public.flows f
            WHERE f.user_id = %s::uuid
              AND f.state_code = %s
              AND f.rule_verification IS NOT TRUE
            ORDER BY f.id
            """,
            (BAFU_USER_ID, BAFU_STATE_CODE),
        )

        # 5. BAFU-owned state_code=100 sources and contact
        bafu_public_sources = pool.query(
            """
            SELECT id::text, btrim(version::text), state_code, created_at::text, modified_at::text,
                   json->'sourceDataSet'->'sourceInformation'->'dataSetInformation'->'common:shortName' AS short_name
            FROM public.sources
            WHERE user_id = %s::uuid AND state_code = 100
            ORDER BY id
            """,
            (BAFU_USER_ID,),
        )
        bafu_public_contacts = pool.query(
            """
            SELECT id::text, btrim(version::text), state_code, created_at::text, modified_at::text,
                   json->'contactDataSet'->'contactInformation'->'dataSetInformation'->'common:shortName' AS short_name
            FROM public.contacts
            WHERE user_id = %s::uuid AND state_code = 100
            ORDER BY id
            """,
            (BAFU_USER_ID,),
        )

        proof_after = collect_readonly_proof(pool)

    def _summarize_payload(p: Any) -> Any:
        if isinstance(p, dict):
            return {
                "keys": sorted(p.keys()),
                "preview": {
                    k: (v if isinstance(v, (int, float, bool, type(None))) else str(v)[:180])
                    for k, v in p.items()
                    if k not in ("json", "json_ordered", "before", "after", "payload")
                },
            }
        return str(p)[:200] if p is not None else None

    report = {
        "schema_version": "bafu.fusion_p1_post_baseline_provenance.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "read_only_proof_before": proof_before,
        "read_only_proof_after": proof_after,
        "post_baseline_process_audits": [
            {
                "command": r[0],
                "actor_id": r[1],
                "audit_rows": int(r[2]),
                "distinct_targets": int(r[3]),
                "min_created_at": r[4],
                "max_created_at": r[5],
                "min_audit_id": int(r[6]),
                "max_audit_id": int(r[7]),
            }
            for r in audit_proc_rows
        ],
        "post_baseline_flow_audits": [
            {
                "command": r[0],
                "actor_id": r[1],
                "audit_rows": int(r[2]),
                "distinct_targets": int(r[3]),
                "min_created_at": r[4],
                "max_created_at": r[5],
                "min_audit_id": int(r[6]),
                "max_audit_id": int(r[7]),
            }
            for r in audit_flow_rows
        ],
        "sep_to_oct_process_audit_by_day": [
            {
                "utc_day": r[0],
                "command": r[1],
                "rows": int(r[2]),
                "distinct_ids": int(r[3]),
            }
            for r in sep14_audit_summary
        ],
        "payload_samples": [
            {
                "id": int(r[0]),
                "command": r[1],
                "target_table": r[2],
                "actor_id": r[3],
                "created_at": r[4],
                "payload_summary": _summarize_payload(r[5]),
            }
            for r in payload_samples
        ],
        "unaudited_modified_processes_total": int(unaudited_proc_total),
        "unaudited_modified_processes": [
            {
                "id": r[0],
                "version": r[1],
                "created_at": r[2],
                "modified_at": r[3],
                "rule_verification": r[4],
                "base_name": r[5],
            }
            for r in unaudited_procs
        ],
        "unaudited_modified_flows_by_day": [
            {
                "utc_day": r[0],
                "count": int(r[1]),
                "min_modified_at": r[2],
                "max_modified_at": r[3],
            }
            for r in unaudited_flows_by_day
        ],
        "audit_around_nov23": [
            {
                "id": int(r[0]),
                "command": r[1],
                "target_table": r[2],
                "target_id": r[3],
                "actor_id": r[4],
                "created_at": r[5],
                "payload_summary": _summarize_payload(r[6]),
            }
            for r in audit_around_nov23
        ],
        "nov23_flow_fp_distribution": [
            {"count": int(r[1]), "fp_node": r[0]} for r in nov23_flow_fp_check
        ],
        "audit_around_oct18": [
            {
                "id": int(r[0]),
                "command": r[1],
                "target_table": r[2],
                "target_id": r[3],
                "actor_id": r[4],
                "created_at": r[5],
                "payload_summary": _summarize_payload(r[6]),
            }
            for r in audit_around_oct18
        ],
        "rule_verification_not_true_processes": [
            {
                "id": r[0],
                "version": r[1],
                "created_at": r[2],
                "modified_at": r[3],
                "rule_verification": r[4],
                "base_name": r[5],
                "audit_history": r[6],
            }
            for r in rv_false_procs
        ],
        "rule_verification_not_true_flows": [
            {
                "id": r[0],
                "version": r[1],
                "created_at": r[2],
                "modified_at": r[3],
                "rule_verification": r[4],
                "base_name": r[5],
                "flow_type": r[6],
                "audit_history": r[7],
            }
            for r in rv_null_flows
        ],
        "bafu_owned_public_st100_support": {
            "sources": [
                {
                    "id": r[0],
                    "version": r[1],
                    "state_code": int(r[2]),
                    "created_at": r[3],
                    "modified_at": r[4],
                    "short_name": r[5],
                }
                for r in bafu_public_sources
            ],
            "contacts": [
                {
                    "id": r[0],
                    "version": r[1],
                    "state_code": int(r[2]),
                    "created_at": r[3],
                    "modified_at": r[4],
                    "short_name": r[5],
                }
                for r in bafu_public_contacts
            ],
        },
    }
    write_json_atomic(out_path, report)
    print(json.dumps(report, ensure_ascii=False, indent=2)[:12000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
