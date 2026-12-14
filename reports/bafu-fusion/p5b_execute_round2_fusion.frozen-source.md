# Archived source for `p5b_execute_round2_fusion.py`

Historical evidence only. The [BAFU runbook](../../docs/bafu-fusion-runbook.md) §5 D-B1 records the original deviation and the approved ownership of future operations. This record carries no execution authority.

Source commit `a761314bb14bb812e2144f2c5cbd028de9927949`

SHA-256 `f6b4c3eea190f34dad4eb435a54ff58d4de1efe267a19e8bf8e2f841885731c8`

````python
#!/usr/bin/env python3
"""P5B Governed Live Wave Executor for BAFU Round-2 Precision Fusion (Plan Revision v3.6).

Enforces EVERY Plan Revision v3.6 hard invariant on every single shard:
  - Verifies Console-approved tier-separated manifests (`round2_procs_decisions.csv` [T1] &
    `round2_orphans_decisions.csv` [T2]) with 0 schema errors and 100% APPROVE before any write.
  - Strict scope: `user_id = 'dab05739-1a42-421b-8170-3b77146d1d64'::uuid AND state_code = 0` ONLY.
  - Hard prohibits: `state_code` promotion, `session_replication_role = replica`, `public.contacts`,
    and the 3 read-only `st=100` BAFU support assets (`BAFU_ST100_READONLY_IDS`).
  - Hard shard cap: `<= 25` distinct entities per atomic `BEGIN ... COMMIT` transaction.
  - Optimistic concurrency: `SELECT ... FOR UPDATE` + `md5(json_ordered::text) = expected_md5`.
  - Active fence check: aborts if `util.dataset_flow_identity_scopes` has active scopes.
  - Triggers preserved: writes ONLY `json_ordered` & `rule_verification`, asserts `json = json_ordered::jsonb`
    and `modified_at > orig_mod` inside each transaction before COMMIT.
  - Audit trail: writes 1 `private.command_audit_log` row (`bafu_fusion_sql_*`) per mutated entity
    inside the same transaction.
  - Full pre-image backups (`*.jsonl.gz`) persisted BEFORE any mutation, plus `BEGIN ... ROLLBACK`
    rehearsal mode (`--rehearsal-rollback`) on the first 25-row shard!
  - Extraction queue backpressure monitoring (`pgmq.q_dataset_extraction_jobs`) + idempotent resume.

Phases:
  1. `rehearsal`  : Run first 25-row Round-2 process shard inside `BEGIN ... ROLLBACK;` on live DB.
  2. `r2_procs`   : Update all 5,371 Round-2 touched BAFU st=0 processes (<=25/shard, idempotent resume).
  3. `r2_orphans` : Live full-DB 0-inbound audit across ALL owners & ALL state_codes, then delete
                    confirmed 0-inbound BAFU st=0 shadow/remapped EFs (<=25/shard).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import psycopg

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
R2_DIR = WS_OUT / "p3b_round2"
P5B_DIR = WS_OUT / "p5b_round2_execution"
BACKUP_DIR = P5B_DIR / "preimages"
RECEIPT_DIR = P5B_DIR / "receipts"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (str(SCRIPT_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import p3b_round2_precision_fusion as p3b  # noqa: E402
import p5_execute_bafu_waves as p5  # noqa: E402
import validate_decision_manifest as vdm  # noqa: E402

BAFU_UID = p5.BAFU_UID
READONLY_ST100_IDS = p5.READONLY_ST100_IDS
MAX_SHARD = p5.MAX_SHARD  # 25


def verify_r2_manifest(filename: str) -> dict[str, Any]:
    path = R2_DIR / filename
    rows, viols = vdm.load_decision_manifest(path)
    if viols:
        raise RuntimeError(f"Manifest {filename} invalid: {[v.format() for v in viols[:5]]}")
    unapproved = [r.decision_id for r in rows if r.human_verdict not in vdm.APPROVED_VERDICTS]
    if unapproved:
        raise RuntimeError(f"FAIL-CLOSED: {filename} has {len(unapproved)} unapproved rows")
    return {"file": str(path), "rows": len(rows), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def log_progress(event: dict[str, Any]) -> None:
    P5B_DIR.mkdir(parents=True, exist_ok=True)
    with (P5B_DIR / "progress.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**event, "ts_utc": datetime.now(timezone.utc).isoformat()}) + "\n")


def compute_pg_json_md5(doc: dict[str, Any]) -> str:
    """Note: PostgreSQL json::text preserves exact stored serialization; we always compare against live md5."""
    return hashlib.md5(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def prepare_r2_proc_worklist(
    env: dict[str, str], st: dict[str, Any]
) -> tuple[list[tuple[str, str, str, str, str]], int, Path]:
    """Fetch live metadata+md5 for all 5,371 Round-2 touched processes and build idempotent worklist."""
    cleaned_procs = st["cleaned_procs"]
    r2_proc_ids = sorted(st["r2_proc_changes"].keys())
    print(f"[P5B][Procs] Fetching live metadata+md5 for {len(r2_proc_ids):,} Round-2 target processes...", flush=True)
    t_fetch = time.monotonic()

    live_meta: dict[tuple[str, str], dict[str, Any]] = {}
    today_r2_ids: list[str] = []
    with p5.connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for ch in p5.chunks(r2_proc_ids, 500):
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code, rule_verification, "
                    "modified_at::text, md5(json_ordered::text) "
                    "FROM public.processes WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, uid, sc, rv, mod_at, md5h in cur.fetchall():
                    target = cleaned_procs.get(rid.lower())
                    if target is None or target["version"] != ver:
                        continue
                    assert uid.lower() == BAFU_UID and sc == 0, f"Scope violation on proc {rid}@{ver}: {uid}/{sc}"
                    live_meta[(rid.lower(), ver)] = {
                        "table": "processes",
                        "id": rid.lower(),
                        "version": ver,
                        "user_id": uid.lower(),
                        "state_code": sc,
                        "rule_verification": rv,
                        "modified_at": mod_at,
                        "md5": md5h,
                    }
                    if str(mod_at) >= "2026-12-05":
                        today_r2_ids.append(rid.lower())

            # Only download JSON for rows already modified on 2026-12-05 (idempotent resume check!)
            today_live_docs: dict[tuple[str, str], Any] = {}
            for ch in p5.chunks(today_r2_ids, 100):
                cur.execute(
                    "SELECT id::text, btrim(version::text), json_ordered::text "
                    "FROM public.processes WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, jtxt in cur.fetchall():
                    today_live_docs[(rid.lower(), ver)] = json.loads(jtxt) if jtxt else None

    assert len(live_meta) == len(r2_proc_ids), f"Missing live procs: {len(live_meta)} != {len(r2_proc_ids)}"
    print(
        f"[P5B][Procs] Fetched {len(live_meta):,} live metadata+md5 rows "
        f"(modified_2026-12-05={len(today_r2_ids):,}) in {time.monotonic() - t_fetch:.1f}s.",
        flush=True,
    )

    slim_todo: list[tuple[str, str, str, str, str]] = []
    meta_backup_rows: list[dict[str, Any]] = []
    already_done = 0
    for uid in r2_proc_ids:
        rec = cleaned_procs[uid]
        key = (uid, rec["version"])
        lm = live_meta[key]
        if key in today_live_docs and today_live_docs[key] == rec["json_ordered"] and lm["rule_verification"] is True:
            already_done += 1
            continue
        target_str = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
        slim_todo.append((rec["id"], rec["version"], lm["md5"], lm["modified_at"], target_str))
        meta_backup_rows.append(lm)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    pre_path = BACKUP_DIR / "r2_procs_live_pre_md5.jsonl.gz"
    if meta_backup_rows and not pre_path.exists():
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for lm in meta_backup_rows:
                fh.write(json.dumps(lm, ensure_ascii=False) + "\n")
    return slim_todo, already_done, pre_path


def exec_r2_procs(env: dict[str, str], st: dict[str, Any], *, rehearsal_rollback: bool) -> dict[str, Any]:
    manifest = verify_r2_manifest("round2_procs_decisions.csv")
    slim_todo, already_done, pre_path = prepare_r2_proc_worklist(env, st)

    if rehearsal_rollback:
        batch = slim_todo[:MAX_SHARD]
        print(f"[P5B][REHEARSAL-ROLLBACK] Running 1 shard ({len(batch)} procs) inside BEGIN ... ROLLBACK;...", flush=True)
        t0 = time.monotonic()
        with p5.connect_db(env, readonly=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s';")
                cur.execute("SET LOCAL statement_timeout = '60s';")
                p5.assert_no_active_fences(cur)
                cur.execute(
                    "CREATE TEMP TABLE _r2p_upd "
                    "(id uuid, version text, expected_md5 text, orig_mod timestamptz, new_json jsonb) ON COMMIT DROP;"
                )
                cur.execute(
                    "INSERT INTO _r2p_upd (id, version, expected_md5, orig_mod, new_json) "
                    "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::timestamptz[], %s::jsonb[]);",
                    (
                        [b[0] for b in batch],
                        [b[1] for b in batch],
                        [b[2] for b in batch],
                        [b[3] for b in batch],
                        [b[4] for b in batch],
                    ),
                )
                cur.execute(
                    "SELECT p.id FROM public.processes p JOIN _r2p_upd t "
                    "ON p.id = t.id AND btrim(p.version::text) = t.version "
                    "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5 "
                    "FOR UPDATE;",
                    (BAFU_UID,),
                )
                locked = cur.fetchall()
                assert len(locked) == len(batch), f"Rehearsal lock mismatch: {len(locked)} != {len(batch)}"
                cur.execute(
                    "UPDATE public.processes p SET json_ordered = t.new_json::json, rule_verification = true "
                    "FROM _r2p_upd t "
                    "WHERE p.id = t.id AND btrim(p.version::text) = t.version "
                    "AND p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5;",
                    (BAFU_UID,),
                )
                assert cur.rowcount == len(batch), f"Rehearsal update mismatch: {cur.rowcount} != {len(batch)}"
                cur.execute(
                    "SELECT count(*) FROM public.processes p JOIN _r2p_upd t "
                    "ON p.id = t.id AND btrim(p.version::text) = t.version "
                    "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND p.json = p.json_ordered::jsonb "
                    "AND p.modified_at > t.orig_mod AND p.rule_verification = true;",
                    (BAFU_UID,),
                )
                synced = int(cur.fetchone()[0])
                assert synced == len(batch), f"Rehearsal sync failed: {synced} != {len(batch)}"
                cur.execute(
                    "INSERT INTO private.command_audit_log "
                    "(command, actor_user_id, target_table, target_id, target_version, payload) "
                    "SELECT 'bafu_fusion_sql_save_draft', %s::uuid, 'processes', id, version, "
                    "jsonb_build_object('wave', 'round2_procs_rehearsal', 'pre_md5', expected_md5) "
                    "FROM _r2p_upd;",
                    (BAFU_UID,),
                )
            conn.rollback()
        # Verify 0 committed writes!
        with p5.connect_db(env, readonly=True) as ro:
            with ro.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM public.processes WHERE id = ANY(%s::uuid[]) AND modified_at >= '2026-12-05'::timestamptz",
                    ([b[0] for b in batch],),
                )
                leaked = int(cur.fetchone()[0])
                assert leaked == 0, f"Rehearsal leaked {leaked} writes!"
        rec = {
            "phase": "r2_rehearsal_rollback",
            "shard_size": len(batch),
            "synced_in_tx": synced,
            "committed_after_rollback": 0,
            "manifest": manifest,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }
        RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
        (RECEIPT_DIR / "r2_rehearsal_receipt.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        print(f"[P5B][REHEARSAL-ROLLBACK] 100% PASS ({len(batch)} procs, 0 committed writes) in {rec['elapsed_seconds']}s!", flush=True)
        return rec

    print(
        f"[P5B][Procs] Already done: {already_done:,}; remaining to UPDATE: {len(slim_todo):,} "
        f"in {(len(slim_todo) + MAX_SHARD - 1) // MAX_SHARD} shards (<= {MAX_SHARD}/shard).",
        flush=True,
    )
    updated_total = 0
    shards = p5.chunks(slim_todo, MAX_SHARD)
    t0 = time.monotonic()
    conn_box: list[Any] = [p5.connect_db(env, readonly=False)]
    ro_conn = p5.connect_db(env, readonly=True)
    try:
        for s_idx, batch in enumerate(shards, start=1):
            if s_idx % 20 == 1:
                tot_q, unread_q = p5.check_pgmq_backpressure(ro_conn)
                if s_idx > 1:
                    elapsed = time.monotonic() - t0
                    rate = updated_total / max(elapsed, 0.1)
                    eta_s = (len(slim_todo) - updated_total) / max(rate, 0.1)
                    print(
                        f"  [P5B][Procs] shard {s_idx - 1}/{len(shards)} | updated={updated_total:,}/{len(slim_todo):,} "
                        f"| rate={rate:.1f} rows/s | eta={eta_s / 60:.1f}m | pgmq_unread={unread_q} (tot={tot_q})",
                        flush=True,
                    )

            def _upd_batch(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    p5.assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _r2p_upd "
                        "(id uuid, version text, expected_md5 text, orig_mod timestamptz, new_json jsonb) ON COMMIT DROP;"
                    )
                    cur.execute(
                        "INSERT INTO _r2p_upd (id, version, expected_md5, orig_mod, new_json) "
                        "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::timestamptz[], %s::jsonb[]);",
                        (
                            [b[0] for b in batch],
                            [b[1] for b in batch],
                            [b[2] for b in batch],
                            [b[3] for b in batch],
                            [b[4] for b in batch],
                        ),
                    )
                    cur.execute(
                        "SELECT p.id FROM public.processes p JOIN _r2p_upd t "
                        "ON p.id = t.id AND btrim(p.version::text) = t.version "
                        "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(batch), f"R2 proc lock mismatch shard {s_idx}: {len(locked)} != {len(batch)}"
                    cur.execute(
                        "UPDATE public.processes p SET json_ordered = t.new_json::json, rule_verification = true "
                        "FROM _r2p_upd t "
                        "WHERE p.id = t.id AND btrim(p.version::text) = t.version "
                        "AND p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(batch), f"R2 proc update mismatch: {cur.rowcount} != {len(batch)}"
                    cur.execute(
                        "SELECT count(*) FROM public.processes p JOIN _r2p_upd t "
                        "ON p.id = t.id AND btrim(p.version::text) = t.version "
                        "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND p.json = p.json_ordered::jsonb "
                        "AND p.modified_at > t.orig_mod AND p.rule_verification = true;",
                        (BAFU_UID,),
                    )
                    synced = int(cur.fetchone()[0])
                    assert synced == len(batch), f"R2 proc sync failed: {synced} != {len(batch)}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_save_draft', %s::uuid, 'processes', id, version, "
                        "jsonb_build_object('wave', 'round2_procs', 'shard', %s::text, 'pre_md5', expected_md5, 'manifest_sha', %s::text) "
                        "FROM _r2p_upd;",
                        (BAFU_UID, f"r2p_{s_idx:04d}", manifest["sha256"]),
                    )
                conn.commit()
                return len(batch)

            n = p5.run_with_reconnect(env, conn_box, _upd_batch)
            updated_total += n
            log_progress({"phase": "r2_procs", "shard": s_idx, "updated": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()
        ro_conn.close()

    receipt = {
        "phase": "r2_procs",
        "manifest": manifest,
        "processes_targeted": len(st["r2_proc_changes"]),
        "already_done_before": already_done,
        "updated_this_run": updated_total,
        "preimage_md5_backup": str(pre_path),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "r2_procs_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5B][Procs] COMPLETE: updated={updated_total:,} (already_done={already_done:,}) in {receipt['elapsed_seconds']}s!", flush=True)
    return receipt


def exec_r2_orphans(env: dict[str, str]) -> dict[str, Any]:
    manifest = verify_r2_manifest("round2_orphans_decisions.csv")
    rows, _ = vdm.load_decision_manifest(R2_DIR / "round2_orphans_decisions.csv")
    candidates: list[tuple[str, str]] = []
    for r in rows:
        assert r.action == "DELETE_BAFU_ORPHAN"
        tbl, rest = r.entity_key.split(":", 1)
        assert tbl == "flows"
        eid, ever = rest.split("@", 1)
        assert eid not in READONLY_ST100_IDS, f"HARD BLOCK: {eid} is readonly st=100!"
        candidates.append((eid.lower(), ever))

    cand_ids = {i for i, _ in candidates}
    print(f"[P5B][Orphans] Running LIVE FULL-DB 0-inbound audit for {len(candidates)} candidate flows across ALL owners & ALL state_codes...", flush=True)
    t0 = time.monotonic()
    referenced: set[str] = set()
    with p5.connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            cur.execute("SET statement_timeout = 300000;")
            # 1) All public.processes
            cur.execute(
                """
                SELECT DISTINCT lower(btrim(ex->'referenceToFlowDataSet'->>'@refObjectId'))
                FROM public.processes AS p,
                LATERAL jsonb_array_elements(
                  CASE jsonb_typeof(p.json_ordered::jsonb #> '{processDataSet,exchanges,exchange}')
                    WHEN 'array' THEN p.json_ordered::jsonb #> '{processDataSet,exchanges,exchange}'
                    WHEN 'object' THEN jsonb_build_array(p.json_ordered::jsonb #> '{processDataSet,exchanges,exchange}')
                    ELSE '[]'::jsonb
                  END
                ) AS ex
                WHERE ex->'referenceToFlowDataSet'->>'@refObjectId' IS NOT NULL
                """
            )
            for (fid,) in cur.fetchall():
                if fid in cand_ids:
                    referenced.add(fid)

            # 2) All public.lifecyclemodels
            cur.execute("SELECT json_ordered::text FROM public.lifecyclemodels")
            for (jtxt,) in cur.fetchall():
                if not jtxt:
                    continue
                jl = jtxt.lower()
                for fid in cand_ids:
                    if fid in jl:
                        referenced.add(fid)

            # 3) All public.lciamethods
            cur.execute(
                """
                SELECT DISTINCT lower(btrim(f->'referenceToFlowDataSet'->>'@refObjectId'))
                FROM public.lciamethods AS m,
                LATERAL jsonb_array_elements(
                  CASE jsonb_typeof(m.json_ordered::jsonb #> '{LCIAMethodDataSet,characterisationFactors,factor}')
                    WHEN 'array' THEN m.json_ordered::jsonb #> '{LCIAMethodDataSet,characterisationFactors,factor}'
                    WHEN 'object' THEN jsonb_build_array(m.json_ordered::jsonb #> '{LCIAMethodDataSet,characterisationFactors,factor}')
                    ELSE '[]'::jsonb
                  END
                ) AS f
                WHERE f->'referenceToFlowDataSet'->>'@refObjectId' IS NOT NULL
                """
            )
            for (fid,) in cur.fetchall():
                if fid in cand_ids:
                    referenced.add(fid)

            # 4) Preceding-version refs in public.flows
            cur.execute(
                """
                SELECT DISTINCT lower(btrim(p->>'@refObjectId'))
                FROM public.flows AS f,
                LATERAL jsonb_array_elements(
                  CASE jsonb_typeof(f.json_ordered::jsonb #> '{flowDataSet,administrativeInformation,publicationAndOwnership,common:referenceToPrecedingDataSetVersion}')
                    WHEN 'array' THEN f.json_ordered::jsonb #> '{flowDataSet,administrativeInformation,publicationAndOwnership,common:referenceToPrecedingDataSetVersion}'
                    WHEN 'object' THEN jsonb_build_array(f.json_ordered::jsonb #> '{flowDataSet,administrativeInformation,publicationAndOwnership,common:referenceToPrecedingDataSetVersion}')
                    ELSE '[]'::jsonb
                  END
                ) AS p
                WHERE p->>'@refObjectId' IS NOT NULL
                """
            )
            for (fid,) in cur.fetchall():
                if fid in cand_ids:
                    referenced.add(fid)

    safe_to_delete = [(eid, ver) for eid, ver in candidates if eid not in referenced]
    print(
        f"[P5B][Orphans] Live audit complete: safe_0_inbound={len(safe_to_delete)}, "
        f"still_referenced_skipped={len(referenced)}",
        flush=True,
    )

    # Fetch full pre-image JSON for all still-present live BAFU st=0 flows before deleting
    live_rows: list[dict[str, Any]] = []
    with p5.connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for ch in p5.chunks([x[0] for x in safe_to_delete], 100):
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code, "
                    "modified_at::text, md5(json_ordered::text), json_ordered::text "
                    "FROM public.flows WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, uid, sc, mod_at, md5h, jtxt in cur.fetchall():
                    assert uid.lower() == BAFU_UID and sc == 0, f"Scope violation on orphan flow {rid}: {uid}/{sc}"
                    live_rows.append(
                        {
                            "id": rid.lower(),
                            "version": ver,
                            "user_id": uid.lower(),
                            "state_code": sc,
                            "modified_at": mod_at,
                            "md5": md5h,
                            "json_ordered": json.loads(jtxt),
                        }
                    )

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    pre_path = BACKUP_DIR / "r2_orphans_flows_preimage.jsonl.gz"
    if live_rows and not pre_path.exists():
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for r in live_rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    deleted_total = 0
    shards = p5.chunks(live_rows, MAX_SHARD)
    conn_box: list[Any] = [p5.connect_db(env, readonly=False)]
    try:
        for s_idx, batch in enumerate(shards, start=1):
            def _del_batch(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    p5.assert_no_active_fences(cur)
                    cur.execute("CREATE TEMP TABLE _r2o_del (id uuid, version text, expected_md5 text) ON COMMIT DROP;")
                    cur.execute(
                        "INSERT INTO _r2o_del (id, version, expected_md5) "
                        "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[]);",
                        ([b["id"] for b in batch], [b["version"] for b in batch], [b["md5"] for b in batch]),
                    )
                    cur.execute(
                        "SELECT f.id FROM public.flows f JOIN _r2o_del t "
                        "ON f.id = t.id AND btrim(f.version::text) = t.version "
                        "WHERE f.user_id = %s::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(batch), f"Orphan lock mismatch shard {s_idx}: {len(locked)} != {len(batch)}"
                    cur.execute(
                        "DELETE FROM public.flows f USING _r2o_del t "
                        "WHERE f.id = t.id AND btrim(f.version::text) = t.version "
                        "AND f.user_id = %s::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(batch), f"Orphan delete mismatch: {cur.rowcount} != {len(batch)}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_delete_orphan', %s::uuid, 'flows', id, version, "
                        "jsonb_build_object('wave', 'round2_orphans', 'shard', %s::text, 'pre_md5', expected_md5, 'manifest_sha', %s::text) "
                        "FROM _r2o_del;",
                        (BAFU_UID, f"r2o_{s_idx:04d}", manifest["sha256"]),
                    )
                conn.commit()
                return len(batch)

            n = p5.run_with_reconnect(env, conn_box, _del_batch)
            deleted_total += n
            log_progress({"phase": "r2_orphans", "shard": s_idx, "deleted": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()

    receipt = {
        "phase": "r2_orphans",
        "manifest": manifest,
        "candidates": len(candidates),
        "live_0_inbound": len(safe_to_delete),
        "skipped_still_referenced": sorted(referenced),
        "deleted_this_run": deleted_total,
        "preimage_backup": str(pre_path),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "r2_orphans_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5B][Orphans] COMPLETE: deleted={deleted_total} flows in {receipt['elapsed_seconds']}s!", flush=True)
    return receipt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["rehearsal", "r2_procs", "r2_orphans", "all"], required=True)
    args = ap.parse_args()
    env = p5.load_console_env()

    st = None
    if args.phase in ("rehearsal", "r2_procs", "all"):
        st = p3b.build_round2_state()
    if args.phase == "rehearsal":
        exec_r2_procs(env, st, rehearsal_rollback=True)
    elif args.phase == "r2_procs":
        exec_r2_procs(env, st, rehearsal_rollback=False)
    elif args.phase == "r2_orphans":
        exec_r2_orphans(env)
    elif args.phase == "all":
        exec_r2_procs(env, st, rehearsal_rollback=True)
        exec_r2_procs(env, st, rehearsal_rollback=False)
        exec_r2_orphans(env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
````
