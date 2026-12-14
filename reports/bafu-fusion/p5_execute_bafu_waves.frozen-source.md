# Archived source for `p5_execute_bafu_waves.py`

Historical evidence only. The [BAFU runbook](../../docs/bafu-fusion-runbook.md) §5 D-B1 records the original deviation and the approved ownership of future operations. This record carries no execution authority.

Source commit `a761314bb14bb812e2144f2c5cbd028de9927949`

SHA-256 `57483a252196a726276241d661b074bc065750926d15552dad010771321382d3`

````python
#!/usr/bin/env python3
"""P5 Governed Full-Wave Executor for BAFU Owner-Draft Cleaning (Plan Revision v3.6).

Enforces EVERY Plan Revision v3.6 hard invariant on every single shard:
  - Verifies human-approved `decisions.csv` manifests (100% APPROVE, 0 schema errors) before any write.
  - Strict scope: `user_id = 'dab05739-1a42-421b-8170-3b77146d1d64'::uuid AND state_code = 0` ONLY.
  - Hard prohibits: `state_code` promotion, `session_replication_role = replica`, `public.contacts`,
    and the 3 read-only `st=100` BAFU support assets (`BAFU_ST100_READONLY_IDS`).
  - Hard shard cap: `<= 25` distinct entities per atomic `BEGIN ... COMMIT` transaction.
  - Optimistic concurrency: `SELECT ... FOR UPDATE` + `md5(json_ordered::text) = expected_md5`
    with exact row-count assertion on every UPDATE/DELETE.
  - Active fence check: aborts if `util.dataset_flow_identity_scopes` has active scopes.
  - Triggers preserved: writes ONLY `json_ordered` & `rule_verification` (allowing `*_sync_jsonb_version`,
    `set_modified_at`, and `queue_dataset_extraction_jobs` to fire naturally); asserts
    `json = json_ordered::jsonb` and `modified_at` advancement inside each transaction before COMMIT.
  - Audit trail: writes 1 `private.command_audit_log` row (`bafu_fusion_sql_*`) per mutated entity
    inside the same transaction.
  - Full pre-image backups (`*.jsonl.gz`) persisted BEFORE any mutation, plus deterministic rollback data.
  - Extraction queue backpressure monitoring (`pgmq.q_dataset_extraction_jobs`) + automatic idempotent resume.

Phases (run in strict causal order):
  1. `wave0`          : Delete 7 Oct-2026 non-source test draft processes + 3 parent st=0 rehearsal models.
  2. `wave1a`         : Create remaining R13-A distinct geographic product flows (<=25/shard, 0 collisions).
  3. `wave1_3_flows`  : Update all remaining retained BAFU st=0 flows (T7 FP convergence, T4 unmatched EF
                        compartment repair, T8 CPC 18000 / sentinel timestamps) in one atomic pass/flow.
  4. `wave1_3_procs`  : Update all remaining BAFU st=0 processes (R13-A rewire, QRef, T6 units, T4 EF remap,
                        T8 sentinel timestamps, T9 hygiene, T10 reviewed public ZH) in one atomic pass/process.
  5. `wave3b_orphans` : Live full-DB 0-inbound audit across ALL owners & ALL state_codes, then delete
                        confirmed 0-inbound BAFU st=0 orphans (flows -> flowproperties -> unitgroups -> sources).
"""

from __future__ import annotations

import argparse
from collections import Counter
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
DECISIONS_DIR = WS_OUT / "p3_plan/decisions"
P5_DIR = WS_OUT / "p5_execution"
BACKUP_DIR = P5_DIR / "preimages"
RECEIPT_DIR = P5_DIR / "receipts"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (str(SCRIPT_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import p3_design_and_sim_all as p3  # noqa: E402
import validate_decision_manifest as vdm  # noqa: E402

BAFU_UID = vdm.BAFU_OWNER_USER_ID
READONLY_ST100_IDS = vdm.BAFU_ST100_READONLY_IDS
MAX_SHARD = vdm.BAFU_MAX_ROWS_PER_SHARD  # 25

WAVE0_REHEARSAL_MODELS: list[tuple[str, str]] = [
    ("60668308-3248-4d44-ac8e-61513af26f99", "01.01.000"),
    ("bb736a8a-77ba-413b-b499-d0b61f5f583d", "01.01.000"),
    ("f13c8b61-f410-4f39-bc98-e9da3a5d2128", "01.01.000"),
]


def load_console_env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = CONSOLE_ROOT / ".env.main.local"
    if not env_file.is_file():
        env_file = CONSOLE_ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and (k not in env or not env[k]):
                env[k] = v
    return env


def connect_db(env: dict[str, str], *, readonly: bool) -> psycopg.Connection[Any]:
    if readonly:
        url = (env.get("SUPABASE_DB_READONLY_URL") or env.get("SUPABASE_DB_URL") or "").strip()
    else:
        url = (env.get("SUPABASE_DB_URL") or "").strip()
    if not url:
        raise RuntimeError("Missing SUPABASE_DB_URL in console env")
    kwargs: dict[str, Any] = {
        "autocommit": False if not readonly else True,
        "prepare_threshold": None,
        "connect_timeout": 20,
        "sslmode": "verify-full",
        "keepalives": 1,
        "keepalives_idle": 20,
        "keepalives_interval": 10,
        "keepalives_count": 3,
    }
    ca_raw = (env.get("LCA_DB_CA_FILE") or "").strip()
    if ca_raw:
        ca_path = Path(ca_raw)
        if not ca_path.is_absolute():
            ca_path = (CONSOLE_ROOT / ca_path).resolve()
        kwargs["sslrootcert"] = str(ca_path)
    conn = psycopg.connect(url, **kwargs)
    if readonly:
        with conn.cursor() as cur:
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
    return conn


def verify_approved_manifests(names: list[str]) -> dict[str, dict[str, Any]]:
    """Fail-Closed check that all required decisions.csv manifests are 100% human-approved."""
    meta: dict[str, dict[str, Any]] = {}
    for nm in names:
        path = DECISIONS_DIR / nm
        rows, viols = vdm.load_decision_manifest(path)
        if viols:
            raise RuntimeError(f"Manifest {nm} invalid: {[v.format() for v in viols[:5]]}")
        unapproved = [r.decision_id for r in rows if r.human_verdict not in vdm.APPROVED_VERDICTS]
        if unapproved:
            raise RuntimeError(
                f"FAIL-CLOSED: Manifest {nm} has {len(unapproved)} unapproved row(s), e.g. {unapproved[:5]}"
            )
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        meta[nm] = {"rows": len(rows), "sha256": sha}
    return meta


def chunks(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def check_pgmq_backpressure(
    ro_conn: psycopg.Connection[Any],
    *,
    high_watermark: int = 50000,
    resume_watermark: int = 40000,
    max_wait_s: int = 60,
) -> tuple[int, int]:
    """Read pgmq extraction queue depth; throttle gently if backlog exceeds high_watermark."""
    t_start = time.monotonic()
    while True:
        with ro_conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE read_ct = 0) FROM pgmq.q_dataset_extraction_jobs")
            tot, unread = cur.fetchone()
        tot, unread = int(tot), int(unread)
        if unread <= high_watermark:
            return tot, unread
        if time.monotonic() - t_start >= max_wait_s:
            print(f"  [THROTTLE] Queue unread={unread} (total={tot}); max wait reached, continuing paced.", flush=True)
            return tot, unread
        print(f"  [THROTTLE] pgmq unread={unread} > {high_watermark}; pausing 5s for workers to drain...", flush=True)
        time.sleep(5.0)
        with ro_conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE read_ct = 0) FROM pgmq.q_dataset_extraction_jobs")
            tot2, unread2 = cur.fetchone()
        if int(unread2) <= resume_watermark:
            return int(tot2), int(unread2)


def assert_no_active_fences(cur: psycopg.Cursor[Any]) -> None:
    cur.execute(
        "SELECT count(*) FROM util.dataset_flow_identity_scopes "
        "WHERE status IN ('sealed', 'running', 'primary_complete', 'derivatives_pending')"
    )
    cnt = int(cur.fetchone()[0])
    if cnt > 0:
        raise RuntimeError(f"Aborted: {cnt} active util.dataset_flow_identity_scopes fence(s)")


def log_progress(event: dict[str, Any]) -> None:
    P5_DIR.mkdir(parents=True, exist_ok=True)
    event["ts_utc"] = datetime.now(timezone.utc).isoformat()
    with (P5_DIR / "p5_progress.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def run_with_reconnect(env: dict[str, str], conn_box: list[psycopg.Connection[Any]], fn):
    for attempt in range(1, 5):
        try:
            if conn_box[0] is None or conn_box[0].closed:
                conn_box[0] = connect_db(env, readonly=False)
            return fn(conn_box[0])
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            print(f"  [WARN] Connection error on attempt {attempt}/4: {exc}; reconnecting...", flush=True)
            try:
                if conn_box[0] is not None:
                    conn_box[0].close()
            except Exception:
                pass
            conn_box[0] = None
            if attempt == 4:
                raise
            time.sleep(2.0 * attempt)


# ---------------------------------------------------------------------------
# PHASE 1: WAVE 0 (T2 — Delete 7 Oct Test Draft Procs + 3 Parent st=0 Models)
# ---------------------------------------------------------------------------
def exec_wave0(env: dict[str, str], st: dict[str, Any]) -> dict[str, Any]:
    manifests = verify_approved_manifests(["wave0_t2_decisions.csv"])
    print("[P5][Wave 0] Verifying live targets for 7 Oct test draft processes & 3 st=0 rehearsal lifecyclemodels...")

    proc_targets = sorted((r["id"].lower(), r["version"].strip()) for r in st["extra_oct_procs"])
    model_targets = sorted(WAVE0_REHEARSAL_MODELS)

    for pid, _ in proc_targets:
        assert pid not in READONLY_ST100_IDS
    for mid, _ in model_targets:
        assert mid not in READONLY_ST100_IDS

    preimages: list[dict[str, Any]] = []
    live_procs: list[dict[str, Any]] = []
    live_models: list[dict[str, Any]] = []

    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            cur.execute(
                "SELECT id::text, btrim(version::text), user_id::text, state_code, rule_verification, "
                "model_id::text, btrim(model_version::text), modified_at::text, md5(json_ordered::text), json_ordered::text "
                "FROM public.processes WHERE id = ANY(%s::uuid[])",
                ([p[0] for p in proc_targets],),
            )
            for rid, ver, uid, sc, rv, mid, mver, mod_at, md5h, jtxt in cur.fetchall():
                if (rid.lower(), ver) not in set(proc_targets):
                    continue
                assert uid.lower() == BAFU_UID and sc == 0, f"Scope violation on proc {rid}@{ver}: {uid}/{sc}"
                rec = {
                    "table": "processes",
                    "id": rid.lower(),
                    "version": ver,
                    "user_id": uid.lower(),
                    "state_code": sc,
                    "rule_verification": rv,
                    "model_id": mid,
                    "model_version": mver,
                    "modified_at": mod_at,
                    "md5": md5h,
                    "json_ordered_text": jtxt,
                }
                live_procs.append(rec)
                preimages.append(rec)

            cur.execute(
                "SELECT id::text, btrim(version::text), user_id::text, state_code, rule_verification, "
                "modified_at::text, md5(json_ordered::text), json_ordered::text, json_tg::text "
                "FROM public.lifecyclemodels WHERE id = ANY(%s::uuid[])",
                ([m[0] for m in model_targets],),
            )
            for rid, ver, uid, sc, rv, mod_at, md5h, jtxt, jtg in cur.fetchall():
                if (rid.lower(), ver) not in set(model_targets):
                    continue
                assert uid.lower() == BAFU_UID and sc == 0, f"Scope violation on model {rid}@{ver}: {uid}/{sc}"
                rec = {
                    "table": "lifecyclemodels",
                    "id": rid.lower(),
                    "version": ver,
                    "user_id": uid.lower(),
                    "state_code": sc,
                    "rule_verification": rv,
                    "modified_at": mod_at,
                    "md5": md5h,
                    "json_ordered_text": jtxt,
                    "json_tg_text": jtg,
                }
                live_models.append(rec)
                preimages.append(rec)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if preimages:
        pre_path = BACKUP_DIR / "wave0_t2_preimage.jsonl.gz"
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for r in preimages:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    deleted_procs = 0
    deleted_models = 0
    conn_box: list[Any] = [connect_db(env, readonly=False)]
    try:
        # Shard 1: Delete child processes first (<= 25 rows)
        if live_procs:
            assert len(live_procs) <= MAX_SHARD

            def _del_procs(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _w0_del_procs (id uuid, version text, expected_md5 text) ON COMMIT DROP;"
                    )
                    cur.executemany(
                        "INSERT INTO _w0_del_procs (id, version, expected_md5) VALUES (%s::uuid, %s, %s);",
                        [(r["id"], r["version"], r["md5"]) for r in live_procs],
                    )
                    cur.execute(
                        "SELECT p.id FROM public.processes p JOIN _w0_del_procs d "
                        "ON p.id = d.id AND btrim(p.version::text) = d.version "
                        "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = d.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(live_procs), f"Lock mismatch: {len(locked)} != {len(live_procs)}"
                    cur.execute(
                        "DELETE FROM public.processes p USING _w0_del_procs d "
                        "WHERE p.id = d.id AND btrim(p.version::text) = d.version "
                        "AND p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = d.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(live_procs), f"Delete count mismatch: {cur.rowcount}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_delete_draft', %s::uuid, 'processes', id, version, "
                        "jsonb_build_object('wave', 'wave0_t2', 'manifest_sha256', %s::text, 'pre_md5', expected_md5) "
                        "FROM _w0_del_procs;",
                        (BAFU_UID, manifests["wave0_t2_decisions.csv"]["sha256"]),
                    )
                conn.commit()
                return len(live_procs)

            deleted_procs = run_with_reconnect(env, conn_box, _del_procs)
            log_progress({"phase": "wave0", "shard": "w0_procs", "deleted": deleted_procs})

        # Shard 2: Delete parent st=0 rehearsal lifecyclemodels (<= 25 rows)
        if live_models:
            assert len(live_models) <= MAX_SHARD

            def _del_models(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _w0_del_models (id uuid, version text, expected_md5 text) ON COMMIT DROP;"
                    )
                    cur.executemany(
                        "INSERT INTO _w0_del_models (id, version, expected_md5) VALUES (%s::uuid, %s, %s);",
                        [(r["id"], r["version"], r["md5"]) for r in live_models],
                    )
                    cur.execute(
                        "SELECT m.id FROM public.lifecyclemodels m JOIN _w0_del_models d "
                        "ON m.id = d.id AND btrim(m.version::text) = d.version "
                        "WHERE m.user_id = %s::uuid AND m.state_code = 0 AND md5(m.json_ordered::text) = d.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(live_models), f"Model lock mismatch: {len(locked)} != {len(live_models)}"
                    cur.execute(
                        "DELETE FROM public.lifecyclemodels m USING _w0_del_models d "
                        "WHERE m.id = d.id AND btrim(m.version::text) = d.version "
                        "AND m.user_id = %s::uuid AND m.state_code = 0 AND md5(m.json_ordered::text) = d.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(live_models), f"Model delete mismatch: {cur.rowcount}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_delete_draft', %s::uuid, 'lifecyclemodels', id, version, "
                        "jsonb_build_object('wave', 'wave0_t2', 'manifest_sha256', %s::text, 'pre_md5', expected_md5) "
                        "FROM _w0_del_models;",
                        (BAFU_UID, manifests["wave0_t2_decisions.csv"]["sha256"]),
                    )
                conn.commit()
                return len(live_models)

            deleted_models = run_with_reconnect(env, conn_box, _del_models)
            log_progress({"phase": "wave0", "shard": "w0_models", "deleted": deleted_models})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()

    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.processes WHERE user_id = %s::uuid AND state_code = 0", (BAFU_UID,))
            rem_procs = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM public.lifecyclemodels WHERE user_id = %s::uuid", (BAFU_UID,))
            rem_models = int(cur.fetchone()[0])

    assert rem_procs == 11947, f"Expected 11,947 live BAFU processes post-Wave0, got {rem_procs}"
    assert rem_models == 0, f"Expected 0 live BAFU lifecyclemodels post-Wave0, got {rem_models}"
    receipt = {
        "phase": "wave0",
        "manifests": manifests,
        "deleted_oct_processes": deleted_procs,
        "deleted_rehearsal_lifecyclemodels": deleted_models,
        "live_bafu_processes_after": rem_procs,
        "live_bafu_lifecyclemodels_after": rem_models,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "wave0_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5][Wave 0] COMPLETE: deleted procs={deleted_procs}, models={deleted_models}; live procs={rem_procs}, models={rem_models}")
    return receipt


# ---------------------------------------------------------------------------
# PHASE 2: WAVE 1A (R13-A Distinct Geographic Product Flows Creation)
# ---------------------------------------------------------------------------
def exec_wave1a(env: dict[str, str], st: dict[str, Any]) -> dict[str, Any]:
    manifests = verify_approved_manifests(["wave1_t1_r13a_decisions.csv"])
    r13a_recs = st["r13a_new_flow_records"]
    all_ids = [r["id"] for r in r13a_recs]
    for fid in all_ids:
        assert fid not in READONLY_ST100_IDS

    print(f"[P5][Wave 1A] Checking existing rows among {len(r13a_recs):,} R13-A geo flows (idempotent & collision-safe)...")
    already_bafu_st0: set[tuple[str, str]] = set()
    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for ch in chunks(all_ids, 500):
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code "
                    "FROM public.flows WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, uid, sc in cur.fetchall():
                    if uid.lower() == BAFU_UID and sc == 0:
                        already_bafu_st0.add((rid.lower(), ver))
                    else:
                        raise RuntimeError(f"COLLISION on R13-A UUID {rid}@{ver}: user={uid}, state={sc}")

    todo = [r for r in r13a_recs if (r["id"], r["version"]) not in already_bafu_st0]
    print(
        f"[P5][Wave 1A] Already created (e.g. Pilot 25 / prior run): {len(already_bafu_st0):,}; "
        f"remaining to INSERT: {len(todo):,} in {(len(todo) + MAX_SHARD - 1) // MAX_SHARD} shards (<= {MAX_SHARD}/shard)."
    )

    inserted_total = 0
    shards = chunks(todo, MAX_SHARD)
    t0 = time.monotonic()
    conn_box: list[Any] = [connect_db(env, readonly=False)]
    ro_conn = connect_db(env, readonly=True)
    try:
        for s_idx, batch in enumerate(shards, start=1):
            if s_idx % 25 == 1:
                tot_q, unread_q = check_pgmq_backpressure(ro_conn)
                if s_idx > 1:
                    elapsed = time.monotonic() - t0
                    rate = inserted_total / max(elapsed, 0.1)
                    print(
                        f"  [Wave 1A] shard {s_idx - 1}/{len(shards)} | inserted={inserted_total:,}/{len(todo):,} "
                        f"| rate={rate:.1f} rows/s | pgmq_unread={unread_q} (tot={tot_q})",
                        flush=True,
                    )

            def _insert_batch(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _w1a_ins (id uuid, version text, parent_id text, orig_loc text, new_json jsonb) ON COMMIT DROP;"
                    )
                    cur.execute(
                        "INSERT INTO _w1a_ins (id, version, parent_id, orig_loc, new_json) "
                        "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::text[], %s::jsonb[]);",
                        (
                            [r["id"] for r in batch],
                            [r["version"] for r in batch],
                            [r["parent_collapsed_id"] for r in batch],
                            [r["orig_loc"] for r in batch],
                            [json.dumps(r["json_ordered"], ensure_ascii=False, separators=(",", ":")) for r in batch],
                        ),
                    )
                    cur.execute(
                        "INSERT INTO public.flows (id, version, user_id, state_code, json_ordered, rule_verification) "
                        "SELECT id, version, %s::uuid, 0, new_json::json, true FROM _w1a_ins;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(batch), f"Insert count mismatch: {cur.rowcount} != {len(batch)}"
                    cur.execute(
                        "SELECT count(*) FROM public.flows f JOIN _w1a_ins t "
                        "ON f.id = t.id AND btrim(f.version::text) = t.version "
                        "WHERE f.user_id = %s::uuid AND f.state_code = 0 AND f.json = f.json_ordered::jsonb AND f.rule_verification = true;",
                        (BAFU_UID,),
                    )
                    synced = int(cur.fetchone()[0])
                    assert synced == len(batch), f"Sync trigger check failed: {synced} != {len(batch)}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_create_geo_flow', %s::uuid, 'flows', id, version, "
                        "jsonb_build_object('wave', 'wave1a_r13a', 'shard', %s::text, 'parent_collapsed_id', parent_id, "
                        "'orig_loc', orig_loc, 'manifest_sha256', %s::text) FROM _w1a_ins;",
                        (BAFU_UID, f"w1a_{s_idx:04d}", manifests["wave1_t1_r13a_decisions.csv"]["sha256"]),
                    )
                conn.commit()
                return len(batch)

            n = run_with_reconnect(env, conn_box, _insert_batch)
            inserted_total += n
            log_progress({"phase": "wave1a", "shard": s_idx, "inserted": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()
        ro_conn.close()

    # Final verification count
    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            present = 0
            for ch in chunks(all_ids, 500):
                cur.execute(
                    "SELECT count(*) FROM public.flows WHERE id = ANY(%s::uuid[]) AND user_id = %s::uuid AND state_code = 0",
                    (ch, BAFU_UID),
                )
                present += int(cur.fetchone()[0])
    assert present == len(r13a_recs), f"Expected {len(r13a_recs)} R13-A flows present, got {present}"

    receipt = {
        "phase": "wave1a",
        "manifests": manifests,
        "already_present_before": len(already_bafu_st0),
        "inserted_this_run": inserted_total,
        "total_r13a_flows_live": present,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "wave1a_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5][Wave 1A] COMPLETE: inserted={inserted_total:,}, live_total={present:,} in {receipt['elapsed_seconds']}s")
    return receipt


# ---------------------------------------------------------------------------
# PHASE 3: WAVES 1B-3A RETAINED FLOWS SINGLE-PASS UPDATE
# ---------------------------------------------------------------------------
def exec_wave1_3_flows(env: dict[str, str], st: dict[str, Any]) -> dict[str, Any]:
    manifests = verify_approved_manifests(
        [
            "wave2_t4_ef_decisions.csv",
            "wave2_t8_schema_decisions.csv",
            "wave3_t7_t9_t10_decisions.csv",
        ]
    )
    cleaned_flows = st["cleaned_flows"]
    bafu_flows_raw = st["bafu_flows_raw"]
    retained_ids = sorted(fid for fid in cleaned_flows if fid in bafu_flows_raw)
    for fid in retained_ids:
        assert fid not in READONLY_ST100_IDS

    print(f"[P5][Wave 1-3 Flows] Fetching live pre-images for {len(retained_ids):,} retained BAFU flows...")
    live_meta: dict[tuple[str, str], dict[str, Any]] = {}
    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for ch in chunks(retained_ids, 250):
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code, rule_verification, "
                    "modified_at::text, md5(json_ordered::text), json_ordered::text "
                    "FROM public.flows WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, uid, sc, rv, mod_at, md5h, jtxt in cur.fetchall():
                    key = (rid.lower(), ver)
                    target = cleaned_flows.get(rid.lower())
                    if target is None or target["version"] != ver:
                        continue
                    assert uid.lower() == BAFU_UID and sc == 0, f"Scope violation on flow {key}: {uid}/{sc}"
                    live_meta[key] = {
                        "table": "flows",
                        "id": rid.lower(),
                        "version": ver,
                        "user_id": uid.lower(),
                        "state_code": sc,
                        "rule_verification": rv,
                        "modified_at": mod_at,
                        "md5": md5h,
                        "json_ordered_text": jtxt,
                    }

    todo: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    already_clean = 0
    for fid in retained_ids:
        rec = cleaned_flows[fid]
        key = (fid, rec["version"])
        lm = live_meta[key]
        live_doc = json.loads(lm["json_ordered_text"])
        if live_doc == rec["json_ordered"] and lm["rule_verification"] is True:
            already_clean += 1
            continue
        target_str = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
        todo.append((rec, lm, target_str))

    print(
        f"[P5][Wave 1-3 Flows] Already clean: {already_clean:,}; remaining to UPDATE: {len(todo):,} "
        f"in {(len(todo) + MAX_SHARD - 1) // MAX_SHARD} shards."
    )

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    pre_path = BACKUP_DIR / "wave1_3_flows_preimage.jsonl.gz"
    if todo and not pre_path.exists():
        print(f"[P5][Wave 1-3 Flows] Writing compressed pre-image backup -> {pre_path.name}...")
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for _, lm, _ in todo:
                fh.write(json.dumps(lm, ensure_ascii=False) + "\n")

    manifest_shas = {k: v["sha256"] for k, v in manifests.items()}
    updated_total = 0
    shards = chunks(todo, MAX_SHARD)
    t0 = time.monotonic()
    conn_box: list[Any] = [connect_db(env, readonly=False)]
    ro_conn = connect_db(env, readonly=True)
    try:
        for s_idx, batch in enumerate(shards, start=1):
            if s_idx % 30 == 1:
                tot_q, unread_q = check_pgmq_backpressure(ro_conn)
                if s_idx > 1:
                    elapsed = time.monotonic() - t0
                    rate = updated_total / max(elapsed, 0.1)
                    print(
                        f"  [Wave 1-3 Flows] shard {s_idx - 1}/{len(shards)} | updated={updated_total:,}/{len(todo):,} "
                        f"| rate={rate:.1f} rows/s | pgmq_unread={unread_q} (tot={tot_q})",
                        flush=True,
                    )

            def _upd_batch(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _wf_upd "
                        "(id uuid, version text, expected_md5 text, orig_mod timestamptz, new_json jsonb) ON COMMIT DROP;"
                    )
                    cur.execute(
                        "INSERT INTO _wf_upd (id, version, expected_md5, orig_mod, new_json) "
                        "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::timestamptz[], %s::jsonb[]);",
                        (
                            [rec["id"] for rec, _, _ in batch],
                            [rec["version"] for rec, _, _ in batch],
                            [lm["md5"] for _, lm, _ in batch],
                            [lm["modified_at"] for _, lm, _ in batch],
                            [jstr for _, _, jstr in batch],
                        ),
                    )
                    cur.execute(
                        "SELECT f.id FROM public.flows f JOIN _wf_upd t "
                        "ON f.id = t.id AND btrim(f.version::text) = t.version "
                        "WHERE f.user_id = %s::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(batch), f"Flow lock mismatch on shard {s_idx}: {len(locked)} != {len(batch)}"
                    cur.execute(
                        "UPDATE public.flows f SET json_ordered = t.new_json::json, rule_verification = true "
                        "FROM _wf_upd t "
                        "WHERE f.id = t.id AND btrim(f.version::text) = t.version "
                        "AND f.user_id = %s::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(batch), f"Flow update count mismatch: {cur.rowcount} != {len(batch)}"
                    cur.execute(
                        "SELECT count(*) FROM public.flows f JOIN _wf_upd t "
                        "ON f.id = t.id AND btrim(f.version::text) = t.version "
                        "WHERE f.user_id = %s::uuid AND f.state_code = 0 AND f.json = f.json_ordered::jsonb "
                        "AND f.modified_at > t.orig_mod AND f.rule_verification = true;",
                        (BAFU_UID,),
                    )
                    synced = int(cur.fetchone()[0])
                    assert synced == len(batch), f"Flow sync check failed: {synced} != {len(batch)}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_save_draft', %s::uuid, 'flows', id, version, "
                        "jsonb_build_object('wave', 'wave1_3_flows', 'shard', %s::text, 'pre_md5', expected_md5, 'manifests', %s::jsonb) "
                        "FROM _wf_upd;",
                        (BAFU_UID, f"wf_{s_idx:04d}", json.dumps(manifest_shas)),
                    )
                conn.commit()
                return len(batch)

            n = run_with_reconnect(env, conn_box, _upd_batch)
            updated_total += n
            log_progress({"phase": "wave1_3_flows", "shard": s_idx, "updated": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()
        ro_conn.close()

    receipt = {
        "phase": "wave1_3_flows",
        "manifests": manifests,
        "retained_total": len(retained_ids),
        "already_clean_before": already_clean,
        "updated_this_run": updated_total,
        "preimage_backup": str(pre_path),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "wave1_3_flows_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5][Wave 1-3 Flows] COMPLETE: updated={updated_total:,} (already_clean={already_clean:,}) in {receipt['elapsed_seconds']}s")
    return receipt


# ---------------------------------------------------------------------------
# PHASE 4: WAVES 1-3 PROCESSES SINGLE-PASS ATOMIC CONVERGENCE
# ---------------------------------------------------------------------------
def exec_wave1_3_procs(env: dict[str, str], st: dict[str, Any]) -> dict[str, Any]:
    manifests = verify_approved_manifests(
        [
            "wave1_t1_r13a_decisions.csv",
            "wave1_t6_units_decisions.csv",
            "wave2_t4_ef_decisions.csv",
            "wave2_t8_schema_decisions.csv",
            "wave3_t7_t9_t10_decisions.csv",
        ]
    )
    cleaned_procs = st["cleaned_procs"]
    proc_ids = sorted(cleaned_procs.keys())
    for uid in proc_ids:
        assert uid not in READONLY_ST100_IDS

    print(f"[P5][Wave 1-3 Procs] Fetching lightweight live metadata + md5 locks for {len(proc_ids):,} BAFU processes...", flush=True)
    t_fetch = time.monotonic()
    live_meta: dict[tuple[str, str], dict[str, Any]] = {}
    today_modified_ids: list[str] = []
    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for ch in chunks(proc_ids, 500):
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
                    if str(mod_at) >= "2026-12-04":
                        today_modified_ids.append(rid.lower())

            # Fetch live JSON only for rows already touched today (e.g. Pilot 25 or resumed run)
            today_live_docs: dict[tuple[str, str], Any] = {}
            for ch in chunks(today_modified_ids, 100):
                cur.execute(
                    "SELECT id::text, btrim(version::text), json_ordered::text "
                    "FROM public.processes WHERE id = ANY(%s::uuid[])",
                    (ch,),
                )
                for rid, ver, jtxt in cur.fetchall():
                    today_live_docs[(rid.lower(), ver)] = json.loads(jtxt) if jtxt else None

    print(
        f"[P5][Wave 1-3 Procs] Fetched {len(live_meta):,} live metadata+md5 rows "
        f"(today_modified={len(today_modified_ids):,}) in {time.monotonic() - t_fetch:.1f}s.",
        flush=True,
    )
    assert len(live_meta) == len(proc_ids), f"Missing live processes: {len(live_meta)} != {len(proc_ids)}"

    bafu_procs_raw = st["bafu_procs_raw"]
    slim_todo: list[tuple[str, str, str, str, str]] = []
    meta_backup_rows: list[dict[str, Any]] = []
    already_clean = 0
    for uid in proc_ids:
        rec = cleaned_procs[uid]
        key = (uid, rec["version"])
        lm = live_meta[key]
        if key in today_live_docs:
            if today_live_docs[key] == rec["json_ordered"] and lm["rule_verification"] is True:
                already_clean += 1
                continue
        else:
            if bafu_procs_raw[uid]["json_ordered"] == rec["json_ordered"] and lm["rule_verification"] is True:
                already_clean += 1
                continue
        target_str = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
        slim_todo.append((rec["id"], rec["version"], lm["md5"], lm["modified_at"], target_str))
        meta_backup_rows.append(lm)

    print(
        f"[P5][Wave 1-3 Procs] Already clean (Pilot 25 / resumed): {already_clean:,}; "
        f"remaining to UPDATE: {len(slim_todo):,} in {(len(slim_todo) + MAX_SHARD - 1) // MAX_SHARD} shards.",
        flush=True,
    )

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    pre_path = BACKUP_DIR / "wave1_3_procs_live_pre_md5.jsonl.gz"
    if meta_backup_rows and not pre_path.exists():
        print(
            f"[P5][Wave 1-3 Procs] Recording live pre-image md5 manifest -> {pre_path.name} "
            "(full pre-cleaning JSON preserved in snapshot/bafu_processes.jsonl.gz)...",
            flush=True,
        )
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for lm in meta_backup_rows:
                fh.write(json.dumps(lm, ensure_ascii=False) + "\n")
    live_meta.clear()
    meta_backup_rows.clear()
    today_live_docs.clear()

    manifest_shas = {k: v["sha256"] for k, v in manifests.items()}
    updated_total = 0
    shards = chunks(slim_todo, MAX_SHARD)
    t0 = time.monotonic()
    conn_box: list[Any] = [connect_db(env, readonly=False)]
    ro_conn = connect_db(env, readonly=True)
    try:
        for s_idx, batch in enumerate(shards, start=1):
            if s_idx % 20 == 1:
                tot_q, unread_q = check_pgmq_backpressure(ro_conn)
                if s_idx > 1:
                    elapsed = time.monotonic() - t0
                    rate = updated_total / max(elapsed, 0.1)
                    eta_s = (len(slim_todo) - updated_total) / max(rate, 0.1)
                    print(
                        f"  [Wave 1-3 Procs] shard {s_idx - 1}/{len(shards)} | updated={updated_total:,}/{len(slim_todo):,} "
                        f"| rate={rate:.1f} rows/s | eta={eta_s / 60:.1f}m | pgmq_unread={unread_q} (tot={tot_q})",
                        flush=True,
                    )

            def _upd_proc_batch(conn: psycopg.Connection[Any]) -> int:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s';")
                    cur.execute("SET LOCAL statement_timeout = '60s';")
                    assert_no_active_fences(cur)
                    cur.execute(
                        "CREATE TEMP TABLE _wp_upd "
                        "(id uuid, version text, expected_md5 text, orig_mod timestamptz, new_json jsonb) ON COMMIT DROP;"
                    )
                    cur.execute(
                        "INSERT INTO _wp_upd (id, version, expected_md5, orig_mod, new_json) "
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
                        "SELECT p.id FROM public.processes p JOIN _wp_upd t "
                        "ON p.id = t.id AND btrim(p.version::text) = t.version "
                        "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5 "
                        "FOR UPDATE;",
                        (BAFU_UID,),
                    )
                    locked = cur.fetchall()
                    assert len(locked) == len(batch), f"Proc lock mismatch on shard {s_idx}: {len(locked)} != {len(batch)}"
                    cur.execute(
                        "UPDATE public.processes p SET json_ordered = t.new_json::json, rule_verification = true "
                        "FROM _wp_upd t "
                        "WHERE p.id = t.id AND btrim(p.version::text) = t.version "
                        "AND p.user_id = %s::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5;",
                        (BAFU_UID,),
                    )
                    assert cur.rowcount == len(batch), f"Proc update count mismatch: {cur.rowcount} != {len(batch)}"
                    cur.execute(
                        "SELECT count(*) FROM public.processes p JOIN _wp_upd t "
                        "ON p.id = t.id AND btrim(p.version::text) = t.version "
                        "WHERE p.user_id = %s::uuid AND p.state_code = 0 AND p.json = p.json_ordered::jsonb "
                        "AND p.modified_at > t.orig_mod AND p.rule_verification = true;",
                        (BAFU_UID,),
                    )
                    synced = int(cur.fetchone()[0])
                    assert synced == len(batch), f"Proc sync check failed: {synced} != {len(batch)}"
                    cur.execute(
                        "INSERT INTO private.command_audit_log "
                        "(command, actor_user_id, target_table, target_id, target_version, payload) "
                        "SELECT 'bafu_fusion_sql_save_draft', %s::uuid, 'processes', id, version, "
                        "jsonb_build_object('wave', 'wave1_3_procs', 'shard', %s::text, 'pre_md5', expected_md5, 'manifests', %s::jsonb) "
                        "FROM _wp_upd;",
                        (BAFU_UID, f"wp_{s_idx:04d}", json.dumps(manifest_shas)),
                    )
                conn.commit()
                return len(batch)

            n = run_with_reconnect(env, conn_box, _upd_proc_batch)
            updated_total += n
            log_progress({"phase": "wave1_3_procs", "shard": s_idx, "updated": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()
        ro_conn.close()

    receipt = {
        "phase": "wave1_3_procs",
        "manifests": manifests,
        "processes_total": len(proc_ids),
        "already_clean_before": already_clean,
        "updated_this_run": updated_total,
        "preimage_backup": str(pre_path),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "wave1_3_procs_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5][Wave 1-3 Procs] COMPLETE: updated={updated_total:,} (already_clean={already_clean:,}) in {receipt['elapsed_seconds']}s")
    return receipt


# ---------------------------------------------------------------------------
# PHASE 5: WAVE 3B (T11 LIVE FULL-DB 0-INBOUND AUDIT & ORPHAN DELETION)
# ---------------------------------------------------------------------------
def exec_wave3b_orphans(env: dict[str, str]) -> dict[str, Any]:
    manifests = verify_approved_manifests(["wave3_t11_orphans_decisions.csv"])
    rows, _ = vdm.load_decision_manifest(DECISIONS_DIR / "wave3_t11_orphans_decisions.csv")

    candidates_by_tbl: dict[str, list[tuple[str, str]]] = {
        "flows": [],
        "flowproperties": [],
        "unitgroups": [],
        "sources": [],
    }
    for r in rows:
        assert r.action == "DELETE_BAFU_ORPHAN"
        tbl, rest = r.entity_key.split(":", 1)
        eid, ever = rest.split("@", 1)
        assert tbl in candidates_by_tbl, f"Unexpected orphan table {tbl}"
        assert eid not in READONLY_ST100_IDS, f"HARD BLOCK: {eid} is st=100 readonly!"
        candidates_by_tbl[tbl].append((eid, ever))

    print("[P5][Wave 3B] Running LIVE FULL-DB inbound reference audit across ALL owners & ALL state_codes...")
    t0 = time.monotonic()
    referenced_flows: set[str] = set()
    referenced_fps: set[str] = set()
    referenced_ugs: set[str] = set()
    referenced_sources: set[str] = set()

    cand_flow_ids = {i for i, _ in candidates_by_tbl["flows"]}
    cand_fp_ids = {i for i, _ in candidates_by_tbl["flowproperties"]}
    cand_ug_ids = {i for i, _ in candidates_by_tbl["unitgroups"]}
    cand_src_ids = {i for i, _ in candidates_by_tbl["sources"]}

    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            # 1) Check ALL processes in entire DB (all owners, all state_codes) for flow & source refs
            cur.execute("SET statement_timeout = 300000;")
            print("  [Audit 1/5] Scanning ALL public.processes exchange flow references...")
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
                if fid in cand_flow_ids:
                    referenced_flows.add(fid)

            # 2) Check ALL lifecyclemodels in entire DB for flow refs
            print("  [Audit 2/5] Scanning ALL public.lifecyclemodels references...")
            cur.execute("SELECT json_ordered::text FROM public.lifecyclemodels")
            for (jtxt,) in cur.fetchall():
                if not jtxt:
                    continue
                jl = jtxt.lower()
                for fid in cand_flow_ids:
                    if fid in jl:
                        referenced_flows.add(fid)
                for sid in cand_src_ids:
                    if sid in jl:
                        referenced_sources.add(sid)

            # 3) Check ALL lciamethods in entire DB for candidate flow refs
            print("  [Audit 3/5] Scanning ALL public.lciamethods characterisation factor flow references...")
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
                if fid in cand_flow_ids:
                    referenced_flows.add(fid)

            # 4) Check ALL public.flows (excluding candidates we're about to delete) for FP refs & preceding-version flow refs
            print("  [Audit 4/5] Scanning ALL remaining public.flows for flowproperty & preceding flow refs...")
            cur.execute(
                """
                SELECT DISTINCT lower(btrim(fp->'referenceToFlowPropertyDataSet'->>'@refObjectId'))
                FROM public.flows AS f,
                LATERAL jsonb_array_elements(
                  CASE jsonb_typeof(f.json_ordered::jsonb #> '{flowDataSet,flowProperties,flowProperty}')
                    WHEN 'array' THEN f.json_ordered::jsonb #> '{flowDataSet,flowProperties,flowProperty}'
                    WHEN 'object' THEN jsonb_build_array(f.json_ordered::jsonb #> '{flowDataSet,flowProperties,flowProperty}')
                    ELSE '[]'::jsonb
                  END
                ) AS fp
                WHERE NOT (f.user_id = %s::uuid AND f.state_code = 0 AND f.id = ANY(%s::uuid[]))
                  AND fp->'referenceToFlowPropertyDataSet'->>'@refObjectId' IS NOT NULL
                """,
                (BAFU_UID, sorted(cand_flow_ids - referenced_flows)),
            )
            for (fpid,) in cur.fetchall():
                if fpid in cand_fp_ids:
                    referenced_fps.add(fpid)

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
                if fid in cand_flow_ids:
                    referenced_flows.add(fid)

            # 5) Check remaining flowproperties for UG refs & check ALL tables for candidate source refs
            print("  [Audit 5/5] Scanning unitgroup & source references across live DB...")
            cur.execute(
                """
                SELECT DISTINCT lower(btrim(
                  fp.json_ordered::jsonb #>> '{flowPropertyDataSet,flowPropertiesInformation,quantitativeReference,referenceToReferenceUnitGroup,@refObjectId}'
                ))
                FROM public.flowproperties AS fp
                WHERE NOT (fp.user_id = %s::uuid AND fp.state_code = 0 AND fp.id = ANY(%s::uuid[]))
                """,
                (BAFU_UID, sorted(cand_fp_ids - referenced_fps)),
            )
            for (ugid,) in cur.fetchall():
                if ugid in cand_ug_ids:
                    referenced_ugs.add(ugid)

            if cand_src_ids:
                src_regex = "|".join(sorted(cand_src_ids))
                for tbl in ("processes", "flows", "flowproperties", "unitgroups", "sources"):
                    cur.execute(
                        f"SELECT id::text, json_ordered::text FROM public.{tbl} WHERE json_ordered::text ~* %s",
                        (src_regex,),
                    )
                    for rid, jtxt in cur.fetchall():
                        if tbl == "sources" and rid.lower() in cand_src_ids:
                            continue
                        jl = (jtxt or "").lower()
                        for sid in cand_src_ids:
                            if sid in jl:
                                referenced_sources.add(sid)

    print(
        f"[P5][Wave 3B] Live audit finished: skipped_referenced -> flows={len(referenced_flows)}, "
        f"fps={len(referenced_fps)}, ugs={len(referenced_ugs)}, sources={len(referenced_sources)}"
    )

    skipped_map = {
        "flows": sorted(referenced_flows),
        "flowproperties": sorted(referenced_fps),
        "unitgroups": sorted(referenced_ugs),
        "sources": sorted(referenced_sources),
    }

    # Fetch live pre-images for all confirmed 0-inbound orphans
    delete_order = ("flows", "flowproperties", "unitgroups", "sources")
    live_to_delete: dict[str, list[dict[str, Any]]] = {t: [] for t in delete_order}
    all_preimages: list[dict[str, Any]] = []

    with connect_db(env, readonly=True) as ro:
        with ro.cursor() as cur:
            for tbl in delete_order:
                skip_ids = set(skipped_map[tbl])
                pair_set = {(i, v) for i, v in candidates_by_tbl[tbl] if i not in skip_ids}
                if not pair_set:
                    continue
                for ch in chunks(sorted({i for i, _ in pair_set}), 300):
                    cur.execute(
                        f"SELECT id::text, btrim(version::text), user_id::text, state_code, rule_verification, "
                        f"modified_at::text, md5(json_ordered::text), json_ordered::text "
                        f"FROM public.{tbl} WHERE id = ANY(%s::uuid[])",
                        (ch,),
                    )
                    for rid, ver, uid, sc, rv, mod_at, md5h, jtxt in cur.fetchall():
                        if (rid.lower(), ver) not in pair_set:
                            continue
                        if uid.lower() != BAFU_UID or sc != 0 or rid.lower() in READONLY_ST100_IDS:
                            print(f"  [SKIP-SAFETY] {tbl}:{rid}@{ver} uid={uid} sc={sc}")
                            continue
                        rec = {
                            "table": tbl,
                            "id": rid.lower(),
                            "version": ver,
                            "user_id": uid.lower(),
                            "state_code": sc,
                            "rule_verification": rv,
                            "modified_at": mod_at,
                            "md5": md5h,
                            "json_ordered_text": jtxt,
                        }
                        live_to_delete[tbl].append(rec)
                        all_preimages.append(rec)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    pre_path = BACKUP_DIR / "wave3b_orphans_preimage.jsonl.gz"
    if all_preimages and not pre_path.exists():
        print(f"[P5][Wave 3B] Backing up {len(all_preimages):,} orphan pre-images -> {pre_path.name}...")
        with gzip.open(pre_path, "wt", encoding="utf-8") as fh:
            for r in all_preimages:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    deleted_counts: dict[str, int] = {t: 0 for t in delete_order}
    conn_box: list[Any] = [connect_db(env, readonly=False)]
    try:
        for tbl in delete_order:
            items = live_to_delete[tbl]
            if not items:
                continue
            shards = chunks(items, MAX_SHARD)
            print(f"[P5][Wave 3B] Deleting {len(items):,} confirmed 0-inbound {tbl} in {len(shards)} shards...")
            for s_idx, batch in enumerate(shards, start=1):
                if s_idx % 30 == 0:
                    print(f"  [Wave 3B {tbl}] shard {s_idx}/{len(shards)} | deleted={deleted_counts[tbl]:,}/{len(items):,}", flush=True)

                def _del_batch(conn: psycopg.Connection[Any]) -> int:
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '5s';")
                        cur.execute("SET LOCAL statement_timeout = '60s';")
                        assert_no_active_fences(cur)
                        cur.execute(
                            "CREATE TEMP TABLE _w3b_del (id uuid, version text, expected_md5 text) ON COMMIT DROP;"
                        )
                        cur.execute(
                            "INSERT INTO _w3b_del (id, version, expected_md5) "
                            "SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[]);",
                            (
                                [r["id"] for r in batch],
                                [r["version"] for r in batch],
                                [r["md5"] for r in batch],
                            ),
                        )
                        cur.execute(
                            f"SELECT t.id FROM public.{tbl} t JOIN _w3b_del d "
                            "ON t.id = d.id AND btrim(t.version::text) = d.version "
                            "WHERE t.user_id = %s::uuid AND t.state_code = 0 AND md5(t.json_ordered::text) = d.expected_md5 "
                            "FOR UPDATE;",
                            (BAFU_UID,),
                        )
                        locked = cur.fetchall()
                        assert len(locked) == len(batch), f"Orphan lock mismatch {tbl} shard {s_idx}: {len(locked)} != {len(batch)}"
                        cur.execute(
                            f"DELETE FROM public.{tbl} t USING _w3b_del d "
                            "WHERE t.id = d.id AND btrim(t.version::text) = d.version "
                            "AND t.user_id = %s::uuid AND t.state_code = 0 AND md5(t.json_ordered::text) = d.expected_md5;",
                            (BAFU_UID,),
                        )
                        assert cur.rowcount == len(batch), f"Orphan delete count mismatch: {cur.rowcount}"
                        cur.execute(
                            "INSERT INTO private.command_audit_log "
                            "(command, actor_user_id, target_table, target_id, target_version, payload) "
                            "SELECT 'bafu_fusion_sql_delete_orphan', %s::uuid, %s::text, id, version, "
                            "jsonb_build_object('wave', 'wave3b_t11_orphans', 'shard', %s::text, 'pre_md5', expected_md5, 'manifest_sha256', %s::text) "
                            "FROM _w3b_del;",
                            (
                                BAFU_UID,
                                tbl,
                                f"w3b_{tbl}_{s_idx:04d}",
                                manifests["wave3_t11_orphans_decisions.csv"]["sha256"],
                            ),
                        )
                    conn.commit()
                    return len(batch)

                n = run_with_reconnect(env, conn_box, _del_batch)
                deleted_counts[tbl] += n
                log_progress({"phase": "wave3b_orphans", "table": tbl, "shard": s_idx, "deleted": n})
    finally:
        if conn_box[0] is not None:
            conn_box[0].close()

    receipt = {
        "phase": "wave3b_orphans",
        "manifests": manifests,
        "skipped_due_to_live_inbound_refs": {k: len(v) for k, v in skipped_map.items()},
        "skipped_details": {k: v[:20] for k, v in skipped_map.items()},
        "deleted_counts": deleted_counts,
        "preimage_backup": str(pre_path),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    (RECEIPT_DIR / "wave3b_orphans_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[P5][Wave 3B] COMPLETE: deleted={deleted_counts}, skipped={receipt['skipped_due_to_live_inbound_refs']} in {receipt['elapsed_seconds']}s")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description="P5 BAFU Governed Full-Wave Executor (v3.6).")
    parser.add_argument(
        "--phase",
        choices=("wave0", "wave1a", "wave1_3_flows", "wave1_3_procs", "wave3b_orphans", "all"),
        required=True,
    )
    args = parser.parse_args()
    env = load_console_env()

    st: dict[str, Any] | None = None
    if args.phase in ("wave0", "wave1a", "wave1_3_flows", "wave1_3_procs", "all"):
        st = p3.build_cleaned_bafu_state()

    if args.phase in ("wave0", "all"):
        assert st is not None
        exec_wave0(env, st)
    if args.phase in ("wave1a", "all"):
        assert st is not None
        exec_wave1a(env, st)
    if args.phase in ("wave1_3_flows", "all"):
        assert st is not None
        exec_wave1_3_flows(env, st)
    if args.phase in ("wave1_3_procs", "all"):
        assert st is not None
        exec_wave1_3_procs(env, st)
    if args.phase in ("wave3b_orphans", "all"):
        exec_wave3b_orphans(env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
````
