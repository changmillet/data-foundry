#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage C1: Comprehensive Read-Only D1-D9 Fusion Quality Assessment & Live DB vs openLCA 09.0 Parity.

Reads ONLY the fresh post-upgrade read-only snapshot (`snapshot_stage_c_09/`),
`b7_live_verification_report.json`, `benchmark_09/olca_baseline_09_priority.csv`,
`merged_source_09_elci/`, and Stage A `03.0` baseline artifacts (ZERO remote mutations).

Solves the LIVE upgraded DB 2,099x2,099 technosphere matrix via scipy.sparse.linalg.splu
with ZERO counterfactual patching — testing exact TianGong worker linking & allocation —
and compares EF 3.1 Climate Change + CO2 air totals directly against openLCA 2.7.0 09.0+eLCI.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

sys.path.insert(0, str(Path(__file__).resolve().parent))
_REPORTS_DIR = str(Path(__file__).resolve().parent.parent)
if _REPORTS_DIR not in sys.path:
    sys.path.insert(0, _REPORTS_DIR)
import _common  # noqa: E402
from b4_classification_and_location import CpcManualReviewRequired, product_evidence_cpc  # noqa: E402
from _fusion_lib import verify as fusion_verify  # noqa: E402


CLIMATE_METHOD_ID = "6209b35f-9447-40b5-b68c-a1099e3674a0"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def get_en(node: Any) -> str:
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        return str(node.get("#text") or "").strip()
    if isinstance(node, list):
        for x in node:
            if isinstance(x, dict) and x.get("@xml:lang") == "en":
                t = str(x.get("#text") or "").strip()
                if t:
                    return t
        for x in node:
            if isinstance(x, dict):
                t = str(x.get("#text") or "").strip()
                if t:
                    return t
    return ""


def has_zh(node: Any) -> bool:
    for x in as_list(node):
        if isinstance(x, dict) and str(x.get("@xml:lang") or "").lower().startswith("zh") and str(x.get("#text") or "").strip():
            return True
    return False


def load_jsonl_gz(path: Path) -> list[dict[str, Any]]:
    rows = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def pct_summary(ratios: list[float]) -> dict[str, Any]:
    if not ratios:
        return {"n": 0}
    arr = np.array(ratios, dtype=float)
    nz = arr[arr > 0]
    def within(tol: float) -> float:
        return round(100.0 * float(np.mean(np.abs(arr - 1.0) <= tol)), 2)
    return {
        "n": int(len(arr)),
        "zeros": int(np.sum(arr == 0.0)),
        "min": round(float(np.min(arr)), 4),
        "p10": round(float(np.percentile(arr, 10)), 4),
        "p25": round(float(np.percentile(arr, 25)), 4),
        "median": round(float(np.median(arr)), 4),
        "p75": round(float(np.percentile(arr, 75)), 4),
        "p90": round(float(np.percentile(arr, 90)), 4),
        "max": round(float(np.max(arr)), 4),
        "within_5pct": within(0.05),
        "within_10pct": within(0.10),
        "within_25pct": within(0.25),
        "nonzero_count": int(len(nz)),
    }


def extract_ef31_gwp_cfs(lcia_rows: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, set[str]], dict[str, str]]:
    """Extract EF 3.1 Climate change CFs (legacy flow-id map) and all 23-method flow coverage."""
    dir_cfs, flow_methods, method_names = extract_ef31_gwp_cfs_directional(lcia_rows)
    ef31_gwp: dict[str, float] = {}
    for (fid, direction), val in dir_cfs.items():
        if direction == "output" or fid not in ef31_gwp:
            ef31_gwp[fid] = val
    return ef31_gwp, flow_methods, method_names


def extract_ef31_gwp_cfs_versioned_directional(
    lcia_rows: list[dict[str, Any]],
) -> tuple[
    dict[tuple[str, str, str], float],
    dict[tuple[str, str], float],
    dict[str, set[str]],
    dict[str, str],
]:
    """Extract Rust-worker-aligned `(flow_id, flow_version, direction)` and fallback `(flow_id, direction)` CFs."""
    ef31_gwp_by_ver_dir: dict[tuple[str, str, str], float] = {}
    ef31_gwp_by_dir: dict[tuple[str, str], float] = {}
    flow_methods: dict[str, set[str]] = defaultdict(set)
    method_names: dict[str, str] = {}

    for row in lcia_rows:
        mid = str(row["id"]).lower()
        doc = row.get("json_ordered") or row.get("json") or {}
        lds = doc.get("LCIAMethodDataSet") or {}
        dsi = (lds.get("LCIAMethodInformation") or {}).get("dataSetInformation") or {}
        mname = get_en(dsi.get("common:name"))
        method_names[mid] = mname
        factors = as_list(((lds.get("characterisationFactors") or {}).get("factor")))
        is_ef31_gwp = (
            mname.strip().lower() == "climate change"
            or mid in {CLIMATE_METHOD_ID, "6209b35f-515b-4265-8d5c-307a213d546d"}
            or (
                ("ef 3.1" in mname.lower() or "ef v3.1" in mname.lower())
                and "climate change" in mname.lower()
                and "fossil" not in mname.lower()
                and "biogenic" not in mname.lower()
                and "land use" not in mname.lower()
            )
        )
        for f in factors:
            if not isinstance(f, dict):
                continue
            ref = f.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            if not fid:
                continue
            fver = str(ref.get("@version") or "").strip()
            flow_methods[fid].add(mid)
            if is_ef31_gwp:
                try:
                    val = float(str(f.get("meanValue") or "0"))
                except ValueError:
                    val = 0.0
                direction = str(f.get("exchangeDirection") or "Output").strip().lower()
                # Preserve exact EF 3.1 signed meanValue keyed by (flow_id, flow_version, exchangeDirection)
                # matching Rust worker C-01 BiosphereFlowAxisKey (no cross-version leak or double sign flip).
                ef31_gwp_by_ver_dir[(fid, fver, direction)] = val
                ef31_gwp_by_dir[(fid, direction)] = val

    if not ef31_gwp_by_dir:
        for row in lcia_rows:
            doc = row.get("json_ordered") or row.get("json") or {}
            lds = doc.get("LCIAMethodDataSet") or {}
            mname = get_en(((lds.get("LCIAMethodInformation") or {}).get("dataSetInformation") or {}).get("common:name"))
            if "climate change" in mname.lower() and ("ef" in mname.lower() or "gwp" in mname.lower()):
                for f in as_list(((lds.get("characterisationFactors") or {}).get("factor"))):
                    if isinstance(f, dict):
                        ref = f.get("referenceToFlowDataSet") or {}
                        fid = str(ref.get("@refObjectId") or "").lower()
                        fver = str(ref.get("@version") or "").strip()
                        try:
                            val = float(str(f.get("meanValue") or "0"))
                        except ValueError:
                            val = 0.0
                        direction = str(f.get("exchangeDirection") or "Output").strip().lower()
                        if fid:
                            ef31_gwp_by_ver_dir[(fid, fver, direction)] = val
                            ef31_gwp_by_dir[(fid, direction)] = val
                if ef31_gwp_by_dir:
                    break
    return ef31_gwp_by_ver_dir, ef31_gwp_by_dir, flow_methods, method_names


def extract_ef31_gwp_cfs_directional(
    lcia_rows: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str], float], dict[str, set[str]], dict[str, str]]:
    """Extract Rust-worker-aligned directional `(flow_id, direction) -> signed CF` for EF 3.1 Climate change."""
    _by_ver_dir, ef31_gwp_by_dir, flow_methods, method_names = extract_ef31_gwp_cfs_versioned_directional(lcia_rows)
    return ef31_gwp_by_dir, flow_methods, method_names


def _load_optional_attribution_map(path: str | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        return {str(k).strip().lower(): v for k, v in raw.items() if isinstance(v, dict)}
    return {}


def _resolve_tidas_ref_unit_by_flow(
    uslci_flow_by_id: dict[str, dict[str, Any]],
    fp_rows: list[dict[str, Any]],
    ug_rows: list[dict[str, Any]],
) -> dict[str, str]:
    """Resolve each flow UUID's canonical reference unit symbol (e.g. `kg`, `MJ`, `Item(s)`)."""
    ug_ref_unit: dict[str, str] = {}
    for r in ug_rows:
        doc = r.get("json_ordered") or r.get("json") or {}
        ugs = doc.get("unitGroupDataSet") or {}
        qref = str((((ugs.get("unitGroupInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceUnit")) or "")
        for u in as_list(((ugs.get("units") or {}).get("unit"))):
            if isinstance(u, dict) and str(u.get("@dataSetInternalID") or "") == qref:
                ug_ref_unit[str(r["id"]).lower()] = str(u.get("name") or "").strip()
                break
    fp_to_unit: dict[str, str] = {}
    for r in fp_rows:
        doc = r.get("json_ordered") or r.get("json") or {}
        fps = doc.get("flowPropertyDataSet") or {}
        ug_ref = (((fps.get("flowPropertiesInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceUnitGroup")) or {}
        ug_id = str(ug_ref.get("@refObjectId") or "").lower()
        if ug_id in ug_ref_unit:
            fp_to_unit[str(r["id"]).lower()] = ug_ref_unit[ug_id]
    fp_name_fallback = {
        "mass": "kg",
        "net calorific value": "MJ",
        "gross calorific value": "MJ",
        "energy": "MJ",
        "volume": "m3",
        "area": "m2",
        "area*time": "m2*a",
        "number of items": "Item(s)",
        "items": "Item(s)",
        "goods transport (mass*distance)": "t*km",
        "length": "m",
        "time": "hr",
    }
    flow_unit: dict[str, str] = {}
    for fid, fr in uslci_flow_by_id.items():
        fds = (fr.get("json_ordered") or fr.get("json") or {}).get("flowDataSet") or {}
        qref_fp = str((((fds.get("flowInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceFlowProperty")) or "")
        for fp in as_list(((fds.get("flowProperties") or {}).get("flowProperty"))):
            if isinstance(fp, dict) and str(fp.get("@dataSetInternalID") or "") == qref_fp:
                ref = fp.get("referenceToFlowPropertyDataSet") or {}
                fpid = str(ref.get("@refObjectId") or "").lower()
                if fpid in fp_to_unit:
                    flow_unit[fid] = fp_to_unit[fpid]
                else:
                    fp_sd = get_en(ref.get("common:shortDescription")).lower()
                    if fp_sd in fp_name_fallback:
                        flow_unit[fid] = fp_name_fallback[fp_sd]
                break
    return flow_unit


def _resolve_olca_canonical_ref_unit_by_process(src_dir: Path) -> dict[str, str]:
    """Resolve each openLCA source process's canonical flow reference unit (e.g. `MJ`, `kg`).

    `olca_baseline_09_priority.csv` records the process exchange display unit (`MWh`, `sh tn`, `t`) in
    `ref_unit`, whereas openLCA `data/create/system` evaluates `ol_ipcc` per canonical flow reference unit.
    """
    if not src_dir.is_dir():
        return {}
    ug_ref: dict[str, str] = {}
    ug_dir = src_dir / "unit_groups"
    if ug_dir.is_dir():
        for p in ug_dir.glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            ref_u = next((str(u.get("name") or "").strip() for u in (d.get("units") or []) if u.get("isRefUnit")), "")
            if ref_u:
                ug_ref[str(d.get("@id") or "").lower()] = ref_u

    fp_unit: dict[str, str] = {}
    fp_dir = src_dir / "flow_properties"
    if fp_dir.is_dir():
        for p in fp_dir.glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            ug_id = str((d.get("unitGroup") or {}).get("@id") or "").lower()
            if ug_id in ug_ref:
                fp_unit[str(d.get("@id") or "").lower()] = ug_ref[ug_id]

    flow_unit: dict[str, str] = {}
    flows_dir = src_dir / "flows"
    if flows_dir.is_dir():
        for p in flows_dir.glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            fps = d.get("flowProperties") or []
            rfp = next((x for x in fps if x.get("isRefFlowProperty")), fps[0] if fps else None)
            if isinstance(rfp, dict):
                fpid = str((rfp.get("flowProperty") or {}).get("@id") or "").lower()
                if fpid in fp_unit:
                    flow_unit[str(d.get("@id") or "").lower()] = fp_unit[fpid]

    proc_ref_unit: dict[str, str] = {}
    procs_dir = src_dir / "processes"
    if procs_dir.is_dir():
        for p in procs_dir.glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            qex = next((e for e in (d.get("exchanges") or []) if e.get("isQuantitativeReference")), None)
            if isinstance(qex, dict):
                fid = str((qex.get("flow") or {}).get("@id") or "").lower()
                if fid in flow_unit:
                    proc_ref_unit[str(d.get("@id") or "").lower()] = flow_unit[fid]
    return proc_ref_unit


def evaluate_stage_c_qa_redlines(
    *,
    process_rows: list[dict[str, Any]],
    flow_types_by_id: dict[str, str],
    characterized_flow_ids: set[str],
    benchmark_records: list[dict[str, Any]],
    python_scores: dict[str, float],
    st100_tables: dict[str, list[dict[str, Any]]],
    attributions: dict[str, dict[str, Any]] | None = None,
    worker_scores: dict[str, float] | None = None,
    require_worker_parity: bool = False,
) -> dict[str, Any]:
    """Evaluate all 5 C-12 mechanical release QA redlines + Rust worker solver parity."""
    st0_procs = [r for r in process_rows if r.get("state_code") in (0, None)]
    dual_ef = fusion_verify.audit_dual_direction_elementary_flows(
        st0_procs,
        flow_types_by_id=flow_types_by_id,
        characterized_flow_ids=characterized_flow_ids,
    )
    neg_tech = fusion_verify.audit_negative_technosphere_exchanges(
        st0_procs,
        flow_types_by_id=flow_types_by_id,
    )
    zero_and_unit = fusion_verify.audit_zero_benchmark_and_unit_mismatch(
        benchmark_records,
        attributions=attributions,
    )
    dev_gate = fusion_verify.evaluate_benchmark_deviation_gate(
        benchmark_records,
        threshold_pct=10.0,
        attributions=attributions,
        require_nonempty=True,
    )
    stale_by_table: dict[str, Any] = {}
    stale_ok = True
    for tbl_name, rows in sorted(st100_tables.items()):
        res = fusion_verify.audit_stale_multiversion_st100(rows, table_name=tbl_name)
        res["readonly_check_sql"] = fusion_verify.build_stale_multiversion_st100_sql(tbl_name)
        stale_by_table[tbl_name] = res
        if res["status"] != "PASS":
            stale_ok = False

    worker_parity = fusion_verify.compare_solver_parity(
        python_scores,
        worker_scores,
        require_worker_scores=require_worker_parity,
    )
    checks_pass = (
        dual_ef["status"] == "PASS"
        and neg_tech["status"] == "PASS"
        and zero_and_unit["status"] == "PASS"
        and dev_gate["status"] == "PASS"
        and stale_ok
    )
    status = worker_parity["status"] if checks_pass else "FAIL"
    return {
        "status": "INCOMPLETE" if status == "SKIPPED_NO_WORKER_SCORES" else status,
        "dual_direction_elementary_flows": dual_ef,
        "negative_technosphere_exchanges": neg_tech,
        "zero_benchmark_and_unit_mismatch": zero_and_unit,
        "benchmark_deviation_gate_10pct": dev_gate,
        "stale_multiversion_st100": {
            "status": "PASS" if stale_ok else "FAIL",
            "tables": stale_by_table,
        },
        "worker_solver_parity": worker_parity,
    }


def audit_cpc_coverage(flow_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Count nonempty chains separately from narrow product-based counterexamples."""
    counts: Counter[str] = Counter()
    review = []
    present = 0
    for row in flow_rows:
        if row.get("state_code") != 0:
            continue
        fds = row["json_ordered"]["flowDataSet"]
        kind = ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet")
        if kind == "Elementary flow":
            continue
        info = fds["flowInformation"]["dataSetInformation"]
        name = get_en((info.get("name") or {}).get("baseName"))
        cls = (info.get("classificationInformation") or {}).get("common:classification")
        chain = as_list(cls.get("common:class")) if isinstance(cls, dict) and cls.get("@name") == "CPC" else []
        leaf = str(chain[-1].get("@classId") or "") if chain and isinstance(chain[-1], dict) else ""
        present += bool(leaf)
        item = {"id": row["id"], "version": row.get("version"), "name": name, "code": leaf}
        try:
            evidence = product_evidence_cpc(name, "PRODUCT_FLOW" if kind == "Product flow" else "")
        except CpcManualReviewRequired as exc:
            counts["needs_review"] += 1
            review.append({**item, "reason": str(exc)})
            continue
        if evidence is None:
            counts["not_assessed"] += 1
        elif leaf == evidence[0]:
            counts["match"] += 1
        else:
            counts["mismatch"] += 1
            review.append({**item, "expected_code": evidence[0], "reason": evidence[1]})
    return {
        "product_waste_flows_total": sum(counts.values()),
        "cpc_chain_present": present,
        "cpc_content_counts": dict(counts),
        "cpc_review": review,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snap-subdir", default="snapshot_stage_c_09")
    ap.add_argument("--olca-csv", default="benchmark_09/olca_baseline_09_priority.csv")
    ap.add_argument("--out-dir", default="stage_c_audit")
    ap.add_argument(
        "--attribution-file",
        default=None,
        help="Optional JSON mapping process_id -> {root_cause_category, evidence} for >10% benchmark attribution.",
    )
    ap.add_argument(
        "--worker-parity-file",
        default=None,
        help="JSON with matching solver context and all Worker climate scores per reference-flow unit.",
    )
    ap.add_argument(
        "--require-worker-parity",
        action="store_true",
        help="Fail the C-12 worker_solver_parity check when --worker-parity-file is missing or empty.",
    )
    ap.add_argument(
        "--fail-on-qa-redlines",
        action="store_true",
        help="Exit non-zero if any C-12 mechanical release QA redline fails.",
    )
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    snap_dir = ws / args.snap_subdir
    out_dir = ws / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    console_root = _common.resolve_console_root()
    contracts_dir = str(console_root / "workflows/database-change/contracts")
    if contracts_dir not in sys.path:
        sys.path.insert(0, contracts_dir)

    import validate_tidas_documents as vtd  # type: ignore[import-not-found]
    import validate_matrix_readiness as vmr  # type: ignore[import-not-found]

    print("[C1] Loading live post-upgrade snapshot...", flush=True)
    proc_rows = load_jsonl_gz(snap_dir / "uslci_processes.jsonl.gz")
    flow_rows = load_jsonl_gz(snap_dir / "uslci_flows.jsonl.gz")
    src_rows = load_jsonl_gz(snap_dir / "uslci_sources.jsonl.gz")
    cnt_rows = load_jsonl_gz(snap_dir / "uslci_contacts.jsonl.gz")
    fp_rows = load_jsonl_gz(snap_dir / "uslci_flowproperties.jsonl.gz")
    ug_rows = load_jsonl_gz(snap_dir / "uslci_unitgroups.jsonl.gz")
    pub_flows_meta = load_jsonl_gz(snap_dir / "public_st100_flows_meta.jsonl.gz")
    other_st0_flows = load_jsonl_gz(snap_dir / "other_owner_st0_flows_meta.jsonl.gz")
    lcia_rows = load_jsonl_gz(snap_dir / "public_lciamethods_st100.jsonl.gz")

    pub_flow_by_id: dict[str, dict[str, Any]] = {}
    for pf in pub_flows_meta:
        pub_flow_by_id[str(pf["id"]).lower()] = pf

    # Load ref_closure for full live ref verification
    known_pairs: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for pf in pub_flows_meta:
        known_pairs["flows"].add((str(pf["id"]).lower(), str(pf["version"])))
    for fn, tbl in [
        ("ref_closure_contacts.jsonl.gz", "contacts"),
        ("ref_closure_sources.jsonl.gz", "sources"),
        ("ref_closure_flows.jsonl.gz", "flows"),
        ("ref_closure_flowproperties.jsonl.gz", "flowproperties"),
        ("ref_closure_unitgroups.jsonl.gz", "unitgroups"),
    ]:
        p = snap_dir / fn
        if p.is_file():
            for r in load_jsonl_gz(p):
                known_pairs[tbl].add((str(r["id"]).lower(), str(r["version"])))
    for tbl, rows in [
        ("processes", proc_rows),
        ("flows", flow_rows),
        ("sources", src_rows),
        ("contacts", cnt_rows),
        ("flowproperties", fp_rows),
        ("unitgroups", ug_rows),
    ]:
        for r in rows:
            known_pairs[tbl].add((str(r["id"]).lower(), str(r["version"])))

    # ============================================================
    # D1: Source Fidelity against merged_source_09_elci
    # ============================================================
    src_olca_procs = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (ws / "merged_source_09_elci/processes").glob("*.json")}
    live_proc_by_id = {str(r["id"]).lower(): r for r in proc_rows if r.get("state_code") == 0}
    d1_matched = 0
    d1_ex_count_exact = 0
    d1_type_exact = 0
    d1_dqi_present = 0
    d1_review_present = 0
    d1_formulas_in_src = 0
    d1_coprod_count = len(live_proc_by_id) - len(set(live_proc_by_id) & set(src_olca_procs))
    for pid, sp in src_olca_procs.items():
        s_exs = sp.get("exchanges") or []
        d1_formulas_in_src += sum(1 for e in s_exs if e.get("amountFormula"))
        lp = live_proc_by_id.get(pid)
        if not lp:
            continue
        d1_matched += 1
        pds = lp["json_ordered"]["processDataSet"]
        l_exs = as_list(((pds.get("exchanges") or {}).get("exchange")))
        if len(l_exs) == len(s_exs):
            d1_ex_count_exact += 1
        l_type = str(((pds.get("modellingAndValidation") or {}).get("LCIMethodAndAllocation") or {}).get("typeOfDataSet") or "")
        expected_type = "LCI result" if sp.get("processType") == "LCI_RESULT" else "Unit process, single operation"
        if l_type == expected_type:
            d1_type_exact += 1
        if ((pds.get("modellingAndValidation") or {}).get("validation") or {}).get("review"):
            d1_review_present += 1
        if ((pds.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}).get("dataQualityIndicators"):
            d1_dqi_present += 1

    d1 = {
        "source_base_processes": len(src_olca_procs),
        "live_base_processes_matched": d1_matched,
        "live_coproduct_processes_materialized": d1_coprod_count,
        "live_total_st0_processes": len(live_proc_by_id),
        "exchange_count_exact_matches": d1_ex_count_exact,
        "process_type_exact_matches": d1_type_exact,
        "review_metadata_present": d1_review_present,
        "source_amount_formula_residual_count": d1_formulas_in_src,
    }

    # ============================================================
    # D2: Dual-Schema Conformance, Content Hygiene & Localization Count
    # ============================================================
    print("[C1] Running D2 dual-schema & hygiene validation on live snapshot...", flush=True)
    ws_root = _common.resolve_workspace_root()
    toolkit_schemas = ws_root / "tidas-toolkit/assets/tidas/schemas"
    spec_schemas = ws_root / "tidas-spec/assets/tidas/schemas"
    validator = vtd.TidasDocumentValidator(
        schema_dirs={"tidas-tools": toolkit_schemas, "tidas-spec": spec_schemas},
        profile="both",
    )

    d2_schema_errs = Counter()
    d2_hygiene_errs = Counter()
    d2_sentinel_ts = 0
    d2_tidasimport_leak = 0
    d2_raw_uuid_sd = 0
    d2_zh_proc = 0
    d2_zh_flow = 0
    d2_rule_ver = Counter()
    d2_json_sync = Counter()
    d7_unresolved = []

    ref_type_map = {
        "contact data set": "contacts",
        "source data set": "sources",
        "flow data set": "flows",
        "flow property data set": "flowproperties",
        "unit group data set": "unitgroups",
    }

    def scan_refs(node: Any, from_tbl: str, from_id: str) -> None:
        nonlocal d2_raw_uuid_sd
        if isinstance(node, list):
            for x in node:
                scan_refs(x, from_tbl, from_id)
            return
        if not isinstance(node, dict):
            return
        rt = node.get("@type")
        rid = node.get("@refObjectId")
        if isinstance(rt, str) and isinstance(rid, str):
            rver = str(node.get("@version") or "")
            ttbl = ref_type_map.get(rt)
            if ttbl and (rid.lower(), rver) not in known_pairs.get(ttbl, set()):
                if len(d7_unresolved) < 100:
                    d7_unresolved.append({"from": f"{from_tbl}/{from_id}", "ref": f"{ttbl}/{rid.lower()}@{rver}"})
            sd = get_en(node.get("common:shortDescription"))
            if sd and UUID_RE.match(sd):
                d2_raw_uuid_sd += 1
        for v in node.values():
            if isinstance(v, (dict, list)):
                scan_refs(v, from_tbl, from_id)

    for tbl, rows in [("contacts", cnt_rows), ("sources", src_rows), ("flows", flow_rows), ("processes", proc_rows)]:
        for r in rows:
            if r.get("state_code") != 0:
                continue
            did = str(r["id"]).lower()
            ver = str(r["version"])
            doc = r["json_ordered"]
            d2_rule_ver[f"{tbl}:{r.get('rule_verification')}"] += 1
            d2_json_sync[f"{tbl}:{r.get('json_eq_ordered')}"] += 1
            raw_res = validator.validate_document(
                table=tbl, dataset_id=did, version=ver, doc=doc, check_process_self_loop=True, strict_flow_bilingual=False
            )
            vs = raw_res[0] if isinstance(raw_res, tuple) else raw_res
            for v in vs:
                if v.profile == "flow-methodology":
                    d2_hygiene_errs[tbl] += 1
                else:
                    d2_schema_errs[tbl] += 1
            raw_txt = json.dumps(doc, ensure_ascii=False)
            if "1900-01-01" in raw_txt:
                d2_sentinel_ts += 1
            if "tidasimport:" in raw_txt:
                d2_tidasimport_leak += 1
            scan_refs(doc, tbl, did)
            if tbl == "processes":
                bn = doc["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName")
                if has_zh(bn):
                    d2_zh_proc += 1
            elif tbl == "flows":
                bn = doc["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName")
                if has_zh(bn):
                    d2_zh_flow += 1

    d2 = {
        "dual_schema_errors_by_table": dict(d2_schema_errs),
        "dual_schema_errors_total": sum(d2_schema_errs.values()),
        "flow_hygiene_blocking_total": sum(d2_hygiene_errs.values()),
        "sentinel_1900_timestamp_count": d2_sentinel_ts,
        "tidasimport_tag_leak_count": d2_tidasimport_leak,
        "raw_uuid_short_description_count": d2_raw_uuid_sd,
        "rule_verification_breakdown": dict(d2_rule_ver),
        "json_eq_ordered_breakdown": dict(d2_json_sync),
        "zh_localization_deferred_counts": {
            "processes_with_zh_basename": d2_zh_proc,
            "processes_total": len(live_proc_by_id),
            "flows_with_zh_basename": d2_zh_flow,
            "flows_total": sum(1 for r in flow_rows if r.get("state_code") == 0),
        },
    }

    # ============================================================
    # D3: Elementary Flow Reuse Purity, Support & Cross-Account Duplicates
    # ============================================================
    print("[C1] Running D3 reuse purity & cross-account duplicate audit...", flush=True)
    ef31_gwp_by_ver_dir, ef31_gwp_by_dir, flow_methods, method_names = extract_ef31_gwp_cfs_versioned_directional(lcia_rows)
    ef31_gwp = {fid: val for (fid, d), val in ef31_gwp_by_dir.items() if d == "output"}
    uslci_flow_by_id = {str(r["id"]).lower(): r for r in flow_rows if r.get("state_code") == 0}

    ef_pub_ex = 0
    ef_priv_ex = 0
    ef_pub_ids: set[str] = set()
    ef_priv_ids: set[str] = set()
    ef_lcia_hit_ex = 0
    ef_lcia_hit_ids: set[str] = set()
    prod_ex = 0
    ghg_biogenic_leak_suspects = 0

    for r in proc_rows:
        if r.get("state_code") != 0:
            continue
        exs = as_list(((r["json_ordered"]["processDataSet"].get("exchanges") or {}).get("exchange")))
        for ex in exs:
            ref = ex.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            if fid in pub_flow_by_id:
                ef_pub_ex += 1
                ef_pub_ids.add(fid)
                if fid in flow_methods:
                    ef_lcia_hit_ex += 1
                    ef_lcia_hit_ids.add(fid)
            elif fid in uslci_flow_by_id:
                fdoc = uslci_flow_by_id[fid]["json_ordered"]["flowDataSet"]
                ft = str(((fdoc.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
                if ft == "Elementary flow":
                    ef_priv_ex += 1
                    ef_priv_ids.add(fid)
                else:
                    prod_ex += 1

    # Cross-account st=0 duplicate overlap (full-DB service fact vs USLCI RLS-visible!)
    other_by_name_type: dict[tuple[str, str], set[str]] = defaultdict(set)
    other_by_cas: dict[str, set[str]] = defaultdict(set)
    for of in other_st0_flows:
        bn = get_en(of.get("base_name")).lower()
        ft = str(of.get("flow_type") or "")
        uid = str(of.get("user_id") or "")[:8]
        cas = str(of.get("cas") or "").strip()
        if bn:
            other_by_name_type[(bn, ft)].add(uid)
        if cas and cas not in {"0", "None", ""}:
            other_by_cas[cas].add(uid)

    cross_ef_overlap = 0
    cross_pw_overlap = 0
    cross_by_owner = Counter()
    for fid, fr in uslci_flow_by_id.items():
        fds = fr["json_ordered"]["flowDataSet"]
        dsi = fds["flowInformation"]["dataSetInformation"]
        bn = get_en((dsi.get("name") or {}).get("baseName")).lower()
        cas = str(dsi.get("CASNumber") or "").strip()
        ft = str(((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
        owners = set()
        if (bn, ft) in other_by_name_type:
            owners |= other_by_name_type[(bn, ft)]
        if ft == "Elementary flow" and cas and cas in other_by_cas:
            owners |= other_by_cas[cas]
        if owners:
            if ft == "Elementary flow":
                cross_ef_overlap += 1
            else:
                cross_pw_overlap += 1
            for ow in owners:
                cross_by_owner[f"{ow}:{ft}"] += 1

    d3 = {
        "ef_exchanges_public_st100": ef_pub_ex,
        "ef_exchanges_private_st0": ef_priv_ex,
        "ef_exchange_public_reuse_pct": round(100.0 * ef_pub_ex / max(ef_pub_ex + ef_priv_ex, 1), 2),
        "ef_unique_public_st100": len(ef_pub_ids),
        "ef_unique_private_st0": len(ef_priv_ids),
        "ef_lcia_any_method_hit_unique": len(ef_lcia_hit_ids),
        "ef_lcia_any_method_hit_exchanges": ef_lcia_hit_ex,
        "ef_lcia_any_method_hit_exchange_pct": round(100.0 * ef_lcia_hit_ex / max(ef_pub_ex + ef_priv_ex, 1), 2),
        "public_lcia_method_count": len(method_names),
        "public_traci_method_count": sum(1 for n in method_names.values() if "traci" in n.lower()),
        "cross_account_overlap_service_fact": {
            "other_owner_st0_flow_pool_size": len(other_st0_flows),
            "uslci_private_ef_overlapping_other_owners": cross_ef_overlap,
            "uslci_private_product_waste_overlapping_other_owners": cross_pw_overlap,
            "top_overlapping_owners": dict(cross_by_owner.most_common(12)),
        },
    }

    # ============================================================
    # D4: Live Matrix Readiness + Disconnected Bridges / Cutoffs Inventory
    # ============================================================
    print("[C1] Running D4 live 2,099-process Hawkins-Simon & LU matrix readiness...", flush=True)
    m_recs = [
        vmr.ProcessRecord(
            process_id=str(r["id"]).lower(),
            version=str(r["version"]),
            user_id=_common.USLCI_EXPECTED_OWNER_USER_ID,
            doc=r["json_ordered"],
        )
        for r in sorted(proc_rows, key=lambda x: str(x["id"]).lower())
        if r.get("state_code") == 0
    ]
    mat_rep = vmr.evaluate_process_matrix(m_recs, fail_on_raw_self_loop=True, check_solve=True, full_solve=True)

    # Disconnected product/waste inputs (no QRef provider in USLCI upgraded DB)
    qref_provider_flows: set[tuple[str, str]] = set()
    for rec in m_recs:
        pds = rec.doc["processDataSet"]
        qiid = str(((pds["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""))
        for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
            if str(ex.get("@dataSetInternalID") or "") == qiid:
                ref = ex.get("referenceToFlowDataSet") or {}
                qref_provider_flows.add((str(ref.get("@refObjectId") or "").lower(), str(ref.get("@version") or "")))
                break

    unlinked_by_bucket = Counter()
    unlinked_flows_detail: dict[str, dict[str, Any]] = {}
    for rec in m_recs:
        pds = rec.doc["processDataSet"]
        qiid = str(((pds["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""))
        for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
            if str(ex.get("@dataSetInternalID") or "") == qiid:
                continue
            ref = ex.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            fver = str(ref.get("@version") or "")
            if fid in uslci_flow_by_id:
                fdoc = uslci_flow_by_id[fid]["json_ordered"]["flowDataSet"]
                ft = str(((fdoc.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
                direction = str(ex.get("exchangeDirection") or "")
                is_demand = (ft == "Product flow" and direction == "Input") or (ft == "Waste flow" and direction == "Output")
                if is_demand and (fid, fver) not in qref_provider_flows:
                    sd = get_en(ref.get("common:shortDescription"))
                    if "USEEIO" in sd:
                        bucket = "USEEIO_bridge_cutoff"
                    elif "CUTOFF" in sd:
                        bucket = "eLCI_or_USLCI_CUTOFF"
                    elif "USFS" in sd or "forestry" in sd.lower():
                        bucket = "USFS_bridge_cutoff"
                    elif ft == "Waste flow":
                        bucket = "unlinked_waste_treatment"
                    else:
                        bucket = "other_unlinked_product_input"
                    unlinked_by_bucket[bucket] += 1
                    ent = unlinked_flows_detail.setdefault(fid, {"flow_id": fid, "name": sd, "flow_type": ft, "bucket": bucket, "consumer_exchanges": 0})
                    ent["consumer_exchanges"] += 1

    d4 = {
        "matrix_status": mat_rep.get("status"),
        "metrics": mat_rep.get("metrics"),
        "blocker_count": len(mat_rep.get("blockers") or []),
        "advisory_count": len(mat_rep.get("advisories") or []),
        "solve": mat_rep.get("solve"),
        "disconnected_upstream_exchanges_by_bucket": dict(unlinked_by_bucket),
        "disconnected_unique_flows_count": len(unlinked_flows_detail),
        "top_disconnected_flows": sorted(unlinked_flows_detail.values(), key=lambda x: -x["consumer_exchanges"])[:25],
    }

    # ============================================================
    # D5: PURE LIVE UPGRADED DB SOLVE vs openLCA 09.0 + eLCI Official Benchmark
    # ============================================================
    print("[C1] Running D5 LIVE DB sparse LU solve vs openLCA 09.0 + eLCI benchmark...", flush=True)
    olca_csv = ws / args.olca_csv
    olca_rows = {}
    if olca_csv.is_file():
        for row in csv.DictReader(olca_csv.open("r", encoding="utf-8")):
            if row.get("status") == "ok":
                olca_rows[row["process_id"].lower()] = row

    # Assemble live technosphere A (n x n) and biosphere gwp / co2_air vectors (length n) directly from live DB rows
    n = len(m_recs)
    pid_to_idx = {rec.process_id: i for i, rec in enumerate(m_recs)}
    prov_idx_by_flow: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    qref_amt = np.ones(n, dtype=float)
    qref_iid_list: list[str] = []

    flow_ref_unit_by_id = _resolve_tidas_ref_unit_by_flow(uslci_flow_by_id, fp_rows, ug_rows)
    qref_unit_by_idx: list[str] = [""] * n
    for i, rec in enumerate(m_recs):
        pds = rec.doc["processDataSet"]
        qiid = str(((pds["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""))
        qref_iid_list.append(qiid)
        for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
            if str(ex.get("@dataSetInternalID") or "") == qiid:
                ref = ex.get("referenceToFlowDataSet") or {}
                fid = str(ref.get("@refObjectId") or "").lower()
                fver = str(ref.get("@version") or "")
                qdir = str(ex.get("exchangeDirection") or "")
                amt = float(str(ex.get("resultingAmount") or ex.get("meanAmount") or "1"))
                qref_amt[i] = amt if amt > 0 else 1.0
                qref_unit_by_idx[i] = flow_ref_unit_by_id.get(fid, "")
                prov_idx_by_flow[(fid, fver, qdir)].append(i)
                break

    # Identify all CO2-to-air flow UUIDs in public st=100 (for exact CO2 air total parity check)
    co2_air_fids: set[str] = set()
    for fid, pf in pub_flow_by_id.items():
        bn = get_en(pf.get("base_name")).lower()
        cat = str(pf.get("class_path") or pf.get("cat_path") or "").lower()
        if "carbon dioxide" in bn and "biogenic" not in bn and "land use" not in bn and ("air" in cat or not cat):
            co2_air_fids.add(fid)
    # Also explicitly include the fossil CO2 air UUIDs we know from EF 3.1 (CF == 1.0)
    for fid, cf in ef31_gwp.items():
        pf = pub_flow_by_id.get(fid)
        if pf and "carbon dioxide" in get_en(pf.get("base_name")).lower() and abs(cf - 1.0) < 0.05:
            co2_air_fids.add(fid)

    rows_a, cols_a, vals_a = [], [], []
    direct_gwp = np.zeros(n, dtype=float)
    direct_co2 = np.zeros(n, dtype=float)

    for col_i, rec in enumerate(m_recs):
        pds = rec.doc["processDataSet"]
        qiid = qref_iid_list[col_i]
        qa = qref_amt[col_i]
        for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
            iid = str(ex.get("@dataSetInternalID") or "")
            if iid == qiid:
                continue
            ref = ex.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            fver = str(ref.get("@version") or "")
            ex_dir = str(ex.get("exchangeDirection") or "")
            raw_amt = vmr._effective_exchange_amount(ex)
            if raw_amt is None or raw_amt == 0.0:
                continue
            alloc = vmr._parse_allocation_factor_for_qref(ex, qiid) if qiid else 1.0
            eff = raw_amt * alloc / qa
            if eff == 0.0:
                continue

            # Technosphere link check (exact worker flow-UUID + opposite-direction rule)
            opp = "Output" if ex_dir == "Input" else "Input"
            provs = prov_idx_by_flow.get((fid, fver, opp))
            if provs:
                share = eff / len(provs)
                for p_i in provs:
                    rows_a.append(p_i)
                    cols_a.append(col_i)
                    vals_a.append(share)
                continue

            # Biosphere / EF 3.1 GWP & CO2 air accumulation (exact (flow_id, flow_version, direction) lookup aligned with Rust worker C-01)
            cf = ef31_gwp_by_ver_dir.get((fid, fver, ex_dir.lower()))
            if cf is None:
                cf = ef31_gwp_by_ver_dir.get((fid, "", ex_dir.lower()))
            if cf is not None and cf != 0.0:
                direct_gwp[col_i] += eff * cf
            if fid in co2_air_fids and ex_dir == "Output":
                direct_co2[col_i] += eff

    A = sparse.csc_matrix((vals_a, (rows_a, cols_a)), shape=(n, n))
    M = sparse.eye(n, format="csc") - A
    lu = splu(M)
    # Solve M^T * total_gwp = direct_gwp  => total_gwp[j] = direct_gwp^T * M^{-1} e_j!
    total_gwp_per_unit = lu.solve(direct_gwp, trans="T")
    total_co2_per_unit = lu.solve(direct_co2, trans="T")

    # Compare against openLCA 09.0 priority benchmark!
    olca_canonical_unit_by_pid = _resolve_olca_canonical_ref_unit_by_process(ws / "merged_source_09_elci")
    parity_rows = []
    gwp_ratios_ipcc = []
    gwp_ratios_traci = []
    co2_ratios = []
    outliers = []
    qa_benchmark_records: list[dict[str, Any]] = []
    # Worker parity covers the entire solved scope per reference unit. The openLCA
    # benchmark below independently rescales its selected processes by demand.
    if len(pid_to_idx) != n:
        raise ValueError("Worker score keys require one solved version per process ID")
    python_scores_by_pid = {pid: float(total_gwp_per_unit[i]) for pid, i in pid_to_idx.items()}

    for pid, orow in sorted(olca_rows.items()):
        idx = pid_to_idx.get(pid)
        if idx is None:
            continue
        # openLCA ProductSystem (`data/create/system`) evaluates `olca_ref_amount` in the flow's canonical reference unit
        # (e.g., 1.0 MJ for eLCI 1.0 MWh processes, 1.0 kg for 1.0 sh tn processes), matching `orow["ref_amount"]`!
        ol_amt = float(orow.get("ref_amount") or 1.0)
        db_gwp = float(total_gwp_per_unit[idx] * ol_amt)
        db_co2 = float(total_co2_per_unit[idx] * ol_amt)
        ol_ipcc = float(orow.get("IPCC:AR6-100") or 0.0)
        ol_traci = float(orow.get("TRACI:Global warming") or 0.0)
        ol_co2 = float(orow.get("LCI:CO2_air_kg") or orow.get("LCI:carbon dioxide") or 0.0)
        qa_benchmark_records.append({
            "process_id": pid,
            "process_name": orow.get("process_name", ""),
            "benchmark_value": ol_ipcc,
            "calculated_value": db_gwp,
            "benchmark_unit": olca_canonical_unit_by_pid.get(pid) or str(orow.get("ref_unit") or "").strip(),
            "calculated_unit": qref_unit_by_idx[idx],
        })

        r_ipcc = (db_gwp / ol_ipcc) if ol_ipcc > 1e-12 else None
        r_traci = (db_gwp / ol_traci) if ol_traci > 1e-12 else None
        r_co2 = (db_co2 / ol_co2) if ol_co2 > 1e-12 else None

        if r_ipcc is not None and math.isfinite(r_ipcc):
            gwp_ratios_ipcc.append(r_ipcc)
            if abs(r_ipcc - 1.0) > 0.10:
                outliers.append({
                    "process_id": pid,
                    "process_name": orow.get("process_name", ""),
                    "db_ef31_gwp": round(db_gwp, 6),
                    "olca_ipcc_ar6": round(ol_ipcc, 6),
                    "olca_traci_gwp": round(ol_traci, 6),
                    "ratio_ipcc": round(r_ipcc, 4),
                    "ratio_co2": round(r_co2, 4) if r_co2 is not None else None,
                })
        if r_traci is not None and math.isfinite(r_traci):
            gwp_ratios_traci.append(r_traci)
        if r_co2 is not None and math.isfinite(r_co2):
            co2_ratios.append(r_co2)

        parity_rows.append({
            "process_id": pid,
            "process_name": orow.get("process_name", ""),
            "process_type": orow.get("process_type", ""),
            "ref_amount_tidas": round(float(qref_amt[idx]), 8),
            "olca_ref_amount": orow.get("ref_amount", ""),
            "olca_ref_unit": orow.get("ref_unit", ""),
            "db_ef31_gwp": round(db_gwp, 8),
            "olca_ipcc_ar6_100": round(ol_ipcc, 8),
            "olca_traci_gwp": round(ol_traci, 8),
            "ratio_db_vs_ipcc": round(r_ipcc, 6) if r_ipcc is not None else "",
            "ratio_db_vs_traci": round(r_traci, 6) if r_traci is not None else "",
            "db_co2_air": round(db_co2, 8),
            "olca_co2_air": round(ol_co2, 8),
            "ratio_co2": round(r_co2, 6) if r_co2 is not None else "",
        })

    # Write parity CSV
    parity_csv = out_dir / "stage_c_09_live_db_vs_olca_parity.csv"
    if parity_rows:
        with parity_csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(parity_rows[0].keys()))
            w.writeheader()
            w.writerows(parity_rows)

    d5 = {
        "benchmark_matched_processes": len(parity_rows),
        "live_db_ef31_vs_olca_ipcc_ar6_100": pct_summary(gwp_ratios_ipcc),
        "live_db_ef31_vs_olca_traci_gwp": pct_summary(gwp_ratios_traci),
        "live_db_co2_air_vs_olca_co2": pct_summary(co2_ratios),
        "gt_10pct_outliers_by_method": {
            "ipcc_ar6_100": len(outliers),
            "traci_gwp": sum(abs(r - 1.0) > 0.10 for r in gwp_ratios_traci),
            "co2_air": sum(abs(r - 1.0) > 0.10 for r in co2_ratios),
        },
        "gt_10pct_outliers_method": "ipcc_ar6_100",
        "gt_10pct_outliers_count": len(outliers),
        "gt_10pct_outliers": sorted(outliers, key=lambda x: -abs(x["ratio_ipcc"] - 1.0))[:25],
        "parity_csv": str(parity_csv),
    }

    # ============================================================
    # D6: Classification & Geography
    # ============================================================
    ilcd_locs = {x["const"] for x in json.loads((toolkit_schemas / "tidas_locations_category.json").read_text()).get("oneOf", []) if "const" in x}
    proc_with_isic = 0
    proc_valid_loc = 0
    proc_preserved_ba = 0
    for r in proc_rows:
        if r.get("state_code") != 0:
            continue
        pi = r["json_ordered"]["processDataSet"]["processInformation"]
        cls = (((pi["dataSetInformation"].get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
        if as_list(cls):
            proc_with_isic += 1
        losp = ((pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {})
        if str(losp.get("@location") or "") in ilcd_locs:
            proc_valid_loc += 1
        if "source location:" in get_en(losp.get("descriptionOfRestrictions")).lower():
            proc_preserved_ba += 1

    d6 = {
        "processes_with_valid_isic_rev5": proc_with_isic,
        "processes_total": len(live_proc_by_id),
        "processes_with_valid_ilcd_location": proc_valid_loc,
        "processes_preserving_original_ba_region_tag": proc_preserved_ba,
        **audit_cpc_coverage(flow_rows),
    }

    # ============================================================
    # D7: Reference Closure & Orphan Hygiene
    # ============================================================
    d7 = {
        "unresolved_reference_count": len(d7_unresolved),
        "sample_unresolved": d7_unresolved[:15],
        "live_table_counts": {
            "processes_st0": sum(1 for r in proc_rows if r.get("state_code") == 0),
            "flows_st0": sum(1 for r in flow_rows if r.get("state_code") == 0),
            "sources_st0": sum(1 for r in src_rows if r.get("state_code") == 0),
            "contacts_st0": sum(1 for r in cnt_rows if r.get("state_code") == 0),
            "contacts_st100_protected": sum(1 for r in cnt_rows if r.get("state_code") == 100),
            "flowproperties_st0": sum(1 for r in fp_rows if r.get("state_code") == 0),
            "flowproperties_st100_protected": sum(1 for r in fp_rows if r.get("state_code") == 100),
            "unitgroups_st0": sum(1 for r in ug_rows if r.get("state_code") == 0),
            "unitgroups_st100_protected": sum(1 for r in ug_rows if r.get("state_code") == 100),
        },
    }

    # ============================================================
    # D8 & D9: Derivatives, Upgrade Audit Trail (CLI Checkpoint + Delete Verify)
    # ============================================================
    b7_path = ws / "b7_verification/b7_live_verification_report.json"
    b7 = json.loads(b7_path.read_text(encoding="utf-8")) if b7_path.is_file() else {}
    chk_path = ws / "b5_apply/apply_checkpoint.sqlite"
    cli_audit: dict[str, Any] = {}
    if chk_path.is_file():
        con = sqlite3.connect(chk_path.resolve().as_uri() + "?mode=ro", uri=True)
        rows_c = con.execute(
            "SELECT tbl, action, status, count(*) FROM apply_log WHERE dry_run=0 GROUP BY tbl, action, status ORDER BY tbl, action, status"
        ).fetchall()
        cli_audit["apply_log_counts"] = [{"table": r[0], "action": r[1], "status": r[2], "count": r[3]} for r in rows_c]
        con.close()

    # ============================================================
    # C-12: Mechanical Release QA Redlines & Rust Worker Parity
    # ============================================================
    flow_types_by_id: dict[str, str] = {}
    for fid, pf in pub_flow_by_id.items():
        if pf.get("flow_type"):
            flow_types_by_id[fid] = str(pf["flow_type"])
    for fid, fr in uslci_flow_by_id.items():
        fds = fr["json_ordered"]["flowDataSet"]
        ft = str(((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
        if ft:
            flow_types_by_id[fid] = ft

    attributions = _load_optional_attribution_map(args.attribution_file)
    versions = [str(r.get("version") or "").strip() for r in lcia_rows
                if str(r["id"]).lower() == CLIMATE_METHOD_ID]
    context = fusion_verify.solver_context(
        {rec.process_id: (rec.version, rec.doc) for rec in m_recs},
        CLIMATE_METHOD_ID, versions[0] if len(versions) == 1 else "",
        "unit_of_reference_flow",
        sorted((*axis, value) for axis, value in ef31_gwp_by_ver_dir.items()),
    )
    worker_scores = (
        fusion_verify.load_worker_scores(args.worker_parity_file, expected_context=context)
        if args.worker_parity_file else None
    )
    release_qa_redlines = evaluate_stage_c_qa_redlines(
        process_rows=proc_rows,
        flow_types_by_id=flow_types_by_id,
        characterized_flow_ids=set(flow_methods.keys()),
        benchmark_records=qa_benchmark_records,
        python_scores=python_scores_by_pid,
        st100_tables={
            "flows": pub_flows_meta,
            "processes": proc_rows,
            "contacts": cnt_rows,
            "flowproperties": fp_rows,
            "unitgroups": ug_rows,
        },
        attributions=attributions,
        worker_scores=worker_scores,
        require_worker_parity=args.require_worker_parity or args.worker_parity_file is not None,
    )

    release_qa_redlines["worker_solver_parity"]["context"] = context
    report = {
        "d1_source_fidelity": d1,
        "d2_schema_hygiene": d2,
        "d3_reuse_and_cross_account": d3,
        "d4_matrix_and_cutoffs": d4,
        "d5_lcia_and_olca_parity": d5,
        "d6_classification_and_geography": d6,
        "d7_closure_and_counts": d7,
        "d8_derivatives_and_b7": b7,
        "d9_governance_and_cli_audit": cli_audit,
        "release_qa_redlines": release_qa_redlines,
    }
    _common.write_json_atomic(out_dir / "stage_c_09_full_assessment.json", report)
    print(json.dumps({
        "D1": d1,
        "D2_errors": d2["dual_schema_errors_total"],
        "D2_hygiene": d2["flow_hygiene_blocking_total"],
        "D3_ef_reuse_pct": d3["ef_exchange_public_reuse_pct"],
        "D4_matrix": d4["matrix_status"],
        "D5_ipcc_ar6_parity": d5["live_db_ef31_vs_olca_ipcc_ar6_100"],
        "D5_co2_parity": d5["live_db_co2_air_vs_olca_co2"],
        "D7_unresolved": d7["unresolved_reference_count"],
        "C12_release_qa_redlines_status": release_qa_redlines["status"],
    }, ensure_ascii=False, indent=2))
    if (args.fail_on_qa_redlines and release_qa_redlines["status"] != "PASS") or (
        args.require_worker_parity and release_qa_redlines["worker_solver_parity"]["status"] != "PASS"
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
