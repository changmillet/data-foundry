#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B5: Phased, Resumable, CLI-Only Remote Write Executor (ZERO SQL Writes).

Executes materialized USLCI candidate creates & in-place saves EXCLUSIVELY through
`@tiangong-lca/cli` (`0.4.0`):
  - `tiangong-lca auth whoami --json` (fail-closed actor & environment identity verification)
  - `tiangong-lca dataset <type> get --id <id> --version <ver> --json` (server CAS baseline for `save`)
  - `tiangong-lca dataset <type> create|save --input <req.json> [--dry-run] --json`

Hard Safety Invariants:
  1. ZERO SQL-lane writes (BAFU SQL exception is non-transferable and forbidden).
  2. ZERO state_code promotion, ZERO writes to state_code != 0 or foreign owners.
  3. Protected st=100 assets (`0dacb2f1`, `fdfecf14`, `da299c4d`) are hard-blocked.
  4. Requires valid <=24h task-authorization receipt bound to `user-decision-20261205.md`
     for all live writes (`--dry-run` exempted).
  5. Per-row SQLite checkpoint with deterministic requestId for idempotent resume.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


EXPECTED_OWNER = _common.USLCI_EXPECTED_OWNER_USER_ID
PROTECTED_IDS = frozenset(
    {
        "0dacb2f1-0b45-5a36-9e68-041480876c0d",
        "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27",
        "da299c4d-1741-4da8-9fbd-5ccfb5e1d688",
    }
)
TABLE_TO_CLI_TYPE = {
    "contacts": "contact",
    "sources": "source",
    "flows": "flow",
    "processes": "process",
}


def cli_bin() -> Path:
    return _common.resolve_foundry_root() / "node_modules/.bin/tiangong-lca"


def run_cli(args: list[str], env: dict[str, str], timeout_s: int = 120) -> tuple[int, dict[str, Any] | None, str, str]:
    cmd = [str(cli_bin())] + args
    proc = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=timeout_s)
    parsed: dict[str, Any] | None = None
    out = proc.stdout.strip()
    if out:
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            # Handle occasional leading/trailing lines
            i = out.find("{")
            j = out.rfind("}")
            if i != -1 and j > i:
                try:
                    parsed = json.loads(out[i : j + 1])
                except json.JSONDecodeError:
                    parsed = None
    return proc.returncode, parsed, out, proc.stderr.strip()


def verify_session(session_file: Path) -> tuple[str, str, dict[str, Any]]:
    if not session_file.is_file():
        raise RuntimeError(
            f"FAIL-CLOSED: USLCI CLI session file missing: {session_file}\n"
            f"Run: TIANGONG_LCA_SESSION_FILE={session_file} {cli_bin()} auth login"
        )
    env = dict(os.environ)
    env["TIANGONG_LCA_SESSION_FILE"] = str(session_file)
    rc, data, out, err = run_cli(["auth", "whoami", "--json"], env=env, timeout_s=45)
    if rc != 0 or not data or data.get("status") != "completed":
        raise RuntimeError(f"FAIL-CLOSED: auth whoami failed (rc={rc}): {out[:400]} | {err[:400]}")

    ctx = data.get("context") or {}
    actor = ctx.get("actor") or (data.get("data") or {}).get("user") or {}
    receipt = (data.get("data") or {}).get("receipt") or {}
    actor_id = str(
        (actor.get("id") if isinstance(actor, dict) else actor)
        or (receipt.get("identity") or {}).get("user_id")
        or (data.get("data") or {}).get("userId")
        or ""
    ).lower()
    env_info = ctx.get("environment")
    if isinstance(env_info, str) and env_info.strip():
        env_origin = env_info.strip()
    elif isinstance(env_info, dict):
        env_origin = str(
            env_info.get("apiBaseUrl") or env_info.get("origin") or env_info.get("supabaseUrl") or ""
        ).strip()
    else:
        env_origin = str((receipt.get("project") or {}).get("project_base_url") or "").strip()

    if actor_id != EXPECTED_OWNER:
        raise RuntimeError(
            f"FAIL-CLOSED: CLI OAuth session actor mismatch! Got {actor_id!r}, expected USLCI owner {EXPECTED_OWNER!r}."
        )
    if not env_origin:
        raise RuntimeError(f"FAIL-CLOSED: Could not determine expectedEnvironment from auth whoami: {json.dumps(ctx)[:300]}")
    return actor_id, env_origin, data


def verify_task_authorization(auth_file: Path) -> None:
    if not auth_file.is_file():
        raise RuntimeError(f"FAIL-CLOSED: Missing task authorization grant file: {auth_file}")
    grant = json.loads(auth_file.read_text(encoding="utf-8"))
    if grant.get("schema") != "tiangong-foundry.task-authorization.v1":
        raise RuntimeError(f"FAIL-CLOSED: Unexpected authorization schema: {grant.get('schema')!r}")
    if str(grant.get("owner_user_id") or "").lower() != EXPECTED_OWNER:
        raise RuntimeError("FAIL-CLOSED: Authorization grant owner_user_id mismatch")
    if not grant.get("allow_remote_commit"):
        raise RuntimeError("FAIL-CLOSED: Authorization grant allow_remote_commit is not true")
    exp = str(grant.get("expires_at_utc") or "")
    exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
    if exp_dt <= datetime.now(timezone.utc):
        raise RuntimeError(f"FAIL-CLOSED: Task authorization grant expired at {exp}")
    ev_path = Path(str(grant.get("user_decision_evidence_path") or ""))
    if not ev_path.is_file():
        raise RuntimeError(f"FAIL-CLOSED: Bound user decision evidence missing: {ev_path}")
    actual_sha = hashlib.sha256(ev_path.read_bytes()).hexdigest()
    if actual_sha != str(grant.get("user_decision_evidence_sha256") or ""):
        raise RuntimeError("FAIL-CLOSED: Bound user decision evidence SHA-256 mismatch")


def init_checkpoint_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS apply_log (
            tbl TEXT NOT NULL,
            dataset_id TEXT NOT NULL,
            version TEXT NOT NULL,
            action TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            status TEXT NOT NULL,
            outcome TEXT,
            request_id TEXT NOT NULL,
            error_msg TEXT,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (tbl, dataset_id, version, dry_run)
        )
        """
    )
    conn.commit()
    return conn


def extract_live_content(get_resp: dict[str, Any]) -> tuple[dict[str, Any], int | None, str | None]:
    d = get_resp.get("data") or {}
    row = d.get("dataset") or d.get("row") or d
    content = row.get("content") or row.get("json") or row.get("json_ordered")
    if not isinstance(content, dict):
        raise RuntimeError(f"Could not extract dataset content from CLI get response keys={list(row.keys())}")
    st = row.get("stateCode") if "stateCode" in row else row.get("state_code")
    uid = row.get("userId") or row.get("user_id")
    return content, (int(st) if st is not None else None), (str(uid).lower() if uid else None)


def apply_one(
    *,
    tbl: str,
    entry: dict[str, Any],
    cand_dir: Path,
    env: dict[str, str],
    actor_id: str,
    env_origin: str,
    dry_run: bool,
    run_tag: str,
    snapshot_expected: dict[str, Any] | None = None,
    max_retries: int = 3,
) -> dict[str, Any]:
    did = str(entry["id"]).lower()
    ver = str(entry["version"])
    action = str(entry["action"])
    cli_type = TABLE_TO_CLI_TYPE[tbl]

    if did in PROTECTED_IDS:
        raise RuntimeError(f"HARD-BLOCKED: Attempted mutation of protected st=100 asset {tbl}/{did}@{ver}")

    cand_doc = json.loads((cand_dir / entry["file"]).read_text(encoding="utf-8"))
    req_hash = hashlib.sha256(f"{run_tag}:{tbl}:{did}:{ver}:{action}".encode("utf-8")).hexdigest()[:16]
    request_id = f"uslci09-{cli_type}-{did[:8]}-{req_hash}"

    for attempt in range(1, max_retries + 1):
        try:
            payload: dict[str, Any] = {
                "id": did,
                "version": ver,
                "content": cand_doc,
                "requestId": request_id,
                "expectedActor": actor_id,
                "expectedEnvironment": env_origin,
            }
            eff_action = action
            if action == "save":
                if attempt == 1 and snapshot_expected is not None:
                    expected_content = snapshot_expected
                else:
                    rc_g, resp_g, out_g, err_g = run_cli(
                        ["dataset", cli_type, "get", "--id", did, "--version", ver, "--json"],
                        env=env,
                        timeout_s=60,
                    )
                    if rc_g != 0 or not resp_g or resp_g.get("status") != "completed":
                        raise RuntimeError(f"CLI get failed for {tbl}/{did}@{ver}: rc={rc_g} {out_g[:200]} {err_g[:200]}")
                    expected_content, live_st, live_uid = extract_live_content(resp_g)
                    if live_st is not None and live_st != 0:
                        raise RuntimeError(f"HARD-BLOCKED: Live row {tbl}/{did}@{ver} has state_code={live_st} != 0")
                    if live_uid and live_uid != EXPECTED_OWNER:
                        raise RuntimeError(f"HARD-BLOCKED: Live row {tbl}/{did}@{ver} owned by {live_uid} != {EXPECTED_OWNER}")
                if json.dumps(expected_content, sort_keys=True) == json.dumps(cand_doc, sort_keys=True):
                    return {
                        "tbl": tbl,
                        "id": did,
                        "version": ver,
                        "action": eff_action,
                        "status": "completed",
                        "outcome": "noop_identical",
                        "request_id": request_id,
                        "error_msg": "",
                    }
                payload["expectedContent"] = expected_content

            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
                json.dump(payload, tf, ensure_ascii=False)
                req_path = Path(tf.name)
            try:
                cli_args = ["dataset", cli_type, eff_action, "--input", str(req_path), "--json"]
                if dry_run:
                    cli_args.insert(-1, "--dry-run")
                rc, resp, out, err = run_cli(cli_args, env=env, timeout_s=120)
            finally:
                req_path.unlink(missing_ok=True)

            if rc == 0 and resp and resp.get("status") in {"completed", "accepted"}:
                return {
                    "tbl": tbl,
                    "id": did,
                    "version": ver,
                    "action": eff_action,
                    "status": "completed",
                    "outcome": str(resp.get("outcome") or "ok"),
                    "request_id": request_id,
                    "error_msg": "",
                }
            err_detail = json.dumps(resp.get("error"), ensure_ascii=False)[:300] if resp else (out[:200] + " | " + err[:200])
            # Do not retry schema/validation/conflict errors unless CAS conflict
            if rc == 2:
                return {
                    "tbl": tbl,
                    "id": did,
                    "version": ver,
                    "action": eff_action,
                    "status": "failed",
                    "outcome": str((resp or {}).get("outcome") or "invalid_input"),
                    "request_id": request_id,
                    "error_msg": err_detail,
                }
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
                continue
            return {
                "tbl": tbl,
                "id": did,
                "version": ver,
                "action": eff_action,
                "status": "failed",
                "outcome": str((resp or {}).get("outcome") or f"exit_{rc}"),
                "request_id": request_id,
                "error_msg": err_detail,
            }
        except Exception as exc:  # noqa: BLE001
            if "HARD-BLOCKED" in str(exc) or attempt >= max_retries:
                return {
                    "tbl": tbl,
                    "id": did,
                    "version": ver,
                    "action": action,
                    "status": "failed",
                    "outcome": "exception",
                    "request_id": request_id,
                    "error_msg": str(exc)[:350],
                }
            time.sleep(1.5 * attempt)
    raise RuntimeError("unreachable")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", required=True, choices=["contacts", "sources", "flows", "processes"])
    ap.add_argument("--cand-subdir", default="b3_candidates")
    ap.add_argument("--session-file", default=str(_common.resolve_foundry_root() / ".foundry/sessions/uslci-session.json"))
    ap.add_argument("--auth-grant", default=str(_common.resolve_workspace_dir("evidence") / "task-authorization-grant.json"))
    ap.add_argument("--ids-file", default="", help="Optional newline-delimited UUID allowlist (e.g. Pilot 20 wave)")
    ap.add_argument("--actions", default="create,save", help="Comma-separated actions to run")
    ap.add_argument("--workers", type=int, default=6, help="Bounded concurrency 1..8")
    ap.add_argument("--limit", type=int, default=0, help="0 = all pending")
    ap.add_argument("--snapshot-cas", action="store_true", help="Use verified Stage A snapshot as attempt-1 server CAS expectedContent (auto-falls back to live CLI get on conflict)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--run-tag", default="wave1")
    args = ap.parse_args()

    if args.workers < 1 or args.workers > 8:
        raise ValueError("--workers must be between 1 and 8")

    ws = _common.resolve_workspace_dir()
    cand_dir = ws / args.cand_subdir
    apply_dir = ws / "b5_apply"
    apply_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify OAuth session & task authorization (fail-closed!)
    session_file = Path(args.session_file)
    actor_id, env_origin, whoami = verify_session(session_file)
    if not args.dry_run:
        verify_task_authorization(Path(args.auth_grant))

    env = dict(os.environ)
    env["TIANGONG_LCA_SESSION_FILE"] = str(session_file)

    # 2. Load delta entries & filter by table, actions, optional ids-file, and checkpoint
    entries = json.loads((cand_dir / "b3_delta_entries.json").read_text(encoding="utf-8"))[args.table]
    allowed_actions = {a.strip() for a in args.actions.split(",") if a.strip()}
    entries = [e for e in entries if e["action"] in allowed_actions]
    if args.ids_file:
        allow_ids = {l.strip().lower() for l in Path(args.ids_file).read_text(encoding="utf-8").splitlines() if l.strip()}
        entries = [e for e in entries if e["id"].lower() in allow_ids]

    conn = init_checkpoint_db(apply_dir / "apply_checkpoint.sqlite")
    dry_flag = 1 if args.dry_run else 0
    done_keys = {
        (row[0], row[1])
        for row in conn.execute(
            "SELECT dataset_id, version FROM apply_log WHERE tbl=? AND dry_run=? AND status='completed'",
            (args.table, dry_flag),
        ).fetchall()
    }
    all_pending = [e for e in entries if (e["id"].lower(), e["version"]) not in done_keys]
    already_done = len(entries) - len(all_pending)
    pending = all_pending[: args.limit] if args.limit > 0 else all_pending

    snap_map: dict[tuple[str, str], dict[str, Any]] = {}
    if args.snapshot_cas:
        snap_path = ws / "snapshot_stage_a_03" / f"uslci_{args.table}.jsonl.gz"
        if snap_path.is_file():
            with gzip.open(snap_path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    if r.get("state_code") == 0 and r.get("json_eq_ordered") and isinstance(r.get("json_ordered"), dict):
                        snap_map[(str(r["id"]).lower(), str(r["version"]))] = r["json_ordered"]

    print(
        f"[B5-CLI] table={args.table} dry_run={args.dry_run} actor={actor_id[:8]} env={env_origin} "
        f"total={len(entries)} already_done={already_done} pending={len(pending)} workers={args.workers} snapshot_cas={len(snap_map)}",
        flush=True,
    )
    if not pending:
        print("[B5-CLI] Nothing pending.", flush=True)
        return

    db_lock = threading.Lock()
    ok_cnt = 0
    fail_cnt = 0
    noop_cnt = 0
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(
                apply_one,
                tbl=args.table,
                entry=e,
                cand_dir=cand_dir,
                env=env,
                actor_id=actor_id,
                env_origin=env_origin,
                dry_run=args.dry_run,
                run_tag=args.run_tag,
                snapshot_expected=snap_map.get((e["id"].lower(), e["version"])),
            )
            for e in pending
        ]
        for idx, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            now = datetime.now(timezone.utc).isoformat()
            with db_lock:
                conn.execute(
                    """
                    INSERT INTO apply_log (tbl, dataset_id, version, action, dry_run, status, outcome, request_id, error_msg, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tbl, dataset_id, version, dry_run) DO UPDATE SET
                        action=excluded.action, status=excluded.status, outcome=excluded.outcome,
                        request_id=excluded.request_id, error_msg=excluded.error_msg, updated_at_utc=excluded.updated_at_utc
                    """,
                    (
                        res["tbl"],
                        res["id"],
                        res["version"],
                        res["action"],
                        dry_flag,
                        res["status"],
                        res["outcome"],
                        res["request_id"],
                        res["error_msg"],
                        now,
                    ),
                )
                conn.commit()
            if res["status"] == "completed":
                ok_cnt += 1
                if res["outcome"] == "noop_identical":
                    noop_cnt += 1
            else:
                fail_cnt += 1
                print(f"  [FAIL] {res['tbl']}/{res['id']}@{res['version']} ({res['action']}): {res['error_msg']}", flush=True)
            if idx % 25 == 0 or idx == len(pending):
                rate = idx / max(time.time() - t0, 0.1)
                print(
                    f"  [{idx}/{len(pending)}] ok={ok_cnt} (noop={noop_cnt}) fail={fail_cnt} rate={rate:.2f}/s",
                    flush=True,
                )

    print(f"[B5-CLI] FINISHED {args.table}: ok={ok_cnt} (noop={noop_cnt}) fail={fail_cnt} elapsed={time.time()-t0:.1f}s", flush=True)
    sys.exit(0 if fail_cnt == 0 else 1)


if __name__ == "__main__":
    main()
