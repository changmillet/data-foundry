#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B5 Helper: Generate fresh <=24h task-authorization grant and select Pilot 20-process scope."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cand-subdir", default="b3_candidates")
    ap.add_argument("--dp-a-note", default="DP-A approved by user")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    ev_dir = ws / "evidence"
    cand_dir = ws / args.cand_subdir
    apply_dir = ws / "b5_apply"
    apply_dir.mkdir(parents=True, exist_ok=True)

    # 1. Generate <=24h task-authorization grant bound to user-decision-20261205.md
    decision_path = ev_dir / "user-decision-20261205.md"
    if not decision_path.is_file():
        raise RuntimeError(f"Missing bound user decision file: {decision_path}")
    decision_sha = hashlib.sha256(decision_path.read_bytes()).hexdigest()
    now = datetime.now(timezone.utc)
    grant = {
        "schema": "tiangong-foundry.task-authorization.v1",
        "task_id": "uslci-upgrade-20261205",
        "github_issue": "https://github.com/tiangong-lca/foundry/issues/345",
        "owner_user_id": _common.USLCI_EXPECTED_OWNER_USER_ID,
        "target_state_code": 0,
        "allow_remote_commit": True,
        "write_lane": "cli_only_0.4.0",
        "sql_lane_forbidden": True,
        "issued_at_utc": now.isoformat(),
        "expires_at_utc": (now + timedelta(hours=24)).isoformat(),
        "user_decision_evidence_path": str(decision_path),
        "user_decision_evidence_sha256": decision_sha,
        "dp_a_note": args.dp_a_note,
    }
    grant_path = ev_dir / "task-authorization-grant.json"
    _common.write_json_atomic(grant_path, grant)

    # 2. Select deterministic Pilot 20-process scope
    manifest = json.loads((cand_dir / "b3_materialization_manifest.json").read_text(encoding="utf-8"))
    entries = json.loads((cand_dir / "b3_delta_entries.json").read_text(encoding="utf-8"))["processes"]
    by_id = {e["id"]: e for e in entries}
    src_procs_dir = ws / "merged_source_09_elci/processes"

    pilot: list[str] = []
    seen: set[str] = set()

    def add(pid: str) -> None:
        pid = pid.lower()
        if pid in by_id and pid not in seen:
            seen.add(pid)
            pilot.append(pid)

    # 2 mega-scopes (largest exchange counts)
    sized = []
    bridges = []
    for p in src_procs_dir.glob("*.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        pid = str(d["@id"]).lower()
        n_ex = len(d.get("exchanges") or [])
        sized.append((n_ex, pid))
        if (d.get("category") or "") == "Bridge Processes/USLCI to US Electricity Baseline":
            bridges.append(pid)
    for _, pid in sorted(sized, reverse=True)[:2]:
        add(pid)
    # 2 electricity bridges
    for pid in sorted(bridges)[:2]:
        add(pid)
    # Must-include allocation & petroleum refining & hardwood flooring in-place updates
    for pfx in ("0aaf1e13", "027d304f"):
        for pid in sorted(by_id):
            if pid.startswith(pfx):
                add(pid)
                break
    # Fill up to 5 saves
    saves = [e["id"] for e in entries if e["action"] == "save" and e["id"] not in seen]
    for pid in saves[:3]:
        add(pid)
    # Up to 2 co-product processes if materialized
    for s in (manifest.get("coproduct_specs") or [])[:2]:
        add(s["coprod_process_id"])
    # Fill remaining to 20 with net-new creates + mixed saves
    creates = [e["id"] for e in entries if e["action"] == "create" and e["id"] not in seen]
    for pid in creates:
        if len(pilot) >= 16:
            break
        add(pid)
    for pid in saves[3:]:
        if len(pilot) >= 20:
            break
        add(pid)

    pilot_file = apply_dir / "pilot_20_process_ids.txt"
    pilot_file.write_text("\n".join(pilot) + "\n", encoding="utf-8")
    print(f"[B5-PREP] grant={grant_path} (sha256={decision_sha[:12]}...) | pilot_20={len(pilot)} -> {pilot_file}")


if __name__ == "__main__":
    main()
