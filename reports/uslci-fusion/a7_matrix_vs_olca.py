#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage A7 (also reusable for Stage C D4/D5/D6):
1. D4: Technosphere matrix readiness via Console validate_matrix_readiness.py (worker semantics),
   plus comparison of worker flow-linking vs source openLCA defaultProvider linking,
   and exact quantification of the 17 electricity library 1-exchange shells (direct + transitive blast).
2. D5: LCIA characterization factor coverage across all 23 public st=100 lciamethods
   (both by exchange count and by distinct elementary flow UUID; public-reused vs private-minted).
3. A7/D6: Full-system sparse LU solve of DB (I-A)s = e_j -> total LCI & EF 3.1 Climate Change,
   compared against local openLCA benchmark (TRACI 2.1, IPCC AR6-100, key LCI flows),
   with layered counterfactual decomposition:
     1) Current DB (worker linking + DB TIDAS allocations on QRef)
     2) + A-P0-1 fix (CO2/CH4 fossil vs biogenic/LULUCF)
     3) + A-P0-2 fix (inject 17 electricity shells' openLCA LCI)
     4) + A-P0-3 fix (exact defaultProvider linking instead of worker multi-provider dilution)
     5) + A-P0-5 fix (exact openLCA defaultAllocationMethod & multi-output co-product columns)
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import glob
import gzip
import json
import os
from pathlib import Path
import sys
from typing import Any

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

FOUNDRY_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _common  # noqa: E402

CONSOLE_ROOT = _common.resolve_console_root()
_CONSOLE_CONTRACTS_DIR = str(CONSOLE_ROOT / "workflows/database-change/contracts")
if _CONSOLE_CONTRACTS_DIR not in sys.path:
    sys.path.insert(0, _CONSOLE_CONTRACTS_DIR)

import validate_matrix_readiness as vmr  # type: ignore[import-not-found]  # noqa: E402

SRC_ROOT = FOUNDRY_ROOT / "inputs/National_Renewable_Energy_Laboratory-USLCI_Database_Public"
EF31_CLIMATE_CHANGE_ID = "6209b35f-9447-40b5-b68c-a1099e3674a0"

# Known Stage A-P0-1 mis-mapped flows in 03.0
MIS_CO2_BIOGENIC_IDS = {
    "08a91e70-3ddc-11dd-9c15-0050c2490048",  # carbon dioxide (biogenic), air
    "08a91e70-3ddc-11dd-9240-0050c2490048",  # carbon dioxide (biogenic), air urban
}
MIS_CH4_BIOGENIC_IDS = {
    "08a91e70-3ddc-11dd-96df-0050c2490048",  # methane (biogenic), air (CF 27.0 -> fossil 29.8)
    "08a91e70-3ddc-11dd-96e0-0050c2490048",
}


def ensure_list(v: Any) -> list[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def get_lang_text(val: Any, lang: str = "en") -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    items = ensure_list(val)
    for it in items:
        if isinstance(it, dict) and str(it.get("@xml:lang", "")).lower() == lang:
            return str(it.get("#text") or "")
    for it in items:
        if isinstance(it, dict) and it.get("#text"):
            return str(it["#text"])
    return ""


def load_jsonl_gz(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


def parse_lcia_methods(methods_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract (id, version, name, ref_unit, cf_by_flow_id) from public_lciamethods_st100."""
    parsed = []
    for rec in methods_rows:
        doc = rec.get("json_ordered") or {}
        lds = doc.get("LCIAMethodDataSet") or doc.get("lciaMethodDataSet") or {}
        dsi = (lds.get("LCIAMethodInformation") or {}).get("dataSetInformation") or {}
        name = get_lang_text(dsi.get("common:name")) or get_lang_text(dsi.get("name"))
        qref = (lds.get("LCIAMethodInformation") or {}).get("quantitativeReference") or {}
        ref_unit = str(qref.get("referenceQuantity") or "")
        cfs: dict[Any, float] = {}
        factors_blk = (lds.get("characterisationFactors") or {}).get("factor")
        for f in ensure_list(factors_blk):
            if not isinstance(f, dict):
                continue
            ref = f.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            mv = f.get("meanValue")
            if fid and mv is not None:
                try:
                    val = float(mv)
                except (TypeError, ValueError):
                    continue
                fdir = str(f.get("exchangeDirection") or "").lower()
                cfs[(fid, fdir)] = val
                if fid not in cfs:
                    cfs[fid] = val
        parsed.append(
            {
                "id": rec["id"].lower(),
                "version": rec["version"],
                "name": name,
                "ref_unit": ref_unit,
                "cf_count": len([k for k in cfs if isinstance(k, str)]),
                "cfs": cfs,
            }
        )
    return parsed


def classify_flow_key_lci(flow_doc: dict[str, Any]) -> str | None:
    fds = flow_doc.get("flowDataSet") or {}
    dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
    bn = get_lang_text((dsi.get("name") or {}).get("baseName")).strip().lower()
    cls_obj = dsi.get("classificationInformation") or {}
    cat_texts = []
    for cg in ensure_list(cls_obj.get("common:elementaryFlowCategorization")):
        if isinstance(cg, dict):
            for c in ensure_list(cg.get("common:category")):
                if isinstance(c, dict) and c.get("#text"):
                    cat_texts.append(str(c["#text"]).lower())
    cpath = " / ".join(cat_texts)
    is_air = "air" in cpath and "emission" in cpath
    is_res = "resource" in cpath
    if bn == "carbon dioxide" or bn == "carbon dioxide, fossil" or bn.startswith("carbon dioxide (fossil"):
        if is_air:
            return "CO2_air_kg"
        if is_res:
            return "CO2_resource_kg"
    if "carbon dioxide" in bn and ("biogenic" in bn or "non-fossil" in bn or "from soil" in bn) and is_air:
        return "CO2_biogenic_air_kg"
    if (bn == "methane" or bn.startswith("methane,") or bn.startswith("methane (")) and is_air:
        return "CH4_air_kg"
    if bn in ("dinitrogen monoxide", "nitrous oxide") and is_air:
        return "N2O_air_kg"
    if bn in ("sulfur dioxide", "sulphur dioxide") and is_air:
        return "SO2_air_kg"
    if bn in ("nitrogen oxides", "nitrogen dioxide") and is_air:
        return "NOx_air_kg"
    if ("particulate matter" in bn or "particulates" in bn) and "2.5" in bn and is_air:
        return "PM25_air_kg"
    return None


def tidas_alloc_factor_for_target(exch: dict[str, Any], target_iid: str) -> float:
    """Apply TIDAS worker allocation semantics for target co-product internal ID."""
    alloc_blk = exch.get("allocations")
    if not isinstance(alloc_blk, dict):
        return 1.0
    items = ensure_list(alloc_blk.get("allocation"))
    targeted = [a for a in items if isinstance(a, dict) and a.get("@internalReferenceToCoProduct") is not None]
    if not targeted:
        return 1.0
    for a in targeted:
        if str(a.get("@internalReferenceToCoProduct")) == target_iid:
            try:
                return float(a.get("@allocatedFraction") or 0.0) / 100.0
            except (TypeError, ValueError):
                return 0.0
    # Closed sparse vector omitting target_iid -> 0.0 (SparseZero)
    return 0.0


def load_source_alloc_metadata(src_root: Path) -> tuple[set[str], dict[tuple[str, int], str], dict[str, dict[str, Any]]]:
    """Load shell_pids, src_default_prov[(pid, exch_idx)], and openLCA allocation rules per process."""
    shell_pids: set[str] = set()
    src_default_prov: dict[tuple[str, int], str] = {}
    src_alloc_meta: dict[str, dict[str, Any]] = {}
    if not src_root.is_dir():
        return shell_pids, src_default_prov, src_alloc_meta
    for p in glob.glob(str(src_root / "libraries/**/processes/*.json"), recursive=True):
        shell_pids.add(Path(p).stem.lower())
    for p in glob.glob(str(src_root / "processes/*.json")):
        sid = Path(p).stem.lower()
        d = json.load(open(p, encoding="utf-8"))
        exs = d.get("exchanges", [])
        iid_to_idx: dict[Any, int] = {}
        coprod_flow_to_idx: dict[str, int] = {}
        qref_idx = 0
        for idx_e, e in enumerate(exs):
            iid_to_idx[e.get("internalId")] = idx_e
            dp = (e.get("defaultProvider") or {}).get("@id")
            if dp:
                src_default_prov[(sid, idx_e)] = dp.lower()
            if e.get("isQuantitativeReference"):
                qref_idx = idx_e
            ft = (e.get("flow") or {}).get("flowType")
            is_in = bool(e.get("isInput"))
            if (not is_in and ft == "PRODUCT_FLOW") or (is_in and ft == "WASTE_FLOW"):
                fid = str((e.get("flow") or {}).get("@id") or "").lower()
                if fid and fid not in coprod_flow_to_idx:
                    coprod_flow_to_idx[fid] = idx_e
        if len(coprod_flow_to_idx) > 1:
            method = d.get("defaultAllocationMethod") or "NO_ALLOCATION"
            phys_by_flow: dict[str, float] = {}
            econ_by_flow: dict[str, float] = {}
            causal_by_exch_flow: dict[tuple[int, str], float] = {}
            for af in d.get("allocationFactors", []):
                atype = af.get("allocationType")
                pfid = str((af.get("product") or {}).get("@id") or "").lower()
                val = float(af.get("value") or 0.0)
                if atype == "PHYSICAL_ALLOCATION":
                    phys_by_flow[pfid] = val
                elif atype == "ECONOMIC_ALLOCATION":
                    econ_by_flow[pfid] = val
                elif atype == "CAUSAL_ALLOCATION":
                    eiid = (af.get("exchange") or {}).get("internalId")
                    if eiid in iid_to_idx:
                        causal_by_exch_flow[(iid_to_idx[eiid], pfid)] = val
            src_alloc_meta[sid] = {
                "method": method,
                "qref_idx": qref_idx,
                "coprod_flow_to_idx": coprod_flow_to_idx,
                "phys": phys_by_flow,
                "econ": econ_by_flow,
                "causal": causal_by_exch_flow,
            }
    return shell_pids, src_default_prov, src_alloc_meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage-tag", default="stage_a_03")
    ap.add_argument("--olca-csv", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--src-root", default=str(SRC_ROOT))
    ap.add_argument("--check-03-shells", action="store_true")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    snap_dir = ws / f"snapshot_{args.stage_tag}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    src_root = Path(args.src_root)

    db_procs = [r for r in load_jsonl_gz(snap_dir / "uslci_processes.jsonl.gz") if r["state_code"] == 0]
    db_flows = load_jsonl_gz(snap_dir / "uslci_flows.jsonl.gz")
    ref_flows = load_jsonl_gz(snap_dir / "ref_closure_flows.jsonl.gz")
    methods_raw = load_jsonl_gz(snap_dir / "public_lciamethods_st100.jsonl.gz")

    flow_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    flow_by_id: dict[str, dict[str, Any]] = {}
    for f in db_flows + ref_flows:
        flow_by_key[(f["id"].lower(), f["version"])] = f
        flow_by_id[f["id"].lower()] = f

    def flow_type_of(fid: str, fver: str = "") -> str:
        frec = flow_by_key.get((fid, fver)) or flow_by_id.get(fid)
        if not frec:
            return ""
        return str(
            ((frec["json_ordered"].get("flowDataSet") or {}).get("modellingAndValidation") or {})
            .get("LCIMethod", {})
            .get("typeOfDataSet", "")
        )

    # =========================================================================
    # 1. D4: Console validate_matrix_readiness
    # =========================================================================
    print(f"[D4] Running Console validate_matrix_readiness on {len(db_procs)} processes...", flush=True)
    records = [
        vmr.ProcessRecord(
            process_id=r["id"].lower(),
            version=str(r["version"]).strip(),
            user_id=str(r.get("user_id") or "").lower(),
            doc=r["json_ordered"],
        )
        for r in db_procs
    ]
    records.sort(key=lambda r: (r.process_id, r.version))
    vmr_res = vmr.evaluate_process_matrix(
        records,
        check_solve=True,
        solve_limit=200,
        full_solve=False,
    )
    print(
        f"[D4] Matrix readiness: status={vmr_res.get('status')} blockers={len(vmr_res.get('blockers', []))} advisories={len(vmr_res.get('advisories', []))}",
        flush=True,
    )

    # =========================================================================
    # 2. D4b: Linking analysis & Electricity shell blast
    # =========================================================================
    proc_ids = [r["id"].lower() for r in db_procs]
    pid_to_idx = {pid: i for i, pid in enumerate(proc_ids)}
    n_p = len(proc_ids)

    qref_flow: list[str] = []
    qref_amt: list[float] = []
    qref_iid_list: list[str] = []
    providers_by_flow: dict[str, list[int]] = defaultdict(list)

    for i, r in enumerate(db_procs):
        pds = r["json_ordered"].get("processDataSet") or {}
        qref_iid = str(((pds.get("processInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceFlow") or "")
        qref_iid_list.append(qref_iid)
        exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        qex = next((e for e in exs if isinstance(e, dict) and str(e.get("@dataSetInternalID", "")) == qref_iid), None)
        if qex:
            fid = str((qex.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "").lower()
            amt = float(qex.get("meanAmount") or 1.0)
            qref_flow.append(fid)
            qref_amt.append(amt if amt != 0 else 1.0)
            providers_by_flow[fid].append(i)
        else:
            qref_flow.append("")
            qref_amt.append(1.0)

    shell_pids_raw, src_default_prov, src_alloc_meta = load_source_alloc_metadata(src_root)
    shell_pids = {p for p in shell_pids_raw if p in pid_to_idx} if args.check_03_shells else set()

    def build_worker_or_src_A(use_src_provider: bool, apply_db_alloc: bool = True) -> tuple[sparse.csc_matrix, dict[str, Any]]:
        rows_a, cols_a, vals_a = [], [], []
        link_stats: Counter[str] = Counter()
        for j, r in enumerate(db_procs):
            pid = proc_ids[j]
            pds = r["json_ordered"].get("processDataSet") or {}
            qref_iid = qref_iid_list[j]
            exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
            norm = qref_amt[j]
            for idx_e, e in enumerate(exs):
                if not isinstance(e, dict):
                    continue
                if str(e.get("@dataSetInternalID", "")) == qref_iid:
                    continue
                ref = e.get("referenceToFlowDataSet") or {}
                fid = str(ref.get("@refObjectId") or "").lower()
                fver = str(ref.get("@version") or "")
                ft = flow_type_of(fid, fver)
                if ft not in ("Product flow", "Waste flow"):
                    continue
                edir = str(e.get("exchangeDirection") or "")
                needs_provider = (ft == "Product flow" and edir == "Input") or (ft == "Waste flow" and edir == "Output")
                if not needs_provider:
                    continue
                af = tidas_alloc_factor_for_target(e, qref_iid) if apply_db_alloc else 1.0
                amt = float(e.get("meanAmount") or 0.0) * af / norm
                if amt == 0.0:
                    continue
                link_stats["technosphere_demands_total"] += 1
                provs = providers_by_flow.get(fid, [])
                dp_pid = src_default_prov.get((pid, idx_e)) if use_src_provider else None
                if dp_pid and dp_pid in pid_to_idx and qref_flow[pid_to_idx[dp_pid]] == fid:
                    chosen = [pid_to_idx[dp_pid]]
                    link_stats["linked_via_src_defaultProvider"] += 1
                elif provs:
                    chosen = provs
                    if len(provs) == 1:
                        link_stats["linked_unique_provider"] += 1
                    else:
                        link_stats["linked_multi_provider_split"] += 1
                else:
                    link_stats["unlinked_cutoff"] += 1
                    continue
                dp_ref = src_default_prov.get((pid, idx_e))
                if not use_src_provider and dp_ref and dp_ref in pid_to_idx:
                    dp_i = pid_to_idx[dp_ref]
                    if len(provs) == 1 and provs[0] == dp_i:
                        link_stats["worker_matches_src_defaultProvider_exact"] += 1
                    elif dp_i in provs:
                        link_stats["worker_dilutes_src_defaultProvider_multi"] += 1
                    else:
                        link_stats["worker_misses_src_defaultProvider"] += 1
                share = 1.0 / len(chosen)
                for pi in chosen:
                    rows_a.append(pi)
                    cols_a.append(j)
                    vals_a.append(amt * share)
        A = sparse.csc_matrix((vals_a, (rows_a, cols_a)), shape=(n_p, n_p))
        return A, dict(link_stats)

    A_worker, link_stats_worker = build_worker_or_src_A(use_src_provider=False, apply_db_alloc=True)
    A_src, link_stats_src = build_worker_or_src_A(use_src_provider=True, apply_db_alloc=True)

    # Electricity shell direct + transitive blast
    shell_indices = {pid_to_idx[p] for p in shell_pids if p in pid_to_idx}
    direct_shell_deps: set[int] = set()
    transitive_shell_deps: set[int] = set()
    if shell_indices:
        A_csc = A_worker.tocsc()
        for j in range(n_p):
            col_rows = set(A_csc.indices[A_csc.indptr[j] : A_csc.indptr[j + 1]])
            if col_rows & shell_indices:
                direct_shell_deps.add(j)
        A_csr = A_worker.tocsr()
        queue = list(shell_indices)
        seen = set(shell_indices)
        while queue:
            u = queue.pop()
            for v in A_csr.indices[A_csr.indptr[u] : A_csr.indptr[u + 1]]:
                if v not in seen:
                    seen.add(v)
                    transitive_shell_deps.add(v)
                    queue.append(v)

    # =========================================================================
    # 3. D5: LCIA Coverage across all 23 public lciamethods (st=100)
    # =========================================================================
    print(f"[D5] Evaluating LCIA CF coverage across {len(methods_raw)} public st=100 methods...", flush=True)
    methods = parse_lcia_methods(methods_raw)

    ef_exch_total = 0
    ef_exch_pub = 0
    ef_exch_priv = 0
    ef_distinct_all: set[str] = set()
    ef_distinct_pub: set[str] = set()
    ef_distinct_priv: set[str] = set()
    ef_freq: Counter[str] = Counter()

    ef_list: list[str] = []
    ef_to_idx: dict[str, int] = {}
    b_rows, b_cols, b_vals = [], [], []
    ef_key_lci: dict[str, str | None] = {}

    for j, r in enumerate(db_procs):
        pds = r["json_ordered"].get("processDataSet") or {}
        qref_iid = qref_iid_list[j]
        exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        norm = qref_amt[j]
        for e in exs:
            if not isinstance(e, dict):
                continue
            ref = e.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            fver = str(ref.get("@version") or "")
            frec = flow_by_key.get((fid, fver)) or flow_by_id.get(fid)
            if not frec:
                continue
            ft = str(
                ((frec["json_ordered"].get("flowDataSet") or {}).get("modellingAndValidation") or {})
                .get("LCIMethod", {})
                .get("typeOfDataSet", "")
            )
            if ft != "Elementary flow":
                continue
            ef_exch_total += 1
            ef_distinct_all.add(fid)
            ef_freq[fid] += 1
            if frec["state_code"] == 100:
                ef_exch_pub += 1
                ef_distinct_pub.add(fid)
            else:
                ef_exch_priv += 1
                ef_distinct_priv.add(fid)
            if fid not in ef_to_idx:
                ef_to_idx[fid] = len(ef_list)
                ef_list.append(fid)
                ef_key_lci[fid] = classify_flow_key_lci(frec["json_ordered"])
            edir = str(e.get("exchangeDirection") or "")
            af = tidas_alloc_factor_for_target(e, qref_iid)
            amt = float(e.get("meanAmount") or 0.0) * af / norm
            signed = amt if edir == "Output" else -amt
            b_rows.append(ef_to_idx[fid])
            b_cols.append(j)
            b_vals.append(signed)

    B = sparse.csc_matrix((b_vals, (b_rows, b_cols)), shape=(len(ef_list), n_p))

    d5_method_coverage: list[dict[str, Any]] = []
    any_method_hit_flows: set[str] = set()
    ef31_cc_cf_vec = np.zeros(len(ef_list), dtype=float)
    ef31_cc_method_name = ""

    for m in methods:
        cfs = m["cfs"]
        hit_flows = {fid for fid in ef_distinct_all if fid in cfs}
        any_method_hit_flows |= hit_flows
        hit_exch = sum(ef_freq[fid] for fid in hit_flows)
        d5_method_coverage.append(
            {
                "id": m["id"],
                "version": m["version"],
                "name": m["name"],
                "method_cf_total": m["cf_count"],
                "hit_distinct_flows": len(hit_flows),
                "hit_distinct_flows_pct": round(100.0 * len(hit_flows) / max(len(ef_distinct_all), 1), 2),
                "hit_exchanges": hit_exch,
                "hit_exchanges_pct": round(100.0 * hit_exch / max(ef_exch_total, 1), 2),
                "hit_public_flows": len(hit_flows & ef_distinct_pub),
                "hit_private_flows": len(hit_flows & ef_distinct_priv),
            }
        )
        if m["id"] == EF31_CLIMATE_CHANGE_ID or (
            not ef31_cc_method_name and "climate change" in m["name"].lower() and "ef 3.1" in m["name"].lower()
        ):
            ef31_cc_method_name = m["name"]
            for idx_f, fid in enumerate(ef_list):
                if fid in cfs:
                    ef31_cc_cf_vec[idx_f] = float(cfs[fid])

    unhit_top = []
    for fid, cnt in ef_freq.most_common(50):
        if fid not in any_method_hit_flows:
            frec = flow_by_id.get(fid)
            bn = (
                get_lang_text(
                    ((frec["json_ordered"].get("flowDataSet") or {}).get("flowInformation") or {})
                    .get("dataSetInformation", {})
                    .get("name", {})
                    .get("baseName")
                )
                if frec
                else ""
            )
            unhit_top.append({"flow_id": fid, "state_code": frec["state_code"] if frec else None, "name": bn, "exchanges": cnt})

    # =========================================================================
    # 4. A7 / D6: Solve DB Matrix vs openLCA Benchmark (Layered Counterfactuals)
    # =========================================================================
    olca_by_pid: dict[str, dict[str, Any]] = {}
    if Path(args.olca_csv).is_file():
        with Path(args.olca_csv).open("r", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row.get("status") == "ok":
                    olca_by_pid[row["process_id"].lower()] = row
    print(f"[A7] Loaded {len(olca_by_pid)} openLCA benchmark rows from {args.olca_csv}", flush=True)

    key_lci_names = ["CO2_air_kg", "CH4_air_kg", "N2O_air_kg", "SO2_air_kg", "NOx_air_kg", "PM25_air_kg"]
    direct_key_lci: dict[str, np.ndarray] = {}
    for kname in key_lci_names:
        mask = np.array([1.0 if ef_key_lci.get(fid) == kname else 0.0 for fid in ef_list], dtype=float)
        direct_key_lci[kname] = np.asarray(mask @ B).ravel()

    direct_cc = np.asarray(ef31_cc_cf_vec @ B).ravel()

    # Counterfactual EF 3.1 CF vector fixing A-P0-1 (biogenic CO2 -> fossil CF=1.0, biogenic CH4 -> fossil CF=29.8)
    ef31_cc_fixed_vec = ef31_cc_cf_vec.copy()
    co2_all_air_mask = np.array(
        [1.0 if (ef_key_lci.get(fid) == "CO2_air_kg" or fid in MIS_CO2_BIOGENIC_IDS) else 0.0 for fid in ef_list],
        dtype=float,
    )
    for idx_f, fid in enumerate(ef_list):
        if fid in MIS_CO2_BIOGENIC_IDS:
            ef31_cc_fixed_vec[idx_f] = 1.0
        elif fid in MIS_CH4_BIOGENIC_IDS:
            ef31_cc_fixed_vec[idx_f] = 29.8
    direct_cc_co2_fixed = np.asarray(ef31_cc_fixed_vec @ B).ravel()
    direct_co2_all = np.asarray(co2_all_air_mask @ B).ravel()

    direct_cc_cf_elec = direct_cc.copy()
    direct_cc_cf_co2_and_elec = direct_cc_co2_fixed.copy()
    direct_co2_cf_elec = direct_co2_all.copy()
    for pid in shell_pids:
        if pid in pid_to_idx and pid in olca_by_pid:
            idx = pid_to_idx[pid]
            row = olca_by_pid[pid]
            denom = qref_amt[idx] if qref_amt[idx] != 0 else 1.0
            if row.get("IPCC:AR6-100"):
                v = float(row["IPCC:AR6-100"]) / denom
                direct_cc_cf_elec[idx] = v
                direct_cc_cf_co2_and_elec[idx] = v
            if row.get("LCI:CO2_air_kg"):
                direct_co2_cf_elec[idx] = float(row["LCI:CO2_air_kg"]) / denom

    def solve_all(A_mat: sparse.csc_matrix, direct_vec: np.ndarray) -> np.ndarray | None:
        M = (sparse.eye(A_mat.shape[0], format="csc") - A_mat).tocsc()
        try:
            lu = splu(M.T)
            return lu.solve(direct_vec)
        except Exception as exc:
            print(f"[A7] LU solve failed: {exc}", flush=True)
            return None

    cc_db_worker = solve_all(A_worker, direct_cc)
    cc_db_co2_fixed_worker = solve_all(A_worker, direct_cc_co2_fixed)
    cc_db_cf_elec_worker = solve_all(A_worker, direct_cc_cf_elec)
    cc_db_cf_co2_elec_worker = solve_all(A_worker, direct_cc_cf_co2_and_elec)
    cc_db_cf_co2_elec_srcprov = solve_all(A_src, direct_cc_cf_co2_and_elec)

    co2_db_worker = solve_all(A_worker, direct_key_lci["CO2_air_kg"])
    co2_db_cf_elec_srcprov = solve_all(A_src, direct_co2_cf_elec)

    # =========================================================================
    # Scenario 7: Expanded Multi-Output Co-Product Matrix using true openLCA
    # defaultAllocationMethod (PHYSICAL / ECONOMIC / CAUSAL) + A-P0-1/2/3 fixes!
    # Every (process_id, coproduct_flow_id) becomes its own technosphere column!
    # =========================================================================
    cols_meta: list[tuple[int, str, int, float]] = []  # (proc_idx, prod_flow_id, exch_idx, prod_amt)
    col_by_pid_fid: dict[tuple[str, str], int] = {}
    cols_by_fid: dict[str, list[int]] = defaultdict(list)
    qref_col_of_proc: list[int] = [-1] * n_p

    for i, r in enumerate(db_procs):
        pid = proc_ids[i]
        pds = r["json_ordered"].get("processDataSet") or {}
        exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        meta = src_alloc_meta.get(pid)
        if meta:
            q_idx = meta["qref_idx"]
            for cfid, cidx in meta["coprod_flow_to_idx"].items():
                if cidx < len(exs):
                    camt = float(exs[cidx].get("meanAmount") or 1.0)
                    if camt == 0.0:
                        camt = 1.0
                    c_id = len(cols_meta)
                    cols_meta.append((i, cfid, cidx, camt))
                    col_by_pid_fid[(pid, cfid)] = c_id
                    cols_by_fid[cfid].append(c_id)
                    if cidx == q_idx:
                        qref_col_of_proc[i] = c_id
        if qref_col_of_proc[i] == -1:
            c_id = len(cols_meta)
            cols_meta.append((i, qref_flow[i], -1, qref_amt[i]))
            col_by_pid_fid[(pid, qref_flow[i])] = c_id
            cols_by_fid[qref_flow[i]].append(c_id)
            qref_col_of_proc[i] = c_id

    n_cols = len(cols_meta)
    exp_a_rows, exp_a_cols, exp_a_vals = [], [], []
    exp_direct_cc = np.zeros(n_cols, dtype=float)
    exp_direct_co2 = np.zeros(n_cols, dtype=float)

    def olca_alloc_factor(pid: str, exch_idx: int, prod_fid: str) -> float:
        meta = src_alloc_meta.get(pid)
        if not meta:
            return 1.0
        method = meta["method"]
        if method == "PHYSICAL_ALLOCATION":
            return meta["phys"].get(prod_fid, 1.0)
        if method == "ECONOMIC_ALLOCATION":
            return meta["econ"].get(prod_fid, 1.0)
        if method == "CAUSAL_ALLOCATION":
            return meta["causal"].get((exch_idx, prod_fid), meta["phys"].get(prod_fid, 1.0))
        return 1.0

    for c_j, (p_j, prod_fid, prod_eidx, prod_amt) in enumerate(cols_meta):
        pid = proc_ids[p_j]
        if pid in shell_pids and pid in olca_by_pid:
            row = olca_by_pid[pid]
            if row.get("IPCC:AR6-100"):
                exp_direct_cc[c_j] = float(row["IPCC:AR6-100"]) / prod_amt
            if row.get("LCI:CO2_air_kg"):
                exp_direct_co2[c_j] = float(row["LCI:CO2_air_kg"]) / prod_amt
            continue
        pds = db_procs[p_j]["json_ordered"].get("processDataSet") or {}
        exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        qref_iid = qref_iid_list[p_j]
        meta = src_alloc_meta.get(pid)
        coprod_indices = set(meta["coprod_flow_to_idx"].values()) if meta else set()
        for idx_e, e in enumerate(exs):
            if not isinstance(e, dict):
                continue
            if idx_e in coprod_indices or str(e.get("@dataSetInternalID", "")) == qref_iid:
                continue
            ref = e.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").lower()
            fver = str(ref.get("@version") or "")
            ft = flow_type_of(fid, fver)
            af = olca_alloc_factor(pid, idx_e, prod_fid)
            raw_amt = float(e.get("meanAmount") or 0.0) * af / prod_amt
            if raw_amt == 0.0:
                continue
            edir = str(e.get("exchangeDirection") or "")
            if ft == "Elementary flow":
                ef_i = ef_to_idx.get(fid)
                if ef_i is not None:
                    signed = raw_amt if edir == "Output" else -raw_amt
                    exp_direct_cc[c_j] += ef31_cc_fixed_vec[ef_i] * signed
                    exp_direct_co2[c_j] += co2_all_air_mask[ef_i] * signed
            elif (ft == "Product flow" and edir == "Input") or (ft == "Waste flow" and edir == "Output"):
                dp_pid = src_default_prov.get((pid, idx_e))
                chosen_cols: list[int] = []
                if dp_pid and (dp_pid, fid) in col_by_pid_fid:
                    chosen_cols = [col_by_pid_fid[(dp_pid, fid)]]
                elif cols_by_fid.get(fid):
                    chosen_cols = cols_by_fid[fid]
                if not chosen_cols:
                    continue
                share = 1.0 / len(chosen_cols)
                for ci in chosen_cols:
                    exp_a_rows.append(ci)
                    exp_a_cols.append(c_j)
                    exp_a_vals.append(raw_amt * share)

    A_exp = sparse.csc_matrix((exp_a_vals, (exp_a_rows, exp_a_cols)), shape=(n_cols, n_cols))
    cc_exp_all = solve_all(A_exp, exp_direct_cc)
    co2_exp_all = solve_all(A_exp, exp_direct_co2)
    cc_exp_proc = np.array([cc_exp_all[qref_col_of_proc[i]] for i in range(n_p)]) if cc_exp_all is not None else None
    co2_exp_proc = np.array([co2_exp_all[qref_col_of_proc[i]] for i in range(n_p)]) if co2_exp_all is not None else None

    def ratio_stats(db_vec: np.ndarray | None, olca_col: str, subset_indices: list[int]) -> dict[str, Any]:
        if db_vec is None:
            return {"status": "solve_failed"}
        ratios = []
        zeros_db = 0
        for i in subset_indices:
            pid = proc_ids[i]
            row = olca_by_pid.get(pid)
            if not row or not row.get(olca_col):
                continue
            ov = float(row[olca_col])
            if abs(ov) < 1e-12:
                continue
            # openLCA IPC result/calculate with amount=ref_amount (no explicit unit) evaluates
            # ref_amount in the flow's reference unit (identical to DB's normalized reference unit!).
            ol_amt = float(row.get("ref_amount") or 1.0)
            dv = float(db_vec[i]) * (ol_amt if ol_amt != 0 else 1.0)
            if abs(dv) < 1e-12:
                zeros_db += 1
            ratios.append(dv / ov)
        if not ratios:
            return {"count": 0}
        arr = np.array(ratios, dtype=float)
        return {
            "count": len(ratios),
            "zeros_in_db": zeros_db,
            "p10": round(float(np.percentile(arr, 10)), 4),
            "p25": round(float(np.percentile(arr, 25)), 4),
            "median": round(float(np.median(arr)), 4),
            "p75": round(float(np.percentile(arr, 75)), 4),
            "p90": round(float(np.percentile(arr, 90)), 4),
            "within_5pct": round(100.0 * float(np.mean(np.abs(arr - 1.0) <= 0.05)), 2),
            "within_10pct": round(100.0 * float(np.mean(np.abs(arr - 1.0) <= 0.10)), 2),
            "within_25pct": round(100.0 * float(np.mean(np.abs(arr - 1.0) <= 0.25)), 2),
        }

    all_non_shell = [i for i in range(n_p) if i not in shell_indices]
    elec_affected = sorted(transitive_shell_deps - shell_indices)
    elec_unaffected = [i for i in all_non_shell if i not in transitive_shell_deps]

    comparison = {
        "ef31_cc_method_used": ef31_cc_method_name,
        "olca_csv": str(args.olca_csv),
        "olca_rows_loaded": len(olca_by_pid),
        "all_non_shell_processes": len(all_non_shell),
        "electricity_transitive_affected": len(elec_affected),
        "electricity_unaffected": len(elec_unaffected),
        "expanded_coproduct_columns": n_cols,
        "GWP_vs_IPCC_AR6_100": {
            "1_current_db_worker_all": ratio_stats(cc_db_worker, "IPCC:AR6-100", all_non_shell),
            "2_co2_fossil_fix_only_worker_all": ratio_stats(cc_db_co2_fixed_worker, "IPCC:AR6-100", all_non_shell),
            "3_co2_fossil_fix_only_elec_unaffected": ratio_stats(cc_db_co2_fixed_worker, "IPCC:AR6-100", elec_unaffected),
            "4_elec_only_worker_all": ratio_stats(cc_db_cf_elec_worker, "IPCC:AR6-100", all_non_shell),
            "5_co2_and_elec_worker_all": ratio_stats(cc_db_cf_co2_elec_worker, "IPCC:AR6-100", all_non_shell),
            "6_co2_and_elec_and_exact_provider_all": ratio_stats(cc_db_cf_co2_elec_srcprov, "IPCC:AR6-100", all_non_shell),
            "7_full_fix_incl_alloc_and_coproducts_all": ratio_stats(cc_exp_proc, "IPCC:AR6-100", all_non_shell),
            "7b_full_fix_incl_alloc_and_coproducts_elec_affected": ratio_stats(cc_exp_proc, "IPCC:AR6-100", elec_affected),
        },
        "CO2_air_kg_vs_openLCA": {
            "current_db_worker_all": ratio_stats(co2_db_worker, "LCI:CO2_air_kg", all_non_shell),
            "cf_co2_elec_exact_provider_all": ratio_stats(co2_db_cf_elec_srcprov, "LCI:CO2_air_kg", all_non_shell),
            "cf_full_fix_incl_alloc_and_coproducts_all": ratio_stats(co2_exp_proc, "LCI:CO2_air_kg", all_non_shell),
        },
    }

    # Per-process comparison CSV (aligned on identical functional unit = 1 process QRef!)
    per_proc_rows = []
    outliers_s7 = []
    for i in range(n_p):
        pid = proc_ids[i]
        row = olca_by_pid.get(pid)
        if not row:
            continue
        ov_ar6 = float(row["IPCC:AR6-100"]) if row.get("IPCC:AR6-100") else None
        ov_traci = float(row["TRACI:Global warming"]) if row.get("TRACI:Global warming") else None
        ov_co2 = float(row["LCI:CO2_air_kg"]) if row.get("LCI:CO2_air_kg") else None
        ol_amt = float(row.get("ref_amount") or 1.0)
        scale = ol_amt if ol_amt != 0 else 1.0
        dv_cur = float(cc_db_worker[i]) * scale if cc_db_worker is not None else None
        dv_s6 = float(cc_db_cf_co2_elec_srcprov[i]) * scale if cc_db_cf_co2_elec_srcprov is not None else None
        dv_s7 = float(cc_exp_proc[i]) * scale if cc_exp_proc is not None else None
        r_s7 = (dv_s7 / ov_ar6) if (dv_s7 is not None and ov_ar6 and abs(ov_ar6) > 1e-12) else None
        rec_out = {
            "process_id": pid,
            "process_name": row.get("process_name", ""),
            "is_shell": i in shell_indices,
            "elec_direct": i in direct_shell_deps,
            "elec_transitive": i in transitive_shell_deps,
            "olca_ref_amt": row.get("ref_amount", ""),
            "olca_ref_unit": row.get("ref_unit", ""),
            "db_qref_amt": qref_amt[i],
            "olca_ar6_100": round(ov_ar6, 8) if ov_ar6 is not None else "",
            "olca_traci_gwp": round(ov_traci, 8) if ov_traci is not None else "",
            "db_s1_current": round(dv_cur, 8) if dv_cur is not None else "",
            "db_s6_no_alloc_fix": round(dv_s6, 8) if dv_s6 is not None else "",
            "db_s7_full_fix": round(dv_s7, 8) if dv_s7 is not None else "",
            "ratio_s1_over_ar6": round(dv_cur / ov_ar6, 6) if (dv_cur is not None and ov_ar6 and abs(ov_ar6) > 1e-12) else "",
            "ratio_s6_over_ar6": round(dv_s6 / ov_ar6, 6) if (dv_s6 is not None and ov_ar6 and abs(ov_ar6) > 1e-12) else "",
            "ratio_s7_over_ar6": round(r_s7, 6) if r_s7 is not None else "",
            "olca_co2_air": round(ov_co2, 8) if ov_co2 is not None else "",
            "db_s7_co2_air": round(float(co2_exp_proc[i]) * scale, 8) if co2_exp_proc is not None else "",
        }
        per_proc_rows.append(rec_out)
        if r_s7 is not None and (i not in shell_indices) and abs(r_s7 - 1.0) > 0.10:
            outliers_s7.append((abs(r_s7 - 1.0), pid, row.get("process_name", "")[:50], round(r_s7, 4), round(ov_ar6, 6), round(dv_s7, 6)))

    csv_out = out_dir / f"{args.stage_tag}_db_vs_olca_comparison.csv"
    if per_proc_rows:
        with csv_out.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(per_proc_rows[0].keys()))
            w.writeheader()
            w.writerows(per_proc_rows)

    outliers_s7.sort(reverse=True)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "stage_tag": args.stage_tag,
        "d4_validate_matrix_readiness": vmr_res,
        "d4_linking_worker": link_stats_worker,
        "d4_linking_src_provider": link_stats_src,
        "d4_electricity_shells": {
            "shell_count": len(shell_indices),
            "direct_dependent_processes": len(direct_shell_deps),
            "transitive_dependent_processes": len(transitive_shell_deps),
        },
        "d5_elementary_summary": {
            "total_exchanges": ef_exch_total,
            "public_reused_exchanges": ef_exch_pub,
            "private_minted_exchanges": ef_exch_priv,
            "distinct_ef_all": len(ef_distinct_all),
            "distinct_ef_public": len(ef_distinct_pub),
            "distinct_ef_private": len(ef_distinct_priv),
            "hit_by_any_public_method_distinct_ef": len(any_method_hit_flows),
            "hit_by_any_public_method_exchanges": sum(ef_freq[f] for f in any_method_hit_flows),
            "traci_methods_present": sum(1 for m in methods if "traci" in m["name"].lower()),
        },
        "d5_methods_coverage": d5_method_coverage,
        "d5_top_unhit_elementary_flows": unhit_top[:25],
        "a7_db_vs_olca_comparison": comparison,
        "a7_s7_outliers_gt_10pct": [
            {"process_id": x[1], "name": x[2], "ratio_s7": x[3], "olca_ar6": x[4], "db_s7": x[5]}
            for x in outliers_s7[:25]
        ],
    }
    _common.write_json_atomic(out_dir / f"{args.stage_tag}_d4_d5_a7_report.json", report)
    print(f"[D4/D5/A7] DONE -> {out_dir / f'{args.stage_tag}_d4_d5_a7_report.json'}", flush=True)
    print(
        json.dumps(
            {
                "d4_vmr_status": vmr_res.get("status"),
                "d4_vmr_blockers": len(vmr_res.get("blockers", [])),
                "d4_vmr_advisories": len(vmr_res.get("advisories", [])),
                "d4_electricity_shells": report["d4_electricity_shells"],
                "a7_comparison": comparison["GWP_vs_IPCC_AR6_100"],
                "a7_co2_comparison": comparison["CO2_air_kg_vs_openLCA"],
                "a7_s7_outliers_gt_10pct_count": len(outliers_s7),
                "a7_s7_outliers_top5": report["a7_s7_outliers_gt_10pct"][:5],
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
