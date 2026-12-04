#!/usr/bin/env python3
"""P2 CLI Validation Sample (D2): Run `@tiangong-lca/cli dataset process validate`
on 200 stratified live BAFU processes (local schema + business validation).

Strata (200 processes total):
- 60 unmodified since 2026-07-25 (payload_origin == reused_0725_snapshot)
- 60 modified in 2026-09-13/14 batch
- 30 modified in 2026-09-22 batch (Time/Length repair)
- 43 added in BAFU 2026-v1 (from 2026-07-15 added-processes.csv)
- 7 non-source extra drafts (rule_verification = false)
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"
COMPARE_DIR = FOUNDRY_ROOT / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715"
CLI_BIN = WS_ROOT / "cli/bin/tiangong-lca.js"


def load_2026_added_uuids() -> set[str]:
    out: set[str] = set()
    p = COMPARE_DIR / "raw-diff/added-processes.csv"
    if p.is_file():
        with p.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                u = (row.get("process_uuid") or "").strip().lower()
                if u:
                    out.add(u)
    return out


def load_source_2026_uuids() -> set[str]:
    out: set[str] = set()
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            out.add(json.loads(line)["process_uuid"].lower())
    return out


def main() -> int:
    t0 = time.monotonic()
    rng = random.Random(20261204)
    src_uuids = load_source_2026_uuids()
    added_2026 = load_2026_added_uuids()

    buckets: dict[str, list[dict[str, Any]]] = {
        "extra_non_source": [],
        "added_2026": [],
        "mod_20260922": [],
        "mod_20260913_14": [],
        "unmodified_0725": [],
        "mod_other": [],
    }

    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            uid = rec["id"].lower()
            mod = str(rec.get("modified_at") or "")
            if uid not in src_uuids:
                buckets["extra_non_source"].append(rec)
            elif uid in added_2026:
                buckets["added_2026"].append(rec)
            elif mod.startswith("2026-09-22") or mod.startswith("2026-09-21"):
                buckets["mod_20260922"].append(rec)
            elif mod.startswith("2026-09-13") or mod.startswith("2026-09-14"):
                buckets["mod_20260913_14"].append(rec)
            elif rec.get("payload_origin") == "reused_0725_snapshot":
                buckets["unmodified_0725"].append(rec)
            else:
                buckets["mod_other"].append(rec)

    quotas = [
        ("extra_non_source", 7),
        ("added_2026", 43),
        ("mod_20260922", 30),
        ("mod_20260913_14", 60),
        ("unmodified_0725", 60),
    ]
    selected: list[tuple[str, dict[str, Any]]] = []
    for stratum, q in quotas:
        pool = buckets[stratum]
        chosen = rng.sample(pool, min(q, len(pool))) if len(pool) > q else list(pool)
        for rec in chosen:
            selected.append((stratum, rec))

    print(
        f"[D2-CLI] Selected {len(selected)} stratified processes across strata: "
        + ", ".join(f"{s}={sum(1 for x, _ in selected if x == s)}" for s, _ in quotas),
        flush=True,
    )

    env = dict(os.environ)
    env["TIANGONG_LCA_SESSION_FILE"] = str(FOUNDRY_ROOT / ".foundry/sessions/bafu-session.json")

    def _validate_one(stratum: str, rec: dict[str, Any]) -> dict[str, Any]:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(rec["json_ordered"], tf, ensure_ascii=False)
            tmp_path = tf.name
        try:
            proc = subprocess.run(
                ["node", str(CLI_BIN), "dataset", "process", "validate", "--input", tmp_path, "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            try:
                out = json.loads(proc.stdout)
            except Exception:
                out = {"parse_error": proc.stdout[:300], "stderr": proc.stderr[:300]}
            data = out.get("data") or {} if isinstance(out, dict) else {}
            val = data.get("validation") if isinstance(data.get("validation"), dict) else data
            issues = val.get("issues") or []
            layers = val.get("validation_layers") or {}
            layer_statuses = {
                lk: (lv.get("status") if isinstance(lv, dict) else lv)
                for lk, lv in layers.items()
            } if isinstance(layers, dict) else {}
            return {
                "stratum": stratum,
                "id": rec["id"].lower(),
                "version": rec["version"],
                "rule_verification_db": rec.get("rule_verification"),
                "returncode": proc.returncode,
                "status": out.get("status") if isinstance(out, dict) else None,
                "outcome": out.get("outcome") if isinstance(out, dict) else None,
                "summary": out.get("summary") if isinstance(out, dict) else None,
                "valid": val.get("ok") if isinstance(val, dict) else None,
                "validation_status": val.get("status") if isinstance(val, dict) else None,
                "layer_statuses": layer_statuses,
                "schema_valid": (layers.get("schema") or {}).get("status") == "passed"
                if isinstance(layers.get("schema"), dict)
                else None,
                "business_valid": all(
                    (layers.get(k) or {}).get("status") == "passed"
                    for k in ("authoring_evidence", "content", "multilingual")
                    if isinstance(layers.get(k), dict)
                ) if isinstance(layers, dict) and layers else None,
                "issue_count": int(val.get("issue_count", len(issues))) if isinstance(val, dict) else len(issues),
                "issues_preview": issues[:15] if isinstance(issues, list) else [],
            }
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_validate_one, s, r) for s, r in selected]
        for i, fut in enumerate(as_completed(futs), 1):
            results.append(fut.result())
            if i % 50 == 0 or i == len(selected):
                print(f"[D2-CLI] validated {i}/{len(selected)} ({time.monotonic() - t0:.1f}s)", flush=True)

    results.sort(key=lambda x: (x["stratum"], x["id"]))
    by_stratum: dict[str, dict[str, Any]] = {}
    outcome_counts = Counter()
    issue_code_counts = Counter()
    layer_pass_fail: dict[str, Counter[str]] = {}

    for r in results:
        st = r["stratum"]
        sb = by_stratum.setdefault(
            st,
            {"total": 0, "ok_true": 0, "schema_pass": 0, "rc0": 0, "rc_nonzero": 0, "outcomes": Counter(), "with_issues": 0},
        )
        sb["total"] += 1
        if r.get("valid") is True:
            sb["ok_true"] += 1
        if r.get("schema_valid") is True:
            sb["schema_pass"] += 1
        if r["returncode"] == 0:
            sb["rc0"] += 1
        else:
            sb["rc_nonzero"] += 1
        sb["outcomes"][str(r["outcome"])] += 1
        outcome_counts[str(r["outcome"])] += 1
        for lk, lv in (r.get("layer_statuses") or {}).items():
            layer_pass_fail.setdefault(lk, Counter())[str(lv)] += 1
        if r["issue_count"] > 0:
            sb["with_issues"] += 1
            for iss in r["issues_preview"]:
                if isinstance(iss, dict):
                    code = str(iss.get("code") or iss.get("rule") or iss.get("message") or iss.get("path") or "unknown")[:100]
                else:
                    code = str(iss)[:100]
                issue_code_counts[code] += 1

    for sb in by_stratum.values():
        sb["outcomes"] = dict(sb["outcomes"])

    report = {
        "schema_version": "bafu.fusion_d2_cli_validate_200.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "sample_size": len(results),
        "overall_outcomes": dict(outcome_counts),
        "validation_layers_summary": {k: dict(v) for k, v in layer_pass_fail.items()},
        "by_stratum": by_stratum,
        "top_issue_codes": issue_code_counts.most_common(30),
        "failing_samples": [r for r in results if r["issue_count"] > 0 or r.get("valid") is False][:40],
        "passing_sample_example": next((r for r in results if r.get("valid") is True), None),
    }
    out_path = WS_OUT / "d2_cli_validate_200.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"[D2-CLI] Done in {time.monotonic() - t0:.1f}s -> {out_path.name} | "
        f"outcomes={dict(outcome_counts)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
