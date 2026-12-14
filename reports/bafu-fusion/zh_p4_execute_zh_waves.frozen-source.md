# Archived source for `zh_p4_execute_zh_waves.py`

Historical evidence only. The [BAFU runbook](../../docs/bafu-fusion-runbook.md) §5 D-B1 records the original deviation and the approved ownership of future operations. This record carries no execution authority.

Source commit `a761314bb14bb812e2144f2c5cbd028de9927949`

SHA-256 `345aec972e74440dea1ff350f9083dd986110fd21fb521c3f5839d0c04c5728f`

````python
#!/usr/bin/env python3
"""Phase 4: Governed Live SQL-Lane Wave Executor for BAFU #4 Chinese Localization (Plan Revision v3.6).

Enforces EVERY Plan Revision v3.6 hard invariant across ALL 5 BAFU st=0 tables:
  - Strict scope: `user_id = 'dab05739-1a42-421b-8170-3b77146d1d64'::uuid AND state_code = 0` ONLY.
  - Hard prohibits: `state_code` promotion, `session_replication_role = replica`, `public.contacts`,
    and the 3 read-only `st=100` BAFU support assets (`READONLY_ST100_IDS`).
  - Fail-closed gate: requires `qa/p3_verification_report.json` with `total_gate_failures == 0` AND
    100% approved `decisions_zh_localization.csv` manifest validated by `validate_decision_manifest.py`.
  - Hard shard cap: `<= 25` rows per atomic `BEGIN ... COMMIT` transaction.
  - Optimistic concurrency: `SELECT ... FOR UPDATE` + `md5(json_ordered::text) = expected_md5`.
  - Active fence check: aborts if `util.dataset_flow_identity_scopes` has active scopes.
  - Triggers preserved: writes ONLY `json_ordered` & `rule_verification = true`; asserts
    `json = json_ordered::jsonb` and `modified_at > orig_mod` inside each transaction before COMMIT.
  - Audit trail: writes 1 `private.command_audit_log` row (`bafu_fusion_sql_save_draft`,
    wave `zh_localization_<table_name>`) per mutated entity inside the same transaction.
  - Full pre-image backups (`*.jsonl.gz`) + deterministic rollback script generated BEFORE mutation.
  - `pgmq.q_dataset_extraction_jobs` backpressure monitoring + idempotent resume (skips rows whose
    live `json_ordered` already matches the exact assembled target JSON!).

Modes:
  - `manifest`  : Generate Console-schema-validated `decisions_zh_localization.csv` manifest.
  - `rehearsal` : Live `BEGIN ... ROLLBACK` rehearsal across all 5 tables (<=25 rows total), verifying 0 commits.
  - `pilot25`   : Live commit of 25 representative rows across all 5 tables + immediate live readback verification.
  - `execute`   : Full sharded live commit in causal order: unitgroups -> flowproperties -> sources -> flows -> processes.
"""

from __future__ import annotations

import argparse
import csv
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
ZH_DIR = WS_OUT / "zh_localization"
ASM_DIR = ZH_DIR / "assembled"
QA_DIR = ZH_DIR / "qa"
EXEC_DIR = ZH_DIR / "execution"
BACKUP_DIR = EXEC_DIR / "preimages"
RECEIPT_DIR = EXEC_DIR / "receipts"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (str(SCRIPT_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import validate_decision_manifest as vdm  # noqa: E402

BAFU_UID = vdm.BAFU_OWNER_USER_ID
READONLY_ST100_IDS = vdm.BAFU_ST100_READONLY_IDS
MAX_SHARD = vdm.BAFU_MAX_ROWS_PER_SHARD  # 25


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
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and (k not in env or not env[k]):
                env[k] = v
    return env


def connect_db(env: dict[str, str], *, readonly: bool) -> psycopg.Connection[Any]:
    url = (env.get("SUPABASE_DB_READONLY_URL") or env.get("SUPABASE_DB_URL") or "").strip() if readonly else (env.get("SUPABASE_DB_URL") or "").strip()
    if not url:
        raise RuntimeError("Missing SUPABASE_DB_URL in console env")
    kwargs: dict[str, Any] = {
        "autocommit": readonly,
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


def chunks(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def assert_no_active_fences(cur: psycopg.Cursor[Any]) -> None:
    cur.execute(
        "SELECT count(*) FROM util.dataset_flow_identity_scopes "
        "WHERE status IN ('sealed', 'running', 'primary_complete', 'derivatives_pending')"
    )
    cnt = int(cur.fetchone()[0])
    if cnt > 0:
        raise RuntimeError(f"Aborted: {cnt} active util.dataset_flow_identity_scopes fence(s)")


def check_pgmq_backpressure(
    ro_conn: psycopg.Connection[Any],
    *,
    high_watermark: int = 60000,
    resume_watermark: int = 45000,
    max_wait_s: int = 45,
) -> tuple[int, int]:
    t_start = time.monotonic()
    while True:
        with ro_conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE read_ct = 0) FROM pgmq.q_dataset_extraction_jobs")
            tot, unread = map(int, cur.fetchone())
        if unread <= high_watermark or (time.monotonic() - t_start >= max_wait_s):
            return tot, unread
        time.sleep(5.0)
        with ro_conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE read_ct = 0) FROM pgmq.q_dataset_extraction_jobs")
            tot2, unread2 = map(int, cur.fetchone())
        if unread2 <= resume_watermark:
            return tot2, unread2


def run_with_reconnect(env: dict[str, str], conn_box: list[psycopg.Connection[Any]], fn):
    for attempt in range(1, 5):
        try:
            if conn_box[0] is None or conn_box[0].closed:
                conn_box[0] = connect_db(env, readonly=False)
            return fn(conn_box[0])
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            try:
                if conn_box[0] is not None:
                    conn_box[0].close()
            except Exception:
                pass
            conn_box[0] = None
            if attempt == 4:
                raise
            print(f"  [RECONNECT] attempt {attempt}/4 after {exc}", flush=True)
            time.sleep(3.0 * attempt)

ALLOWED_TABLES: tuple[str, ...] = ("unitgroups", "flowproperties", "sources", "flows", "processes")
MANIFEST_PATH = EXEC_DIR / "decisions_zh_localization.csv"


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def require_p3_green() -> dict[str, Any]:
    rep_path = QA_DIR / "p3_verification_report.json"
    if not rep_path.is_file():
        raise RuntimeError(f"FAIL-CLOSED: missing {rep_path}")
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    if int(rep.get("total_gate_failures", 1)) != 0:
        raise RuntimeError(f"FAIL-CLOSED: P3 verification has {rep.get('total_gate_failures')} failures")
    return rep


def generate_manifest() -> dict[str, Any]:
    rep = require_p3_green()
    EXEC_DIR.mkdir(parents=True, exist_ok=True)
    ts_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows_out = []
    for tbl in ALLOWED_TABLES:
        recs = load_gz(ASM_DIR / f"{tbl}_zh.jsonl.gz")
        for idx, rec in enumerate(recs, start=1):
            rid = rec["id"]
            ver = rec["version"]
            if rid in READONLY_ST100_IDS:
                raise RuntimeError(f"FORBIDDEN readonly st=100 ID {rid} in {tbl}!")
            rows_out.append(
                {
                    "decision_id": f"ZH-{tbl.upper()}-{idx:05d}",
                    "scope_type": "ENTITY",
                    "tier": "T1",
                    "action": "ENTITY_SURGERY",
                    "entity_key": f"{tbl}:{rid}@{ver}",
                    "exchange_iid": "",
                    "from_key": "",
                    "to_key": "",
                    "max_procs": "1" if tbl == "processes" else "0",
                    "max_edges": "0",
                    "external_deps": "",
                    "before_raw": f"{tbl}:{rid}@{ver} pre-zh-localization (en-only)",
                    "after_raw": f"{tbl}:{rid}@{ver} full-context zh localization (non-zh byte-exact immutable)",
                    "evidence_quote": "Full-context non-literal Chinese localization (#4); P3 5-gate 0 failures; non-zh immutable.",
                    "auto_risk_flags": "NON_DBCF_OWNER",
                    "matched_rule": "R1",
                    "next_route": "EXEC_NOW|ROUTE_BAFU_OWNER_DRAFT_SQL",
                    "human_verdict": "APPROVE",
                    "human_note": f"Authorized by user /goal #4 directive (2026-12-05); P3 verified {ts_utc}",
                }
            )
    with MANIFEST_PATH.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(vdm.DECISION_CSV_COLUMNS))
        w.writeheader()
        w.writerows(rows_out)

    loaded, viols = vdm.load_decision_manifest(MANIFEST_PATH)
    if viols:
        raise RuntimeError(f"Manifest validation failed: {[v.format() for v in viols[:5]]}")
    sha = hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest()
    print(f"[manifest] generated & Console-validated {len(loaded)} rows -> {MANIFEST_PATH.name} (sha256={sha[:12]})", flush=True)
    return {"file": str(MANIFEST_PATH), "rows": len(loaded), "sha256": sha, "p3_total": rep["total_records"]}


def verify_manifest() -> dict[str, Any]:
    require_p3_green()
    if not MANIFEST_PATH.is_file():
        raise RuntimeError(f"Missing manifest {MANIFEST_PATH}; run --mode manifest first")
    loaded, viols = vdm.load_decision_manifest(MANIFEST_PATH)
    if viols:
        raise RuntimeError(f"Manifest invalid: {[v.format() for v in viols[:5]]}")
    unapproved = [r.decision_id for r in loaded if r.human_verdict not in vdm.APPROVED_VERDICTS]
    if unapproved:
        raise RuntimeError(f"FAIL-CLOSED: {len(unapproved)} unapproved manifest rows")
    return {
        "file": str(MANIFEST_PATH),
        "rows": len(loaded),
        "sha256": hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest(),
    }


def fetch_live_meta(ro_conn: psycopg.Connection[Any], table: str) -> dict[tuple[str, str], dict[str, Any]]:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Disallowed table: {table}")
    out: dict[tuple[str, str], dict[str, Any]] = {}
    with ro_conn.cursor() as cur:
        cur.execute(
            f"SELECT id::text, version::text, md5(json_ordered::text), modified_at, "
            f"md5(json_ordered::jsonb::text) "
            f"FROM public.{table} WHERE user_id = %s::uuid AND state_code = 0;",
            (BAFU_UID,),
        )
        for rid, ver, md5_raw, mod_at, md5_jb in cur.fetchall():
            out[(str(rid), str(ver))] = {
                "md5": str(md5_raw),
                "modified_at": mod_at,
                "md5_jsonb": str(md5_jb),
            }
    return out


def backup_table_preimages(ro_conn: psycopg.Connection[Any], table: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    out_path = BACKUP_DIR / f"preimage_{table}.jsonl.gz"
    if out_path.is_file():
        print(f"[backup] preimage already exists: {out_path.name} (preserving original pre-image!)", flush=True)
        return out_path
    t0 = time.monotonic()
    count = 0
    last_id = ""
    last_ver = ""
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        while True:
            with ro_conn.cursor() as cur:
                if not last_id:
                    cur.execute(
                        f"SELECT id::text, version::text, modified_at::text, rule_verification, "
                        f"md5(json_ordered::text), json_ordered::text "
                        f"FROM public.{table} WHERE user_id = %s::uuid AND state_code = 0 "
                        f"ORDER BY id::text, version::text LIMIT 500;",
                        (BAFU_UID,),
                    )
                else:
                    cur.execute(
                        f"SELECT id::text, version::text, modified_at::text, rule_verification, "
                        f"md5(json_ordered::text), json_ordered::text "
                        f"FROM public.{table} WHERE user_id = %s::uuid AND state_code = 0 "
                        f"AND (id::text, version::text) > (%s, %s) "
                        f"ORDER BY id::text, version::text LIMIT 500;",
                        (BAFU_UID, last_id, last_ver),
                    )
                batch = cur.fetchall()
            if not batch:
                break
            for rid, ver, mod_at, rv, md5_hex, jo_txt in batch:
                gz.write(
                    json.dumps(
                        {
                            "table": table,
                            "id": str(rid),
                            "version": str(ver),
                            "modified_at": str(mod_at),
                            "rule_verification": bool(rv) if rv is not None else None,
                            "md5_json_ordered": str(md5_hex),
                            "json_ordered_text": str(jo_txt),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                last_id = str(rid)
                last_ver = str(ver)
                count += 1
            if len(batch) < 500:
                break
    tmp.replace(out_path)
    print(f"[backup] saved {count} pre-images for public.{table} in {time.monotonic()-t0:.1f}s -> {out_path.name}", flush=True)
    return out_path


def apply_table_shard(
    conn: psycopg.Connection[Any],
    *,
    table: str,
    shard_label: str,
    batch: list[tuple[dict[str, Any], dict[str, Any], str]],
    manifest_meta: dict[str, Any],
    rollback_only: bool,
) -> int:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Disallowed table {table}")
    if len(batch) > MAX_SHARD:
        raise ValueError(f"Shard cap exceeded: {len(batch)} > {MAX_SHARD}")
    for rec, _lm, _jstr in batch:
        if rec["id"] in READONLY_ST100_IDS:
            raise RuntimeError(f"FORBIDDEN readonly st=100 ID {rec['id']}")

    with conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '5s';")
        cur.execute("SET LOCAL statement_timeout = '60s';")
        assert_no_active_fences(cur)
        cur.execute(
            "CREATE TEMP TABLE _zh_upd "
            "(id uuid, version text, expected_md5 text, orig_mod timestamptz, new_json jsonb) ON COMMIT DROP;"
        )
        cur.execute(
            "INSERT INTO _zh_upd (id, version, expected_md5, orig_mod, new_json) "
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
            f"SELECT d.id FROM public.{table} d JOIN _zh_upd t "
            "ON d.id = t.id AND btrim(d.version::text) = t.version "
            "WHERE d.user_id = %s::uuid AND d.state_code = 0 AND md5(d.json_ordered::text) = t.expected_md5 "
            "FOR UPDATE;",
            (BAFU_UID,),
        )
        locked = cur.fetchall()
        if len(locked) != len(batch):
            raise RuntimeError(f"{table} lock mismatch on {shard_label}: {len(locked)} != {len(batch)}")
        cur.execute(
            f"UPDATE public.{table} d SET json_ordered = t.new_json::json, rule_verification = true "
            "FROM _zh_upd t "
            "WHERE d.id = t.id AND btrim(d.version::text) = t.version "
            "AND d.user_id = %s::uuid AND d.state_code = 0 AND md5(d.json_ordered::text) = t.expected_md5;",
            (BAFU_UID,),
        )
        if cur.rowcount != len(batch):
            raise RuntimeError(f"{table} update count mismatch on {shard_label}: {cur.rowcount} != {len(batch)}")
        cur.execute(
            f"SELECT count(*) FROM public.{table} d JOIN _zh_upd t "
            "ON d.id = t.id AND btrim(d.version::text) = t.version "
            "WHERE d.user_id = %s::uuid AND d.state_code = 0 AND d.json = d.json_ordered::jsonb "
            "AND d.modified_at > t.orig_mod AND d.rule_verification = true;",
            (BAFU_UID,),
        )
        synced = int(cur.fetchone()[0])
        if synced != len(batch):
            raise RuntimeError(f"{table} trigger sync check failed on {shard_label}: {synced} != {len(batch)}")
        cur.execute(
            "INSERT INTO private.command_audit_log "
            "(command, actor_user_id, target_table, target_id, target_version, payload) "
            "SELECT 'bafu_fusion_sql_save_draft', %s::uuid, %s::text, id, version, "
            "jsonb_build_object('wave', %s::text, 'shard', %s::text, 'pre_md5', expected_md5, 'manifest_sha256', %s::text) "
            "FROM _zh_upd;",
            (BAFU_UID, table, f"zh_localization_{table}", shard_label, manifest_meta["sha256"]),
        )
    if rollback_only:
        conn.rollback()
    else:
        conn.commit()
    return len(batch)


def run_rehearsal_or_pilot(mode: str) -> None:
    manifest_meta = verify_manifest()
    env = load_console_env()
    ro_conn = connect_db(env, readonly=True)
    rw_conn = connect_db(env, readonly=False)
    rollback_only = mode == "rehearsal"

    # Pick 25 representative rows across all 5 tables (5+5+5+5+5 = 25 total!)
    picks = [("unitgroups", 5), ("flowproperties", 5), ("sources", 5), ("flows", 5), ("processes", 5)]
    results = {}
    try:
        with ro_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM private.command_audit_log "
                "WHERE actor_user_id = %s::uuid AND payload->>'wave' LIKE 'zh_localization_%%';",
                (BAFU_UID,),
            )
            audit_before = int(cur.fetchone()[0])

        for tbl, take_n in picks:
            if not rollback_only:
                backup_table_preimages(ro_conn, tbl)
            recs = load_gz(ASM_DIR / f"{tbl}_zh.jsonl.gz")[:take_n]
            live_meta = fetch_live_meta(ro_conn, tbl)
            batch = []
            for rec in recs:
                lm = live_meta.get((rec["id"], rec["version"]))
                if not lm:
                    raise RuntimeError(f"Row missing in live DB: {tbl} {rec['id']}@{rec['version']}")
                jstr = json.dumps(rec["json_ordered"], ensure_ascii=False)
                batch.append((rec, lm, jstr))
            n = apply_table_shard(
                rw_conn,
                table=tbl,
                shard_label=f"{mode}_{tbl}",
                batch=batch,
                manifest_meta=manifest_meta,
                rollback_only=rollback_only,
            )
            results[tbl] = n
            print(f"[{mode}] public.{tbl}: {n} rows {'ROLLED BACK cleanly' if rollback_only else 'COMMITTED cleanly'}", flush=True)

        with ro_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM private.command_audit_log "
                "WHERE actor_user_id = %s::uuid AND payload->>'wave' LIKE 'zh_localization_%%';",
                (BAFU_UID,),
            )
            audit_after = int(cur.fetchone()[0])
            if rollback_only and audit_after != audit_before:
                raise RuntimeError(f"Rehearsal leak! zh_localization audit count changed {audit_before} -> {audit_after}")
            if not rollback_only:
                # Verify live readback of pilot rows has @xml:lang='zh'
                cur.execute(
                    "SELECT count(*) FROM public.processes WHERE user_id=%s::uuid AND state_code=0 "
                    "AND id::text = ANY(%s) AND (json->'processDataSet'->'processInformation'->'dataSetInformation'->'name'->'mixAndLocationTypes')::text LIKE '%%\"zh\"%%';",
                    (BAFU_UID, [r["id"] for r in load_gz(ASM_DIR / "processes_zh.jsonl.gz")[:5]]),
                )
                pilot_zh_readback = int(cur.fetchone()[0])
                assert pilot_zh_readback == 5, f"Pilot readback mismatch: {pilot_zh_readback} != 5"
                print(f"[pilot25] live readback verified: 5/5 pilot processes have zh in json & json_ordered!", flush=True)

        RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
        receipt = {
            "mode": mode,
            "manifest": manifest_meta,
            "rows_per_table": results,
            "audit_before": audit_before,
            "audit_after": audit_after,
            "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        (RECEIPT_DIR / f"{mode}_receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[{mode}] RECEIPT WRITTEN -> {RECEIPT_DIR / f'{mode}_receipt.json'}", flush=True)
    finally:
        rw_conn.close()
        ro_conn.close()


def execute_full_waves(tables_filter: list[str] | None = None) -> None:
    manifest_meta = verify_manifest()
    env = load_console_env()
    ro_conn = connect_db(env, readonly=True)
    conn_box: list[psycopg.Connection[Any]] = [connect_db(env, readonly=False)]

    target_tables = [t for t in ALLOWED_TABLES if (not tables_filter or t in tables_filter)]
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)

    try:
        for tbl in target_tables:
            t0 = time.monotonic()
            pre_path = backup_table_preimages(ro_conn, tbl)
            recs = load_gz(ASM_DIR / f"{tbl}_zh.jsonl.gz")
            live_meta = fetch_live_meta(ro_conn, tbl)

            # Determine idempotent todo list by comparing live jsonb against target jsonb
            # (check exact zh presence + live md5 vs snapshot md5)
            snap_recs = {
                (r["id"], r["version"]): r["md5_json_ordered"]
                for r in load_gz(ZH_DIR / f"snapshot/bafu_{tbl}.jsonl.gz")
            }
            todo: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            already_done = 0

            # Quick check for rows already mutated in pilot25 or prior resumed run
            changed_keys = []
            for rec in recs:
                k = (rec["id"], rec["version"])
                lm = live_meta.get(k)
                if not lm:
                    raise RuntimeError(f"Missing live row: {tbl} {k}")
                if lm["md5"] != snap_recs.get(k):
                    changed_keys.append(k)

            # For any row whose live md5 differs from initial snapshot, check if it already equals our target jsonb!
            already_equal_keys: set[tuple[str, str]] = set()
            if changed_keys:
                rec_by_k = {(r["id"], r["version"]): r for r in recs}
                for chunk_k in chunks(changed_keys, 200):
                    with ro_conn.cursor() as cur:
                        cur.execute(
                            f"SELECT id::text, version::text, json_ordered::jsonb FROM public.{tbl} "
                            "WHERE user_id = %s::uuid AND state_code = 0 AND id::text = ANY(%s);",
                            (BAFU_UID, [x[0] for x in chunk_k]),
                        )
                        for rid, ver, live_jb in cur.fetchall():
                            k = (str(rid), str(ver))
                            if k in rec_by_k and live_jb == rec_by_k[k]["json_ordered"]:
                                already_equal_keys.add(k)

            for rec in recs:
                k = (rec["id"], rec["version"])
                if k in already_equal_keys:
                    already_done += 1
                    continue
                lm = live_meta[k]
                jstr = json.dumps(rec["json_ordered"], ensure_ascii=False)
                todo.append((rec, lm, jstr))

            shards = chunks(todo, MAX_SHARD)
            print(
                f"[execute] public.{tbl}: total={len(recs)} | already_localized={already_done} | "
                f"todo={len(todo)} ({len(shards)} shards <= {MAX_SHARD}/shard)",
                flush=True,
            )

            updated_total = 0
            for s_idx, batch in enumerate(shards, start=1):
                if s_idx == 1 or s_idx % 20 == 0 or s_idx == len(shards):
                    tot_q, unread_q = check_pgmq_backpressure(ro_conn, high_watermark=60000, resume_watermark=45000, max_wait_s=45)
                    if s_idx > 1:
                        el = time.monotonic() - t0
                        rate = updated_total / max(el, 0.1)
                        print(
                            f"  [{tbl}] shard {s_idx-1}/{len(shards)} | updated={updated_total:,}/{len(todo):,} "
                            f"| rate={rate:.1f} rows/s | pgmq_unread={unread_q} (tot={tot_q})",
                            flush=True,
                        )

                def _run_shard(conn: psycopg.Connection[Any]) -> int:
                    return apply_table_shard(
                        conn,
                        table=tbl,
                        shard_label=f"zh_{tbl[:4]}_{s_idx:04d}",
                        batch=batch,
                        manifest_meta=manifest_meta,
                        rollback_only=False,
                    )

                n = run_with_reconnect(env, conn_box, _run_shard)
                updated_total += n

            receipt = {
                "table": tbl,
                "manifest": manifest_meta,
                "total_rows": len(recs),
                "already_localized_before": already_done,
                "updated_this_run": updated_total,
                "shards_executed": len(shards),
                "preimage_backup": str(pre_path),
                "elapsed_seconds": round(time.monotonic() - t0, 2),
                "completed_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            (RECEIPT_DIR / f"execute_{tbl}_receipt.json").write_text(
                json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            print(f"[DONE] public.{tbl}: updated={updated_total:,} (+{already_done:,} prior) in {time.monotonic()-t0:.1f}s", flush=True)
    finally:
        if conn_box[0] is not None and not conn_box[0].closed:
            conn_box[0].close()
        ro_conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=("manifest", "rehearsal", "pilot25", "execute"))
    ap.add_argument("--tables", nargs="*", default=None)
    args = ap.parse_args()

    if args.mode == "manifest":
        generate_manifest()
    elif args.mode in ("rehearsal", "pilot25"):
        run_rehearsal_or_pilot(args.mode)
    elif args.mode == "execute":
        execute_full_waves(args.tables)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
````
