#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B5 (DP-B2): CLI-Only Dataset Maintenance Deletion Wave with All-Owner Zero-Inbound Proof.

Strictly executes deletions EXCLUSIVELY via `@tiangong-lca/cli` `dataset maintenance plan|apply|verify`
after proving zero all-owner, all-state inbound references across the full database.
NEVER touches protected st=100 assets (`0dacb2f1`, `fdfecf14`, `da299c4d`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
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


def cli_bin() -> Path:
    return _common.resolve_foundry_root() / "node_modules/.bin/tiangong-lca"


def run_cli(args: list[str], env: dict[str, str], timeout_s: int = 300) -> tuple[int, dict[str, Any] | None, str, str]:
    proc = subprocess.run([str(cli_bin())] + args, env=env, text=True, capture_output=True, timeout=timeout_s)
    out = proc.stdout.strip()
    parsed = None
    if out:
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            i, j = out.find("{"), out.rfind("}")
            if i != -1 and j > i:
                try:
                    parsed = json.loads(out[i : j + 1])
                except json.JSONDecodeError:
                    parsed = None
    return proc.returncode, parsed, out, proc.stderr.strip()


def build_zero_inbound_proof(candidates: dict[str, list[dict[str, str]]], out_file: Path) -> tuple[dict[str, Any], dict[str, list[dict[str, str]]]]:
    """Run read-only SELECT-only all-owner, all-state inbound reference check across the live DB."""
    pool, _ = _common.open_readonly_pool(workers=1, statement_timeout_ms=120_000)

    # Check exact live state_code=0 ownership of every candidate first!
    verified_live: dict[str, list[dict[str, str]]] = {}
    skipped_missing_or_st100: list[dict[str, Any]] = []
    for tbl in ("processes", "flows", "sources", "contacts"):
        rows_in = candidates.get(tbl) or []
        if not rows_in:
            verified_live[tbl] = []
            continue
        ids = sorted({r["id"].lower() for r in rows_in})
        db_rows = pool.query(
            f"SELECT id::text, version, state_code, user_id::text FROM {tbl} WHERE id::text = ANY(%s)",
            (ids,),
        )
        live_map = {(r[0].lower(), r[1]): (r[2], r[3].lower()) for r in db_rows}
        kept = []
        for r in rows_in:
            did, ver = r["id"].lower(), r["version"]
            if did in PROTECTED_IDS:
                skipped_missing_or_st100.append({"table": tbl, "id": did, "version": ver, "reason": "protected_st100"})
                continue
            info = live_map.get((did, ver))
            if not info:
                skipped_missing_or_st100.append({"table": tbl, "id": did, "version": ver, "reason": "already_deleted"})
                continue
            st, uid = info
            if st != 0 or uid != EXPECTED_OWNER:
                skipped_missing_or_st100.append({"table": tbl, "id": did, "version": ver, "reason": f"st={st}_uid={uid}"})
                continue
            kept.append({"id": did, "version": ver})
        verified_live[tbl] = kept

    # Verify zero inbound refs from ALL owners / ALL states for every candidate UUID!
    # Use fast indexed/JSONB extraction queries on processes (exchanges/sources/contacts), flows (sources/contacts), lifecyclemodels, lciamethods.
    cand_flow_pairs = {(r["id"], r["version"]) for r in verified_live.get("flows", [])}
    cand_flow_ids = sorted({r["id"] for r in verified_live.get("flows", [])})
    cand_src_ids = sorted({r["id"] for r in verified_live.get("sources", [])})
    cand_proc_ids = sorted({r["id"] for r in verified_live.get("processes", [])})

    inbound_hits: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    if cand_flow_ids:
        # Check all processes across ALL owners/states referencing any candidate flow UUID
        proc_flow_refs = pool.query(
            """
            SELECT p.id::text, p.version, p.user_id::text, p.state_code,
                   ex->'referenceToFlowDataSet'->>'@refObjectId' AS ref_id,
                   ex->'referenceToFlowDataSet'->>'@version' AS ref_ver
            FROM processes p,
                 LATERAL jsonb_array_elements(
                     CASE
                         WHEN jsonb_typeof(p.json->'processDataSet'->'exchanges'->'exchange') = 'array'
                         THEN p.json->'processDataSet'->'exchanges'->'exchange'
                         WHEN jsonb_typeof(p.json->'processDataSet'->'exchanges'->'exchange') = 'object'
                         THEN jsonb_build_array(p.json->'processDataSet'->'exchanges'->'exchange')
                         ELSE '[]'::jsonb
                     END
                 ) AS ex
            WHERE lower(ex->'referenceToFlowDataSet'->>'@refObjectId') = ANY(%s)
            """,
            (cand_flow_ids,),
        )
        # Note: exclude the 31 candidate USLCI processes that are ALSO being deleted in this wave
        del_proc_set = {(r["id"], r["version"]) for r in verified_live.get("processes", [])}
        for pid, pver, puid, pst, rid, rver in proc_flow_refs:
            if puid.lower() == EXPECTED_OWNER and (pid.lower(), pver) in del_proc_set:
                continue
            rid_l = (rid or "").lower()
            rver_s = (rver or "").strip()
            # Match exact (id, version) or any version if consumer didn't pin version
            for f_id, f_ver in cand_flow_pairs:
                if f_id == rid_l and (not rver_s or rver_s == f_ver):
                    inbound_hits.setdefault(("flows", f_id, f_ver), []).append(
                        {"from_table": "processes", "from_id": pid, "from_version": pver, "from_user": puid, "from_state": pst}
                    )

        # Check lciamethods across ALL owners/states
        lcia_refs = pool.query(
            """
            SELECT m.id::text, m.version, m.user_id::text, m.state_code,
                   f->'referenceToFlowDataSet'->>'@refObjectId' AS ref_id,
                   f->'referenceToFlowDataSet'->>'@version' AS ref_ver
            FROM lciamethods m,
                 LATERAL jsonb_array_elements(
                     CASE
                         WHEN jsonb_typeof(m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor') = 'array'
                         THEN m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor'
                         WHEN jsonb_typeof(m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor') = 'object'
                         THEN jsonb_build_array(m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor')
                         ELSE '[]'::jsonb
                     END
                 ) AS f
            WHERE lower(f->'referenceToFlowDataSet'->>'@refObjectId') = ANY(%s)
            """,
            (cand_flow_ids,),
        )
        for mid, mver, muid, mst, rid, rver in lcia_refs:
            rid_l = (rid or "").lower()
            rver_s = (rver or "").strip()
            for f_id, f_ver in cand_flow_pairs:
                if f_id == rid_l and (not rver_s or rver_s == f_ver):
                    inbound_hits.setdefault(("flows", f_id, f_ver), []).append(
                        {"from_table": "lciamethods", "from_id": mid, "from_version": mver, "from_user": muid, "from_state": mst}
                    )

    if cand_proc_ids:
        # Check lifecyclemodels referencing any candidate process UUID
        lcm_refs = pool.query(
            """
            SELECT l.id::text, l.version, l.user_id::text, l.state_code,
                   pi->'referenceToProcess'->>'@refObjectId' AS ref_id
            FROM lifecyclemodels l,
                 LATERAL jsonb_array_elements(
                     CASE
                         WHEN jsonb_typeof(l.json->'lifeCycleModelDataSet'->'lifeCycleModelInformation'->'technology'->'processes'->'processInstance') = 'array'
                         THEN l.json->'lifeCycleModelDataSet'->'lifeCycleModelInformation'->'technology'->'processes'->'processInstance'
                         WHEN jsonb_typeof(l.json->'lifeCycleModelDataSet'->'lifeCycleModelInformation'->'technology'->'processes'->'processInstance') = 'object'
                         THEN jsonb_build_array(l.json->'lifeCycleModelDataSet'->'lifeCycleModelInformation'->'technology'->'processes'->'processInstance')
                         ELSE '[]'::jsonb
                     END
                 ) AS pi
            WHERE lower(pi->'referenceToProcess'->>'@refObjectId') = ANY(%s)
            """,
            (cand_proc_ids,),
        )
        for lid, lver, luid, lst, rid in lcm_refs:
            rid_l = (rid or "").lower()
            for r in verified_live.get("processes", []):
                if r["id"] == rid_l:
                    inbound_hits.setdefault(("processes", r["id"], r["version"]), []).append(
                        {"from_table": "lifecyclemodels", "from_id": lid, "from_version": lver, "from_user": luid, "from_state": lst}
                    )

    if cand_src_ids:
        # Check USLCI remaining processes/flows/sources referencing candidate sources + foreign owners
        src_pat = "(" + "|".join(cand_src_ids) + ")"
        for from_tbl in ("processes", "flows", "sources", "contacts"):
            rows_hit = pool.query(
                f"""
                SELECT id::text, version, user_id::text, state_code,
                       (regexp_matches(json::text, %s, 'gi'))[1] AS matched_id
                FROM {from_tbl}
                WHERE json::text ~* %s
                """,
                (src_pat, src_pat),
            )
            del_self = {(r["id"], r["version"]) for r in verified_live.get(from_tbl, [])}
            for fid, fver, fuid, fst, mid in rows_hit:
                if fuid.lower() == EXPECTED_OWNER and (fid.lower(), fver) in del_self:
                    continue
                mid_l = (mid or "").lower()
                for r in verified_live.get("sources", []):
                    if r["id"] == mid_l:
                        inbound_hits.setdefault(("sources", r["id"], r["version"]), []).append(
                            {"from_table": from_tbl, "from_id": fid, "from_version": fver, "from_user": fuid, "from_state": fst}
                        )

    safe_to_delete: dict[str, list[dict[str, str]]] = {}
    blocked_inbound: list[dict[str, Any]] = []
    for tbl in ("processes", "flows", "sources", "contacts"):
        safe_list = []
        for r in verified_live.get(tbl, []):
            key = (tbl, r["id"], r["version"])
            if key in inbound_hits:
                blocked_inbound.append({"table": tbl, "id": r["id"], "version": r["version"], "inbound": inbound_hits[key][:10]})
            else:
                safe_list.append(r)
        safe_to_delete[tbl] = safe_list

    proof = {
        "schema": "tiangong-foundry.global-zero-inbound-proof.v1",
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "owner_user_id": EXPECTED_OWNER,
        "query_mode": "SELECT_ONLY_ALL_OWNERS_ALL_STATES",
        "safe_delete_counts": {k: len(v) for k, v in safe_to_delete.items()},
        "blocked_inbound_count": len(blocked_inbound),
        "skipped_missing_or_st100_count": len(skipped_missing_or_st100),
        "blocked_inbound": blocked_inbound,
        "skipped_missing_or_st100": skipped_missing_or_st100[:50],
        "safe_to_delete": safe_to_delete,
    }
    _common.write_json_atomic(out_file, proof)
    return proof, safe_to_delete


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cand-subdir", default="b3_candidates")
    ap.add_argument("--session-file", default=str(_common.resolve_foundry_root() / ".foundry/sessions/uslci-session.json"))
    ap.add_argument("--table", choices=["processes", "flows", "sources", "all"], default="all")
    ap.add_argument("--commit", action="store_true", help="Execute maintenance apply + verify after plan")
    ap.add_argument("--reuse-proof", action="store_true", help="Reuse freshly captured global_zero_inbound_proof.json")
    ap.add_argument("--confirm-email", default="", help="Authenticated USLCI account email for maintenance apply --confirm")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    cand_dir = ws / args.cand_subdir
    del_dir = ws / "b5_delete"
    del_dir.mkdir(parents=True, exist_ok=True)

    cands = json.loads((cand_dir / "b3_delete_candidates.json").read_text(encoding="utf-8"))
    proof_path = del_dir / "global_zero_inbound_proof.json"
    if args.reuse_proof and proof_path.is_file():
        proof = json.loads(proof_path.read_text(encoding="utf-8"))
        safe = proof["safe_to_delete"]
    else:
        proof, safe = build_zero_inbound_proof(cands, proof_path)
    print(
        f"[B5-DEL] Zero-inbound proof: safe={proof['safe_delete_counts']}, "
        f"blocked_inbound={proof['blocked_inbound_count']}, skipped={proof['skipped_missing_or_st100_count']}",
        flush=True,
    )

    env = dict(os.environ)
    env["TIANGONG_LCA_SESSION_FILE"] = str(Path(args.session_file))

    # Delete in strict reverse-dependency order: processes -> flows -> sources!
    tables = ["processes", "flows", "sources"] if args.table == "all" else [args.table]
    for tbl in tables:
        rows = safe.get(tbl) or []
        if not rows:
            print(f"[B5-DEL] {tbl}: 0 safe rows to delete, skipping.", flush=True)
            continue
        scope_file = del_dir / f"delete_scope_{tbl}.json"
        plan_dir = del_dir / f"plan_{tbl}"
        actions = [
            {
                "action_id": f"del-{tbl}-{idx:04d}-{r['id'][:8]}",
                "action": "delete",
                "table": tbl,
                "id": r["id"],
                "version": r["version"],
                "expected_user_id": EXPECTED_OWNER,
                "expected_state_code": 0,
                "reason_code": "uslci_09_upgrade_obsolete_or_reused",
                "reason": f"Removed/obsolete USLCI v1.2026-03.0 {tbl} row superseded by v1.2026-09.0 + eLCI upgrade (zero all-owner inbound refs verified).",
                "evidence": [str(proof_path)],
            }
            for idx, r in enumerate(rows, 1)
        ]
        scope_doc = {
            "schema_version": 1,
            "task_id": f"uslci-upgrade-20261205-dp-b2-{tbl}",
            "operation": "delete",
            "account": {"user_id": EXPECTED_OWNER},
            "actions": actions,
        }
        _common.write_json_atomic(scope_file, scope_doc)

        plan_file = plan_dir / "maintenance-plan.json"
        if not plan_file.is_file():
            rc, resp, out, err = run_cli(
                ["dataset", "maintenance", "plan", "--scope", str(scope_file), "--operation", "delete", "--out-dir", str(plan_dir), "--page-size", "150", "--timeout-ms", "120000", "--json"],
                env=env,
                timeout_s=600,
            )
            print(f"[B5-DEL] plan {tbl}: rc={rc} status={(resp or {}).get('status')} outcome={(resp or {}).get('outcome')}", flush=True)
            if rc != 0:
                print("  PLAN STDERR/STDOUT:", err[:400], out[:400], flush=True)
                sys.exit(1)
        else:
            print(f"[B5-DEL] reusing existing plan {plan_file}", flush=True)

        plan_sha = hashlib.sha256(plan_file.read_bytes()).hexdigest()
        # Check plan JSON for recorded plan_sha256 if any
        plan_obj = json.loads(plan_file.read_text(encoding="utf-8"))
        recorded_sha = str(plan_obj.get("plan_sha256") or plan_sha)
        print(f"  plan_file={plan_file} sha256={recorded_sha}", flush=True)

        if not args.commit:
            continue

        if not args.confirm_email:
            raise RuntimeError("--confirm-email is required with --commit")
        apply_cmd = [
            "dataset",
            "maintenance",
            "apply",
            "--plan",
            str(plan_file),
            "--commit",
            "--approve-plan",
            recorded_sha,
            "--confirm",
            args.confirm_email,
            "--timeout-ms",
            "120000",
            "--json",
        ]
        rc_a, resp_a, out_a, err_a = run_cli(apply_cmd, env=env, timeout_s=1200)
        print(f"[B5-DEL] apply {tbl}: rc={rc_a} status={(resp_a or {}).get('status')} outcome={(resp_a or {}).get('outcome')}", flush=True)
        if rc_a != 0:
            print("  APPLY ERR:", err_a[:400], out_a[:400], flush=True)
            sys.exit(1)

        rc_v, resp_v, out_v, err_v = run_cli(
            ["dataset", "maintenance", "verify", "--plan", str(plan_file), "--out-dir", str(plan_dir / "verify"), "--timeout-ms", "120000", "--json"],
            env=env,
            timeout_s=600,
        )
        print(f"[B5-DEL] verify {tbl}: rc={rc_v} status={(resp_v or {}).get('status')} outcome={(resp_v or {}).get('outcome')}", flush=True)
        if rc_v != 0:
            print("  VERIFY ERR:", err_v[:400], out_v[:400], flush=True)
            sys.exit(1)


if __name__ == "__main__":
    main()
