#!/usr/bin/env python3
"""Diagnostic & Counterfactual Validation for D1/D4/D6/D9b (Strictly Offline, Zero DB Writes).

Answers two critical questions uncovered by D1/D3/D4/D5/D9b:
1. Unit-scale audit of the post-07-25 batches (2026-09-13/14 5,585 processes,
   2026-09-21/22 287 processes, and 2026-11-23 365 flows migrated from deprecated FP
   118f2a40 -> 838aaa20 Goods transport t*km):
   - Classify exact multiplier ratios (3.6x kWh->MJ, 1000x tkm->kg*km, 1/8760 hr->a, etc.).
   - Check whether BOTH supplier process QRefs and consumer exchanges were scaled consistently,
     and check whether the 2026-11-23 FP migration to 838aaa20 (t*km) created a 1000x unit mismatch
     against the 2026-09-14 kg*km exchange amounts!
2. Counterfactual Simulation (strictly in-memory, zero DB mutations):
   - Simulation S1 (Post-R13-A): disambiguate the 767 geo-collapsed flows by original BAFU 2026
     source exchange location `(flow_id, orig_loc)` and re-run `validate_matrix_readiness` + `splu`.
     Proves whether R13 geography collapse is the direct root cause of the live matrix singularity!
   - Simulation S2 (Post-R13-A + Post-T4): on the solved S1 matrix, map BAFU private EFs using
     D3's exact/high/medium public st=100 EF candidates (`d3_private_ef_public_candidates.csv`)
     and solve all 16 EF 3.1 categories vs official BAFU 2025 V2 LCIA benchmark!
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"
PLATFORM_LCIA_DIR = WS_ROOT / "platform/public/lciamethods"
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
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)
for p in (str(SCRIPT_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import analyze_d4_d5_d6_matrix_lcia as d456  # noqa: E402
import validate_matrix_readiness as vmr  # noqa: E402


def classify_ratio(r: float) -> str:
    if not math.isfinite(r) or r <= 0:
        return "non_positive_or_nan"
    for label, target in (
        ("x3.6_kWh_to_MJ", 3.6),
        ("x1000_tkm_or_t_to_kg", 1000.0),
        ("x0.001_kg_to_t", 0.001),
        ("x1_div_8760_hr_to_a", 1.0 / 8760.0),
        ("x1_div_8766_hr_to_a", 1.0 / 8766.0),
        ("x8760_a_to_hr", 8760.0),
        ("x1_div_3.6_MJ_to_kWh", 1.0 / 3.6),
        ("x1e6", 1e6),
        ("x1e-6", 1e-6),
        ("x100", 100.0),
        ("x0.01", 0.01),
        ("x10", 10.0),
        ("x0.1", 0.1),
        ("x24_d_to_hr", 24.0),
        ("x3600_hr_to_s", 3600.0),
    ):
        if abs(r / target - 1.0) <= 0.005:
            return label
    return f"other_{r:.4g}"


def run_unit_scale_audit(
    flows_cat: dict[str, dict[str, Any]],
    fp_units: dict[str, str],
) -> dict[str, Any]:
    """Compare 07-25 vs live exchange amounts on all 5,872 modified BAFU processes."""
    # Identify the 365 flows migrated on 2026-11-23 to 838aaa20
    nov23_flows: set[str] = set()
    with gzip.open(SNAP_DIR / "bafu_flows.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            if str(rec.get("modified_at") or "").startswith("2026-11-23"):
                nov23_flows.add(rec["id"].lower())

    live_mod: dict[str, dict[str, Any]] = {}
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec.get("payload_origin") == "live_download":
                live_mod[rec["id"].lower()] = rec

    ratio_by_batch: dict[str, Counter[str]] = defaultdict(Counter)
    ratio_by_batch_qref: dict[str, Counter[str]] = defaultdict(Counter)
    ratio_by_batch_non_qref: dict[str, Counter[str]] = defaultdict(Counter)
    nov23_flow_ex_ratios = Counter()
    nov23_flow_qref_ratios = Counter()
    nov23_flow_samples: list[dict[str, Any]] = []
    unit_by_ratio: dict[str, Counter[str]] = defaultdict(Counter)

    with (OWNER_CENSUS_0725_DIR / "owner-processes.jsonl").open("r", encoding="utf-8") as fh:
        for line in fh:
            old_rec = json.loads(line)
            pid = str(old_rec.get("id") or "").lower()
            if pid not in live_mod:
                continue
            new_rec = live_mod[pid]
            day = str(new_rec.get("modified_at") or "")[:10]
            batch = (
                "sep13_14"
                if day in ("2026-09-13", "2026-09-14")
                else ("sep21_22" if day in ("2026-09-21", "2026-09-22") else day)
            )
            old_pds = (old_rec.get("json_ordered") or {}).get("processDataSet") or {}
            new_pds = (new_rec.get("json_ordered") or {}).get("processDataSet") or {}
            q_raw = (
                ((new_pds.get("processInformation") or {}).get("quantitativeReference") or {}).get(
                    "referenceToReferenceFlow"
                )
            )
            q_iid = str(q_raw[0] if isinstance(q_raw, list) and q_raw else (q_raw or "")).strip()

            old_exs = {
                str(e.get("@dataSetInternalID")): e
                for e in d456.ensure_list((old_pds.get("exchanges") or {}).get("exchange"))
                if isinstance(e, dict)
            }
            for ne in d456.ensure_list((new_pds.get("exchanges") or {}).get("exchange")):
                if not isinstance(ne, dict):
                    continue
                iid = str(ne.get("@dataSetInternalID") or "").strip()
                oe = old_exs.get(iid)
                if not oe:
                    continue
                oa = vmr._effective_exchange_amount(oe)
                na = vmr._effective_exchange_amount(ne)
                if oa is None or na is None or oa == 0.0 or na == oa:
                    continue
                if abs(na - oa) / max(abs(oa), abs(na), 1e-30) <= 1e-9:
                    continue
                r = na / oa
                lbl = classify_ratio(r)
                fid = str((ne.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "").lower()
                finfo = flows_cat.get(fid) or {}
                cur_unit = fp_units.get(finfo.get("ref_fp_id", ""), "") or "<unknown>"

                ratio_by_batch[batch][lbl] += 1
                unit_by_ratio[lbl][cur_unit] += 1
                is_qref = iid == q_iid
                if is_qref:
                    ratio_by_batch_qref[batch][lbl] += 1
                else:
                    ratio_by_batch_non_qref[batch][lbl] += 1

                if fid in nov23_flows:
                    nov23_flow_ex_ratios[lbl] += 1
                    if is_qref:
                        nov23_flow_qref_ratios[lbl] += 1
                    if len(nov23_flow_samples) < 15:
                        nov23_flow_samples.append(
                            {
                                "process_id": pid,
                                "batch": batch,
                                "is_qref": is_qref,
                                "flow_id": fid,
                                "flow_name": finfo.get("base_name", "")[:60],
                                "current_live_fp_ref_unit": cur_unit,
                                "old_0725_amt": oa,
                                "new_live_amt": na,
                                "ratio": round(r, 6),
                            }
                        )

    # Also check consumer-vs-supplier consistency across all scaled flows
    # (verifying whether 1000x / 3.6x / 1/8760 scaled BOTH QRefs and consumers consistently,
    # while exposing the 2026-11-23 unit-definition mismatch on the 9 transport flows now declaring t*km!)
    qref_by_flow: dict[str, list[tuple[str, float]]] = defaultdict(list)
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            pds = (r.get("json_ordered") or {}).get("processDataSet") or {}
            q_raw = ((pds.get("processInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceFlow")
            q_iid = str(q_raw[0] if isinstance(q_raw, list) and q_raw else (q_raw or "")).strip()
            for ex in d456.ensure_list((pds.get("exchanges") or {}).get("exchange")):
                if isinstance(ex, dict) and str(ex.get("@dataSetInternalID") or "").strip() == q_iid:
                    fid = str((ex.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "").lower()
                    amt = vmr._effective_exchange_amount(ex)
                    if fid and amt is not None:
                        qref_by_flow[fid].append((r["id"].lower(), amt))

    nov23_qref_1 = 0
    nov23_qref_1000 = 0
    nov23_scaled_flow_ids: set[str] = set()
    for fid in nov23_flows:
        for _, amt in qref_by_flow.get(fid, []):
            if abs(amt - 1000.0) <= 1e-6:
                nov23_qref_1000 += 1
                nov23_scaled_flow_ids.add(fid)
            elif abs(amt - 1.0) <= 1e-6:
                nov23_qref_1 += 1

    return {
        "nov23_migrated_flows_count": len(nov23_flows),
        "nov23_supplier_qrefs_at_1_tkm": nov23_qref_1,
        "nov23_supplier_qrefs_at_1000_unit_mismatch": nov23_qref_1000,
        "nov23_flows_with_1000x_scaled_qref_and_consumers": sorted(nov23_scaled_flow_ids),
        "ratio_by_batch_all_exchanges": {k: dict(v.most_common(15)) for k, v in ratio_by_batch.items()},
        "ratio_by_batch_qref_only": {k: dict(v.most_common(15)) for k, v in ratio_by_batch_qref.items()},
        "ratio_by_batch_non_qref": {k: dict(v.most_common(15)) for k, v in ratio_by_batch_non_qref.items()},
        "current_live_fp_ref_unit_by_ratio": {
            k: dict(v.most_common(5)) for k, v in unit_by_ratio.items() if sum(v.values()) >= 5
        },
        "nov23_migrated_365_flows_exchange_ratios": dict(nov23_flow_ex_ratios),
        "nov23_migrated_365_flows_qref_ratios": dict(nov23_flow_qref_ratios),
        "nov23_flow_samples": nov23_flow_samples,
    }


def main() -> int:
    t0 = time.monotonic()
    flows_cat = d456.load_flow_catalog()
    fp_units = d456.load_fp_to_ref_unit()
    src_2026 = d456.load_source_2026_index()
    _, geo_collapsed = d456.load_crosswalk_collapsed_targets()

    print("[Audit] Running post-07-25 unit-scale & Nov-23 118f2a40->838aaa20 consistency audit...", flush=True)
    unit_audit = run_unit_scale_audit(flows_cat, fp_units)
    print(
        "[Audit] Unit-scale audit done:\n"
        f"  all_by_batch={unit_audit['ratio_by_batch_all_exchanges']}\n"
        f"  qref_by_batch={unit_audit['ratio_by_batch_qref_only']}\n"
        f"  cur_unit_by_ratio={unit_audit['current_live_fp_ref_unit_by_ratio']}\n"
        f"  nov23_ex_ratios={unit_audit['nov23_migrated_365_flows_exchange_ratios']} (qref={unit_audit['nov23_migrated_365_flows_qref_ratios']})",
        flush=True,
    )

    # =========================================================================
    # Counterfactual S1 (Post-R13-A): Restore distinct `(flow_id, orig_loc)` keys
    # on the 767 geo-collapsed flows across the 11,947 core processes in memory
    # =========================================================================
    print("[Sim-S1] Building in-memory Post-R13-A disambiguated technosphere matrix...", flush=True)
    core_docs: list[tuple[str, str, str, dict[str, Any]]] = []
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            pid = rec["id"].lower()
            if pid in src_2026:
                core_docs.append((pid, str(rec["version"]).strip(), str(rec.get("user_id") or "").lower(), rec["json_ordered"]))
    core_docs.sort(key=lambda x: (x[0], x[1]))

    n = len(core_docs)
    proc_names: list[str] = []
    proc_locs: list[str | None] = []
    proc_vols: list[float] = []
    # Map (flow_id, loc_tag_or_empty, qdir) -> list[proc_idx]
    providers_s1: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    qref_s1: list[tuple[str, str, str, float, str] | None] = []
    parsed_s1: list[list[tuple[str, str, str, float, str | None]]] = []  # (fid, loc_tag, dir, eff_amt, raw_orig_loc)

    # Load D3 high/medium public st=100 EF crosswalk candidates for Sim-S2
    ef_remap_high_med: dict[str, str] = {}
    ef_remap_high_only: dict[str, str] = {}
    d3_csv = WS_OUT / "private-ef-canonical-candidates.csv"
    if d3_csv.is_file():
        with d3_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                tier = (row.get("match_tier") or "").strip()
                bf = (row.get("bafu_flow_id") or "").strip().lower()
                pf = (row.get("candidate_public_id") or "").strip().lower()
                if bf and pf:
                    if tier == "high_cas_compartment_fp_match":
                        ef_remap_high_only[bf] = pf
                        ef_remap_high_med[bf] = pf
                    elif tier == "medium_name_compartment_fp_match":
                        ef_remap_high_med[bf] = pf

    # Build S1 in-memory records for validate_matrix_readiness + sparse LU
    s1_vmr_records: list[vmr.ProcessRecord] = []
    for idx, (pid, ver, uid, doc) in enumerate(core_docs):
        proc_names.append(vmr._extract_process_name(doc))
        ploc = vmr._extract_process_location(doc)
        ploc_u = ploc.strip().upper() if isinstance(ploc, str) and ploc.strip() else ""
        proc_locs.append(ploc)
        vol = vmr.parse_annual_supply_or_production_volume(doc)
        proc_vols.append(vol if (vol is not None and vol > 0.0) else 1.0)

        pds = doc.get("processDataSet") or {}
        pi = pds.get("processInformation") or {}
        qref_obj = pi.get("quantitativeReference") or {}
        raw_qref = qref_obj.get("referenceToReferenceFlow")
        q_iid = str(raw_qref[0] if isinstance(raw_qref, list) and raw_qref else (raw_qref or "")).strip()
        src_proc = src_2026.get(pid)
        used_ords: set[int] = set()

        q_entry: tuple[str, str, str, float, str] | None = None
        ex_rows: list[tuple[str, str, str, float, str | None]] = []
        s1_ex_clones: list[dict[str, Any]] = []

        for ex in d456.ensure_list((pds.get("exchanges") or {}).get("exchange")):
            if not isinstance(ex, dict):
                continue
            iid = str(ex.get("@dataSetInternalID") or "").strip()
            direction = str(ex.get("exchangeDirection") or "").strip()
            ref = ex.get("referenceToFlowDataSet")
            if not isinstance(ref, dict):
                continue
            fid = str(ref.get("@refObjectId") or "").strip().lower()
            fver = vmr._normalize_ref_version(str(ref.get("@version") or ""))
            amt = vmr._effective_exchange_amount(ex)

            loc_tag = ""
            orig_loc = None
            if fid in geo_collapsed:
                if iid == q_iid:
                    # Provider QRef gets process location (which matches EcoSpold1 referenceProduct location)
                    orig_loc = ploc_u or None
                    loc_tag = orig_loc or ""
                else:
                    finfo = flows_cat.get(fid) or {}
                    orig_loc, _ = d456.match_source_exchange_location(
                        ex, finfo.get("base_name", ""), src_proc, used_ords
                    )
                    loc_tag = orig_loc or ploc_u

            # Virtual flow ID for vmr.evaluate_process_matrix simulation
            virt_fid = f"{fid}::{loc_tag}" if loc_tag else fid
            ex_clone = {
                "@dataSetInternalID": iid,
                "exchangeDirection": direction,
                "meanAmount": ex.get("meanAmount"),
                "resultingAmount": ex.get("resultingAmount"),
                "location": orig_loc or ex.get("location"),
                "allocations": ex.get("allocations"),
                "referenceToFlowDataSet": {
                    "@refObjectId": virt_fid,
                    "@version": fver,
                },
            }
            s1_ex_clones.append(ex_clone)

            if iid and iid == q_iid:
                if fid and direction in ("Input", "Output") and amt is not None and amt > 0.0:
                    finfo = flows_cat.get(fid) or {}
                    qunit = fp_units.get(finfo.get("ref_fp_id", ""), "")
                    q_entry = (fid, loc_tag, direction, amt, qunit)
                continue

            if fid and direction in ("Input", "Output") and amt is not None:
                alloc = vmr._parse_allocation_factor_for_qref(ex, q_iid) if q_iid else 1.0
                ex_rows.append((fid, loc_tag, direction, amt * alloc, orig_loc))

        qref_s1.append(q_entry)
        parsed_s1.append(ex_rows)
        if q_entry is not None:
            providers_s1[(q_entry[0], q_entry[1], q_entry[2])].append(idx)

        s1_doc = {
            "processDataSet": {
                "processInformation": pi,
                "exchanges": {"exchange": s1_ex_clones},
            }
        }
        s1_vmr_records.append(vmr.ProcessRecord(process_id=pid, version=ver, user_id=uid, doc=s1_doc))

    vmr_s1 = vmr.evaluate_process_matrix(s1_vmr_records, check_solve=True, solve_limit=200, full_solve=False)
    print(
        f"[Sim-S1] Post-R13-A validate_matrix_readiness: status={vmr_s1['status']}, "
        f"blockers={vmr_s1['blocking_count']}, advisories={vmr_s1['advisory_count']}, "
        f"metrics={vmr_s1['metrics']}, solve={vmr_s1['solve'].get('status')}",
        flush=True,
    )

    # Assemble S1 (I - A) and S2 remapped B matrix for EF 3.1 benchmark counterfactual
    entries_by_col: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    ef_pair_to_idx: dict[tuple[str, str], int] = {}
    b_rows: list[int] = []
    b_cols: list[int] = []
    b_vals: list[float] = []
    ef_remapped_inst = 0
    ef_unmapped_inst = 0

    for col_idx in range(n):
        q_entry = qref_s1[col_idx]
        if q_entry is None:
            continue
        _, _, _, q_amt, _ = q_entry
        cons_loc = proc_locs[col_idx]
        for fid, loc_tag, direction, eff_amt, orig_loc in parsed_s1[col_idx]:
            if eff_amt == 0.0:
                continue
            finfo = flows_cat.get(fid) or {}
            if finfo.get("flow_type") == "Elementary flow":
                mapped_fid = ef_remap_high_med.get(fid)
                if mapped_fid:
                    ef_remapped_inst += 1
                    use_fid = mapped_fid
                else:
                    ef_unmapped_inst += 1
                    use_fid = fid
                ekey = (use_fid, direction.upper())
                e_idx = ef_pair_to_idx.get(ekey)
                if e_idx is None:
                    e_idx = len(ef_pair_to_idx)
                    ef_pair_to_idx[ekey] = e_idx
                b_rows.append(e_idx)
                b_cols.append(col_idx)
                b_vals.append(eff_amt / q_amt)
                continue

            if eff_amt <= 0.0:
                continue
            prov_dir = "Output" if direction == "Input" else "Input"
            cands = providers_s1.get((fid, loc_tag, prov_dir), [])
            if not cands:
                continue
            norm_amt = eff_amt / q_amt
            if len(cands) == 1:
                entries_by_col[col_idx][cands[0]] += norm_amt
            else:
                anchor = orig_loc if orig_loc else cons_loc
                tiered = [(p_idx, vmr.provider_geography_tier_rank(anchor, proc_locs[p_idx])) for p_idx in cands]
                best_t = min(t for _, t in tiered)
                selected = [p_idx for p_idx, t in tiered if t == best_t]
                w_sum = sum(proc_vols[p_idx] for p_idx in selected)
                if not math.isfinite(w_sum) or w_sum <= 0.0:
                    share = 1.0 / len(selected)
                    for p_idx in selected:
                        entries_by_col[col_idx][p_idx] += norm_amt * share
                else:
                    for p_idx in selected:
                        entries_by_col[col_idx][p_idx] += norm_amt * (proc_vols[p_idx] / w_sum)

    m_rows: list[int] = []
    m_cols: list[int] = []
    m_vals: list[float] = []
    for col_idx in range(n):
        col_map = entries_by_col.get(col_idx)
        diag_added = False
        if col_map:
            for row_idx, val in col_map.items():
                if row_idx == col_idx:
                    m_rows.append(col_idx)
                    m_cols.append(col_idx)
                    m_vals.append(1.0 - val)
                    diag_added = True
                elif val != 0.0:
                    m_rows.append(row_idx)
                    m_cols.append(col_idx)
                    m_vals.append(-val)
        if not diag_added:
            m_rows.append(col_idx)
            m_cols.append(col_idx)
            m_vals.append(1.0)

    mat_m = sparse.csc_matrix((m_vals, (m_rows, m_cols)), shape=(n, n))
    n_ef = len(ef_pair_to_idx)
    mat_b = sparse.csc_matrix((b_vals, (b_rows, b_cols)), shape=(n_ef, n))

    # Load platform EF 3.1 CFs for the remapped public UUIDs
    ef_uuid_set = {k[0] for k in ef_pair_to_idx}
    plat_cf: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    with gzip.open(PLATFORM_LCIA_DIR / "flow_factors.json.gz", "rt", encoding="utf-8") as fh:
        raw_ff = json.load(fh)
    for fkey_str, entry in raw_ff.items():
        if ":" not in fkey_str:
            continue
        fid_s, dir_s = fkey_str.rsplit(":", 1)
        fid_l = fid_s.strip().lower()
        if fid_l not in ef_uuid_set:
            continue
        dir_u = dir_s.strip().upper()
        for fac in d456.ensure_list(entry.get("factor")):
            mid = str(fac.get("key") or "").strip().lower()
            try:
                val = float(fac.get("value"))
            except (TypeError, ValueError):
                continue
            if mid and math.isfinite(val):
                plat_cf[mid][(fid_l, dir_u)] = val

    # Load benchmark
    bench_by_uuid: dict[str, dict[str, Any]] = {}
    with (WS_OUT / "benchmark-bafu2025-lcia.csv").open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            u = (row.get("process_uuid") or "").strip().lower()
            if u:
                bench_by_uuid[u] = row

    s2_solved = False
    s2_err = None
    s2_ef31: dict[str, Any] = {}
    s2_unit_scale_outliers: dict[str, Any] = {}
    s2_strat30: list[dict[str, Any]] = []

    try:
        lu_s1 = splu(mat_m)
        s2_solved = True
        print(f"[Sim-S2] Post-R13-A splu(I - A) SUCCEEDED! (n={n}, nnz={mat_m.nnz})", flush=True)
        cc_scores = None
        for mid, (short_name, bench_col) in d456.EF31_METHOD_TO_BENCH_COL.items():
            cf_dict = plat_cf.get(mid, {})
            if not cf_dict:
                continue
            c_vec = np.zeros(n_ef, dtype=np.float64)
            for ekey, e_idx in ef_pair_to_idx.items():
                if ekey in cf_dict:
                    c_vec[e_idx] = cf_dict[ekey]
            direct_imp = np.asarray(c_vec @ mat_b).ravel()
            total_imp = lu_s1.solve(direct_imp, trans="T")
            if short_name == "Climate change":
                cc_scores = total_imp

            ratios_unch: list[float] = []
            buckets = Counter()
            for idx, (pid, _, _, _) in enumerate(core_docs):
                brow = bench_by_uuid.get(pid)
                if not brow or str(brow.get("has_2025_to_2026_amount_or_unit_change", "")).lower() == "true":
                    continue
                try:
                    bval = float(brow[bench_col])
                except (KeyError, TypeError, ValueError):
                    continue
                if not math.isfinite(bval) or abs(bval) < 1e-18:
                    continue
                cval = float(total_imp[idx])
                r = cval / bval
                ratios_unch.append(r)
                if abs(cval) < 1e-18:
                    buckets["calc_zero"] += 1
                elif r < 0:
                    buckets["sign_flip"] += 1
                elif abs(r - 1.0) <= 0.05:
                    buckets["within_5pct"] += 1
                elif abs(r - 1.0) <= 0.10:
                    buckets["within_10pct"] += 1
                elif abs(r - 1.0) <= 0.25:
                    buckets["within_25pct"] += 1
                elif abs(r / 0.001 - 1.0) <= 0.10:
                    buckets["scale_0.001x"] += 1
                elif abs(r / 1000.0 - 1.0) <= 0.10:
                    buckets["scale_1000x"] += 1
                elif abs(r / (1.0 / 3.6) - 1.0) <= 0.10:
                    buckets["scale_1_div_3.6x_kWh_MJ"] += 1
                elif abs(r / 3.6 - 1.0) <= 0.10:
                    buckets["scale_3.6x"] += 1
                elif abs(r / 8760.0 - 1.0) <= 0.10:
                    buckets["scale_8760x_hr_a"] += 1
                else:
                    buckets["other_gt25pct"] += 1

            n_u = len(ratios_unch)
            w5 = buckets["within_5pct"]
            w10 = w5 + buckets["within_10pct"]
            w25 = w10 + buckets["within_25pct"]
            s2_ef31[short_name] = {
                "matched_unchanged": n_u,
                "within_5pct_pct": round(100.0 * w5 / max(n_u, 1), 2),
                "within_10pct_pct": round(100.0 * w10 / max(n_u, 1), 2),
                "within_25pct_pct": round(100.0 * w25 / max(n_u, 1), 2),
                "buckets": dict(buckets),
                "ratio_stats": d456.quantile_stats(ratios_unch),
            }

        # Check QRef unit-mismatch outliers on Climate change (especially tkm vs kg*km, kWh vs MJ, hr vs a)
        if cc_scores is not None:
            bench_cc_col = d456.EF31_METHOD_TO_BENCH_COL["6209b35f-9447-40b5-b68c-a1099e3674a0"][1]
            by_bench_unit: dict[str, list[float]] = defaultdict(list)
            for idx, (pid, _, _, _) in enumerate(core_docs):
                brow = bench_by_uuid.get(pid)
                if not brow or str(brow.get("has_2025_to_2026_amount_or_unit_change", "")).lower() == "true":
                    continue
                try:
                    bval = float(brow[bench_cc_col])
                except Exception:
                    continue
                if not math.isfinite(bval) or abs(bval) < 1e-18:
                    continue
                by_bench_unit[str(brow.get("Unit") or "")].append(float(cc_scores[idx]) / bval)
            s2_unit_scale_outliers = {
                u: {
                    "count": len(rs),
                    "median_ratio": round(float(np.median(rs)), 5),
                    "p25": round(float(np.percentile(rs, 25)), 5),
                    "p75": round(float(np.percentile(rs, 75)), 5),
                }
                for u, rs in sorted(by_bench_unit.items(), key=lambda x: -len(x[1]))[:15]
            }

            # Sample 30 representative processes across units/sectors
            strata = [
                ("electricity_CH", lambda i, b: "electricity" in d456.norm_str(proc_names[i]) and (proc_locs[i] or "").upper() == "CH", 4),
                ("electricity_non_CH", lambda i, b: "electricity" in d456.norm_str(proc_names[i]) and (proc_locs[i] or "").upper() in ("DE", "FR", "RER", "GLO"), 3),
                ("transport_tkm", lambda i, b: (b.get("Unit") or "") == "tkm", 4),
                ("metals", lambda i, b: any(k in d456.norm_str(proc_names[i]) for k in ("steel,", "aluminium,", "copper,")), 4),
                ("building", lambda i, b: any(k in d456.norm_str(proc_names[i]) for k in ("concrete,", "cement,")), 3),
                ("chemicals", lambda i, b: (b.get("Category") or "").lower() in ("chemicals", "plastics"), 3),
                ("agriculture", lambda i, b: (b.get("Category") or "").lower() in ("agricultural", "food", "biomass"), 3),
                ("waste", lambda i, b: "disposal," in d456.norm_str(proc_names[i]), 3),
                ("time_hr_or_a", lambda i, b: (b.get("Unit") or "") in ("hr", "a"), 3),
            ]
            seen: set[int] = set()
            for st_name, pred, quota in strata:
                picked = 0
                for idx, (pid, _, _, _) in enumerate(core_docs):
                    if idx in seen:
                        continue
                    brow = bench_by_uuid.get(pid)
                    if not brow:
                        continue
                    try:
                        bv = float(brow[bench_cc_col])
                        if not math.isfinite(bv) or abs(bv) < 1e-12:
                            continue
                    except Exception:
                        continue
                    if pred(idx, brow):
                        cv = float(cc_scores[idx])
                        s2_strat30.append(
                            {
                                "stratum": st_name,
                                "process_id": pid,
                                "name": proc_names[idx],
                                "location": proc_locs[idx],
                                "bench_unit": brow.get("Unit"),
                                "db_qref_unit": qref_s1[idx][4] if qref_s1[idx] else "",
                                "db_qref_amt": qref_s1[idx][3] if qref_s1[idx] else None,
                                "bench_cc_kg_co2eq": round(bv, 6),
                                "sim_s2_cc_kg_co2eq": round(cv, 6),
                                "sim_s2_ratio": round(cv / bv, 4),
                                "sim_s2_pct_diff": round((cv / bv - 1.0) * 100.0, 2),
                            }
                        )
                        seen.add(idx)
                        picked += 1
                        if picked >= quota:
                            break
    except Exception as exc:
        s2_err = str(exc)
        print(f"[Sim-S2] Post-R13-A splu FAILED: {exc}", flush=True)

    out = {
        "schema_version": "bafu.fusion_d6_counterfactual_and_units.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "post_0725_unit_scale_audit": unit_audit,
        "sim_s1_post_r13a_matrix_readiness": {
            "status": vmr_s1["status"],
            "blocking_count": vmr_s1["blocking_count"],
            "advisory_count": vmr_s1["advisory_count"],
            "metrics": vmr_s1["metrics"],
            "solve": vmr_s1["solve"],
            "blockers": vmr_s1["blockers"],
            "advisories": vmr_s1["advisories"],
        },
        "sim_s2_post_r13a_plus_t4_lcia": {
            "splu_solved": s2_solved,
            "splu_error": s2_err,
            "ef_remapped_high_only_flows": len(ef_remap_high_only),
            "ef_remapped_high_plus_med_flows": len(ef_remap_high_med),
            "ef_remapped_exchange_instances": ef_remapped_inst,
            "ef_unmapped_exchange_instances": ef_unmapped_inst,
            "ef31_summary": s2_ef31,
            "cc_ratio_by_benchmark_unit": s2_unit_scale_outliers,
            "stratified_30_counterfactual": s2_strat30,
        },
    }
    (WS_OUT / "d6_counterfactual_and_units.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if s2_strat30:
        with (WS_OUT / "d6_counterfactual_stratified_30.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(s2_strat30[0].keys()))
            w.writeheader()
            w.writerows(s2_strat30)

    print(
        f"[Sim-S2] Done in {time.monotonic() - t0:.1f}s | "
        f"S1 blockers={vmr_s1['blocking_count']} (vs live 3) | "
        f"S2 CC ratio_by_unit={json.dumps(s2_unit_scale_outliers, ensure_ascii=False)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
