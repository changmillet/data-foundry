#!/usr/bin/env python3
"""P2 Analysis for Dimensions D1 (Fidelity), D2 (Closure & Dual-Schema),
D7 (Metadata, Multilingual & Content Hygiene), and D8 (Platform Usability).

Purely offline/read-only over local frozen P1 snapshots.
Imports live validators at runtime from $LCA_DATA_CONSOLE_ROOT and $LCA_WORKBENCH_ROOT.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import gzip
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"
COMPARE_DIR = FOUNDRY_ROOT / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715"
CONSOLE_ROOT = Path(os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console")))
WORKBENCH_ROOT = Path(os.environ.get("LCA_WORKBENCH_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-workbench")))

for p in (
    str(CONSOLE_ROOT / "workflows/database-change/contracts"),
    str(WORKBENCH_ROOT / "bin"),
):
    if p not in sys.path:
        sys.path.insert(0, p)

import validate_tidas_documents as vtd  # type: ignore[import-not-found]
from dataset_checks import content_hygiene  # type: ignore[import-not-found]


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def lang_map(val: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in ensure_list(val):
        if isinstance(item, dict):
            lang = str(item.get("@xml:lang") or "").strip().lower()
            txt = str(item.get("#text") or "").strip()
            if lang and txt:
                out[lang] = txt
        elif isinstance(item, str) and item.strip():
            out["<bare>"] = item.strip()
    return out


def parse_dec(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def norm_ver(v: Any) -> str:
    return str(v or "").strip()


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


def load_a_to_hr_cases() -> list[dict[str, Any]]:
    """Extract the 396 a->hr exchange changes from 2026-07-15 raw-diff."""
    out: list[dict[str, Any]] = []
    p = COMPARE_DIR / "raw-diff/exchange-changes.jsonl"
    if not p.is_file():
        return out
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            for fc in obj.get("field_changes") or []:
                if (
                    isinstance(fc, dict)
                    and fc.get("field") == "@unit"
                    and str(fc.get("old") or "").strip() == "a"
                    and str(fc.get("new") or "").strip() == "hr"
                ):
                    out.append(obj)
                    break
    return out


def build_entity_lookup() -> tuple[
    dict[tuple[str, str, str], dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
    dict[str, dict[str, Any]],
]:
    """Load lightweight index of all BAFU + non-BAFU referenced + canonical FP/UG entities."""
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_uuid: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    flow_meta: dict[str, dict[str, Any]] = {}

    def _index_file(path: Path, table: str, is_bafu: bool) -> None:
        if not path.is_file():
            return
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                uid = rec["id"].lower()
                ver = norm_ver(rec["version"])
                meta = {
                    "table": table,
                    "id": uid,
                    "version": ver,
                    "state_code": rec.get("state_code"),
                    "user_id": rec.get("user_id"),
                    "is_bafu": is_bafu,
                }
                if table == "flows":
                    fds = (rec.get("json_ordered") or {}).get("flowDataSet") or {}
                    ft = (
                        fds.get("modellingAndValidation", {})
                        .get("LCIMethod", {})
                        .get("typeOfDataSet")
                    )
                    fi = fds.get("flowInformation") or {}
                    dsi = fi.get("dataSetInformation") or {}
                    bn = lang_map((dsi.get("name") or {}).get("baseName"))
                    qref_fp = str((fi.get("quantitativeReference") or {}).get("referenceToReferenceFlowProperty") or "")
                    fps = ensure_list((fds.get("flowProperties") or {}).get("flowProperty"))
                    ref_fp_id = ""
                    ref_fp_name = ""
                    for fp in fps:
                        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID") or "") == qref_fp:
                            ref = fp.get("referenceToFlowPropertyDataSet") or {}
                            ref_fp_id = str(ref.get("@refObjectId") or "").lower()
                            sd = lang_map(ref.get("common:shortDescription"))
                            ref_fp_name = sd.get("en") or next(iter(sd.values()), "")
                            break
                    meta["flow_type"] = ft
                    meta["base_name_en"] = bn.get("en") or next(iter(bn.values()), "")
                    meta["ref_fp_id"] = ref_fp_id
                    meta["ref_fp_name"] = ref_fp_name
                    flow_meta[f"{uid}@{ver}"] = meta
                    if uid not in flow_meta:
                        flow_meta[uid] = meta
                by_key[(table, uid, ver)] = meta
                by_uuid[(table, uid)].append(meta)

    for tbl in ("processes", "flows", "sources", "contacts", "flowproperties", "unitgroups"):
        _index_file(SNAP_DIR / f"bafu_{tbl}.jsonl.gz", tbl, True)
    for tbl in ("flows", "flowproperties", "unitgroups", "sources", "contacts"):
        _index_file(SNAP_DIR / f"non_bafu_referenced_{tbl}.jsonl.gz", tbl, False)

    # Also merge public_canonical_fp_ug.json so all st=100 FP/UG are known
    fp_ug_path = SNAP_DIR / "public_canonical_fp_ug.json"
    if fp_ug_path.is_file():
        fpug = json.loads(fp_ug_path.read_text(encoding="utf-8"))
        for tbl in ("flowproperties", "unitgroups"):
            for r in fpug.get(tbl, []):
                uid = r["id"].lower()
                ver = norm_ver(r["version"])
                meta = {
                    "table": tbl,
                    "id": uid,
                    "version": ver,
                    "state_code": r["state_code"],
                    "user_id": r["user_id"],
                    "is_bafu": False,
                    "name": r.get("name"),
                }
                if (tbl, uid, ver) not in by_key:
                    by_key[(tbl, uid, ver)] = meta
                    by_uuid[(tbl, uid)].append(meta)

    return by_key, by_uuid, flow_meta


def main() -> int:
    t0 = time.monotonic()
    print("[D1/D2/D7/D8] Loading reference lookups & source 2026 index...", flush=True)
    by_key, by_uuid, flow_meta = build_entity_lookup()
    added_2026 = load_2026_added_uuids()
    a_to_hr_cases = load_a_to_hr_cases()
    a_to_hr_by_proc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in a_to_hr_cases:
        u = str(c.get("process_uuid") or "").strip().lower()
        if u:
            a_to_hr_by_proc[u].append(c)

    # Load compact 2026 source index into memory (~11,947 procs, compact dict)
    src26: dict[str, dict[str, Any]] = {}
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            src26[rec["process_uuid"]] = rec

    # Initialize live dual-schema validator (tidas-toolkit + tidas-spec)
    validator = vtd.TidasDocumentValidator.from_environment(
        profile="both",
        repo_root=CONSOLE_ROOT,
    )
    print(f"[D2] Dual-schema validator initialized: { {k: str(v) for k, v in validator.schema_dirs.items()} }", flush=True)

    # Containers for D1, D2, D7, D8
    d1_stats: Counter[str] = Counter()
    d1_mismatches: list[dict[str, Any]] = []
    d1_a_to_hr_audit: Counter[str] = Counter()
    d1_a_to_hr_samples: list[dict[str, Any]] = []
    d1_foundry_locator_procs: list[str] = []
    d1_truncated_comment_samples: list[dict[str, Any]] = []

    d2_schema_by_table: dict[str, Counter[str]] = defaultdict(Counter)
    d2_schema_rule_counts: dict[str, Counter[str]] = defaultdict(Counter)
    d2_violations_sample: list[dict[str, Any]] = []
    d2_ref_stats: dict[str, Counter[str]] = defaultdict(Counter)
    d2_unresolved_refs: list[dict[str, Any]] = []
    d2_qref_stats: Counter[str] = Counter()
    d2_exchange_integrity: Counter[str] = Counter()
    d2_self_loops_summary: Counter[str] = Counter()
    referenced_bafu_entities: dict[str, set[tuple[str, str]]] = defaultdict(set)

    d7_proc: Counter[str] = Counter()
    d7_proc_added200: Counter[str] = Counter()
    d7_flow: Counter[str] = Counter()
    d7_hygiene_proc: Counter[str] = Counter()
    d7_hygiene_flow: Counter[str] = Counter()
    d7_name_authoring: Counter[str] = Counter()
    d7_tds_dist: Counter[str] = Counter()
    d7_geo_dist: Counter[str] = Counter()
    d7_ref_year_dist: Counter[str] = Counter()
    d7_review_type_dist: Counter[str] = Counter()
    d7_dqr_present = 0

    d8_by_table: dict[str, Counter[str]] = defaultdict(Counter)

    # Validate non-process tables first (flows, sources, contacts, flowproperties, unitgroups)
    for tbl in ("flows", "sources", "contacts", "flowproperties", "unitgroups"):
        p = SNAP_DIR / f"bafu_{tbl}.jsonl.gz"
        if not p.is_file():
            continue
        print(f"[D2/D7/D8] Auditing bafu_{tbl}...", flush=True)
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                uid = rec["id"].lower()
                ver = norm_ver(rec["version"])
                doc = rec.get("json_ordered")
                st = rec.get("state_code")
                d2_schema_by_table[tbl]["total"] += 1

                # D8
                d8_by_table[tbl]["total"] += 1
                if rec.get("has_extracted_md") is True:
                    d8_by_table[tbl]["has_extracted_md"] += 1
                elif rec.get("has_extracted_md") is False:
                    d8_by_table[tbl]["missing_extracted_md"] += 1
                if rec.get("has_embedding_ft") is True:
                    d8_by_table[tbl]["has_embedding_ft"] += 1
                elif rec.get("has_embedding_ft") is False:
                    d8_by_table[tbl]["missing_embedding_ft"] += 1
                if rec.get("embedding_ft_at") and rec.get("modified_at") and str(rec["embedding_ft_at"]) < str(rec["modified_at"]):
                    d8_by_table[tbl]["embedding_older_than_modified_at"] += 1
                rv = rec.get("rule_verification")
                d8_by_table[tbl][f"rv_{rv}"] += 1

                # D2 dual-schema validation
                blocking, advisory = validator.validate_document(
                    table=tbl,
                    dataset_id=uid,
                    version=ver,
                    doc=doc,
                    check_json_sync=False,
                    check_process_self_loop=False,
                )
                if not blocking:
                    d2_schema_by_table[tbl]["dual_schema_pass"] += 1
                else:
                    d2_schema_by_table[tbl]["dual_schema_fail"] += 1
                    for v in blocking:
                        d2_schema_rule_counts[tbl][f"{v.profile}|{v.path}|{v.message[:90]}"] += 1
                        if len(d2_violations_sample) < 2000:
                            d2_violations_sample.append(
                                {
                                    "table": tbl,
                                    "id": uid,
                                    "version": ver,
                                    "state_code": st,
                                    "profile": v.profile,
                                    "path": v.path,
                                    "message": v.message,
                                }
                            )

                # Outgoing references from non-process BAFU entities
                for edge in vtd.extract_dataset_reference_edges(doc, source_table=tbl):
                    target_tbl = edge.table
                    tid = edge.dataset_id.lower()
                    tver = norm_ver(edge.version)
                    key_label = f"{tbl}->{target_tbl}"
                    d2_ref_stats[key_label]["total"] += 1
                    if (target_tbl, tid, tver) in by_key:
                        d2_ref_stats[key_label]["exact_resolved"] += 1
                        if by_key[(target_tbl, tid, tver)]["is_bafu"]:
                            referenced_bafu_entities[target_tbl].add((tid, tver))
                    elif (target_tbl, tid) in by_uuid:
                        d2_ref_stats[key_label]["uuid_only_version_mismatch"] += 1
                        for m in by_uuid[(target_tbl, tid)]:
                            if m["is_bafu"]:
                                referenced_bafu_entities[target_tbl].add((m["id"], m["version"]))
                    else:
                        d2_ref_stats[key_label]["unresolved"] += 1
                        if len(d2_unresolved_refs) < 500:
                            d2_unresolved_refs.append(
                                {
                                    "source_table": tbl,
                                    "source_id": uid,
                                    "source_version": ver,
                                    "target_table": target_tbl,
                                    "target_id": tid,
                                    "target_version": tver,
                                }
                            )

                # D7 flow metadata & workbench hygiene
                if tbl == "flows" and isinstance(doc, dict):
                    d7_flow["total"] += 1
                    fds = doc.get("flowDataSet") or {}
                    dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
                    name_obj = dsi.get("name") or {}
                    bn = lang_map(name_obj.get("baseName"))
                    syn = lang_map(dsi.get("common:synonyms"))
                    for lg in ("en", "de", "zh", "fr"):
                        if lg in bn:
                            d7_flow[f"baseName_has_{lg}"] += 1
                        if lg in syn:
                            d7_flow[f"synonyms_has_{lg}"] += 1
                    if dsi.get("CASNumber"):
                        d7_flow["has_cas"] += 1
                    if dsi.get("classificationInformation"):
                        d7_flow["has_classification"] += 1
                    ft = (fds.get("modellingAndValidation") or {}).get("LCIMethod", {}).get("typeOfDataSet") or "<NULL>"
                    d7_flow[f"type_{ft}"] += 1
                    # Workbench content hygiene
                    hyg_issues = content_hygiene.check_native_dataset_hygiene(doc, f"flows/{uid}@{ver}")
                    if not hyg_issues:
                        d7_hygiene_flow["clean"] += 1
                    else:
                        d7_hygiene_flow["with_issues"] += 1
                        for hi in hyg_issues:
                            d7_hygiene_flow[f"code:{hi.get('code', 'unknown')}"] += 1

    # Now stream ALL 11,954 BAFU processes (separating 11,947 BAFU source vs 7 extra Oct drafts)
    print("[D1/D2/D7/D8] Streaming & auditing bafu_processes...", flush=True)
    proc_seen = 0
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            proc_seen += 1
            if proc_seen % 3000 == 0:
                print(f"  ...processed {proc_seen} processes ({round(time.monotonic()-t0, 1)}s)", flush=True)

            uid = rec["id"].lower()
            ver = norm_ver(rec["version"])
            st = rec.get("state_code")
            doc = rec.get("json_ordered")
            is_source_bafu = uid in src26
            is_added_200 = uid in added_2026
            bucket = "processes_bafu_11947" if is_source_bafu else "processes_extra_oct_7"

            # D8
            d8_by_table[bucket]["total"] += 1
            if rec.get("has_extracted_md") is True:
                d8_by_table[bucket]["has_extracted_md"] += 1
            else:
                d8_by_table[bucket]["missing_extracted_md"] += 1
            if rec.get("has_embedding_ft") is True:
                d8_by_table[bucket]["has_embedding_ft"] += 1
            else:
                d8_by_table[bucket]["missing_embedding_ft"] += 1
            if rec.get("embedding_ft_at") and rec.get("modified_at") and str(rec["embedding_ft_at"]) < str(rec["modified_at"]):
                d8_by_table[bucket]["embedding_older_than_modified_at"] += 1
            d8_by_table[bucket][f"rv_{rec.get('rule_verification')}"] += 1

            # D2 dual-schema validation
            d2_schema_by_table[bucket]["total"] += 1
            blocking, advisory = validator.validate_document(
                table="processes",
                dataset_id=uid,
                version=ver,
                doc=doc,
                check_json_sync=False,
                check_process_self_loop=True,
                check_process_tsr_and_dup=True,
            )
            if not blocking:
                d2_schema_by_table[bucket]["dual_schema_pass"] += 1
            else:
                d2_schema_by_table[bucket]["dual_schema_fail"] += 1
                for v in blocking:
                    d2_schema_rule_counts[bucket][f"{v.profile}|{v.path}|{v.message[:90]}"] += 1
                    if len(d2_violations_sample) < 2000:
                        d2_violations_sample.append(
                            {
                                "table": bucket,
                                "id": uid,
                                "version": ver,
                                "state_code": st,
                                "profile": v.profile,
                                "path": v.path,
                                "message": v.message,
                            }
                        )
            for v in advisory:
                d2_schema_rule_counts[bucket + "_advisory"][f"{v.profile}|{v.path}|{v.message[:90]}"] += 1

            # Self-loops via console extractor
            if is_source_bafu:
                sl_findings, _ = vtd.extract_process_self_loops(doc)
                if sl_findings:
                    d2_self_loops_summary["processes_with_any_self_loop"] += 1
                    for sl in sl_findings:
                        if sl.raw_self_ratio >= 1.0:
                            d2_self_loops_summary["raw_self_ratio_ge_1"] += 1
                        else:
                            d2_self_loops_summary["raw_self_ratio_lt_1"] += 1

            # Outgoing reference closure
            for edge in vtd.extract_dataset_reference_edges(doc, source_table="processes"):
                target_tbl = edge.table
                tid = edge.dataset_id.lower()
                tver = norm_ver(edge.version)
                key_label = f"{bucket}->{target_tbl}"
                d2_ref_stats[key_label]["total"] += 1
                if (target_tbl, tid, tver) in by_key:
                    d2_ref_stats[key_label]["exact_resolved"] += 1
                    if by_key[(target_tbl, tid, tver)]["is_bafu"]:
                        referenced_bafu_entities[target_tbl].add((tid, tver))
                elif (target_tbl, tid) in by_uuid:
                    d2_ref_stats[key_label]["uuid_only_version_mismatch"] += 1
                    for m in by_uuid[(target_tbl, tid)]:
                        if m["is_bafu"]:
                            referenced_bafu_entities[target_tbl].add((m["id"], m["version"]))
                else:
                    d2_ref_stats[key_label]["unresolved"] += 1
                    if len(d2_unresolved_refs) < 500:
                        d2_unresolved_refs.append(
                            {
                                "source_table": bucket,
                                "source_id": uid,
                                "source_version": ver,
                                "target_table": target_tbl,
                                "target_id": tid,
                                "target_version": tver,
                            }
                        )

            if not is_source_bafu or not isinstance(doc, dict):
                continue

            # Parse processDataSet for D1, D2 exchange integrity, D7
            pds = doc.get("processDataSet") or {}
            pi = pds.get("processInformation") or {}
            dsi = pi.get("dataSetInformation") or {}
            mv = pds.get("modellingAndValidation") or {}
            exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))

            # QRef 3 redlines (D2)
            qref_obj = pi.get("quantitativeReference") or {}
            raw_qref = qref_obj.get("referenceToReferenceFlow")
            q_iids = [str(x).strip() for x in ensure_list(raw_qref) if str(x).strip()]
            q_ex_found = None
            for ex in exs:
                if isinstance(ex, dict) and str(ex.get("@dataSetInternalID") or "").strip() in q_iids:
                    q_ex_found = ex
                    break
            if len(q_iids) != 1 or q_ex_found is None:
                d2_qref_stats["missing_or_multi_qref"] += 1
            else:
                q_dir = str(q_ex_found.get("exchangeDirection") or "").strip()
                q_ref = q_ex_found.get("referenceToFlowDataSet") or {}
                q_fid = str(q_ref.get("@refObjectId") or "").lower()
                q_fver = norm_ver(q_ref.get("@version"))
                q_fm = flow_meta.get(f"{q_fid}@{q_fver}") or flow_meta.get(q_fid) or {}
                q_ft = q_fm.get("flow_type") or "<UNKNOWN>"
                q_mean = parse_dec(q_ex_found.get("meanAmount"))
                q_res = parse_dec(q_ex_found.get("resultingAmount"))
                q_amt = q_res if q_res is not None else q_mean
                d2_qref_stats[f"qref_flow_type:{q_ft}|dir:{q_dir}"] += 1
                if q_ft == "Elementary flow":
                    d2_qref_stats["redline1_ef_as_qref"] += 1
                if q_amt is None or q_amt <= 0:
                    d2_qref_stats["redline1_non_positive_qref_amount"] += 1
                if q_ft == "Product flow" and q_dir != "Output":
                    d2_qref_stats["redline1_product_qref_not_output"] += 1
                if q_ft == "Waste flow" and q_dir != "Input":
                    d2_qref_stats["redline1_waste_qref_not_input"] += 1

            # Exchange integrity (D2): zero, negative, mean!=resulting, duplicate signatures, exact-500 comments
            seen_sigs: Counter[tuple[str, str, str, str]] = Counter()
            db_ex_exact500 = 0
            db_amounts_by_dir: dict[str, list[Decimal]] = defaultdict(list)
            for ex in exs:
                if not isinstance(ex, dict):
                    continue
                d2_exchange_integrity["total_exchanges"] += 1
                edir = str(ex.get("exchangeDirection") or "").strip()
                ref = ex.get("referenceToFlowDataSet") or {}
                fid = str(ref.get("@refObjectId") or "").lower()
                fver = norm_ver(ref.get("@version"))
                eloc = str(ex.get("location") or "").strip()
                if not fver:
                    d2_exchange_integrity["empty_flow_version"] += 1
                if edir not in ("Input", "Output"):
                    d2_exchange_integrity["invalid_direction"] += 1
                m_amt = parse_dec(ex.get("meanAmount"))
                r_amt = parse_dec(ex.get("resultingAmount"))
                if m_amt is None:
                    d2_exchange_integrity["missing_or_nan_meanAmount"] += 1
                else:
                    if m_amt == 0:
                        d2_exchange_integrity["zero_meanAmount"] += 1
                    elif m_amt < 0:
                        d2_exchange_integrity["negative_meanAmount"] += 1
                    db_amounts_by_dir[edir].append(m_amt)
                if m_amt is not None and r_amt is not None and m_amt != r_amt:
                    d2_exchange_integrity["mean_ne_resulting"] += 1
                sig = (fid, fver, edir, eloc)
                seen_sigs[sig] += 1
                gc = lang_map(ex.get("generalComment"))
                for txt in gc.values():
                    if len(txt) == 500:
                        db_ex_exact500 += 1
                    elif len(txt) > 500:
                        d2_exchange_integrity["exchange_comment_gt_500"] += 1
            dup_sigs = sum(c - 1 for c in seen_sigs.values() if c > 1)
            if dup_sigs:
                d2_exchange_integrity["duplicate_exchange_signatures_extra_rows"] += dup_sigs
                d2_exchange_integrity["processes_with_duplicate_exchange_sig"] += 1

            # D1 Source-to-DB fidelity against 2026 v1 ecoSpold
            srec = src26[uid]
            s_exs = srec["exchanges"]
            d1_stats["source_processes_checked"] += 1
            d1_stats["db_exchanges_total"] += len(exs)
            d1_stats["source_exchanges_total"] += len(s_exs)
            if len(exs) == len(s_exs):
                d1_stats["exchange_count_exact_match"] += 1
            else:
                d1_stats["exchange_count_mismatch"] += 1
                if len(d1_mismatches) < 200:
                    d1_mismatches.append(
                        {
                            "process_uuid": uid,
                            "kind": "exchange_count_mismatch",
                            "source_val": len(s_exs),
                            "db_val": len(exs),
                            "detail": srec["name"][:80],
                        }
                    )

            # Compare direction + decimal amounts multiset (order-independent)
            src_amounts_by_dir: dict[str, list[Decimal]] = defaultdict(list)
            src_gt500_comments = 0
            for sx in s_exs:
                sd = parse_dec(sx["mean_value"])
                if sd is not None:
                    src_amounts_by_dir[sx["direction"]].append(sd)
                if len(sx.get("general_comment") or "") > 500:
                    src_gt500_comments += 1

            # Exact decimal multiset comparison per direction
            dir_amt_ok = True
            for d_key in ("Input", "Output"):
                sa = sorted(src_amounts_by_dir.get(d_key, []))
                da = sorted(db_amounts_by_dir.get(d_key, []))
                if len(sa) != len(da):
                    dir_amt_ok = False
                else:
                    for x, y in zip(sa, da):
                        # Compare normalized Decimal or within 1e-9 relative tolerance
                        if x != y:
                            denom = max(abs(x), abs(y), Decimal("1e-30"))
                            if abs(x - y) / denom > Decimal("1e-9"):
                                dir_amt_ok = False
                                break
            if dir_amt_ok:
                d1_stats["dir_and_amount_multiset_exact"] += 1
            else:
                d1_stats["dir_and_amount_multiset_diff"] += 1
                if len(d1_mismatches) < 300:
                    d1_mismatches.append(
                        {
                            "process_uuid": uid,
                            "kind": "dir_or_amount_diff",
                            "source_val": f"In={len(src_amounts_by_dir.get('Input', []))},Out={len(src_amounts_by_dir.get('Output', []))}",
                            "db_val": f"In={len(db_amounts_by_dir.get('Input', []))},Out={len(db_amounts_by_dir.get('Output', []))}",
                            "detail": srec["name"][:80],
                        }
                    )

            # Check truncated exchange comments (exact-500 in DB when source had >500)
            if db_ex_exact500 > 0:
                d1_stats["db_exchange_comments_exact_500"] += db_ex_exact500
                if src_gt500_comments > 0:
                    d1_stats["confirmed_truncated_exchange_comments_procs"] += 1
                    if len(d1_truncated_comment_samples) < 50:
                        d1_truncated_comment_samples.append(
                            {
                                "process_uuid": uid,
                                "db_exact500_count": db_ex_exact500,
                                "source_gt500_count": src_gt500_comments,
                            }
                        )
            if src_gt500_comments > 0:
                d1_stats["source_exchange_comments_gt_500"] += src_gt500_comments

            # Check .foundry local path leakage anywhere in process JSON
            doc_str = json.dumps(doc, ensure_ascii=False)
            if ".foundry" in doc_str:
                d1_stats["procs_with_local_foundry_locator"] += 1
                if len(d1_foundry_locator_procs) < 200:
                    d1_foundry_locator_procs.append(uid)

            # Check 396 a->hr cases in this process
            if uid in a_to_hr_by_proc:
                src_by_num = {str(sx.get("number")): sx for sx in s_exs}
                for case in a_to_hr_by_proc[uid]:
                    d1_a_to_hr_audit["total_cases"] += 1
                    ex_num = str(case.get("exchange_number") or "")
                    sx_match = src_by_num.get(ex_num)
                    src_amt = parse_dec(sx_match.get("mean_value")) if sx_match else None
                    # Also check if meanValue changed in field_changes
                    mv_fc = next(
                        (
                            fc
                            for fc in (case.get("field_changes") or [])
                            if isinstance(fc, dict) and fc.get("field") == "@meanValue"
                        ),
                        None,
                    )
                    old_amt = parse_dec(mv_fc.get("old")) if mv_fc else src_amt
                    new_amt = parse_dec(mv_fc.get("new")) if mv_fc else src_amt
                    # Inspect DB exchanges for matching flow/amount or time FP
                    matched_same_amt = False
                    matched_scaled_8760 = False
                    db_ref_fps = set()
                    for ex in exs:
                        if not isinstance(ex, dict):
                            continue
                        ma = parse_dec(ex.get("meanAmount"))
                        ref = ex.get("referenceToFlowDataSet") or {}
                        fid = str(ref.get("@refObjectId") or "").lower()
                        fver = norm_ver(ref.get("@version"))
                        fm = flow_meta.get(f"{fid}@{fver}") or flow_meta.get(fid) or {}
                        fp_name = fm.get("ref_fp_name") or ""
                        if "time" in fp_name.lower() or "duration" in fp_name.lower() or (
                            sx_match and str(fm.get("base_name") or "").strip().lower() == str(sx_match.get("name") or "").strip().lower()
                        ):
                            db_ref_fps.add(f"{fm.get('ref_fp_id','')}:{fp_name}")
                            if ma is not None and old_amt is not None and old_amt != 0:
                                ratio = ma / old_amt
                                if abs(ratio - Decimal("1")) < Decimal("1e-5"):
                                    matched_same_amt = True
                                elif abs(ratio - Decimal("8760")) < Decimal("2") or abs(ratio - Decimal("8766")) < Decimal("2"):
                                    matched_scaled_8760 = True
                                elif abs(ratio - Decimal("1") / Decimal("8760")) < Decimal("1e-6"):
                                    matched_scaled_8760 = True
                    if matched_scaled_8760:
                        d1_a_to_hr_audit["scaled_by_8760_in_db"] += 1
                    elif matched_same_amt:
                        d1_a_to_hr_audit["unscaled_same_amount_in_db"] += 1
                    else:
                        d1_a_to_hr_audit["other_or_non_time_fp_in_db"] += 1
                    if len(d1_a_to_hr_samples) < 30:
                        d1_a_to_hr_samples.append(
                            {
                                "process_uuid": uid,
                                "exchange_number": ex_num,
                                "src_name": sx_match.get("name") if sx_match else "",
                                "old_amt": str(old_amt),
                                "new_amt": str(new_amt),
                                "db_time_fps": sorted(db_ref_fps),
                                "matched_same_amt": matched_same_amt,
                                "matched_scaled_8760": matched_scaled_8760,
                            }
                        )

            # D7 Metadata, Multilingual, Content Hygiene, & Name Authoring
            def _bump(counter: Counter[str], key: str, inc: int = 1) -> None:
                counter[key] += inc
                if is_added_200:
                    d7_proc_added200[key] += inc

            _bump(d7_proc, "total")
            name_obj = dsi.get("name") or {}
            bn = lang_map(name_obj.get("baseName"))
            tsr = lang_map(name_obj.get("treatmentStandardsRoutes"))
            mlt = lang_map(name_obj.get("mixAndLocationTypes"))
            fu = lang_map(name_obj.get("functionalUnitFlowProperties"))
            syn = lang_map(dsi.get("common:synonyms"))
            gc_p = lang_map(dsi.get("common:generalComment"))

            for seg_name, seg_val, seg_map in (
                ("baseName", name_obj.get("baseName"), bn),
                ("tsr", name_obj.get("treatmentStandardsRoutes"), tsr),
                ("mlt", name_obj.get("mixAndLocationTypes"), mlt),
                ("fu", name_obj.get("functionalUnitFlowProperties"), fu),
            ):
                if seg_map:
                    _bump(d7_proc, f"has_{seg_name}")
                if isinstance(seg_val, list) and len(seg_val) == 0:
                    _bump(d7_proc, f"empty_array_{seg_name}")

            for lg in ("en", "de", "zh", "fr"):
                if lg in bn:
                    _bump(d7_proc, f"baseName_has_{lg}")
                if lg in syn:
                    _bump(d7_proc, f"synonyms_has_{lg}")
                if lg in gc_p:
                    _bump(d7_proc, f"generalComment_has_{lg}")

            bn_en = bn.get("en") or ""
            if re.search(r"\{[^}]+\}\s*$", bn_en):
                _bump(d7_proc, "baseName_has_loc_braces")
            if bn_en.lower().startswith("xxx "):
                _bump(d7_proc, "baseName_has_xxx_prefix")

            # Classification
            cls_info = dsi.get("classificationInformation") or {}
            cls_list = ensure_list((cls_info.get("common:classification") or {}).get("common:class"))
            if cls_list:
                _bump(d7_proc, "has_classification")
                _bump(d7_proc, f"classification_depth_{len(cls_list)}")
            else:
                _bump(d7_proc, "missing_classification")

            # typeOfDataSet
            tds = (mv.get("LCIMethodAndAllocation") or {}).get("typeOfDataSet")
            d7_tds_dist[str(tds) if tds else "<MISSING>"] += 1
            if tds:
                _bump(d7_proc, "has_typeOfDataSet")
            else:
                _bump(d7_proc, "missing_typeOfDataSet")

            # Geography & reference year
            loc = ((pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}).get("@location")
            d7_geo_dist[str(loc) if loc else "<MISSING>"] += 1
            if loc:
                _bump(d7_proc, "has_location")
            ry = (pi.get("time") or {}).get("common:referenceYear")
            d7_ref_year_dist[str(ry) if ry else "<MISSING>"] += 1
            if ry:
                _bump(d7_proc, "has_referenceYear")

            # Sources / dataSourcesTreatmentAndRepresentativeness
            ref_srcs = ensure_list((mv.get("dataSourcesTreatmentAndRepresentativeness") or {}).get("referenceToDataSource"))
            if ref_srcs:
                _bump(d7_proc, "has_referenceToDataSource")
            else:
                _bump(d7_proc, "missing_referenceToDataSource")

            # Review & DQR (descriptive profile aligned with workbench data-quality-grading-design)
            revs = ensure_list((mv.get("validation") or {}).get("review"))
            if not revs:
                d7_review_type_dist["<NO_REVIEW>"] += 1
            else:
                has_dqr = False
                for rv_item in revs:
                    if isinstance(rv_item, dict):
                        d7_review_type_dist[str(rv_item.get("@type") or "<UNTYPED>")] += 1
                        if (rv_item.get("common:dataQualityIndicators") or {}).get("common:dataQualityIndicator"):
                            has_dqr = True
                if has_dqr:
                    d7_dqr_present += 1

            # Console process name authoring gate
            name_errs = vtd.validate_process_name_authoring(doc, dataset_id=uid, version=ver)
            if not name_errs:
                d7_name_authoring["pass"] += 1
            else:
                d7_name_authoring["fail"] += 1
                for ne in name_errs:
                    d7_name_authoring[f"err:{getattr(ne, 'path', '')}|{getattr(ne, 'message', str(ne))[:70]}"] += 1

            # Workbench content hygiene
            hyg = content_hygiene.check_native_dataset_hygiene(doc, f"processes/{uid}@{ver}")
            if not hyg:
                d7_hygiene_proc["clean"] += 1
            else:
                d7_hygiene_proc["with_issues"] += 1
                for hi in hyg:
                    d7_hygiene_proc[f"code:{hi.get('code', 'unknown')}"] += 1

    # Compute orphan BAFU entities (flows, sources, contacts, flowproperties, unitgroups)
    orphan_summary: dict[str, Any] = {}
    for tbl in ("flows", "sources", "contacts", "flowproperties", "unitgroups"):
        all_bafu = {
            (m["id"], m["version"])
            for (t, _, _), m in by_key.items()
            if t == tbl and m["is_bafu"]
        }
        refd = referenced_bafu_entities.get(tbl, set())
        orphans = sorted(all_bafu - refd)
        orphan_summary[tbl] = {
            "total_bafu_rows": len(all_bafu),
            "referenced_by_bafu": len(all_bafu & refd),
            "unreferenced_by_bafu_orphans": len(orphans),
            "sample_orphans": [f"{i}@{v}" for i, v in orphans[:20]],
        }

    # Write D1 outputs
    d1_out = {
        "schema_version": "bafu.fusion_d1_fidelity.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "stats": dict(d1_stats),
        "a_to_hr_396_audit": dict(d1_a_to_hr_audit),
        "a_to_hr_samples": d1_a_to_hr_samples,
        "local_foundry_locator_process_count": len(d1_foundry_locator_procs),
        "local_foundry_locator_samples": d1_foundry_locator_procs[:20],
        "truncated_comment_samples": d1_truncated_comment_samples,
        "mismatch_sample_count": len(d1_mismatches),
    }
    (WS_OUT / "d1_fidelity_summary.json").write_text(
        json.dumps(d1_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (WS_OUT / "d1_fidelity_mismatches.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["process_uuid", "kind", "source_val", "db_val", "detail"])
        w.writeheader()
        w.writerows(d1_mismatches)

    # Write D2 outputs
    d2_out = {
        "schema_version": "bafu.fusion_d2_closure.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "schema_dirs": {k: str(v) for k, v in validator.schema_dirs.items()},
        "dual_schema_by_table": {k: dict(v) for k, v in d2_schema_by_table.items()},
        "top_schema_violations_by_table": {
            k: dict(v.most_common(25)) for k, v in d2_schema_rule_counts.items()
        },
        "referential_closure": {k: dict(v) for k, v in d2_ref_stats.items()},
        "unresolved_reference_samples": d2_unresolved_refs[:50],
        "orphan_bafu_entities": orphan_summary,
        "qref_redlines_bafu_11947": dict(d2_qref_stats),
        "exchange_integrity_bafu_11947": dict(d2_exchange_integrity),
        "self_loops_bafu_11947": dict(d2_self_loops_summary),
        "cli_validate_200_sample": {
            "status": "未执行（待登录）",
            "note": "Dual-schema validation (tidas-toolkit + tidas-spec) covered 100% of all BAFU rows locally.",
        },
    }
    (WS_OUT / "d2_closure_summary.json").write_text(
        json.dumps(d2_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (WS_OUT / "d2_schema_violations.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(
            fh, fieldnames=["table", "id", "version", "state_code", "profile", "path", "message"]
        )
        w.writeheader()
        w.writerows(d2_violations_sample)

    # Write D7 outputs
    d7_out = {
        "schema_version": "bafu.fusion_d7_metadata.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "processes_bafu_11947": dict(d7_proc),
        "processes_2026_added_200": dict(d7_proc_added200),
        "flows_bafu_11608": dict(d7_flow),
        "workbench_content_hygiene_processes": dict(d7_hygiene_proc.most_common(40)),
        "workbench_content_hygiene_flows": dict(d7_hygiene_flow.most_common(40)),
        "console_process_name_authoring": dict(d7_name_authoring.most_common(30)),
        "typeOfDataSet_distribution": dict(d7_tds_dist),
        "top_geographies": dict(d7_geo_dist.most_common(30)),
        "distinct_geographies": len(d7_geo_dist),
        "reference_year_distribution": dict(d7_ref_year_dist.most_common(25)),
        "ilcd_review_and_dqr_profile": {
            "review_types": dict(d7_review_type_dist),
            "processes_with_dqr_indicators": d7_dqr_present,
            "note": "Descriptive profile aligned with workbench data-quality-grading-design; not a gate.",
        },
    }
    (WS_OUT / "d7_metadata_summary.json").write_text(
        json.dumps(d7_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # Write D8 outputs
    d8_out = {
        "schema_version": "bafu.fusion_d8_usability.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "derivatives_and_verification_by_table": {k: dict(v) for k, v in d8_by_table.items()},
        "web_ui_spot_checks": {
            "status": "未执行（待登录）",
            "reason": "BAFU browser login pending user confirmation.",
        },
    }
    (WS_OUT / "d8_usability_summary.json").write_text(
        json.dumps(d8_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"[D1/D2/D7/D8] Completed in {round(time.monotonic() - t0, 2)}s.\n"
        f"  D1 count_exact={d1_stats['exchange_count_exact_match']}, dir_amt_exact={d1_stats['dir_and_amount_multiset_exact']}, a_to_hr={dict(d1_a_to_hr_audit)}\n"
        f"  D2 proc_11947 pass/fail={d2_schema_by_table['processes_bafu_11947']['dual_schema_pass']}/{d2_schema_by_table['processes_bafu_11947']['dual_schema_fail']}, flows pass/fail={d2_schema_by_table['flows']['dual_schema_pass']}/{d2_schema_by_table['flows']['dual_schema_fail']}\n"
        f"  D7 tds={dict(d7_tds_dist)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
