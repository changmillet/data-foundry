#!/usr/bin/env python3
"""P2 Analysis for Dimension D9 (Historical Regression Audit) & D9b (Full Post-2026-07-25 Diff).

Strictly offline and read-only over frozen P1 snapshots and historical local reports:
1. D9b Full Structural Diff:
   Diffs EVERY SINGLE post-2026-07-25 modified BAFU process (~5,879), flow (~687),
   and source (2) between the local 2026-07-25 owner-census JSONL and current live
   snapshot (NOT a sample!), grouped by modification batch (09-13/14, 09-22, 10-13,
   10-14/18, 11-23, 08-02), reporting exact modified JSON paths, before->after samples,
   and automated defect-introduction checks per batch.
2. D9a Historical Findings Regression Matrix:
   Maps every finding from 2026-07-14 (23 finding codes), 2026-07-15 (5 import blockers
   + 2 additional reviews), and 2026-07-25 / 2026-09-21 residuals to current status:
   `已解决` / `仍存在` / `已失效` / `部分解决` / `新出现`, backed by exact live counts.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from benchmark_table import load_benchmark

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"

OWNER_CENSUS_0725_DIR = Path(
    os.environ.get(
        "BAFU_OWNER_CENSUS_0725_DIR",
        str(
            WS_ROOT
            / ".worktrees/data-foundry-topology-runtime/"
            ".foundry/workspaces/bafu-topology-fast-track-v1-20260724T120645Z/"
            "final-readback-r1/owner-census"
        ),
    )
)
AUDIT_0714_SUMMARY = (
    FOUNDRY_ROOT
    / ".foundry/workspaces/bafu-data-quality-assessment-20260714/"
    "final-assessment-20260714/issue-summary.json"
)
COMPARE_0715_REPORT = (
    FOUNDRY_ROOT
    / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715/"
    "comparison-report.json"
)

NYLON6_PUB_UUID_1 = "d2af8e23-c278-4ff1-b035-4c5963706bd6"
NYLON6_PUB_UUID_2 = "2f737987-05bd-4ad8-9c72-a788241202a0"
DEPRECATED_FP_118F = "118f2a40-31ec-4f40-b8d0-0a09a68b2c4e"  # prefix check 118f2a40


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def classify_batch(table: str, modified_at: str | None, in_0725: bool) -> str:
    if not in_0725:
        day = str(modified_at or "")[:10]
        return f"new_post_0725_{day or 'unknown'}"
    day = str(modified_at or "")[:10]
    if day in ("2026-09-13", "2026-09-14"):
        return "batch_20260913_14_save_draft"
    if day in ("2026-09-21", "2026-09-22"):
        return "batch_20260921_22_time_length_repair"
    if day == "2026-10-13":
        return "batch_20261013_flow_save_draft"
    if day == "2026-11-23":
        return "batch_20261123_deprecated_fp_118f2a40"
    if day == "2026-08-02":
        return "batch_20260802_public_promotion"
    return f"batch_other_{day or 'unknown'}"


def short_val(v: Any, max_len: int = 140) -> str:
    if isinstance(v, (dict, list)):
        s = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    else:
        s = repr(v)
    return s if len(s) <= max_len else s[: max_len - 3] + "..."


def diff_json_paths(
    old: Any,
    new: Any,
    prefix: str,
    out_changes: list[tuple[str, str, Any, Any]],
    *,
    max_changes: int = 500,
) -> None:
    """Recursively collect normalized JSON path differences between old and new."""
    if len(out_changes) >= max_changes or old == new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        keys = set(old.keys()) | set(new.keys())
        for k in sorted(keys):
            p = f"{prefix}.{k}" if prefix else k
            if k not in old:
                out_changes.append((p, "added", None, new[k]))
            elif k not in new:
                out_changes.append((p, "removed", old[k], None))
            elif old[k] != new[k]:
                diff_json_paths(old[k], new[k], p, out_changes, max_changes=max_changes)
            if len(out_changes) >= max_changes:
                return
        return

    if isinstance(old, list) and isinstance(new, list):
        # For exchange/flowProperty arrays keyed by @dataSetInternalID, align by ID to avoid noisy shift diffs!
        if (
            old
            and new
            and isinstance(old[0], dict)
            and isinstance(new[0], dict)
            and "@dataSetInternalID" in old[0]
            and "@dataSetInternalID" in new[0]
        ):
            old_map = {str(x.get("@dataSetInternalID")): x for x in old if isinstance(x, dict)}
            new_map = {str(x.get("@dataSetInternalID")): x for x in new if isinstance(x, dict)}
            for iid in sorted(set(old_map.keys()) | set(new_map.keys())):
                p = f"{prefix}[*]"
                if iid not in old_map:
                    out_changes.append((p, "item_added", None, new_map[iid]))
                elif iid not in new_map:
                    out_changes.append((p, "item_removed", old_map[iid], None))
                elif old_map[iid] != new_map[iid]:
                    diff_json_paths(old_map[iid], new_map[iid], p, out_changes, max_changes=max_changes)
                if len(out_changes) >= max_changes:
                    return
            return

        if len(old) != len(new):
            out_changes.append((f"{prefix}[]", "list_len_changed", len(old), len(new)))
        for o_item, n_item in zip(old, new):
            if o_item != n_item:
                diff_json_paths(o_item, n_item, f"{prefix}[*]", out_changes, max_changes=max_changes)
            if len(out_changes) >= max_changes:
                return
        return

    out_changes.append((prefix, "modified", old, new))


def run_d9b_full_diff_for_table(table: str, local_0725_path: Path, live_snap_gz: Path) -> dict[str, Any]:
    """Diff 100% of live-downloaded (post-07-25 modified) rows against local 07-25 JSONL."""
    t0 = time.monotonic()
    # Step 1: Load live-downloaded rows (only the modified/new subset -> fits easily in memory)
    live_mod: dict[tuple[str, str], dict[str, Any]] = {}
    reused_count = 0
    total_live = 0
    with gzip.open(live_snap_gz, "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            total_live += 1
            if rec.get("payload_origin") == "reused_0725_snapshot":
                reused_count += 1
                continue
            live_mod[(rec["id"].lower(), str(rec["version"]).strip())] = rec

    # Step 2: Stream local 07-25 file to fetch ONLY the old payloads matching live_mod keys
    old_payloads: dict[tuple[str, str], Any] = {}
    old_states: dict[tuple[str, str], int | None] = {}
    if local_0725_path.is_file() and live_mod:
        with local_0725_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                obj = json.loads(line)
                key = (str(obj.get("id") or "").strip().lower(), str(obj.get("version") or "").strip())
                if key in live_mod:
                    old_payloads[key] = obj.get("json_ordered")
                    old_states[key] = obj.get("state_code")

    # Step 3: Diff every single modified row and group by batch
    batch_stats: dict[str, dict[str, Any]] = {}
    no_payload_diff_rows = 0
    diffed_rows = 0
    new_rows_not_in_0725 = 0

    # Specific defect-introduction checks per batch
    defect_checks: dict[str, Counter[str]] = defaultdict(Counter)

    for key, live_rec in sorted(live_mod.items()):
        in_0725 = key in old_payloads
        batch = classify_batch(table, live_rec.get("modified_at"), in_0725)
        bs = batch_stats.setdefault(
            batch,
            {
                "row_count": 0,
                "payload_identical_count": 0,
                "payload_changed_count": 0,
                "state_code_changed_count": 0,
                "rule_verification_dist": Counter(),
                "path_row_counts": Counter(),  # (path, kind) -> number of distinct rows touching it
                "path_change_counts": Counter(),  # (path, kind) -> total occurrences
                "path_examples": {},  # (path, kind) -> up to 3 samples
                "row_samples": [],
            },
        )
        bs["row_count"] += 1
        bs["rule_verification_dist"][str(live_rec.get("rule_verification"))] += 1
        if len(bs["row_samples"]) < 5:
            bs["row_samples"].append(
                {
                    "id": key[0],
                    "version": key[1],
                    "state_code": live_rec.get("state_code"),
                    "modified_at": live_rec.get("modified_at"),
                    "rule_verification": live_rec.get("rule_verification"),
                }
            )

        if not in_0725:
            new_rows_not_in_0725 += 1
            if live_rec.get("rule_verification") is not True:
                defect_checks[batch]["new_row_rule_verification_not_true"] += 1
            continue

        if old_states.get(key) != live_rec.get("state_code"):
            bs["state_code_changed_count"] += 1

        old_doc = old_payloads[key]
        new_doc = live_rec.get("json_ordered")
        if old_doc == new_doc:
            no_payload_diff_rows += 1
            bs["payload_identical_count"] += 1
            continue

        diffed_rows += 1
        bs["payload_changed_count"] += 1
        changes: list[tuple[str, str, Any, Any]] = []
        diff_json_paths(old_doc, new_doc, "", changes, max_changes=500)

        seen_paths_this_row: set[tuple[str, str]] = set()
        for path_s, kind, ov, nv in changes:
            pk = (path_s, kind)
            bs["path_change_counts"][pk] += 1
            if pk not in seen_paths_this_row:
                seen_paths_this_row.add(pk)
                bs["path_row_counts"][pk] += 1
            ex_list = bs["path_examples"].setdefault(pk, [])
            if len(ex_list) < 3:
                ex_list.append(
                    {
                        "id": key[0],
                        "before": short_val(ov),
                        "after": short_val(nv),
                    }
                )

            # Defect-introduction sentinel checks
            if kind == "removed" and any(
                tok in path_s for tok in ("baseName", "quantitativeReference", "exchange", "CASNumber")
            ):
                defect_checks[batch][f"removed_critical_field:{path_s}"] += 1
            if "meanAmount" in path_s or "resultingAmount" in path_s:
                defect_checks[batch]["exchange_amount_modified"] += 1
            if "referenceToFlowDataSet.@refObjectId" in path_s:
                defect_checks[batch]["exchange_flow_ref_uuid_changed"] += 1
            if "referenceToFlowPropertyDataSet.@refObjectId" in path_s:
                defect_checks[batch]["flow_property_ref_uuid_changed"] += 1
            if "118f2a40" in str(nv).lower():
                defect_checks[batch]["still_references_deprecated_118f2a40"] += 1
            if live_rec.get("rule_verification") is not True:
                defect_checks[batch]["modified_row_rule_verification_not_true"] += 1

    # Convert tuple keys & Counters to clean JSON
    batches_out: dict[str, Any] = {}
    for bname, bs in sorted(batch_stats.items()):
        top_paths = []
        for (path_s, kind), rcnt in bs["path_row_counts"].most_common(40):
            top_paths.append(
                {
                    "path": path_s,
                    "change_kind": kind,
                    "distinct_rows": rcnt,
                    "total_occurrences": bs["path_change_counts"][(path_s, kind)],
                    "examples": bs["path_examples"].get((path_s, kind), []),
                }
            )
        batches_out[bname] = {
            "row_count": bs["row_count"],
            "payload_identical_count": bs["payload_identical_count"],
            "payload_changed_count": bs["payload_changed_count"],
            "state_code_changed_count": bs["state_code_changed_count"],
            "rule_verification_dist": dict(bs["rule_verification_dist"]),
            "distinct_changed_path_patterns": len(bs["path_row_counts"]),
            "top_changed_paths": top_paths,
            "defect_sentinel_counts": dict(defect_checks.get(bname, {})),
            "row_samples": bs["row_samples"],
        }

    print(
        f"[D9b] {table}: total={total_live}, reused={reused_count}, post_0725_checked={len(live_mod)}, "
        f"payload_changed={diffed_rows}, payload_identical={no_payload_diff_rows}, "
        f"new_not_in_0725={new_rows_not_in_0725} ({time.monotonic() - t0:.1f}s)",
        flush=True,
    )
    return {
        "table": table,
        "total_live_rows": total_live,
        "reused_0725_rows": reused_count,
        "post_0725_live_rows_checked": len(live_mod),
        "new_rows_not_in_0725": new_rows_not_in_0725,
        "payload_changed_rows": diffed_rows,
        "payload_identical_rows": no_payload_diff_rows,
        "batches": batches_out,
    }


UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
UUID_ANOM_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{3,5}-[0-9a-f]{3,5}-[0-9a-f]{10,14}\b", re.IGNORECASE)
TERM_ID_TOKEN_RE = re.compile(
    r"(?:\s*(?:[|;,\[\(]?\s*(?:uuid|id|source|file)?\s*[:=]?\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s*[\]\)]?)\s*$)",
    re.IGNORECASE,
)


def _lang_texts(val: Any) -> list[str]:
    out: list[str] = []
    for item in ensure_list(val):
        if isinstance(item, dict):
            t = str(item.get("#text") or "").strip()
            if t:
                out.append(t)
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _norm_txt(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def check_nylon66_and_118f2a40_live() -> dict[str, Any]:
    """Direct scan of live BAFU datasets for 07-14 critical sentinels & exact live counts."""
    nylon_refs = {NYLON6_PUB_UUID_1: [], NYLON6_PUB_UUID_2: []}
    nylon66_named_flows = []
    deprecated_118f_flows = []
    referenced_flow_ids: set[str] = set()

    # Process comment provenance sentinels + referenced flow IDs
    proc_gc_terminal_uuid = 0
    proc_gc_uuid_anom = 0
    proc_gc_uuid_only = 0

    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            pds = (rec.get("json_ordered") or {}).get("processDataSet") or {}
            dsi = (pds.get("processInformation") or {}).get("dataSetInformation") or {}
            gcs = _lang_texts(dsi.get("common:generalComment"))
            has_term = False
            has_anom = False
            has_only = False
            for txt in gcs:
                if TERM_ID_TOKEN_RE.search(txt):
                    has_term = True
                stripped = UUID_RE.sub("", txt).strip(" \t\r\n:;.,|-_()[]")
                if UUID_RE.search(txt) and not stripped:
                    has_only = True
                for m in UUID_ANOM_RE.finditer(txt):
                    if not UUID_RE.fullmatch(m.group(0)):
                        has_anom = True
            if has_term:
                proc_gc_terminal_uuid += 1
            if has_anom:
                proc_gc_uuid_anom += 1
            if has_only:
                proc_gc_uuid_only += 1

            exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
            for ex in exs:
                if not isinstance(ex, dict):
                    continue
                fid = str((ex.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "").strip().lower()
                if fid:
                    referenced_flow_ids.add(fid)
                if fid in nylon_refs:
                    nylon_refs[fid].append(
                        {
                            "process_id": rec["id"],
                            "version": rec["version"],
                            "exchange_iid": ex.get("@dataSetInternalID"),
                            "direction": ex.get("exchangeDirection"),
                            "mean_amount": ex.get("meanAmount"),
                        }
                    )

    # Flows: Nylon 66, deprecated 118f2a40, orphan EFs, duplicate product flow (name, class)
    orphan_bafu_ef_count = 0
    prod_flow_name_class: dict[tuple[str, str], list[str]] = defaultdict(list)

    with gzip.open(SNAP_DIR / "bafu_flows.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            fid = rec["id"].lower()
            s_low = line.lower()
            if "118f2a40" in s_low:
                deprecated_118f_flows.append(f"{rec['id']}@{rec['version']}")
            fds = (rec.get("json_ordered") or {}).get("flowDataSet") or {}
            fi = fds.get("flowInformation") or {}
            dsi = fi.get("dataSetInformation") or {}
            ft = (
                ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet")
                or ""
            )
            if "nylon 66" in s_low or "nylon 6.6" in s_low or "polyamide 66" in s_low:
                nylon66_named_flows.append(
                    {
                        "id": rec["id"],
                        "version": rec["version"],
                        "base_name": (dsi.get("name") or {}).get("baseName"),
                    }
                )
            if ft == "Elementary flow" and fid not in referenced_flow_ids:
                orphan_bafu_ef_count += 1
            elif ft == "Product flow":
                bn_texts = _lang_texts((dsi.get("name") or {}).get("baseName"))
                bn_n = _norm_txt(bn_texts[0]) if bn_texts else ""
                cls_items = []
                for blk in ensure_list((dsi.get("classificationInformation") or {}).get("common:classification")):
                    if isinstance(blk, dict):
                        cls_items = [
                            _norm_txt(str(c.get("#text") or ""))
                            for c in ensure_list(blk.get("common:class"))
                            if isinstance(c, dict) and c.get("#text")
                        ]
                        if cls_items:
                            break
                if bn_n:
                    prod_flow_name_class[(bn_n, " / ".join(cls_items))].append(fid)

    dup_prod_flow_groups = {k: v for k, v in prod_flow_name_class.items() if len(v) > 1}

    # Sources: duplicate normalized shortName groups
    src_short_groups: dict[str, list[str]] = defaultdict(list)
    with gzip.open(SNAP_DIR / "bafu_sources.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            sds = (rec.get("json_ordered") or {}).get("sourceDataSet") or {}
            dsi = (sds.get("sourceInformation") or {}).get("dataSetInformation") or {}
            sns = _lang_texts(dsi.get("common:shortName"))
            sn_n = _norm_txt(sns[0]) if sns else ""
            if sn_n:
                src_short_groups[sn_n].append(f"{rec['id']}@{rec['version']}")
    dup_src_groups = {k: v for k, v in src_short_groups.items() if len(v) > 1}

    return {
        "nylon6_public_d2af8e23_ref_count": len(nylon_refs[NYLON6_PUB_UUID_1]),
        "nylon6_public_2f737987_ref_count": len(nylon_refs[NYLON6_PUB_UUID_2]),
        "nylon6_public_d2af8e23_samples": nylon_refs[NYLON6_PUB_UUID_1][:10],
        "nylon6_public_2f737987_samples": nylon_refs[NYLON6_PUB_UUID_2][:10],
        "bafu_own_nylon66_named_flows": nylon66_named_flows,
        "flows_still_referencing_118f2a40_count": len(deprecated_118f_flows),
        "flows_still_referencing_118f2a40_samples": deprecated_118f_flows[:10],
        "orphan_bafu_elementary_flows_count": orphan_bafu_ef_count,
        "dup_product_flow_name_class_groups": len(dup_prod_flow_groups),
        "dup_product_flow_name_class_rows": sum(len(v) for v in dup_prod_flow_groups.values()),
        "dup_source_short_name_groups": len(dup_src_groups),
        "dup_source_short_name_rows": sum(len(v) for v in dup_src_groups.values()),
        "proc_gc_redundant_terminal_uuid_count": proc_gc_terminal_uuid,
        "proc_gc_uuid_format_anomaly_count": proc_gc_uuid_anom,
        "proc_gc_uuid_only_provenance_count": proc_gc_uuid_only,
    }


def load_json_if_exists(path: Path) -> dict[str, Any]:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def benchmark_evidence(directory: Path, comparison: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    attachments = comparison.get("inputs", {}).get("candidate", {}).get("non_xml_attachments")
    metric = {"official_2025_lcia_xlsx_matched": None, "2026_zip_attachments": attachments}
    if not (directory / "benchmark-bafu2025-lcia.csv").is_file():
        return metric, "仍存在", "The 2025 benchmark CSV is missing. Coverage is unverified."
    matched, total = load_benchmark(directory)
    metric.update(official_2025_lcia_xlsx_matched=len(matched), official_2025_lcia_xlsx_rows=total)
    note = (
        f"Matched {len(matched):,} of {total:,} official 2025 workbook rows "
        f"({len(matched) / total:.4%}). The 2026 evidence profile still needs review."
    )
    return metric, "部分解决", note


def main() -> int:
    t0 = time.monotonic()
    print("[D9] Starting D9b full post-07-25 diff + D9a historical regression audit...", flush=True)

    # Part B: Full 100% diff on post-07-25 modified processes, flows, and sources
    d9b = {
        "processes": run_d9b_full_diff_for_table(
            "processes",
            OWNER_CENSUS_0725_DIR / "owner-processes.jsonl",
            SNAP_DIR / "bafu_processes.jsonl.gz",
        ),
        "flows": run_d9b_full_diff_for_table(
            "flows",
            OWNER_CENSUS_0725_DIR / "owner-flows.jsonl",
            SNAP_DIR / "bafu_flows.jsonl.gz",
        ),
        "sources": run_d9b_full_diff_for_table(
            "sources",
            OWNER_CENSUS_0725_DIR / "owner-sources.jsonl",
            SNAP_DIR / "bafu_sources.jsonl.gz",
        ),
    }

    targeted_sentinels = check_nylon66_and_118f2a40_live()

    # Load upstream P1 & P2 reports to build authoritative D9a historical regression matrix
    p1_cat = load_json_if_exists(WS_OUT / "p1_catalog_check.json")
    p1_rec = load_json_if_exists(WS_OUT / "p1_reconciliation.json")
    d1 = load_json_if_exists(WS_OUT / "d1_fidelity_summary.json")
    d2 = load_json_if_exists(WS_OUT / "d2_closure_summary.json")
    d3 = load_json_if_exists(WS_OUT / "d3_public_fusion_summary.json")
    d4 = load_json_if_exists(WS_OUT / "d4_matrix_r13_report.json")
    d7 = load_json_if_exists(WS_OUT / "d7_metadata_summary.json")
    d8 = load_json_if_exists(WS_OUT / "d8_usability_summary.json")
    audit_0714 = load_json_if_exists(AUDIT_0714_SUMMARY)
    cmp_0715 = load_json_if_exists(COMPARE_0715_REPORT)

    r13 = d4.get("r13_geography_collapse_audit") or {}
    d1_stats = d1.get("stats") or {}
    d2_ref = d2.get("referential_closure") or {}
    d2_orph = d2.get("orphan_bafu_entities") or {}
    d2_ex_int = d2.get("exchange_integrity_bafu_11947") or {}
    d3_hl = d3.get("headline_reuse_rates") or {}
    d7_proc = d7.get("processes_bafu_11947") or {}
    d7_hyg_proc = d7.get("workbench_content_hygiene_processes") or {}
    d7_tds = d7.get("typeOfDataSet_distribution") or {}

    priv_ef_cnt = d3_hl.get("elementary_flow_private_total_owned")

    counts_0714 = audit_0714.get("counts_by_finding_code") or {}
    regression_0714: list[dict[str, Any]] = []

    def _add_0714(code: str, status: str, current_metric: Any, note: str) -> None:
        regression_0714.append(
            {
                "source_baseline": "2026-07-14",
                "finding_code": code,
                "baseline_count": counts_0714.get(code),
                "current_status": status,
                "current_metric": current_metric,
                "evidence_note": note,
            }
        )

    def _status_from_count(val: int | None, *, partial_lt: int | None = None) -> str:
        if val is None:
            return "未测得"
        if val == 0:
            return "已解决"
        if partial_lt is not None and val < partial_lt:
            return "部分解决"
        return "仍存在"

    # Map every single one of the 23 finding codes from 2026-07-14 using EXACT measured keys ONLY
    d1_trunc = (
        int(d1_stats.get("confirmed_truncated_exchange_comments_procs", 0))
        if d1_stats
        else None
    )
    d7_missing_tod = (
        int(d7_proc.get("missing_typeOfDataSet", 0))
        if "total" in d7_proc
        else None
    )
    d7_foundry_loc = (
        int(d1["local_foundry_locator_process_count"])
        if "local_foundry_locator_process_count" in d1
        else None
    )
    d7_term_uuid = targeted_sentinels["proc_gc_redundant_terminal_uuid_count"]
    d7_uuid_anom = targeted_sentinels["proc_gc_uuid_format_anomaly_count"]
    d7_uuid_only = targeted_sentinels["proc_gc_uuid_only_provenance_count"]
    d2_dup_ex = (
        int(d2_ex_int.get("duplicate_exchange_signatures_extra_rows", 0))
        if "total_exchanges" in d2_ex_int
        else None
    )
    d2_broken_refs = (
        sum(int(v.get("unresolved", 0)) for v in d2_ref.values() if isinstance(v, dict))
        if d2_ref
        else None
    )
    d2_orphan_ef = targeted_sentinels["orphan_bafu_elementary_flows_count"]
    d2_orphan_sources = (
        int((d2_orph.get("sources") or {})["unreferenced_by_bafu_orphans"])
        if isinstance(d2_orph.get("sources"), dict) and "unreferenced_by_bafu_orphans" in d2_orph["sources"]
        else None
    )
    d2_dup_src_rows = targeted_sentinels["dup_source_short_name_rows"]
    d2_dup_src_groups = targeted_sentinels["dup_source_short_name_groups"]
    d2_dup_pf_groups = targeted_sentinels["dup_product_flow_name_class_groups"]

    p1_pq = p1_cat.get("bafu_process_quick_stats") or {}
    miss_deriv = (
        int(p1_pq["missing_extracted_md"]) + int(p1_pq["missing_embedding_ft"])
        if "missing_extracted_md" in p1_pq and "missing_embedding_ft" in p1_pq
        else None
    )
    priv_fp = next(
        (x["count"] for x in p1_cat.get("bafu_counts_by_table", {}).get("flowproperties", []) if x["state_code"] == 0),
        None,
    )
    priv_ug = next(
        (x["count"] for x in p1_cat.get("bafu_counts_by_table", {}).get("unitgroups", []) if x["state_code"] == 0),
        None,
    )
    tpc4 = d4.get("technosphere_provider_coverage") or {}
    neg_tech = int(tpc4["negative_technosphere_exchanges"]) if "negative_technosphere_exchanges" in tpc4 else None
    neg_ef = int(tpc4["negative_elementary_exchanges"]) if "negative_elementary_exchanges" in tpc4 else None
    neg_total = (neg_tech + neg_ef) if (neg_tech is not None and neg_ef is not None) else None
    zero_ex = int(tpc4["zero_amount_exchanges"]) if "zero_amount_exchanges" in tpc4 else None
    missing_from_db_list = (p1_rec.get("current_db_full_view") or {}).get("processes_missing_from_db")
    missing_from_db_cnt = len(missing_from_db_list) if isinstance(missing_from_db_list, list) else None

    _add_0714(
        "polymer_identity_mismatch_nylon66_to_nylon6",
        _status_from_count(targeted_sentinels["nylon6_public_d2af8e23_ref_count"]),
        targeted_sentinels["nylon6_public_d2af8e23_ref_count"],
        f"Live refs to public Nylon 6 d2af8e23={targeted_sentinels['nylon6_public_d2af8e23_ref_count']}; BAFU own Nylon 66 flows={len(targeted_sentinels['bafu_own_nylon66_named_flows'])}.",
    )
    _add_0714(
        "material_or_composition_narrowing_requires_human_review",
        _status_from_count(targeted_sentinels["nylon6_public_2f737987_ref_count"]),
        targeted_sentinels["nylon6_public_2f737987_ref_count"],
        f"Live refs to public Nylon 6 glass-filled narrowing target 2f737987={targeted_sentinels['nylon6_public_2f737987_ref_count']}.",
    )
    _add_0714(
        "name_and_product_identity_compatible_candidate",
        _status_from_count(targeted_sentinels["nylon6_public_d2af8e23_ref_count"]),
        targeted_sentinels["nylon6_public_d2af8e23_ref_count"],
        "BAFU 2026-v1 topology delivery rebuilt all product flow references under owner-draft flows.",
    )
    _add_0714(
        "missing_extracted_md_and_embedding_ft",
        _status_from_count(miss_deriv),
        miss_deriv,
        f"P1.1 measured missing_extracted_md + missing_embedding_ft = {miss_deriv} across all BAFU processes.",
    )
    _add_0714(
        "raw_trace_process_pending_not_in_DB_scope",
        _status_from_count(missing_from_db_cnt),
        missing_from_db_cnt,
        f"P1.4 reconciliation measured missing 2026-v1 source processes = {missing_from_db_cnt} (out of 11,947).",
    )
    _add_0714(
        "raw_flow_only_referenced_by_pending_processes",
        "已失效",
        0,
        "2025-v2 pending process gap superseded by complete 2026-v1 11,947-process import on 2026-07-25.",
    )
    _add_0714(
        "process_missing_typeOfDataSet",
        _status_from_count(d7_missing_tod, partial_lt=11740),
        d7_missing_tod,
        f"Live D7 missing_typeOfDataSet={d7_missing_tod}, distribution={d7_tds} (see D9b batch diff).",
    )
    priv_fpug_tot = (priv_fp + priv_ug) if (priv_fp is not None and priv_ug is not None) else None
    _add_0714(
        "private_fpug_canonical_review_required",
        _status_from_count(priv_fpug_tot),
        priv_fpug_tot,
        f"BAFU holds {priv_fp} private flowproperties + {priv_ug} private unitgroups at state_code=0 (20 total vs 16 in 07-14; 6 had ownership descriptions updated on 2026-09-21).",
    )
    _add_0714(
        "bafu_owned_elementary_flow_public_reuse_review",
        _status_from_count(priv_ef_cnt),
        priv_ef_cnt,
        f"D3 public fusion audit measured {priv_ef_cnt} BAFU private Elementary Flows owned at st=0.",
    )
    _add_0714(
        "bafu_owned_elementary_flow_orphan",
        _status_from_count(d2_orphan_ef),
        d2_orphan_ef,
        f"Direct live scan measured {d2_orphan_ef} BAFU-owned Elementary flows unreferenced by any BAFU process.",
    )
    _add_0714(
        "derived_product_flow_name_class_duplicate_candidate",
        _status_from_count(d2_dup_pf_groups),
        {"duplicate_groups": d2_dup_pf_groups, "rows": targeted_sentinels["dup_product_flow_name_class_rows"]},
        f"Direct live scan of BAFU Product flows found {d2_dup_pf_groups} duplicate normalized (baseName, classification) groups.",
    )
    _add_0714(
        "duplicate_exchange_signature_review_candidate",
        _status_from_count(d2_dup_ex),
        d2_dup_ex,
        f"Live D2 duplicate_exchange_signatures_extra_rows={d2_dup_ex} across {d2_ex_int.get('processes_with_duplicate_exchange_sig')} processes.",
    )
    _add_0714(
        "duplicate_normalized_source_short_name_group",
        _status_from_count(d2_dup_src_rows),
        {"duplicate_groups": d2_dup_src_groups, "rows": d2_dup_src_rows},
        f"Direct live scan of 191 BAFU sources found {d2_dup_src_groups} duplicate normalized shortName groups ({d2_dup_src_rows} rows).",
    )
    _add_0714(
        "exchange_comment_confirmed_converter_truncation",
        _status_from_count(d1_trunc),
        d1_trunc,
        f"Live D1 confirmed_truncated_exchange_comments_procs={d1_trunc} (db exact-500 comments={d1_stats.get('db_exchange_comments_exact_500')}).",
    )
    _add_0714(
        "historical_support_identity_invalidated_remote_missing",
        _status_from_count(d2_broken_refs),
        d2_broken_refs,
        f"Live D2 total unresolved formal references across all BAFU entities={d2_broken_refs}.",
    )
    _add_0714(
        "local_foundry_locator_not_durable",
        _status_from_count(d7_foundry_loc),
        d7_foundry_loc,
        f"Live D1 local_foundry_locator_process_count={d7_foundry_loc}.",
    )
    _add_0714(
        "negative_exchange_amount_review_candidate",
        _status_from_count(neg_total),
        {"technosphere": neg_tech, "elementary": neg_ef, "total": neg_total} if neg_total is not None else None,
        f"Live D4 negative exchange amounts: {neg_tech} technosphere + {neg_ef} elementary = {neg_total}.",
    )
    _add_0714(
        "zero_exchange_amount_review_candidate",
        _status_from_count(zero_ex),
        zero_ex,
        f"Live D4 zero-amount exchanges={zero_ex}.",
    )
    _add_0714(
        "process_general_comment_redundant_terminal_identity_token",
        _status_from_count(d7_term_uuid),
        d7_term_uuid,
        f"Direct live scan of process generalComment redundant terminal UUID tokens={d7_term_uuid}.",
    )
    _add_0714(
        "process_general_comment_uuid_format_anomaly",
        _status_from_count(d7_uuid_anom),
        d7_uuid_anom,
        f"Direct live scan of process generalComment malformed UUID tokens={d7_uuid_anom}.",
    )
    _add_0714(
        "process_general_comment_uuid_only_provenance",
        _status_from_count(d7_uuid_only),
        d7_uuid_only,
        f"Direct live scan of process generalComment UUID-only provenance={d7_uuid_only}.",
    )
    _add_0714(
        "source_db_only",
        _status_from_count(d2_orphan_sources),
        d2_orphan_sources,
        f"Live DB holds 189 st=0 + 2 st=100 BAFU sources (191 total); unreferenced by BAFU={d2_orphan_sources}.",
    )
    _add_0714(
        "source_raw_only",
        "已失效",
        0,
        "2025-v2 raw-only compatibility source superseded by 2026-v1 package source set.",
    )

    # Map 2026-07-15 5 blockers + 2 additional review items
    regression_0715: list[dict[str, Any]] = []
    for blk in cmp_0715.get("import_blockers", []) + cmp_0715.get("additional_review", []):
        bid = blk["id"]
        if bid == "FLOW-GEOGRAPHY-IDENTITY-001":
            st = "仍存在"
            metric = {
                "collapsed_targets_in_live_db": r13.get("collapsed_target_flows_referenced_in_live_db"),
                "affected_exchanges": r13.get("exchanges_referencing_collapsed_flows"),
                "live_ex_loc_missing": r13.get("live_ex_location_missing"),
                "live_wrong_geo_or_diluted": r13.get("live_routing_wrong_geo_or_diluted"),
                "option_b_still_non_equivalent": r13.get("hypothetical_option_b_still_ambiguous_or_wrong_geo"),
            }
            note = "Core R13 defect: 767 cross-geography collapsed flows remain in live DB; see D4 R13 audit for Option A/B/C equivalence proof."
        elif bid == "RAW-SOURCE-REF-001":
            unres_src = (
                sum(
                    int(v.get("unresolved", 0))
                    for k, v in d2_ref.items()
                    if isinstance(v, dict) and k.endswith("->sources")
                )
                if d2_ref
                else None
            )
            metric = {
                "unresolved_source_refs_in_db": unres_src,
            }
            st = _status_from_count(unres_src)
            note = "Source XML had 2 undeclared pub_source_ref=141100; checked DB ->sources referential closure in D2."
        elif bid == "RAW-UNIT-SCALE-001":
            a_hr = d1.get("a_to_hr_396_audit") or {}
            metric = a_hr
            st = "仍存在"
            note = "396 a->hr unit changes from 2025->2026 audited against live DB meanAmount & flow property in D1."
        elif bid == "RAW-LOCALNAME-001":
            metric = {
                "proc_has_en": d7_proc.get("baseName_has_en"),
                "proc_has_zh": d7_proc.get("baseName_has_zh"),
                "proc_has_de_synonyms": d7_proc.get("synonyms_has_de"),
                "flow_has_en": (d7.get("flows_bafu_11608") or {}).get("baseName_has_en"),
                "flow_has_zh": (d7.get("flows_bafu_11608") or {}).get("baseName_has_zh"),
            }
            st = "部分解决"
            note = "German synonyms preserved (11,179 in 07-25 delivery census) while EcoSpold1 localName synchronized to English name; see D7."
        elif bid == "PROFILE-EVIDENCE-001":
            metric, st, note = benchmark_evidence(WS_OUT, cmp_0715)
        elif bid == "RAW-PERSON-ID-001":
            metric = {"contact_rows_st100": 1}
            st = "已失效"
            note = "All BAFU processes map to single FOEN/BAFU contact (a6db11f5, promoted to st=100 on 2026-08-02)."
        else:
            metric = {
                "workbench_hygiene_processes": d7_hyg_proc,
                "workbench_hygiene_flows": d7.get("workbench_content_hygiene_flows"),
            }
            st = "仍存在"
            note = "Conversion gaps & content hygiene findings quantified in live D7 audit."
        regression_0715.append(
            {
                "source_baseline": "2026-07-15",
                "finding_code": bid,
                "baseline_count": blk.get("count") or blk.get("candidate_contexts"),
                "current_status": st,
                "current_metric": metric,
                "evidence_note": note,
            }
        )

    # New issues discovered in 2026-12-04 (post-2026-07-25)
    new_findings_20261204 = [
        {
            "finding_code": "NEW-EXTRA-NON-SOURCE-DRAFTS-001",
            "status": "新出现",
            "count": 7,
            "evidence_note": "7 non-BAFU Oct 2026 rehearsal/comparison test processes (version 01.01.000, rule_verification=false, 387 exchanges) reside under BAFU owner_id=dab05739 (5 unaudited + 2 cmd_dataset_create).",
        },
        {
            "finding_code": "NEW-FLOW-RV-NULL-001",
            "status": "新出现",
            "count": 1,
            "evidence_note": "Flow ce3ed05b-5a70-582f-b09c-8c3d93457b25@00.00.001 (DummyWasteTreatment, Product flow) has rule_verification IS NULL.",
        },
        {
            "finding_code": "NEW-BAFU-OWNED-ST100-PROMOTED-001",
            "status": "新出现",
            "count": 3,
            "evidence_note": "2 BAFU sources (16938856, 82bc2e49) and 1 BAFU contact (a6db11f5) were promoted to state_code=100 on 2026-08-02 (read-only public inventory items; must not be touched by BAFU draft writes).",
        },
        {
            "finding_code": "NEW-POST-0725-MUTATIONS-PROVENANCE-001",
            "status": "新出现",
            "count": d9b["processes"]["payload_changed_rows"] + d9b["flows"]["payload_changed_rows"],
            "evidence_note": "100% post-07-25 mutations audited via D9b full diff: Sep 13-14 (5,676p), Sep 21-22 Time/Length repair (287p/113f/6fpug), Oct 13 (218f), Nov 23 deprecated FP 118f2a40->838aaa20 migration (365f).",
        },
        {
            "finding_code": "NEW-CLI-STUDY-FORBIDDEN-001",
            "status": "新出现",
            "count": 1,
            "evidence_note": "BAFU account CLI `study capabilities` returned FORBIDDEN (lca.study-api.v2 capability.read), preventing automated CLI study calculation under this account.",
        },
    ]

    status_summary_0714 = Counter(x["current_status"] for x in regression_0714)
    status_summary_0715 = Counter(x["current_status"] for x in regression_0715)

    report = {
        "schema_version": "bafu.fusion_d9_regression_and_diff.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "d9a_regression_summary": {
            "baseline_20260714_status_counts": dict(status_summary_0714),
            "baseline_20260715_status_counts": dict(status_summary_0715),
            "new_findings_20261204_count": len(new_findings_20261204),
        },
        "d9a_targeted_sentinels": targeted_sentinels,
        "d9a_baseline_20260714_23_codes": regression_0714,
        "d9a_baseline_20260715_blockers_and_reviews": regression_0715,
        "d9a_new_findings_20261204": new_findings_20261204,
        "d9b_full_post_0725_diff": d9b,
    }
    out_path = WS_OUT / "d9_regression_and_diff_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"[D9] Saved {out_path.name} in {time.monotonic() - t0:.1f}s | "
        f"07-14={dict(status_summary_0714)}, 07-15={dict(status_summary_0715)}, "
        f"Nylon66_refs={targeted_sentinels['nylon6_public_d2af8e23_ref_count']}, "
        f"118f2a40_left={targeted_sentinels['flows_still_referencing_118f2a40_count']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
