#!/usr/bin/env python3
"""P2 Analysis for Dimensions D4 (Technosphere Matrix & R13 Geography Collapse),
D5 (LCIA Characterization Coverage), and D6 (End-to-End Cradle-to-Gate LCIA
Numerical Validation against Official BAFU 2025 V2 LCIA Benchmark).

Strictly offline and read-only over frozen P1 snapshots.
Reuses tiangong-lca-data-console's validate_matrix_readiness.py at runtime
(worker split_by_process_volume + provider_geography_tier_rank semantics).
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
import re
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
COMPARE_DIR = FOUNDRY_ROOT / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)
PLATFORM_LCIA_DIR = WS_ROOT / "platform/public/lciamethods"
BAFU_USER_ID = "dab05739-1a42-421b-8170-3b77146d1d64"

contracts_dir = str(CONSOLE_ROOT / "workflows/database-change/contracts")
if contracts_dir not in sys.path:
    sys.path.insert(0, contracts_dir)

import validate_matrix_readiness as vmr  # type: ignore[import-not-found]

# Canonical EF 3.1 Method UUID -> BAFU 2025 Official XLSX Benchmark Column
EF31_METHOD_TO_BENCH_COL: dict[str, tuple[str, str]] = {
    "6209b35f-9447-40b5-b68c-a1099e3674a0": (
        "Climate change",
        "EF 3.1 | Climate change [kg CO2 eq]",
    ),
    "b5c611c6-def3-11e6-bf01-fe55135034f3": (
        "Acidification",
        "EF 3.1 | Acidification [mol H+ eq]",
    ),
    "05316e7a-b254-4bea-9cf0-6bf33eb5c630": (
        "Ecotoxicity freshwater",
        "EF 3.1 | Ecotoxicity freshwater [CTUe]",
    ),
    "b53ec18f-7377-4ad3-86eb-cc3f4f276b2b": (
        "Eutrophication freshwater",
        "EF 3.1 | Eutrophication freshwater [kg P eq]",
    ),
    "b5c619fa-def3-11e6-bf01-fe55135034f3": (
        "Eutrophication marine",
        "EF 3.1 | Eutrophication marine [kg N eq]",
    ),
    "b5c614d2-def3-11e6-bf01-fe55135034f3": (
        "Eutrophication terrestrial",
        "EF 3.1 | Eutrophication terrestrial [mol N eq]",
    ),
    "2299222a-bbd8-474f-9d4f-4dd1f18aea7c": (
        "Human toxicity cancer",
        "EF 3.1 | Human toxicity cancer [ CTUh ]",
    ),
    "7cfdcfcf-b222-4b26-888a-a55f9fbf7ac8": (
        "Human toxicity non-cancer",
        "EF 3.1 | Human toxicity non-cancer [CTUh]",
    ),
    "b5c632be-def3-11e6-bf01-fe55135034f3": (
        "Ionising radiation",
        "EF 3.1 | Ionising radiation (human health) [kBq U235 eq]",
    ),
    "b2ad6890-c78d-11e6-9d9d-cec0c932ce01": (
        "Land use",
        "EF 3.1 | Land use [dimensionless (pt)]",
    ),
    "b5c629d6-def3-11e6-bf01-fe55135034f3": (
        "Ozone depletion",
        "EF 3.1 | Ozone depletion [kg CFC11 eq]",
    ),
    "b5c602c6-def3-11e6-bf01-fe55135034f3": (
        "Particulate matter",
        "EF 3.1 | Particulate matter [disease incidence]",
    ),
    "b5c610fe-def3-11e6-bf01-fe55135034f3": (
        "Photochemical ozone formation",
        "EF 3.1 | Photochemical ozone formation (human health) [kg NMVOC eq]",
    ),
    "b2ad6110-c78d-11e6-9d9d-cec0c932ce01": (
        "Resource use fossils",
        "EF 3.1 | Resource use fossils [MJ (net calorific)]",
    ),
    "b2ad6494-c78d-11e6-9d9d-cec0c932ce01": (
        "Resource use minerals and metals",
        "EF 3.1 | Resource use minerals and metals [kg Sb eq]",
    ),
    "b2ad66ce-c78d-11e6-9d9d-cec0c932ce01": (
        "Water use",
        "EF 3.1 | Water use [m3 world eq]",
    ),
}

GEO_TIER_NAMES = {
    0: "LocalSubnational",
    1: "SameCountry",
    2: "SameRegion",
    3: "Global",
    4: "Other",
}


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def lang_en(val: Any) -> str:
    fallback = ""
    for item in ensure_list(val):
        if isinstance(item, dict):
            lg = str(item.get("@xml:lang") or "").strip().lower()
            txt = str(item.get("#text") or "").strip()
            if lg == "en" and txt:
                return txt
            if txt and not fallback:
                fallback = txt
        elif isinstance(item, str) and item.strip() and not fallback:
            fallback = item.strip()
    return fallback


def norm_str(s: Any) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def extract_compartment(cls_info: Any) -> str:
    if not isinstance(cls_info, dict):
        return ""
    for block in ensure_list(cls_info.get("common:elementaryFlowCategorization")):
        if isinstance(block, dict):
            items = sorted(
                [c for c in ensure_list(block.get("common:category")) if isinstance(c, dict)],
                key=lambda x: int(x.get("@level") or 0),
            )
            cats = [str(c.get("#text") or "").strip() for c in items if c.get("#text")]
            if cats:
                return " / ".join(cats)
    return ""


def load_flow_catalog() -> dict[str, dict[str, Any]]:
    """Index BAFU + non-BAFU referenced flows: type, owner, name, CAS, compartment, ref_fp_id."""
    flows: dict[str, dict[str, Any]] = {}
    for fname, default_owner in (
        ("bafu_flows.jsonl.gz", "bafu_private"),
        ("non_bafu_referenced_flows.jsonl.gz", "public_or_other"),
    ):
        p = SNAP_DIR / fname
        if not p.is_file():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                fid = rec["id"].lower()
                fds = (rec.get("json_ordered") or {}).get("flowDataSet") or {}
                fi = fds.get("flowInformation") or {}
                dsi = fi.get("dataSetInformation") or {}
                ft = (
                    ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get(
                        "typeOfDataSet"
                    )
                    or "Unknown"
                )
                uid_owner = str(rec.get("user_id") or "").lower()
                st = rec.get("state_code")
                if uid_owner == BAFU_USER_ID:
                    owner_cat = "bafu_private" if st == 0 else f"bafu_st{st}"
                elif st == 100:
                    owner_cat = "public_st100"
                else:
                    owner_cat = f"other_st{st}"

                q_iid = str(
                    (fi.get("quantitativeReference") or {}).get("referenceToReferenceFlowProperty")
                    or ""
                ).strip()
                ref_fp_id = ""
                for fp in ensure_list((fds.get("flowProperties") or {}).get("flowProperty")):
                    if isinstance(fp, dict) and str(fp.get("@dataSetInternalID") or "").strip() == q_iid:
                        ref_fp_id = str(
                            (fp.get("referenceToFlowPropertyDataSet") or {}).get("@refObjectId")
                            or ""
                        ).strip().lower()
                        break

                entry = {
                    "id": fid,
                    "version": str(rec.get("version") or "").strip(),
                    "state_code": st,
                    "owner_cat": owner_cat,
                    "flow_type": ft,
                    "base_name": lang_en((dsi.get("name") or {}).get("baseName")),
                    "cas_number": str(dsi.get("CASNumber") or "").strip(),
                    "compartment": extract_compartment(dsi.get("classificationInformation")),
                    "ref_fp_id": ref_fp_id,
                }
                # Prefer st=100 if duplicate UUID across files, else BAFU
                if fid not in flows or (
                    flows[fid]["state_code"] != 100 and entry["state_code"] == 100
                ):
                    flows[fid] = entry
    return flows


def load_fp_to_ref_unit() -> dict[str, str]:
    """Map flowproperty UUID -> reference unit name (e.g. kg, kWh, MJ, m3, Item(s))."""
    ug_ref_unit: dict[str, str] = {}
    fp_to_ug: dict[str, str] = {}

    pub_fp_ug_path = SNAP_DIR / "public_canonical_fp_ug.json"
    if pub_fp_ug_path.is_file():
        pub = json.loads(pub_fp_ug_path.read_text(encoding="utf-8"))
        for ug in pub.get("unitgroups", []):
            ref_iid = str(ug.get("ref_unit_iid") or "").strip()
            for u in ensure_list(ug.get("units")):
                if isinstance(u, dict) and str(u.get("@dataSetInternalID") or "").strip() == ref_iid:
                    ug_ref_unit[ug["id"].lower()] = str(u.get("name") or "").strip()
                    break
        for fp in pub.get("flowproperties", []):
            if fp.get("ug_id"):
                fp_to_ug[fp["id"].lower()] = fp["ug_id"].lower()

    for fname in ("bafu_unitgroups.jsonl.gz", "non_bafu_referenced_unitgroups.jsonl.gz"):
        p = SNAP_DIR / fname
        if not p.is_file():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                ugds = (rec.get("json_ordered") or {}).get("unitGroupDataSet") or {}
                ref_iid = str(
                    ((ugds.get("unitGroupInformation") or {}).get("quantitativeReference") or {}).get(
                        "referenceToReferenceUnit"
                    )
                    or ""
                ).strip()
                for u in ensure_list((ugds.get("units") or {}).get("unit")):
                    if isinstance(u, dict) and str(u.get("@dataSetInternalID") or "").strip() == ref_iid:
                        ug_ref_unit[rec["id"].lower()] = str(u.get("name") or "").strip()
                        break

    for fname in ("bafu_flowproperties.jsonl.gz", "non_bafu_referenced_flowproperties.jsonl.gz"):
        p = SNAP_DIR / fname
        if not p.is_file():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                fpds = (rec.get("json_ordered") or {}).get("flowPropertyDataSet") or {}
                ug_id = str(
                    (
                        (
                            (fpds.get("flowPropertiesInformation") or {}).get("quantitativeReference")
                            or {}
                        ).get("referenceToReferenceUnitGroup")
                        or {}
                    ).get("@refObjectId")
                    or ""
                ).strip().lower()
                if ug_id:
                    fp_to_ug[rec["id"].lower()] = ug_id

    return {fp_id: ug_ref_unit.get(ug_id, "") for fp_id, ug_id in fp_to_ug.items()}


def load_source_2026_index() -> dict[str, dict[str, Any]]:
    """Load source 2026-v1 XML index keyed by process_uuid."""
    out: dict[str, dict[str, Any]] = {}
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            obj = json.loads(line)
            out[obj["process_uuid"].lower()] = obj
    return out


def load_crosswalk_collapsed_targets() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load many-to-one targets from 2026-07-15 flow-crosswalk/crosswalk.csv.

    Returns:
      all_m2o: new_flow_uuid -> metadata (768 targets)
      geo_collapsed: subset where incoming source flows span >= 2 distinct geographies (767 targets)
    """
    all_m2o: dict[str, dict[str, Any]] = {}
    cw_path = COMPARE_DIR / "flow-crosswalk/crosswalk.csv"
    if not cw_path.is_file():
        return all_m2o, {}

    with cw_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if (row.get("relation") or "").strip() != "many-to-one":
                continue
            nf = (row.get("new_flow_uuid") or "").strip().lower()
            of = (row.get("old_flow_uuid") or "").strip().lower()
            if not nf:
                continue
            entry = all_m2o.setdefault(
                nf,
                {
                    "new_flow_uuid": nf,
                    "new_name": (row.get("new_name") or "").strip(),
                    "new_flow_type": (row.get("new_flow_type") or "").strip(),
                    "new_unit": (row.get("new_unit") or "").strip(),
                    "old_flows": [],
                    "incoming_geos": set(),
                    "removed_suffixes": set(),
                    "aligned_occurrences": 0,
                },
            )
            entry["old_flows"].append(of)
            entry["aligned_occurrences"] += int(row.get("aligned_occurrences") or 0)
            for col in ("old_source_exchange_locations", "old_terminal_name_suffix", "removed_location_suffixes"):
                val = (row.get(col) or "").strip()
                if val:
                    for tok in re.split(r"[|;,]+", val):
                        t = tok.strip().upper()
                        if t:
                            if col == "removed_location_suffixes":
                                entry["removed_suffixes"].add(t)
                            else:
                                entry["incoming_geos"].add(t)

    geo_collapsed = {
        nf: {
            **v,
            "old_flow_count": len(v["old_flows"]),
            "incoming_geos": sorted(v["incoming_geos"]),
            "removed_suffixes": sorted(v["removed_suffixes"]),
        }
        for nf, v in all_m2o.items()
        if len(v["incoming_geos"]) >= 2 or len(v["removed_suffixes"]) >= 2
    }
    all_m2o_clean = {
        nf: {
            **v,
            "old_flow_count": len(v["old_flows"]),
            "incoming_geos": sorted(v["incoming_geos"]),
            "removed_suffixes": sorted(v["removed_suffixes"]),
        }
        for nf, v in all_m2o.items()
    }
    return all_m2o_clean, geo_collapsed


def load_public_st100_qref_providers() -> tuple[
    dict[tuple[str, str, str], list[dict[str, Any]]],
    dict[tuple[str, str], list[dict[str, Any]]],
]:
    """Load public st=100 process QRef index into provider maps.

    Returns:
      by_exact: (flow_id, flow_ver, qref_dir) -> list of provider summaries
      by_flow_dir: (flow_id, qref_dir) -> list of provider summaries (version-agnostic check)
    """
    by_exact: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    by_flow_dir: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    p = SNAP_DIR / "public_st100_processes_qref.jsonl.gz"
    if not p.is_file():
        return by_exact, by_flow_dir
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            for qex in ensure_list(rec.get("qref_exchanges")):
                if not isinstance(qex, dict):
                    continue
                fid = str(qex.get("flow_id") or "").strip().lower()
                fver = vmr._normalize_ref_version(str(qex.get("flow_ver") or ""))
                qdir = str(qex.get("dir") or "").strip()
                if not fid or qdir not in ("Input", "Output"):
                    continue
                info = {
                    "process_id": rec["id"].lower(),
                    "version": rec["version"],
                    "location": rec.get("location"),
                    "base_name": lang_en(rec.get("base_name")),
                }
                by_exact[(fid, fver, qdir)].append(info)
                by_flow_dir[(fid, qdir)].append(info)
    return by_exact, by_flow_dir


def match_source_exchange_location(
    db_ex: dict[str, Any],
    flow_base_name: str,
    src_proc: dict[str, Any] | None,
    used_ordinals: set[int],
) -> tuple[str | None, str]:
    """Align a DB exchange to its original BAFU 2026 EcoSpold1 exchange to recover orig location.

    Returns (orig_location_upper_or_None, match_method).
    """
    if not src_proc:
        return None, "no_src_proc"
    src_exs = src_proc.get("exchanges") or []
    db_dir = str(db_ex.get("exchangeDirection") or "").strip()
    db_amt = vmr._effective_exchange_amount(db_ex)
    db_name_n = norm_str(flow_base_name)

    # Pass 1: exact (direction, normalized name, close amount)
    candidates: list[tuple[float, int, dict[str, Any]]] = []
    for sx in src_exs:
        ord_i = int(sx.get("ordinal", -1))
        if ord_i in used_ordinals:
            continue
        if sx.get("direction") != db_dir:
            continue
        sx_name_n = norm_str(sx.get("name"))
        if sx_name_n != db_name_n:
            continue
        try:
            s_amt = float(sx.get("mean_value"))
        except (TypeError, ValueError):
            s_amt = None
        if db_amt is not None and s_amt is not None:
            denom = max(abs(s_amt), abs(db_amt), 1e-30)
            rel_err = abs(db_amt - s_amt) / denom
        else:
            rel_err = 1.0
        candidates.append((rel_err, ord_i, sx))

    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1]))
        rel_err, ord_i, sx = candidates[0]
        if rel_err <= 1e-4 or len(candidates) == 1:
            used_ordinals.add(ord_i)
            loc = str(sx.get("location") or "").strip().upper() or None
            return loc, "exact_name_amount" if rel_err <= 1e-4 else "exact_name_unique"
        # Even if amount changed (e.g. a->hr), still best match
        used_ordinals.add(ord_i)
        loc = str(sx.get("location") or "").strip().upper() or None
        return loc, "exact_name_closest_amt"

    # Pass 2: prefix / substring match if name had suffix/normalization difference
    if db_name_n:
        for sx in src_exs:
            ord_i = int(sx.get("ordinal", -1))
            if ord_i in used_ordinals or sx.get("direction") != db_dir:
                continue
            sx_name_n = norm_str(sx.get("name"))
            if sx_name_n and (sx_name_n.startswith(db_name_n) or db_name_n.startswith(sx_name_n)):
                used_ordinals.add(ord_i)
                loc = str(sx.get("location") or "").strip().upper() or None
                return loc, "prefix_name"

    return None, "unmatched"


def quantile_stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    arr = np.array(values, dtype=np.float64)
    return {
        "count": int(len(arr)),
        "min": float(np.min(arr)),
        "p05": float(np.percentile(arr, 5)),
        "p10": float(np.percentile(arr, 10)),
        "p25": float(np.percentile(arr, 25)),
        "median": float(np.percentile(arr, 50)),
        "p75": float(np.percentile(arr, 75)),
        "p90": float(np.percentile(arr, 90)),
        "p95": float(np.percentile(arr, 95)),
        "max": float(np.max(arr)),
    }


def main() -> int:
    t0 = time.monotonic()
    print("[D4/D5/D6] Loading flow catalog, FP/UG units, source 2026 index, crosswalk, public QRef...", flush=True)
    flows_cat = load_flow_catalog()
    fp_units = load_fp_to_ref_unit()
    src_2026 = load_source_2026_index()
    all_m2o, geo_collapsed = load_crosswalk_collapsed_targets()
    pub_prov_exact, pub_prov_flow_dir = load_public_st100_qref_providers()

    print(
        f"[D4/D5/D6] Loaded {len(flows_cat)} flows, {len(src_2026)} source_2026 processes, "
        f"{len(geo_collapsed)}/{len(all_m2o)} geo-collapsed targets, "
        f"{len(pub_prov_exact)} public st=100 provider keys",
        flush=True,
    )

    # Load all BAFU processes once
    core_records: list[vmr.ProcessRecord] = []
    all_records: list[vmr.ProcessRecord] = []
    extra_records: list[vmr.ProcessRecord] = []

    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            pr = vmr.ProcessRecord(
                process_id=rec["id"].lower(),
                version=str(rec["version"]).strip(),
                user_id=str(rec.get("user_id") or "").lower(),
                doc=rec["json_ordered"],
            )
            all_records.append(pr)
            if pr.process_id in src_2026:
                core_records.append(pr)
            else:
                extra_records.append(pr)

    core_records.sort(key=lambda r: (r.process_id, r.version))
    all_records.sort(key=lambda r: (r.process_id, r.version))
    print(
        f"[D4] Processes loaded: core_2026={len(core_records)}, extra_non_source={len(extra_records)}, "
        f"all={len(all_records)}",
        flush=True,
    )

    # =========================================================================
    # D4.1: Console validate_matrix_readiness on BAFU-only core (11,947) & all (11,954)
    # =========================================================================
    print("[D4] Running validate_matrix_readiness.evaluate_process_matrix on BAFU core (11,947)...", flush=True)
    t_mat = time.monotonic()
    vmr_core = vmr.evaluate_process_matrix(
        core_records,
        check_solve=True,
        solve_limit=200,
        full_solve=False,
    )
    print(
        f"[D4] Core matrix readiness done in {time.monotonic() - t_mat:.1f}s: "
        f"status={vmr_core.get('status')}, blockers={vmr_core.get('blocking_count')}, "
        f"advisories={vmr_core.get('advisory_count')}, solve={vmr_core.get('solve', {}).get('status')}",
        flush=True,
    )

    print("[D4] Running validate_matrix_readiness.evaluate_process_matrix on BAFU all (11,954)...", flush=True)
    vmr_all = vmr.evaluate_process_matrix(
        all_records,
        check_solve=True,
        solve_limit=64,
        full_solve=False,
    )
    print(
        f"[D4] All-11954 matrix readiness: status={vmr_all.get('status')}, "
        f"blockers={vmr_all.get('blocking_count')}, "
        f"solve={vmr_all.get('solve', {}).get('status')}",
        flush=True,
    )

    # =========================================================================
    # D4.2 + D4.3 + D5 + D6 Matrix Assembly (Single pass over 11,947 core processes)
    # =========================================================================
    n = len(core_records)
    proc_names: list[str] = []
    proc_locs: list[str | None] = []
    proc_vols: list[float] = []
    proc_qref_flow: list[tuple[str, str, str, float, str] | None] = []  # (fid, fver, qdir, qamt, unit)
    proc_parsed_ex: list[list[tuple[dict[str, Any], vmr.ParsedExchangeRow]]] = []

    bafu_providers_exact: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    bafu_providers_flow_dir: dict[tuple[str, str], list[int]] = defaultdict(list)

    for idx, rec in enumerate(core_records):
        doc = rec.doc
        proc_names.append(vmr._extract_process_name(doc))
        proc_locs.append(vmr._extract_process_location(doc))
        vol = vmr.parse_annual_supply_or_production_volume(doc)
        proc_vols.append(vol if (vol is not None and vol > 0.0) else 1.0)

        pds = doc.get("processDataSet") or {}
        pi = pds.get("processInformation") or {}
        qref_obj = pi.get("quantitativeReference") or {}
        raw_qref = qref_obj.get("referenceToReferenceFlow")
        if isinstance(raw_qref, list):
            q_iid = str(raw_qref[0]).strip() if raw_qref else ""
        elif raw_qref is not None:
            q_iid = str(raw_qref).strip()
        else:
            q_iid = ""

        ex_list = [e for e in ensure_list((pds.get("exchanges") or {}).get("exchange")) if isinstance(e, dict)]
        q_entry: tuple[str, str, str, float, str] | None = None
        parsed_rows: list[tuple[dict[str, Any], vmr.ParsedExchangeRow]] = []
        for ex in ex_list:
            iid = str(ex.get("@dataSetInternalID") or "").strip()
            direction = str(ex.get("exchangeDirection") or "").strip()
            ref = ex.get("referenceToFlowDataSet")
            if not isinstance(ref, dict):
                continue
            fid = str(ref.get("@refObjectId") or "").strip().lower()
            fver = vmr._normalize_ref_version(str(ref.get("@version") or ""))
            amt = vmr._effective_exchange_amount(ex)
            ex_loc = ex.get("location")
            ex_loc_str = ex_loc.strip() if isinstance(ex_loc, str) and ex_loc.strip() else None

            if iid and iid == q_iid:
                if fid and direction in ("Input", "Output") and amt is not None and amt > 0.0:
                    finfo = flows_cat.get(fid) or {}
                    qunit = fp_units.get(finfo.get("ref_fp_id", ""), "")
                    q_entry = (fid, fver, direction, amt, qunit)
                continue

            if fid and direction in ("Input", "Output") and amt is not None:
                alloc = vmr._parse_allocation_factor_for_qref(ex, q_iid) if q_iid else 1.0
                eff_amt = amt * alloc
                parsed_rows.append(
                    (
                        ex,
                        vmr.ParsedExchangeRow(
                            iid=iid,
                            direction=direction,
                            flow_id=fid,
                            flow_version=fver,
                            amount=eff_amt,
                            location=ex_loc_str,
                        ),
                    )
                )

        proc_qref_flow.append(q_entry)
        proc_parsed_ex.append(parsed_rows)
        if q_entry is not None:
            q_fid, q_fver, q_dir, _, _ = q_entry
            bafu_providers_exact[(q_fid, q_fver, q_dir)].append(idx)
            bafu_providers_flow_dir[(q_fid, q_dir)].append(idx)

    # Now scan all non-QRef exchanges for:
    # - D4 provider coverage (BAFU-only vs BAFU+Public st=100)
    # - D4 R13 Geography Collapse audit (exact worker routing + source 2026 orig_loc comparison)
    # - D5 elementary flow inventory
    # - D6 sparse matrix A (I - A) and elementary matrix B
    tech_cov_bafu = Counter()
    tech_cov_union = Counter()
    tech_cov_version_mismatch_only = 0
    cutoff_flows_bafu: Counter[tuple[str, str, str]] = Counter()
    cutoff_resolved_by_public: Counter[tuple[str, str, str]] = Counter()
    cross_db_collision_flows: dict[str, dict[str, Any]] = {}
    proc_cutoff_count: list[int] = [0] * n
    proc_r13_affected_ex_count: list[int] = [0] * n
    proc_r13_misrouted_ex_count: list[int] = [0] * n
    proc_r13_split_ex_count: list[int] = [0] * n

    # R13 audit accumulators
    r13 = {
        "collapsed_target_flows_total_in_crosswalk": len(geo_collapsed),
        "collapsed_target_flows_referenced_in_live_db": set(),
        "collapsed_target_flows_with_multi_bafu_providers": set(),
        "exchanges_referencing_collapsed_flows": 0,
        "processes_referencing_collapsed_flows": set(),
        "live_ex_location_present": 0,
        "live_ex_location_missing": 0,
        "src2026_align_status": Counter(),
        "live_ex_loc_vs_src_orig_loc": Counter(),
        "when_ex_loc_missing_consumer_loc_vs_orig_loc": Counter(),
        "live_worker_routing_selected_count_dist": Counter(),
        "live_worker_routing_best_tier_dist": Counter(),
        "live_routing_exact_match_orig_loc": 0,
        "live_routing_wrong_geo_or_diluted": 0,
        "hypothetical_option_b_with_orig_ex_loc_selected_count_dist": Counter(),
        "hypothetical_option_b_best_tier_dist": Counter(),
        "hypothetical_option_b_still_ambiguous_or_wrong_geo": 0,
        "hypothetical_option_b_exact_1to1_same_geo": 0,
        "option_b_ambiguity_reasons": Counter(),
        "provider_same_flow_same_loc_collision_groups": 0,
        "examples_silent_cross_border_misroute": [],
        "examples_option_b_still_non_equivalent": [],
    }

    # Check how many collapsed flows have multiple BAFU providers sharing identical (flow, provider.location)
    collapsed_same_loc_groups: list[dict[str, Any]] = []
    for fid in geo_collapsed:
        for qdir in ("Output", "Input"):
            p_idxs = bafu_providers_flow_dir.get((fid, qdir), [])
            if len(p_idxs) >= 2:
                r13["collapsed_target_flows_with_multi_bafu_providers"].add(fid)
            loc_groups: dict[str, list[int]] = defaultdict(list)
            for pi in p_idxs:
                loc_groups[str(proc_locs[pi] or "<NULL>").upper()].append(pi)
            for loc_k, members in loc_groups.items():
                if len(members) >= 2:
                    r13["provider_same_flow_same_loc_collision_groups"] += 1
                    if len(collapsed_same_loc_groups) < 30:
                        collapsed_same_loc_groups.append(
                            {
                                "flow_id": fid,
                                "flow_name": geo_collapsed[fid]["new_name"],
                                "provider_location": loc_k,
                                "provider_count": len(members),
                                "provider_samples": [
                                    {
                                        "id": core_records[m].process_id,
                                        "name": proc_names[m],
                                    }
                                    for m in members[:5]
                                ],
                            }
                        )

    # Sparse matrix A entries & Elementary flow tracking
    entries_by_col: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    ef_pair_counts: Counter[tuple[str, str]] = Counter()  # (flow_id, DIR_UPPER) -> exchange instances
    ef_pair_to_idx: dict[tuple[str, str], int] = {}
    b_rows: list[int] = []
    b_cols: list[int] = []
    b_vals: list[float] = []
    negative_tech_exchanges = 0
    negative_ef_exchanges = 0
    zero_exchanges = 0

    for col_idx in range(n):
        q_entry = proc_qref_flow[col_idx]
        if q_entry is None:
            continue
        _, _, _, q_amt, _ = q_entry
        pid = core_records[col_idx].process_id
        src_proc = src_2026.get(pid)
        used_src_ords: set[int] = set()
        cons_loc = proc_locs[col_idx]
        cons_loc_u = cons_loc.strip().upper() if isinstance(cons_loc, str) and cons_loc.strip() else None

        for raw_ex, pex in proc_parsed_ex[col_idx]:
            if pex.amount == 0.0:
                zero_exchanges += 1
                continue
            finfo = flows_cat.get(pex.flow_id) or {}
            ft = finfo.get("flow_type", "Unknown")

            if ft == "Elementary flow":
                if pex.amount < 0.0:
                    negative_ef_exchanges += 1
                ekey = (pex.flow_id, pex.direction.upper())
                ef_pair_counts[ekey] += 1
                e_idx = ef_pair_to_idx.get(ekey)
                if e_idx is None:
                    e_idx = len(ef_pair_to_idx)
                    ef_pair_to_idx[ekey] = e_idx
                b_rows.append(e_idx)
                b_cols.append(col_idx)
                b_vals.append(pex.amount / q_amt)
                continue

            # Technosphere exchange (Product / Waste / Other non-Elementary)
            if pex.amount < 0.0:
                negative_tech_exchanges += 1
            prov_dir = "Output" if pex.direction == "Input" else "Input"
            bafu_cands = bafu_providers_exact.get((pex.flow_id, pex.flow_version, prov_dir), [])
            pub_cands = pub_prov_exact.get((pex.flow_id, pex.flow_version, prov_dir), [])

            if not bafu_cands and bafu_providers_flow_dir.get((pex.flow_id, prov_dir)):
                tech_cov_version_mismatch_only += 1

            n_bafu = len(bafu_cands)
            n_union = n_bafu + len(pub_cands)
            tech_cov_bafu["0" if n_bafu == 0 else ("1" if n_bafu == 1 else "2+")] += 1
            tech_cov_union["0" if n_union == 0 else ("1" if n_union == 1 else "2+")] += 1

            if n_bafu == 0:
                proc_cutoff_count[col_idx] += 1
                ckey = (pex.flow_id, pex.flow_version, prov_dir)
                cutoff_flows_bafu[ckey] += 1
                if pub_cands:
                    cutoff_resolved_by_public[ckey] += 1
            elif pub_cands:
                if pex.flow_id not in cross_db_collision_flows:
                    cross_db_collision_flows[pex.flow_id] = {
                        "flow_id": pex.flow_id,
                        "flow_name": finfo.get("base_name", ""),
                        "flow_type": ft,
                        "owner_cat": finfo.get("owner_cat", ""),
                        "bafu_providers": n_bafu,
                        "public_st100_providers": len(pub_cands),
                        "exchange_occurrences": 0,
                    }
                cross_db_collision_flows[pex.flow_id]["exchange_occurrences"] += 1

            # Assemble matrix A (exact worker semantics: only positive technosphere amounts enter A,
            # matching validate_matrix_readiness.py line 577; also check negative tech count separately)
            if bafu_cands and pex.amount > 0.0:
                norm_amt = pex.amount / q_amt
                if len(bafu_cands) == 1:
                    entries_by_col[col_idx][bafu_cands[0]] += norm_amt
                else:
                    anchor = pex.location if pex.location is not None else cons_loc
                    tiered = [
                        (p_idx, vmr.provider_geography_tier_rank(anchor, proc_locs[p_idx]))
                        for p_idx in bafu_cands
                    ]
                    best_tier = min(t for _, t in tiered)
                    selected = [p_idx for p_idx, t in tiered if t == best_tier]
                    w_sum = sum(proc_vols[p_idx] for p_idx in selected)
                    if not math.isfinite(w_sum) or w_sum <= 0.0:
                        share = 1.0 / len(selected)
                        for p_idx in selected:
                            entries_by_col[col_idx][p_idx] += norm_amt * share
                    else:
                        for p_idx in selected:
                            entries_by_col[col_idx][p_idx] += norm_amt * (proc_vols[p_idx] / w_sum)

            # Deep R13 Geography Collapse Audit on exchanges referencing any of the 767 collapsed targets
            if pex.flow_id in geo_collapsed:
                r13["collapsed_target_flows_referenced_in_live_db"].add(pex.flow_id)
                r13["exchanges_referencing_collapsed_flows"] += 1
                r13["processes_referencing_collapsed_flows"].add(pid)
                proc_r13_affected_ex_count[col_idx] += 1

                if pex.location:
                    r13["live_ex_location_present"] += 1
                else:
                    r13["live_ex_location_missing"] += 1

                orig_loc, align_m = match_source_exchange_location(
                    raw_ex, finfo.get("base_name", ""), src_proc, used_src_ords
                )
                r13["src2026_align_status"][align_m] += 1

                live_ex_u = pex.location.upper() if pex.location else None
                if live_ex_u is None:
                    r13["live_ex_loc_vs_src_orig_loc"]["live_missing"] += 1
                    if orig_loc is None:
                        r13["when_ex_loc_missing_consumer_loc_vs_orig_loc"]["orig_loc_unknown"] += 1
                    elif cons_loc_u == orig_loc:
                        r13["when_ex_loc_missing_consumer_loc_vs_orig_loc"]["consumer_equals_orig"] += 1
                    else:
                        r13["when_ex_loc_missing_consumer_loc_vs_orig_loc"]["consumer_DIFFERS_from_orig"] += 1
                else:
                    if orig_loc is None:
                        r13["live_ex_loc_vs_src_orig_loc"]["live_present_orig_unknown"] += 1
                    elif live_ex_u == orig_loc:
                        r13["live_ex_loc_vs_src_orig_loc"]["live_matches_orig"] += 1
                    else:
                        r13["live_ex_loc_vs_src_orig_loc"]["live_DIFFERS_from_orig"] += 1

                # Simulate LIVE worker routing on bafu_cands
                if bafu_cands:
                    anchor_live = pex.location if pex.location is not None else cons_loc
                    tiered_live = [
                        (p_idx, vmr.provider_geography_tier_rank(anchor_live, proc_locs[p_idx]))
                        for p_idx in bafu_cands
                    ]
                    best_t_live = min(t for _, t in tiered_live)
                    sel_live = [p_idx for p_idx, t in tiered_live if t == best_t_live]
                    sel_live_locs = sorted({str(proc_locs[p] or "").upper() for p in sel_live})

                    r13["live_worker_routing_best_tier_dist"][GEO_TIER_NAMES.get(best_t_live, str(best_t_live))] += 1
                    r13["live_worker_routing_selected_count_dist"][
                        "1" if len(sel_live) == 1 else ("2-5" if len(sel_live) <= 5 else "6+")
                    ] += 1

                    if len(sel_live) > 1:
                        proc_r13_split_ex_count[col_idx] += 1

                    # Compare live routed provider location(s) vs original intended location
                    if orig_loc:
                        if len(sel_live) == 1 and sel_live_locs == [orig_loc]:
                            r13["live_routing_exact_match_orig_loc"] += 1
                        else:
                            r13["live_routing_wrong_geo_or_diluted"] += 1
                            if orig_loc not in sel_live_locs:
                                proc_r13_misrouted_ex_count[col_idx] += 1
                                if len(r13["examples_silent_cross_border_misroute"]) < 25:
                                    r13["examples_silent_cross_border_misroute"].append(
                                        {
                                            "consumer_id": pid,
                                            "consumer_name": proc_names[col_idx],
                                            "consumer_loc": cons_loc_u,
                                            "flow_id": pex.flow_id,
                                            "flow_name": finfo.get("base_name", ""),
                                            "live_ex_loc": live_ex_u,
                                            "orig_source_ex_loc": orig_loc,
                                            "total_bafu_providers": len(bafu_cands),
                                            "live_routed_provider_count": len(sel_live),
                                            "live_routed_provider_locs": sel_live_locs,
                                            "live_best_tier": GEO_TIER_NAMES.get(best_t_live, str(best_t_live)),
                                        }
                                    )

                        # Simulate HYPOTHETICAL OPTION R13-B: what if live exchange.location were populated with orig_loc?
                        tiered_b = [
                            (p_idx, vmr.provider_geography_tier_rank(orig_loc, proc_locs[p_idx]))
                            for p_idx in bafu_cands
                        ]
                        best_t_b = min(t for _, t in tiered_b)
                        sel_b = [p_idx for p_idx, t in tiered_b if t == best_t_b]
                        sel_b_locs = sorted({str(proc_locs[p] or "").upper() for p in sel_b})
                        r13["hypothetical_option_b_best_tier_dist"][
                            GEO_TIER_NAMES.get(best_t_b, str(best_t_b))
                        ] += 1
                        r13["hypothetical_option_b_with_orig_ex_loc_selected_count_dist"][
                            "1" if len(sel_b) == 1 else ("2-5" if len(sel_b) <= 5 else "6+")
                        ] += 1

                        if len(sel_b) == 1 and sel_b_locs == [orig_loc]:
                            r13["hypothetical_option_b_exact_1to1_same_geo"] += 1
                        else:
                            r13["hypothetical_option_b_still_ambiguous_or_wrong_geo"] += 1
                            if len(sel_b) > 1 and sel_b_locs == [orig_loc]:
                                reason = "multi_provider_same_exact_loc_tie"
                            elif len(sel_b) > 1 and orig_loc in sel_b_locs:
                                reason = "tier_collision_mixes_orig_loc_with_other_locs"
                            elif orig_loc not in sel_b_locs:
                                reason = f"no_exact_provider_for_orig_loc_tier_{GEO_TIER_NAMES.get(best_t_b, best_t_b)}"
                            else:
                                reason = "other"
                            r13["option_b_ambiguity_reasons"][reason] += 1
                            if len(r13["examples_option_b_still_non_equivalent"]) < 25:
                                r13["examples_option_b_still_non_equivalent"].append(
                                    {
                                        "consumer_id": pid,
                                        "consumer_name": proc_names[col_idx],
                                        "flow_id": pex.flow_id,
                                        "flow_name": finfo.get("base_name", ""),
                                        "orig_source_ex_loc": orig_loc,
                                        "option_b_selected_count": len(sel_b),
                                        "option_b_selected_locs": sel_b_locs,
                                        "option_b_best_tier": GEO_TIER_NAMES.get(best_t_b, str(best_t_b)),
                                        "reason": reason,
                                    }
                                )

    # Finalize R13 JSON-serializable summary
    r13_report = {
        **{k: (len(v) if isinstance(v, set) else (dict(v) if isinstance(v, Counter) else v)) for k, v in r13.items()},
        "collapsed_same_flow_same_loc_samples": collapsed_same_loc_groups,
    }

    vm_c = vmr_core.get("metrics") or {}
    vm_a = vmr_all.get("metrics") or {}
    d4_report = {
        "schema_version": "bafu.fusion_d4_matrix_r13.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "core_2026_process_count": n,
        "extra_non_source_process_count": len(extra_records),
        "validate_matrix_readiness_bafu_core_11947": {
            "status": vmr_core.get("status"),
            "process_count": vm_c.get("process_count"),
            "a_nnz": vm_c.get("a_nnz"),
            "m_min_diag": vm_c.get("m_min_diagonal"),
            "m_min_abs_diag": vm_c.get("m_min_abs_diagonal"),
            "max_scc_spectral_radius": vm_c.get("max_scc_spectral_radius"),
            "qref_invalid_count": vm_c.get("qref_invalid_count"),
            "non_positive_diagonals_count": vm_c.get("m_non_positive_diagonal_count"),
            "raw_self_loops_ge_one_count": vm_c.get("raw_self_loop_ge_one_total"),
            "diluted_raw_self_loops_count": vm_c.get("raw_self_loop_ge_one_diluted"),
            "scc_blocking_count": vm_c.get("scc_blocking_count"),
            "scc_warnings_count": vm_c.get("scc_warning_count"),
            "blockers": vmr_core.get("blockers", []),
            "warnings": vmr_core.get("advisories", []),
            "solve_summary": vmr_core.get("solve", {}),
            "raw_self_loops_samples": (vmr_core.get("all_raw_self_loops_ge_one") or [])[:20],
        },
        "validate_matrix_readiness_bafu_all_11954": {
            "status": vmr_all.get("status"),
            "metrics": vm_a,
            "blockers_count": len(vmr_all.get("blockers", [])),
            "blockers": vmr_all.get("blockers", []),
            "solve_summary": vmr_all.get("solve", {}),
        },
        "technosphere_provider_coverage": {
            "bafu_only_11947": dict(tech_cov_bafu),
            "bafu_plus_public_st100_union": dict(tech_cov_union),
            "version_mismatch_only_missed_links": tech_cov_version_mismatch_only,
            "negative_technosphere_exchanges": negative_tech_exchanges,
            "negative_elementary_exchanges": negative_ef_exchanges,
            "zero_amount_exchanges": zero_exchanges,
            "distinct_cutoff_flows_in_bafu_only": len(cutoff_flows_bafu),
            "total_cutoff_exchange_instances_bafu_only": sum(cutoff_flows_bafu.values()),
            "cutoff_flows_resolved_by_public_st100": len(cutoff_resolved_by_public),
            "cutoff_instances_resolved_by_public_st100": sum(cutoff_resolved_by_public.values()),
            "cross_db_provider_collision_distinct_flows": len(cross_db_collision_flows),
            "cross_db_provider_collision_exchange_instances": sum(
                x["exchange_occurrences"] for x in cross_db_collision_flows.values()
            ),
            "top_30_cutoff_flows_bafu_only": [
                {
                    "flow_id": fid,
                    "flow_ver": fver,
                    "provider_dir": pdir,
                    "occurrences": cnt,
                    "flow_name": (flows_cat.get(fid) or {}).get("base_name", ""),
                    "flow_type": (flows_cat.get(fid) or {}).get("flow_type", ""),
                    "owner_cat": (flows_cat.get(fid) or {}).get("owner_cat", ""),
                    "public_st100_provider_count": len(pub_prov_exact.get((fid, fver, pdir), [])),
                }
                for (fid, fver, pdir), cnt in cutoff_flows_bafu.most_common(30)
            ],
            "top_20_cross_db_collision_flows": sorted(
                cross_db_collision_flows.values(),
                key=lambda x: -x["exchange_occurrences"],
            )[:20],
        },
        "r13_geography_collapse_audit": r13_report,
    }
    (WS_OUT / "d4_matrix_r13_report.json").write_text(
        json.dumps(d4_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"[D4] Saved d4_matrix_r13_report.json | tech_cov_bafu={dict(tech_cov_bafu)} | "
        f"R13 ex={r13_report['exchanges_referencing_collapsed_flows']}, "
        f"live_ex_loc_missing={r13_report['live_ex_location_missing']}, "
        f"wrong_geo_or_diluted={r13_report['live_routing_wrong_geo_or_diluted']}, "
        f"optB_still_non_equiv={r13_report['hypothetical_option_b_still_ambiguous_or_wrong_geo']}",
        flush=True,
    )

    # =========================================================================
    # D5: LCIA Characterization Coverage (DB st=100 20 methods + Platform 25 cache)
    # =========================================================================
    print("[D5] Evaluating LCIA characterization factor coverage...", flush=True)
    lcia_meta = json.loads((SNAP_DIR / "lciamethods_metadata.json").read_text(encoding="utf-8"))
    db_method_info = {m["id"].lower(): m for m in lcia_meta if m.get("state_code") == 100}

    # DB st=100 factors: method_id -> {(flow_id, DIR_UPPER): float_cf}
    db_cf: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    db_cf_uuid_only: dict[str, set[str]] = defaultdict(set)
    with gzip.open(SNAP_DIR / "lcia_factors_bafu_referenced.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            fr = json.loads(line)
            mid = fr["method_id"].lower()
            fid = fr["flow_id"].lower()
            edir = str(fr.get("exchange_direction") or "").strip().upper()
            try:
                mv = float(fr["mean_value"])
            except (TypeError, ValueError):
                continue
            if not math.isfinite(mv):
                continue
            db_cf_uuid_only[mid].add(fid)
            # If duplicate factors exist for same (flow_id, dir) with regional locations, prefer empty/GLO location
            loc = str(fr.get("location") or "").strip().upper()
            key = (fid, edir)
            if key not in db_cf[mid] or loc in ("", "GLO"):
                db_cf[mid][key] = mv

    # Platform cached factors: method_id -> {(flow_id, DIR_UPPER): float_cf}
    plat_list = json.loads((PLATFORM_LCIA_DIR / "list.json").read_text(encoding="utf-8"))
    plat_method_info = {
        f["id"].lower(): {
            "id": f["id"].lower(),
            "version": f.get("version"),
            "name_en": lang_en(f.get("description")),
            "impact_model": f.get("impactModel"),
        }
        for f in plat_list.get("files", [])
    }
    plat_cf: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    plat_cf_uuid_only: dict[str, set[str]] = defaultdict(set)
    ef_uuid_set = {k[0] for k in ef_pair_counts}
    with gzip.open(PLATFORM_LCIA_DIR / "flow_factors.json.gz", "rt", encoding="utf-8") as fh:
        raw_ff = json.load(fh)
    for fkey_str, entry in raw_ff.items():
        if ":" not in fkey_str:
            continue
        fid_s, dir_s = fkey_str.rsplit(":", 1)
        fid_l = fid_s.strip().lower()
        dir_u = dir_s.strip().upper()
        if (fid_l, dir_u) not in ef_pair_counts and fid_l not in ef_uuid_set:
            continue
        for fac in ensure_list(entry.get("factor")):
            mid = str(fac.get("key") or "").strip().lower()
            try:
                val = float(fac.get("value"))
            except (TypeError, ValueError):
                continue
            if mid and math.isfinite(val):
                plat_cf[mid][(fid_l, dir_u)] = val
                plat_cf_uuid_only[mid].add(fid_l)

    total_ef_distinct_pairs = len(ef_pair_counts)
    total_ef_instances = sum(ef_pair_counts.values())
    ef_owner_dist_pairs = Counter()
    ef_owner_dist_instances = Counter()
    for (fid, edir), cnt in ef_pair_counts.items():
        oc = (flows_cat.get(fid) or {}).get("owner_cat", "missing")
        ef_owner_dist_pairs[oc] += 1
        ef_owner_dist_instances[oc] += cnt

    def _eval_method_coverage(
        cf_map: dict[tuple[str, str], float],
        uuid_set: set[str],
    ) -> dict[str, Any]:
        hit_pairs = 0
        hit_instances = 0
        hit_nonzero_pairs = 0
        hit_nonzero_instances = 0
        uuid_only_hit_pairs = 0
        hit_public_pairs = 0
        hit_bafu_priv_pairs = 0
        for (fid, edir), cnt in ef_pair_counts.items():
            oc = (flows_cat.get(fid) or {}).get("owner_cat", "missing")
            if fid in uuid_set:
                uuid_only_hit_pairs += 1
            if (fid, edir) in cf_map:
                hit_pairs += 1
                hit_instances += cnt
                if cf_map[(fid, edir)] != 0.0:
                    hit_nonzero_pairs += 1
                    hit_nonzero_instances += cnt
                if oc == "public_st100":
                    hit_public_pairs += 1
                elif oc.startswith("bafu"):
                    hit_bafu_priv_pairs += 1
        return {
            "matched_distinct_ef_dir": hit_pairs,
            "matched_distinct_pct": round(100.0 * hit_pairs / max(total_ef_distinct_pairs, 1), 2),
            "matched_nonzero_distinct_ef_dir": hit_nonzero_pairs,
            "matched_exchange_instances": hit_instances,
            "matched_instances_pct": round(100.0 * hit_instances / max(total_ef_instances, 1), 2),
            "matched_nonzero_instances": hit_nonzero_instances,
            "matched_nonzero_instances_pct": round(
                100.0 * hit_nonzero_instances / max(total_ef_instances, 1), 2
            ),
            "uuid_only_matched_pairs": uuid_only_hit_pairs,
            "direction_mismatch_lost_pairs": uuid_only_hit_pairs - hit_pairs,
            "hit_public_st100_pairs": hit_public_pairs,
            "hit_bafu_private_pairs": hit_bafu_priv_pairs,
        }

    db_method_cov = []
    for mid, minfo in sorted(db_method_info.items(), key=lambda x: lang_en(x[1].get("name"))):
        cov = _eval_method_coverage(db_cf.get(mid, {}), db_cf_uuid_only.get(mid, set()))
        db_method_cov.append(
            {
                "method_id": mid,
                "version": minfo.get("version"),
                "name_en": lang_en(minfo.get("name")),
                "impact_category": minfo.get("impact_category"),
                "total_factors_in_method": minfo.get("total_factor_count"),
                "is_ef31_benchmark_target": mid in EF31_METHOD_TO_BENCH_COL,
                **cov,
            }
        )

    plat_method_cov = []
    for mid, minfo in sorted(plat_method_info.items(), key=lambda x: x[1]["name_en"]):
        cov = _eval_method_coverage(plat_cf.get(mid, {}), plat_cf_uuid_only.get(mid, set()))
        plat_method_cov.append(
            {
                "method_id": mid,
                "version": minfo.get("version"),
                "name_en": minfo.get("name_en"),
                "impact_model": minfo.get("impact_model"),
                "in_db_st100": mid in db_method_info,
                "is_ef31_benchmark_target": mid in EF31_METHOD_TO_BENCH_COL,
                **cov,
            }
        )

    # Union of all DB st=100 CF hits & union of all Platform EF 3.1 CF hits
    any_db_cf_pairs = {k for m in db_cf.values() for k, v in m.items() if v != 0.0}
    any_plat_cf_pairs = {k for m in plat_cf.values() for k, v in m.items() if v != 0.0}
    unchar_any_db = [(k, cnt) for k, cnt in ef_pair_counts.most_common() if k not in any_db_cf_pairs]
    unchar_any_plat = [(k, cnt) for k, cnt in ef_pair_counts.most_common() if k not in any_plat_cf_pairs]

    top50_unchar = []
    for (fid, edir), cnt in unchar_any_db[:50]:
        finfo = flows_cat.get(fid) or {}
        top50_unchar.append(
            {
                "flow_id": fid,
                "direction": edir,
                "exchange_occurrences": cnt,
                "owner_cat": finfo.get("owner_cat", "missing"),
                "base_name": finfo.get("base_name", ""),
                "cas_number": finfo.get("cas_number", ""),
                "compartment": finfo.get("compartment", ""),
                "characterized_in_platform_cache": (fid, edir) in any_plat_cf_pairs,
            }
        )

    d5_report = {
        "schema_version": "bafu.fusion_d5_lcia_coverage.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "bafu_elementary_inventory_summary": {
            "total_distinct_ef_dir_pairs": total_ef_distinct_pairs,
            "total_distinct_ef_uuids": len({k[0] for k in ef_pair_counts}),
            "total_ef_exchange_instances": total_ef_instances,
            "distinct_pairs_by_owner": dict(ef_owner_dist_pairs),
            "instances_by_owner": dict(ef_owner_dist_instances),
            "characterized_by_any_db_st100_method_pairs": total_ef_distinct_pairs - len(unchar_any_db),
            "characterized_by_any_db_st100_method_pct": round(
                100.0 * (total_ef_distinct_pairs - len(unchar_any_db)) / max(total_ef_distinct_pairs, 1),
                2,
            ),
            "characterized_by_any_db_st100_instances": total_ef_instances
            - sum(c for _, c in unchar_any_db),
            "characterized_by_any_db_st100_instances_pct": round(
                100.0
                * (total_ef_instances - sum(c for _, c in unchar_any_db))
                / max(total_ef_instances, 1),
                2,
            ),
            "characterized_by_any_platform_cache_pairs": total_ef_distinct_pairs - len(unchar_any_plat),
            "characterized_by_any_platform_cache_instances_pct": round(
                100.0
                * (total_ef_instances - sum(c for _, c in unchar_any_plat))
                / max(total_ef_instances, 1),
                2,
            ),
        },
        "db_st100_methods_total": len(db_method_info),
        "db_st0_methods_total": sum(1 for m in lcia_meta if m.get("state_code") != 100),
        "db_st100_vs_platform_cache_alignment": {
            "ef31_16_present_in_db_st100": sorted(
                mid for mid in EF31_METHOD_TO_BENCH_COL if mid in db_method_info
            ),
            "ef31_16_missing_from_db_st100": sorted(
                mid for mid in EF31_METHOD_TO_BENCH_COL if mid not in db_method_info
            ),
            "ef31_16_present_in_platform_cache": sorted(
                mid for mid in EF31_METHOD_TO_BENCH_COL if mid in plat_method_info
            ),
        },
        "db_st100_method_coverage": db_method_cov,
        "platform_cache_method_coverage": plat_method_cov,
        "top_50_uncharacterized_elementary_flows_in_db_st100": top50_unchar,
    }
    (WS_OUT / "d5_lcia_coverage_report.json").write_text(
        json.dumps(d5_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"[D5] Saved d5_lcia_coverage_report.json | EF pairs={total_ef_distinct_pairs}, "
        f"any_db_st100_pairs={d5_report['bafu_elementary_inventory_summary']['characterized_by_any_db_st100_method_pct']}%, "
        f"any_db_st100_inst={d5_report['bafu_elementary_inventory_summary']['characterized_by_any_db_st100_instances_pct']}%",
        flush=True,
    )

    # =========================================================================
    # D6: End-to-End Cradle-to-Gate Sparse-LU LCIA Validation vs BAFU 2025 XLSX
    # =========================================================================
    print("[D6] Building sparse (I - A) and B matrices for full-graph EF 3.1 LCIA solve...", flush=True)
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

    # Load official BAFU 2025 V2 LCIA benchmark
    bench_by_uuid: dict[str, dict[str, Any]] = {}
    with (WS_OUT / "benchmark-bafu2025-lcia.csv").open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            u = (row.get("process_uuid") or "").strip().lower()
            if u:
                bench_by_uuid[u] = row

    solve_ok = False
    solve_err = None
    lu_obj = None
    try:
        t_lu = time.monotonic()
        lu_obj = splu(mat_m)
        solve_ok = True
        print(f"[D6] splu(I - A) succeeded in {time.monotonic() - t_lu:.2f}s (n={n}, nnz={mat_m.nnz})", flush=True)
    except Exception as exc:
        solve_err = str(exc)
        print(f"[D6] splu(I - A) FAILED: {exc}", flush=True)

    d6_categories_db: dict[str, Any] = {}
    d6_categories_plat: dict[str, Any] = {}
    calc_db_scores: dict[str, np.ndarray] = {}
    calc_plat_scores: dict[str, np.ndarray] = {}
    direct_vs_transpose_check: list[dict[str, Any]] = []

    if solve_ok and lu_obj is not None:
        # Compute cradle-to-gate EF 3.1 impact vectors via exact transposed solve:
        # (I - A)^T y_m = (c_m @ B)^T  ==>  y_m[j] = c_m @ B @ (I - A)^{-1} e_j
        for mid, (short_name, bench_col) in EF31_METHOD_TO_BENCH_COL.items():
            for src_label, cf_dict, target_scores, target_summary in (
                ("db_st100", db_cf.get(mid, {}), calc_db_scores, d6_categories_db),
                ("platform_cache", plat_cf.get(mid, {}), calc_plat_scores, d6_categories_plat),
            ):
                if not cf_dict:
                    target_summary[short_name] = {
                        "method_id": mid,
                        "benchmark_column": bench_col,
                        "status": "method_absent_or_zero_factors",
                    }
                    continue
                c_vec = np.zeros(n_ef, dtype=np.float64)
                for ekey, e_idx in ef_pair_to_idx.items():
                    if ekey in cf_dict:
                        c_vec[e_idx] = cf_dict[ekey]
                direct_imp = np.asarray(c_vec @ mat_b).ravel()
                total_imp = lu_obj.solve(direct_imp, trans="T")
                target_scores[short_name] = total_imp

                # Compare against official BAFU 2025 V2 benchmark across all matched processes
                ratios_all: list[float] = []
                ratios_unchanged: list[float] = []
                ratios_changed: list[float] = []
                buckets = Counter()
                buckets_unchanged = Counter()

                for idx, rec in enumerate(core_records):
                    brow = bench_by_uuid.get(rec.process_id)
                    if not brow:
                        continue
                    try:
                        bval = float(brow[bench_col])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not math.isfinite(bval):
                        continue
                    cval = float(total_imp[idx])
                    is_chg = str(brow.get("has_2025_to_2026_amount_or_unit_change", "")).lower() == "true"

                    def _bucket(cv: float, bv: float) -> str:
                        if abs(bv) < 1e-18 and abs(cv) < 1e-18:
                            return "both_zero"
                        if abs(bv) < 1e-18:
                            return "bench_zero_calc_nonzero"
                        if abs(cv) < 1e-18:
                            return "calc_zero_bench_nonzero"
                        r = cv / bv
                        if r < 0.0:
                            return "sign_flip"
                        err = abs(r - 1.0)
                        if err <= 0.01:
                            return "within_1pct"
                        if err <= 0.05:
                            return "within_5pct"
                        if err <= 0.10:
                            return "within_10pct"
                        if err <= 0.25:
                            return "within_25pct"
                        if err <= 0.50:
                            return "within_50pct"
                        return "gt_2x" if r > 2.0 else "lt_0.5x"

                    bk = _bucket(cval, bval)
                    buckets[bk] += 1
                    if not is_chg:
                        buckets_unchanged[bk] += 1
                    if abs(bval) >= 1e-18 and math.isfinite(cval):
                        r = cval / bval
                        ratios_all.append(r)
                        if is_chg:
                            ratios_changed.append(r)
                        else:
                            ratios_unchanged.append(r)

                n_unch = sum(buckets_unchanged.values())
                within10_unch = (
                    buckets_unchanged["both_zero"]
                    + buckets_unchanged["within_1pct"]
                    + buckets_unchanged["within_5pct"]
                    + buckets_unchanged["within_10pct"]
                )
                within5_unch = (
                    buckets_unchanged["both_zero"]
                    + buckets_unchanged["within_1pct"]
                    + buckets_unchanged["within_5pct"]
                )
                target_summary[short_name] = {
                    "method_id": mid,
                    "benchmark_column": bench_col,
                    "status": "solved",
                    "matched_total": sum(buckets.values()),
                    "matched_unchanged_2025_2026": n_unch,
                    "within_5pct_unchanged_pct": round(100.0 * within5_unch / max(n_unch, 1), 2),
                    "within_10pct_unchanged_pct": round(100.0 * within10_unch / max(n_unch, 1), 2),
                    "buckets_all": dict(buckets),
                    "buckets_unchanged_2025_2026": dict(buckets_unchanged),
                    "ratio_stats_all": quantile_stats(ratios_all),
                    "ratio_stats_unchanged_2025_2026": quantile_stats(ratios_unchanged),
                    "ratio_stats_changed_2025_2026": quantile_stats(ratios_changed),
                }

        # Verify transposed solve equals direct forward solve on 10 spread processes (Climate change)
        cc_mid = "6209b35f-9447-40b5-b68c-a1099e3674a0"
        cc_cf = db_cf.get(cc_mid) or plat_cf.get(cc_mid) or {}
        cc_scores = calc_db_scores.get("Climate change")
        if cc_scores is None:
            cc_scores = calc_plat_scores.get("Climate change")
        if cc_scores is not None and cc_cf:
            c_cc = np.zeros(n_ef, dtype=np.float64)
            for ekey, e_idx in ef_pair_to_idx.items():
                if ekey in cc_cf:
                    c_cc[e_idx] = cc_cf[ekey]
            for j in range(0, n, max(1, n // 10))[:10]:
                rhs = np.zeros(n, dtype=np.float64)
                rhs[j] = 1.0
                xj = lu_obj.solve(rhs)
                fwd_val = float(c_cc @ (mat_b @ xj))
                tr_val = float(cc_scores[j])
                direct_vs_transpose_check.append(
                    {
                        "process_id": core_records[j].process_id,
                        "forward_val": fwd_val,
                        "transpose_val": tr_val,
                        "abs_diff": abs(fwd_val - tr_val),
                    }
                )

    # Root-cause attribution for >10% deviations on EF 3.1 Climate Change (DB st=100 vs Platform cache)
    cc_primary = calc_db_scores.get("Climate change")
    cc_primary_src = "db_st100"
    if cc_primary is None:
        cc_primary = calc_plat_scores.get("Climate change")
        cc_primary_src = "platform_cache"

    # Compute cradle-to-gate uncharacterized EF load per process (how many uncharacterized direct/upstream EFs?)
    # Plus direct uncharacterized CO2/CH4/N2O check!
    unchar_ghg_pairs = {
        (fid, edir)
        for (fid, edir) in ef_pair_counts
        if (fid, edir) not in db_cf.get("6209b35f-9447-40b5-b68c-a1099e3674a0", {})
        and any(
            kw in norm_str((flows_cat.get(fid) or {}).get("base_name", ""))
            for kw in ("carbon dioxide", "methane", "dinitrogen monoxide", "nitrous oxide", "sulfur hexafluoride", "hexafluoro", "cfc-", "hfc-")
        )
    }
    proc_has_unchar_direct_ghg = [False] * n
    for col_idx in range(n):
        for _, pex in proc_parsed_ex[col_idx]:
            if (pex.flow_id, pex.direction.upper()) in unchar_ghg_pairs:
                proc_has_unchar_direct_ghg[col_idx] = True
                break

    dev_gt10_causes = Counter()
    dev_gt10_total = 0
    dev_samples: list[dict[str, Any]] = []

    if cc_primary is not None:
        bench_cc_col = EF31_METHOD_TO_BENCH_COL["6209b35f-9447-40b5-b68c-a1099e3674a0"][1]
        for idx, rec in enumerate(core_records):
            brow = bench_by_uuid.get(rec.process_id)
            if not brow:
                continue
            try:
                bval = float(brow[bench_cc_col])
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(bval) or abs(bval) < 1e-18:
                continue
            cval = float(cc_primary[idx])
            ratio = cval / bval
            if abs(ratio - 1.0) <= 0.10:
                continue
            dev_gt10_total += 1
            causes: list[str] = []
            is_chg = str(brow.get("has_2025_to_2026_amount_or_unit_change", "")).lower() == "true"
            if is_chg:
                causes.append("genuine_2025_to_2026_amount_or_unit_change")
            if proc_cutoff_count[idx] > 0:
                causes.append("has_0_provider_cutoff_exchange")
            if proc_r13_misrouted_ex_count[idx] > 0:
                causes.append("r13_direct_cross_border_misroute")
            elif proc_r13_split_ex_count[idx] > 0:
                causes.append("r13_direct_multi_provider_split")
            if proc_has_unchar_direct_ghg[idx]:
                causes.append("direct_uncharacterized_ghg_ef")
            if abs(cval) < 1e-18:
                causes.append("zero_calculated_impact")
            # Check obvious scale factors (1000x, 0.001x, 3.6x, 8760x)
            for fac_name, target_r in (
                ("scale_1000x_unit", 1000.0),
                ("scale_0.001x_unit", 0.001),
                ("scale_3.6x_mj_kwh", 3.6),
                ("scale_1_3.6x_kwh_mj", 1.0 / 3.6),
                ("scale_8760x_a_hr", 8760.0),
                ("scale_1_8760x_hr_a", 1.0 / 8760.0),
            ):
                if ratio > 0 and abs(ratio / target_r - 1.0) <= 0.05:
                    causes.append(fac_name)
            if not causes:
                causes.append("upstream_propagation_or_method_cf_difference")
            for c in causes:
                dev_gt10_causes[c] += 1
            if len(dev_samples) < 50:
                dev_samples.append(
                    {
                        "process_id": rec.process_id,
                        "name": proc_names[idx],
                        "location": proc_locs[idx],
                        "bench_unit": brow.get("Unit"),
                        "db_qref_unit": proc_qref_flow[idx][4] if proc_qref_flow[idx] else "",
                        "bench_cc": bval,
                        "calc_cc_db": float(calc_db_scores["Climate change"][idx])
                        if "Climate change" in calc_db_scores
                        else None,
                        "calc_cc_plat": float(calc_plat_scores["Climate change"][idx])
                        if "Climate change" in calc_plat_scores
                        else None,
                        "ratio": round(ratio, 6),
                        "causes": causes,
                    }
                )

    # Build Stratified 30-Process Benchmark Comparison Table
    stratified_30: list[dict[str, Any]] = []
    if cc_primary is not None:
        bench_cc_col = EF31_METHOD_TO_BENCH_COL["6209b35f-9447-40b5-b68c-a1099e3674a0"][1]
        bench_ac_col = EF31_METHOD_TO_BENCH_COL["b5c611c6-def3-11e6-bf01-fe55135034f3"][1]
        bench_wu_col = EF31_METHOD_TO_BENCH_COL["b2ad66ce-c78d-11e6-9d9d-cec0c932ce01"][1]
        bench_rf_col = EF31_METHOD_TO_BENCH_COL["b2ad6110-c78d-11e6-9d9d-cec0c932ce01"][1]

        strata_rules: list[tuple[str, Any, int]] = [
            ("electricity_CH", lambda i, b: "electricity" in norm_str(proc_names[i]) and (proc_locs[i] or "").upper() == "CH", 4),
            ("electricity_non_CH", lambda i, b: "electricity" in norm_str(proc_names[i]) and (proc_locs[i] or "").upper() in ("DE", "FR", "RER", "GLO", "EU-27"), 3),
            ("transport", lambda i, b: "transport," in norm_str(proc_names[i]), 4),
            ("metals_steel_alu", lambda i, b: any(k in norm_str(proc_names[i]) for k in ("steel,", "aluminium,", "copper,")), 4),
            ("building_concrete_cement", lambda i, b: any(k in norm_str(proc_names[i]) for k in ("concrete,", "cement,", "portland")), 3),
            ("chemicals_plastics", lambda i, b: (b.get("Category") or "").lower() in ("chemicals", "plastics"), 3),
            ("agriculture_food", lambda i, b: (b.get("Category") or "").lower() in ("agricultural", "food", "biomass"), 3),
            ("waste_disposal", lambda i, b: "disposal," in norm_str(proc_names[i]) or "treatment," in norm_str(proc_names[i]), 3),
            ("high_deviation_outlier", lambda i, b: abs(float(cc_primary[i]) / float(b[bench_cc_col]) - 1.0) > 0.25 if (b and abs(float(b[bench_cc_col])) > 1e-12) else False, 3),
        ]
        chosen_idxs: list[tuple[str, int]] = []
        seen_idx: set[int] = set()
        for stratum, pred, quota in strata_rules:
            picked = 0
            for idx, rec in enumerate(core_records):
                if idx in seen_idx:
                    continue
                brow = bench_by_uuid.get(rec.process_id)
                if not brow:
                    continue
                try:
                    bv = float(brow[bench_cc_col])
                    if not math.isfinite(bv) or abs(bv) < 1e-12:
                        continue
                except Exception:
                    continue
                if pred(idx, brow):
                    chosen_idxs.append((stratum, idx))
                    seen_idx.add(idx)
                    picked += 1
                    if picked >= quota:
                        break

        for stratum, idx in chosen_idxs:
            rec = core_records[idx]
            brow = bench_by_uuid[rec.process_id]
            b_cc = float(brow[bench_cc_col])
            c_cc_db = float(calc_db_scores["Climate change"][idx]) if "Climate change" in calc_db_scores else None
            c_cc_pl = float(calc_plat_scores["Climate change"][idx]) if "Climate change" in calc_plat_scores else None
            c_cc_use = c_cc_db if c_cc_db is not None else c_cc_pl
            ratio_cc = (c_cc_use / b_cc) if (c_cc_use is not None and abs(b_cc) > 1e-18) else None

            b_ac = float(brow[bench_ac_col]) if brow.get(bench_ac_col) else None
            c_ac = float(calc_db_scores["Acidification"][idx]) if "Acidification" in calc_db_scores else (
                float(calc_plat_scores["Acidification"][idx]) if "Acidification" in calc_plat_scores else None
            )
            b_rf = float(brow[bench_rf_col]) if brow.get(bench_rf_col) else None
            c_rf = float(calc_db_scores["Resource use fossils"][idx]) if "Resource use fossils" in calc_db_scores else (
                float(calc_plat_scores["Resource use fossils"][idx]) if "Resource use fossils" in calc_plat_scores else None
            )
            b_wu = float(brow[bench_wu_col]) if brow.get(bench_wu_col) else None
            c_wu = float(calc_db_scores["Water use"][idx]) if "Water use" in calc_db_scores else (
                float(calc_plat_scores["Water use"][idx]) if "Water use" in calc_plat_scores else None
            )

            stratified_30.append(
                {
                    "stratum": stratum,
                    "process_id": rec.process_id,
                    "name": proc_names[idx],
                    "location": proc_locs[idx],
                    "bench_unit": brow.get("Unit"),
                    "db_qref_unit": proc_qref_flow[idx][4] if proc_qref_flow[idx] else "",
                    "changed_2025_2026": brow.get("has_2025_to_2026_amount_or_unit_change"),
                    "bench_cc_kg_co2eq": round(b_cc, 6),
                    "calc_cc_db_st100": round(c_cc_db, 6) if c_cc_db is not None else None,
                    "calc_cc_platform_cache": round(c_cc_pl, 6) if c_cc_pl is not None else None,
                    "ratio_cc": round(ratio_cc, 4) if ratio_cc is not None else None,
                    "pct_diff_cc": round((ratio_cc - 1.0) * 100.0, 2) if ratio_cc is not None else None,
                    "ratio_acidification": round(c_ac / b_ac, 4) if (c_ac is not None and b_ac and abs(b_ac) > 1e-18) else None,
                    "ratio_resource_fossils": round(c_rf / b_rf, 4) if (c_rf is not None and b_rf and abs(b_rf) > 1e-18) else None,
                    "ratio_water_use": round(c_wu / b_wu, 4) if (c_wu is not None and b_wu and abs(b_wu) > 1e-18) else None,
                    "direct_cutoff_exchanges": proc_cutoff_count[idx],
                    "direct_r13_misrouted_exchanges": proc_r13_misrouted_ex_count[idx],
                    "direct_r13_split_exchanges": proc_r13_split_ex_count[idx],
                }
            )

    # Check CLI study capability status recorded earlier
    cli_study_status = None
    study_cap_path = WS_OUT / "cli_study_capabilities.json"
    if study_cap_path.is_file():
        cli_study_status = json.loads(study_cap_path.read_text(encoding="utf-8"))

    d6_report = {
        "schema_version": "bafu.fusion_d6_lcia_validation.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "matrix_splu_solved": solve_ok,
        "matrix_splu_error": solve_err,
        "direct_vs_transpose_numerical_verification": direct_vs_transpose_check,
        "max_transpose_abs_diff": max(
            (x["abs_diff"] for x in direct_vs_transpose_check), default=None
        ),
        "primary_cc_source": cc_primary_src,
        "benchmark_matched_processes": len(bench_by_uuid),
        "cli_study_capability_probe": cli_study_status,
        "cli_study_note": (
            "CLI `study capabilities --json` returned FORBIDDEN (lca.study-api.v2 capability.read) "
            "under the BAFU account session; therefore D6 relies on exact offline worker-aligned "
            "sparse-LU cradle-to-gate calculation compared against the official BAFU 2025 V2 LCIA Results.xlsx "
            "(11,744/11,747 matched processes across all 16 EF 3.1 categories)."
        ),
        "ef31_results_using_db_st100_methods": d6_categories_db,
        "ef31_results_using_platform_cache_methods": d6_categories_plat,
        "cc_gt10pct_deviation_attribution": {
            "total_gt10pct_processes": dev_gt10_total,
            "uncharacterized_ghg_ef_pairs_in_db_st100": len(unchar_ghg_pairs),
            "cause_tag_counts_non_exclusive": dict(dev_gt10_causes),
            "sample_deviations": dev_samples[:30],
        },
        "stratified_30_processes": stratified_30,
    }
    (WS_OUT / "d6_lcia_validation_report.json").write_text(
        json.dumps(d6_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if stratified_30:
        csv_path = WS_OUT / "d6_stratified_30_benchmark.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(stratified_30[0].keys()))
            w.writeheader()
            w.writerows(stratified_30)

    print(
        f"[D6] Saved d6_lcia_validation_report.json in {time.monotonic() - t0:.1f}s | "
        f"DB CC summary={d6_categories_db.get('Climate change', {}).get('within_10pct_unchanged_pct')}% within ±10% | "
        f"Platform CC summary={d6_categories_plat.get('Climate change', {}).get('within_10pct_unchanged_pct')}% within ±10%",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
