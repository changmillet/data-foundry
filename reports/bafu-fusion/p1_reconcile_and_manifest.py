#!/usr/bin/env python3
"""P1.4 Census reconciliation against 2026-07-25 final delivery + analysis-manifest.json."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
DELIVERY_CENSUS = (
    FOUNDRY_ROOT
    / ".foundry/workspaces/bafu-final-cleaning-20260715/"
    "part-b-topology-final-delivery-20260725T052203Z/reports/delivery-census.json"
)
CONSOLE_ROOT = Path(os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console")))
WORKBENCH_ROOT = Path(os.environ.get("LCA_WORKBENCH_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-workbench")))


def git_head(repo: Path) -> str:
    try:
        return (
            subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        )
    except Exception:
        return "unknown"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def ensure_list(v: Any) -> list[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def main() -> int:
    cat = json.loads((WS_OUT / "p1_catalog_check.json").read_text(encoding="utf-8"))
    prov = json.loads((WS_OUT / "p1_post_baseline_provenance.json").read_text(encoding="utf-8"))
    snap = json.loads((WS_OUT / "p1_snapshot_summary.json").read_text(encoding="utf-8"))
    src_rep = json.loads((WS_OUT / "source_2026_index_report.json").read_text(encoding="utf-8"))
    bm_rep = json.loads((WS_OUT / "benchmark-bafu2025-match-report.json").read_text(encoding="utf-8"))
    delivery = json.loads(DELIVERY_CENSUS.read_text(encoding="utf-8"))

    # Classify the 11,954 processes into 2026-v1 source UUIDs vs extra rows
    source_uuids: set[str] = set()
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            source_uuids.add(json.loads(line)["process_uuid"])

    in_source_count = 0
    in_source_exchanges = 0
    extra_procs: list[dict[str, Any]] = []
    missing_from_db: set[str] = set(source_uuids)

    with gzip.open(WS_OUT / "snapshot/bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            uid = rec["id"].lower()
            exs = ensure_list(
                rec.get("json_ordered", {})
                .get("processDataSet", {})
                .get("exchanges", {})
                .get("exchange")
            )
            if uid in source_uuids:
                in_source_count += 1
                in_source_exchanges += len(exs)
                missing_from_db.discard(uid)
            else:
                extra_procs.append(
                    {
                        "id": uid,
                        "version": rec["version"],
                        "state_code": rec["state_code"],
                        "rule_verification": rec["rule_verification"],
                        "created_at": rec["created_at"],
                        "modified_at": rec["modified_at"],
                        "exchange_count": len(exs),
                        "base_name": (
                            rec.get("json_ordered", {})
                            .get("processDataSet", {})
                            .get("processInformation", {})
                            .get("dataSetInformation", {})
                            .get("name", {})
                            .get("baseName")
                        ),
                    }
                )

    cli_proc_path = WS_OUT / "cli_process_stats.json"
    cli_spot_path = WS_OUT / "cli_rls_spot_checks.json"
    cli_study_path = WS_OUT / "cli_study_capabilities.json"
    cli_rls: dict[str, Any] = {"status": "未执行（待登录）"}
    if cli_proc_path.is_file():
        cli_proc = json.loads(cli_proc_path.read_text(encoding="utf-8"))
        pdata = cli_proc.get("data") or {}
        psummary = pdata.get("summary") or {}
        cli_total = pdata.get("total_process_rows")
        sql_total = cat["bafu_process_quick_stats"]["proc_count"]
        cli_rls = {
            "status": "completed",
            "account_user_id": psummary.get("user_id"),
            "cli_visible_process_count": cli_total,
            "sql_st0_process_count": sql_total,
            "process_count_exact_match": (cli_total == sql_total),
            "cli_rows_by_state_code": psummary.get("rows_by_state_code"),
            "cli_unit_process_rows": psummary.get("unit_process_rows"),
            "cli_product_count": psummary.get("product_count"),
            "cli_domain_count_primary": psummary.get("domain_count_primary"),
            "cli_domain_count_leaf": psummary.get("domain_count_leaf"),
            "cli_rows_missing_classification": psummary.get("rows_missing_classification"),
            "cli_rows_missing_reference_exchange": psummary.get("rows_missing_reference_exchange"),
            "cli_completeness": cli_proc.get("completeness"),
            "spot_checks_by_table": (
                json.loads(cli_spot_path.read_text(encoding="utf-8"))
                if cli_spot_path.is_file()
                else {}
            ),
            "study_capabilities_probe": (
                json.loads(cli_study_path.read_text(encoding="utf-8"))
                if cli_study_path.is_file()
                else None
            ),
        }

    reconciliation = {
        "schema_version": "bafu.fusion_p1_reconciliation.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "baseline_20260725": {
            "processes": delivery["candidate"]["processes"],
            "flows": delivery["candidate"]["flows"],
            "exchanges": delivery["candidate"]["exchanges"],
            "zip_sha256": delivery["candidate"]["zip_sha256"],
        },
        "current_db_full_view": {
            "processes_st0_total": cat["bafu_process_quick_stats"]["proc_count"],
            "processes_matching_2026_source_uuids": in_source_count,
            "processes_missing_from_db": sorted(missing_from_db),
            "processes_extra_non_source": len(extra_procs),
            "extra_non_source_details": extra_procs,
            "exchanges_total_st0": cat["bafu_process_quick_stats"]["total_exchanges"],
            "exchanges_on_2026_source_processes": in_source_exchanges,
            "exchanges_on_extra_processes": sum(p["exchange_count"] for p in extra_procs),
            "flows_st0_total": cat["bafu_flow_quick_stats"]["flow_count"],
            "sources_st0": next((x["count"] for x in cat["bafu_counts_by_table"]["sources"] if x["state_code"] == 0), 0),
            "sources_st100_public_read_only": next((x["count"] for x in cat["bafu_counts_by_table"]["sources"] if x["state_code"] == 100), 0),
            "contacts_st100_public_read_only": next((x["count"] for x in cat["bafu_counts_by_table"]["contacts"] if x["state_code"] == 100), 0),
            "flowproperties_st0": next((x["count"] for x in cat["bafu_counts_by_table"]["flowproperties"] if x["state_code"] == 0), 0),
            "unitgroups_st0": next((x["count"] for x in cat["bafu_counts_by_table"]["unitgroups"] if x["state_code"] == 0), 0),
        },
        "delta_explanation": {
            "process_delta": cat["bafu_process_quick_stats"]["proc_count"] - delivery["candidate"]["processes"],
            "exchange_delta": cat["bafu_process_quick_stats"]["total_exchanges"] - delivery["candidate"]["exchanges"],
            "in_source_exchange_delta": in_source_exchanges - delivery["candidate"]["exchanges"],
            "explanation": (
                f"All {in_source_count}/11,947 2026-v1 source processes are present (missing={len(missing_from_db)}). "
                f"The +{len(extra_procs)} extra processes (version 01.01.000, rule_verification=false) are Oct 2026 "
                f"rehearsal/comparison test drafts carrying {sum(p['exchange_count'] for p in extra_procs)} exchanges. "
                f"Residual exchange delta on the 11,947 BAFU processes is {in_source_exchanges - delivery['candidate']['exchanges']}."
            ),
        },
        "cli_rls_reconciliation": cli_rls,
    }
    (WS_OUT / "p1_reconciliation.json").write_text(
        json.dumps(reconciliation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # Assemble analysis-manifest.json
    artifact_files = [
        WS_OUT / "p1_catalog_check.json",
        WS_OUT / "p1_post_baseline_provenance.json",
        WS_OUT / "p1_snapshot_summary.json",
        WS_OUT / "p1_reconciliation.json",
        WS_OUT / "source_2026_index.jsonl.gz",
        WS_OUT / "source_2026_index_report.json",
        WS_OUT / "benchmark-bafu2025-lcia.csv",
        WS_OUT / "benchmark-bafu2025-match-report.json",
    ]
    for p in sorted((WS_OUT / "snapshot").glob("*")):
        if p.is_file():
            artifact_files.append(p)

    manifest = {
        "schema_version": "bafu.fusion_analysis_manifest.v1",
        "task_id": "bafu-fusion-quality-20261204",
        "github_issue": "https://github.com/tiangong-lca/foundry/issues/338",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_heads": {
            "foundry": git_head(FOUNDRY_ROOT),
            "cli": git_head(WS_ROOT / "cli"),
            "tiangong_lca_data_console": git_head(CONSOLE_ROOT),
            "tiangong_lca_workbench": git_head(WORKBENCH_ROOT),
        },
        "source_archives": {
            "bafu_2026_v1_zip_sha256": src_rep["zip_sha256"],
            "bafu_2025_v2_zip_sha256": bm_rep["source_zip_sha256"],
            "delivery_20260725_manifest_sha256": delivery["execution_authority"]["manifest_sha256"],
        },
        "read_only_audit_proof": {
            "p1_catalog_before": cat["read_only_proof_before"],
            "p1_catalog_after": cat["read_only_proof_after"],
            "p1_provenance_before": prov["read_only_proof_before"],
            "p1_provenance_after": prov["read_only_proof_after"],
            "p1_snapshot_before": snap["read_only_proof_before"],
            "p1_snapshot_after": snap["read_only_proof_after"],
        },
        "artifacts": [
            {
                "path": str(f),
                "bytes": f.stat().st_size,
                "sha256": sha256_file(f),
            }
            for f in artifact_files
            if f.is_file()
        ],
    }
    (WS_OUT / "analysis-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(reconciliation["delta_explanation"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
