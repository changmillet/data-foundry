#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B4a: Deterministic Elementary Flow Resolver + A-P0-1 GHG / Dimension / Medium Guard.

Strictly read-only offline over:
  - merged_source_09_elci/ (USLCI v1.2026-09.0 + US Electricity Baseline v1.2026-06.1)
  - snapshot_stage_a_03/public_st100_flows_meta.jsonl.gz (106,340 public st=100 flows)
  - snapshot_stage_a_03/public_lciamethods_st100.jsonl.gz (23 public LCIA methods, for CF preference)
  - snapshot_stage_a_03/uslci_flows.jsonl.gz (existing USLCI st=0 flows)
  - Historical decisions-v6/identity-decisions.jsonl (audited & sanitized against A-P0-1 & unit bugs!)

Produces:
  - b4_resolution/ef_decisions_deterministic.jsonl (verified reuse_existing_reference decisions)
  - b4_resolution/ef_ai_review_queue.jsonl (remaining unmatched EFs with top-8 public candidates)
  - b4_resolution/ef_ghg_and_unit_fixes.csv (audit log of every A-P0-1 & unit-bug repair)
  - b4_resolution/ef_resolution_summary.json
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import glob
import gzip
import json
from pathlib import Path
import re
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402

FOUNDRY_ROOT = Path(__file__).resolve().parents[2]
HIST_V6 = FOUNDRY_ROOT / ".foundry/workspaces/uslci-full-import-20260612T093202Z/decisions-v6/identity-decisions.jsonl"
CAS_RE = re.compile(r"^[0-9]{2,7}-[0-9]{2}-[0-9]$")

# Verified legal cross-dimension unit conversions from 2026-10-02--10-07 (Stage A D1 audit):
# Only allow cross-dimension reuse if explicitly listed here with exact physical conversion factor!
APPROVED_CROSS_DIM_CONVERSIONS: dict[tuple[str, str, str], tuple[float, str]] = {
    # (norm_substance_prefix, src_dim, pub_dim): (multiplier, rationale)
    ("water", "Mass", "Volume"): (0.001, "Fresh water density 1000 kg/m3 -> 0.001 m3/kg"),
    ("water, fresh", "Mass", "Volume"): (0.001, "Fresh water density 1000 kg/m3 -> 0.001 m3/kg"),
    ("water, salt", "Mass", "Volume"): (0.000975609756097561, "Saline water density 1025 kg/m3"),
    ("water, saline", "Mass", "Volume"): (0.000975609756097561, "Saline water density 1025 kg/m3"),
    ("water, sea", "Mass", "Volume"): (0.000975609756097561, "Seawater density 1025 kg/m3"),
    ("water, brackish", "Mass", "Volume"): (0.000975609756097561, "Brackish water density 1025 kg/m3"),
    ("hydrogen", "Energy", "Mass"): (1.0 / 120.0, "Hydrogen LHV 120 MJ/kg (verified if Energy->Mass)"),
}

# Canonical FP UUID -> physical dimension
FP_TO_DIM: dict[str, str] = {
    "93a60a56-a3c8-11da-a746-0800200b9a66": "Mass",
    "93a60a56-a3c8-22da-a746-0800200c9a66": "Volume",
    "93a60a56-a3c8-11da-a746-0800200c9a66": "Energy",
    "f6811440-ee37-11de-8a39-0800200c9a66": "Energy",
    "93a60a56-a3c8-12da-a746-0800200c9a66": "Energy",
    "93a60a56-a3c8-19da-a746-0800200c9a66": "Area",
    "93a60a56-a3c8-21da-a746-0800200c9a66": "Area*time",
    "93a60a56-a3c8-17da-a746-0800200c9a66": "Radioactivity",
    "01846770-4cfe-4a25-8ad9-919d8d378345": "Items",
    "441238a3-ba09-46ec-b35b-c30cfba746d1": "Volume*time",
    "838aaa23-0117-11db-92e3-0800200c9a66": "Length",
    "c0447923-0e60-4ba3-97b7-dcf82b7e640a": "Time",
}


def get_en(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return str(v.get("#text") or "")
    if isinstance(v, list):
        for x in v:
            if isinstance(x, dict) and str(x.get("@xml:lang", "")).lower() == "en":
                return str(x.get("#text") or "")
        for x in v:
            if isinstance(x, dict) and x.get("#text"):
                return str(x["#text"])
    return ""


def norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def clean_cas(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.lower().startswith("cas "):
        s = s[4:].strip()
    return s if CAS_RE.match(s) else ""


def origin_tag(name: str) -> str:
    nl = name.lower()
    if "biogenic" in nl or "non-fossil" in nl or "non fossil" in nl:
        return "biogenic"
    if "land use" in nl or "lulucf" in nl or "land transformation" in nl or "from soil or biomass" in nl:
        return "lulucf"
    if "fossil" in nl:
        return "fossil"
    return "unqualified"


def is_carbon_ghg(name: str, cas: str) -> bool:
    nl = name.lower()
    if cas in ("124-38-9", "74-82-8", "630-08-0"):
        return True
    return any(
        nl.startswith(p)
        for p in ("carbon dioxide", "methane", "carbon monoxide")
    ) and not any(k in nl for k in ("methane,", "methanesulf", "dichloromethane", "trichloro", "bromo", "chloro", "fluoro", "nitro"))


def parse_medium_and_sub(cat_str: str) -> tuple[str, str]:
    sl = cat_str.lower()
    if "resource" in sl or "land" in sl:
        if "air" in sl:
            return "resource", "air"
        if "water" in sl:
            if "fresh" in sl or "surface" in sl or "river" in sl or "lake" in sl:
                return "resource", "water_fresh"
            if "ground" in sl or "subterranean" in sl:
                return "resource", "water_ground"
            if "sea" in sl or "ocean" in sl or "salt" in sl or "saline" in sl:
                return "resource", "water_sea"
            return "resource", "water"
        if "biotic" in sl or "biomass" in sl:
            return "resource", "biotic"
        if "land" in sl:
            return "resource", "land"
        if "ground" in sl or "subterranean" in sl or "soil" in sl:
            return "resource", "ground"
        return "resource", "unspecified"
    if "air" in sl:
        if "stratosphere" in sl or "very high" in sl:
            return "air", "stratosphere"
        if "urban" in sl and "non-urban" not in sl and "non urban" not in sl:
            return "air", "urban"
        if "non-urban" in sl or "non urban" in sl or "rural" in sl or "low population" in sl:
            return "air", "non_urban"
        if "high" in sl:
            return "air", "high_stack"
        return "air", "unspecified"
    if "water" in sl:
        if "sea" in sl or "ocean" in sl or "salt" in sl or "saline" in sl or "marine" in sl:
            return "water", "sea"
        if "ground" in sl or "subterranean" in sl:
            return "water", "ground"
        if "fresh" in sl or "surface" in sl or "river" in sl or "lake" in sl:
            return "water", "fresh"
        return "water", "unspecified"
    if "soil" in sl or "ground" in sl:
        if "agricult" in sl:
            return "soil", "agricultural"
        if "industr" in sl:
            return "soil", "industrial"
        return "soil", "unspecified"
    return "other", "unspecified"


def fp_dim_from_olca_flow(fdoc: dict[str, Any]) -> str:
    fps = fdoc.get("flowProperties") or []
    ref_fp = next((x for x in fps if x.get("isRefFlowProperty")), fps[0] if fps else None)
    if not ref_fp:
        return "Unknown"
    fp_obj = ref_fp.get("flowProperty") or {}
    fpid = str(fp_obj.get("@id") or "").lower()
    if fpid in FP_TO_DIM:
        return FP_TO_DIM[fpid]
    nm = str(fp_obj.get("name") or "").lower()
    if "mass" in nm:
        return "Mass"
    if "volume*time" in nm or "volume * time" in nm:
        return "Volume*time"
    if "volume" in nm:
        return "Volume"
    if "energy" in nm or "calorific" in nm:
        return "Energy"
    if "area*time" in nm or "area * time" in nm:
        return "Area*time"
    if "area" in nm:
        return "Area"
    if "radioactiv" in nm:
        return "Radioactivity"
    if "item" in nm or "number" in nm:
        return "Items"
    if "length" in nm:
        return "Length"
    return nm or "Unknown"


def fp_dim_from_pub_meta(rec: dict[str, Any]) -> str:
    qref = str(rec.get("qref") or "")
    fps = rec.get("flow_properties") or []
    if isinstance(fps, dict):
        fps = [fps]
    ref_fp = next((x for x in fps if isinstance(x, dict) and str(x.get("@dataSetInternalID", "")) == qref), fps[0] if fps else None)
    if not isinstance(ref_fp, dict):
        return "Unknown"
    ref = ref_fp.get("referenceToFlowPropertyDataSet") or {}
    fpid = str(ref.get("@refObjectId") or "").lower()
    if fpid in FP_TO_DIM:
        return FP_TO_DIM[fpid]
    sd = get_en(ref.get("common:shortDescription")).lower()
    if "mass" in sd:
        return "Mass"
    if "volume*time" in sd:
        return "Volume*time"
    if "volume" in sd:
        return "Volume"
    if "energy" in sd or "calorific" in sd:
        return "Energy"
    if "area*time" in sd:
        return "Area*time"
    if "area" in sd:
        return "Area"
    if "radioactiv" in sd:
        return "Radioactivity"
    if "item" in sd or "number" in sd:
        return "Items"
    if "length" in sd:
        return "Length"
    return sd or "Unknown"


def origin_compatible(src_name: str, src_cas: str, src_orig: str, pub_orig: str) -> bool:
    """Strict A-P0-1 guard: unqualified carbon GHGs MUST match fossil or unqualified, NEVER biogenic/lulucf!"""
    if src_orig == "biogenic":
        return pub_orig == "biogenic"
    if src_orig == "lulucf":
        return pub_orig == "lulucf"
    if src_orig == "fossil":
        return pub_orig in ("fossil", "unqualified")
    # src_orig == "unqualified":
    if is_carbon_ghg(src_name, src_cas):
        return pub_orig in ("fossil", "unqualified")
    # Non-GHG unqualified flows also must NOT jump to biogenic/lulucf!
    return pub_orig not in ("biogenic", "lulucf")


def rank_candidate(
    src_name: str,
    src_sub: str,
    src_orig: str,
    cand: dict[str, Any],
) -> tuple[int, int, int, int, str, str]:
    """Higher tuple = better canonical public st=100 match."""
    sub_exact = 2 if cand["sub"] == src_sub else (1 if cand["sub"] == "unspecified" else 0)
    # Prefer explicit (fossil) for unqualified carbon GHGs when EF 3.1 hits it
    orig_pref = 0
    if src_orig == "biogenic" and cand["orig"] == "biogenic":
        orig_pref = 3
    elif src_orig == "lulucf" and cand["orig"] == "lulucf":
        orig_pref = 3
    elif src_orig in ("fossil", "unqualified") and cand["orig"] == "fossil":
        orig_pref = 3
    elif src_orig == "unqualified" and cand["orig"] == "unqualified":
        orig_pref = 2
    name_exact = 2 if norm_text(cand["base_name"]) == norm_text(src_name) else (
        1 if norm_text(src_name) in norm_text(cand["base_name"]) else 0
    )
    return (
        sub_exact,
        orig_pref,
        1 if cand["lcia_hits"] > 0 else 0,
        cand["lcia_hits"],
        name_exact,
        cand["version"],
    )


def main() -> None:
    ws = _common.resolve_workspace_dir()
    src_dir = ws / "merged_source_09_elci"
    snap_dir = ws / "snapshot_stage_a_03"
    out_dir = ws / "b4_resolution"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load public LCIA method hit counts per flow UUID
    lcia_hit_count: Counter[str] = Counter()
    with gzip.open(snap_dir / "public_lciamethods_st100.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            m = json.loads(line)
            lds = (m.get("json_ordered") or {}).get("LCIAMethodDataSet") or {}
            facs = (lds.get("characterisationFactors") or {}).get("factor") or []
            if isinstance(facs, dict):
                facs = [facs]
            seen_m: set[str] = set()
            for f in facs:
                fid = str((f.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "").lower()
                if fid and fid not in seen_m:
                    seen_m.add(fid)
                    lcia_hit_count[fid] += 1

    # 2. Index 106,340 public st=100 elementary flows
    pub_by_id: dict[str, dict[str, Any]] = {}
    pub_by_cas_med: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_by_name_med: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_by_med_dim: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    with gzip.open(snap_dir / "public_st100_flows_meta.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("flow_type") != "Elementary flow":
                continue
            fid = r["id"].lower()
            bn = get_en(r.get("base_name"))
            cls_str = json.dumps(r.get("classification") or "")
            med, sub = parse_medium_and_sub(cls_str)
            dim = fp_dim_from_pub_meta(r)
            cas = clean_cas(r.get("cas"))
            orig = origin_tag(bn)
            entry = {
                "id": fid,
                "version": r["version"],
                "base_name": bn,
                "norm_name": norm_text(bn),
                "cas": cas,
                "med": med,
                "sub": sub,
                "dim": dim,
                "orig": orig,
                "lcia_hits": lcia_hit_count.get(fid, 0),
                "cls_str": cls_str,
            }
            # Keep highest version per UUID
            prev = pub_by_id.get(fid)
            if prev is None or entry["version"] > prev["version"]:
                pub_by_id[fid] = entry
            if cas:
                pub_by_cas_med[(cas, med)].append(entry)
            if entry["norm_name"]:
                pub_by_name_med[(entry["norm_name"], med)].append(entry)
            pub_by_med_dim[(med, dim)].append(entry)

    # 3. Load historical decisions-v6
    v6_by_src: dict[str, dict[str, Any]] = {}
    if HIST_V6.is_file():
        with HIST_V6.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = json.loads(line)
                sid = str(d.get("dataset_id") or d.get("source_dataset_id") or "").lower()
                if sid:
                    v6_by_src[sid] = d

    # 4. Collect used elementary flows & usage frequencies in merged_source_09_elci
    used_freq: Counter[str] = Counter()
    for p in glob.glob(str(src_dir / "processes/*.json")):
        d = json.load(open(p, encoding="utf-8"))
        for e in d.get("exchanges", []):
            if (e.get("flow") or {}).get("flowType") == "ELEMENTARY_FLOW":
                used_freq[e["flow"]["@id"].lower()] += 1

    # 5. Resolve every used elementary flow
    decisions: list[dict[str, Any]] = []
    ai_queue: list[dict[str, Any]] = []
    fixes_log: list[dict[str, Any]] = []
    stats: Counter[str] = Counter()

    def pick_best_from_pool(
        pool: list[dict[str, Any]],
        src_name: str,
        src_cas: str,
        src_sub: str,
        src_dim: str,
        src_orig: str,
    ) -> dict[str, Any] | None:
        filtered = [
            c
            for c in pool
            if c["dim"] == src_dim and origin_compatible(src_name, src_cas, src_orig, c["orig"])
        ]
        if not filtered:
            return None
        filtered.sort(key=lambda c: rank_candidate(src_name, src_sub, src_orig, c), reverse=True)
        return filtered[0]

    for p in sorted(glob.glob(str(src_dir / "flows/*.json"))):
        fdoc = json.load(open(p, encoding="utf-8"))
        if fdoc.get("flowType") != "ELEMENTARY_FLOW":
            continue
        fid = fdoc["@id"].lower()
        if fid not in used_freq:
            continue
        src_name = str(fdoc.get("name") or "").strip()
        src_cat = str(fdoc.get("category") or "").strip()
        src_cas = clean_cas(fdoc.get("cas"))
        src_med, src_sub = parse_medium_and_sub(src_cat)
        src_dim = fp_dim_from_olca_flow(fdoc)
        src_orig = origin_tag(src_name)
        freq = used_freq[fid]

        # Tier 0: Direct UUID match in public st=100 (same med, dim, origin)
        if fid in pub_by_id:
            cand = pub_by_id[fid]
            if cand["med"] == src_med and cand["dim"] == src_dim and origin_compatible(src_name, src_cas, src_orig, cand["orig"]):
                stats["tier0_direct_uuid"] += 1
                decisions.append({
                    "source_flow_id": fid,
                    "source_name": src_name,
                    "source_category": src_cat,
                    "source_cas": src_cas,
                    "source_dim": src_dim,
                    "usage_exchanges": freq,
                    "decision": "reuse_existing_reference",
                    "tier": "tier0_direct_uuid",
                    "canonical_id": cand["id"],
                    "canonical_version": cand["version"],
                    "canonical_name": cand["base_name"],
                    "canonical_dim": cand["dim"],
                    "unit_multiplier": 1.0,
                    "lcia_hits": cand["lcia_hits"],
                })
                continue

        # Tier 1: Carry forward verified decisions-v6 ONLY IF it passes ALL A-P0-1/medium/dimension guards!
        v6 = v6_by_src.get(fid)
        v6_rejected_reason = None
        if v6 and str(v6.get("decision") or v6.get("identity_decision")) == "reuse_existing_reference":
            cid = str(v6.get("canonical_flow_id") or (v6.get("canonical") or {}).get("ref_object_id") or "").lower()
            cand = pub_by_id.get(cid)
            if not cand:
                v6_rejected_reason = "canonical_not_in_public_st100"
            elif cand["med"] != src_med:
                v6_rejected_reason = f"medium_mismatch:{src_med}->{cand['med']}"
            elif not origin_compatible(src_name, src_cas, src_orig, cand["orig"]):
                v6_rejected_reason = f"a_p0_1_origin_mismatch:{src_orig}->{cand['orig']}({cand['base_name']})"
            elif cand["dim"] != src_dim:
                # Check if approved physical conversion OR better same-dimension match exists!
                conv = APPROVED_CROSS_DIM_CONVERSIONS.get((norm_text(src_name), src_dim, cand["dim"]))
                if not conv:
                    # Also check prefix match for Water, ...
                    for (npref, sd, pd), cval in APPROVED_CROSS_DIM_CONVERSIONS.items():
                        if norm_text(src_name).startswith(npref) and sd == src_dim and pd == cand["dim"]:
                            conv = cval
                            break
                if conv:
                    stats["tier1_v6_verified_with_unit_conv"] += 1
                    decisions.append({
                        "source_flow_id": fid,
                        "source_name": src_name,
                        "source_category": src_cat,
                        "source_cas": src_cas,
                        "source_dim": src_dim,
                        "usage_exchanges": freq,
                        "decision": "reuse_existing_reference",
                        "tier": "tier1_v6_verified_with_unit_conv",
                        "canonical_id": cand["id"],
                        "canonical_version": cand["version"],
                        "canonical_name": cand["base_name"],
                        "canonical_dim": cand["dim"],
                        "unit_multiplier": conv[0],
                        "unit_conv_rationale": conv[1],
                        "lcia_hits": cand["lcia_hits"],
                    })
                    continue
                v6_rejected_reason = f"unapproved_dim_mismatch:{src_dim}->{cand['dim']}({cand['base_name']})"
            else:
                # Extra check: if unqualified CO2/CH4/CO matched an unqualified/non-LCIA flow when a fossil LCIA-hit flow exists, upgrade!
                if is_carbon_ghg(src_name, src_cas) and cand["lcia_hits"] == 0:
                    v6_rejected_reason = f"ghg_zero_lcia_hits_upgrade({cand['base_name']})"
                else:
                    stats["tier1_v6_verified"] += 1
                    decisions.append({
                        "source_flow_id": fid,
                        "source_name": src_name,
                        "source_category": src_cat,
                        "source_cas": src_cas,
                        "source_dim": src_dim,
                        "usage_exchanges": freq,
                        "decision": "reuse_existing_reference",
                        "tier": "tier1_v6_verified",
                        "canonical_id": cand["id"],
                        "canonical_version": cand["version"],
                        "canonical_name": cand["base_name"],
                        "canonical_dim": cand["dim"],
                        "unit_multiplier": 1.0,
                        "lcia_hits": cand["lcia_hits"],
                    })
                    continue

        # Tier 2: Deterministic CAS + Medium + Dimension + Origin match
        best = None
        matched_tier = None
        if src_cas and (src_cas, src_med) in pub_by_cas_med:
            best = pick_best_from_pool(pub_by_cas_med[(src_cas, src_med)], src_name, src_cas, src_sub, src_dim, src_orig)
            if best:
                # Guard: verify name isn't an unrelated chemical sharing a bad CAS (unless carbon GHG / exact CAS)
                src_toks = set(norm_text(src_name).split())
                pub_toks = set(best["norm_name"].split())
                if is_carbon_ghg(src_name, src_cas) or (src_toks & pub_toks) or best["cas"] == src_cas:
                    matched_tier = "tier2_det_cas_med_dim"

        # Tier 3: Deterministic Normalized Name + Medium + Dimension + Origin match
        if not best:
            nn = norm_text(src_name)
            # Also try stripped ", biogenic" / ", fossil" for exact name lookup
            alt_names = [nn]
            if src_orig == "biogenic":
                alt_names.append(norm_text(src_name.replace("biogenic", "").strip(" ,;")) + " biogenic")
            elif is_carbon_ghg(src_name, src_cas) and src_orig == "unqualified":
                alt_names.insert(0, nn + " fossil")
            for an in alt_names:
                if (an, src_med) in pub_by_name_med:
                    best = pick_best_from_pool(pub_by_name_med[(an, src_med)], src_name, src_cas, src_sub, src_dim, src_orig)
                    if best:
                        matched_tier = "tier3_det_name_med_dim"
                        break

        # Tier 3b: Approved physical cross-dimension match (e.g., Water Mass kg -> public Water Volume m3 * 0.001)
        if not best:
            nn = norm_text(src_name)
            for (npref, sd, pd), (mult, rationale) in APPROVED_CROSS_DIM_CONVERSIONS.items():
                if sd == src_dim and (nn == npref or nn.startswith(npref + " ")):
                    pool = pub_by_cas_med.get((src_cas, src_med), []) if src_cas else []
                    if not pool:
                        pool = pub_by_name_med.get((npref, src_med), []) + pub_by_name_med.get((nn, src_med), [])
                    cand_cd = pick_best_from_pool(pool, src_name, src_cas, src_sub, pd, src_orig)
                    if cand_cd:
                        stats["tier3b_approved_cross_dim_conv"] += 1
                        decisions.append({
                            "source_flow_id": fid,
                            "source_name": src_name,
                            "source_category": src_cat,
                            "source_cas": src_cas,
                            "source_dim": src_dim,
                            "usage_exchanges": freq,
                            "decision": "reuse_existing_reference",
                            "tier": "tier3b_approved_cross_dim_conv",
                            "canonical_id": cand_cd["id"],
                            "canonical_version": cand_cd["version"],
                            "canonical_name": cand_cd["base_name"],
                            "canonical_dim": cand_cd["dim"],
                            "unit_multiplier": mult,
                            "unit_conv_rationale": rationale,
                            "lcia_hits": cand_cd["lcia_hits"],
                        })
                        best = cand_cd
                        matched_tier = "DONE_CROSS_DIM"
                        break

        if matched_tier == "DONE_CROSS_DIM":
            continue

        if best and matched_tier:
            if v6_rejected_reason:
                stats["v6_repaired_deterministically"] += 1
                old_cid = str(v6.get("canonical_flow_id") or "") if v6 else ""
                fixes_log.append({
                    "source_flow_id": fid,
                    "source_name": src_name,
                    "source_category": src_cat,
                    "usage_exchanges": freq,
                    "rejected_reason": v6_rejected_reason,
                    "old_canonical_id": old_cid,
                    "new_canonical_id": best["id"],
                    "new_canonical_version": best["version"],
                    "new_canonical_name": best["base_name"],
                    "new_lcia_hits": best["lcia_hits"],
                })
            stats[matched_tier] += 1
            decisions.append({
                "source_flow_id": fid,
                "source_name": src_name,
                "source_category": src_cat,
                "source_cas": src_cas,
                "source_dim": src_dim,
                "usage_exchanges": freq,
                "decision": "reuse_existing_reference",
                "tier": matched_tier,
                "canonical_id": best["id"],
                "canonical_version": best["version"],
                "canonical_name": best["base_name"],
                "canonical_dim": best["dim"],
                "unit_multiplier": 1.0,
                "lcia_hits": best["lcia_hits"],
                "repaired_from_v6": v6_rejected_reason or "",
            })
            continue

        # Tier 4: Export to AI matching / private mint review queue with top-8 ranked candidates
        if v6_rejected_reason:
            stats["v6_rejected_to_ai_queue"] += 1
            fixes_log.append({
                "source_flow_id": fid,
                "source_name": src_name,
                "source_category": src_cat,
                "usage_exchanges": freq,
                "rejected_reason": v6_rejected_reason,
                "old_canonical_id": str(v6.get("canonical_flow_id") or "") if v6 else "",
                "new_canonical_id": "AI_OR_PRIVATE_QUEUE",
                "new_canonical_version": "",
                "new_canonical_name": "",
                "new_lcia_hits": 0,
            })
        src_toks = {t for t in norm_text(src_name).split() if len(t) >= 3}
        scored_cands = []
        for c in pub_by_med_dim.get((src_med, src_dim), []):
            if not origin_compatible(src_name, src_cas, src_orig, c["orig"]):
                continue
            ctoks = {t for t in c["norm_name"].split() if len(t) >= 3}
            inter = len(src_toks & ctoks)
            if inter == 0:
                continue
            jacc = inter / max(len(src_toks | ctoks), 1)
            scored_cands.append((round(jacc, 4), inter, 1 if c["sub"] == src_sub else 0, c["lcia_hits"], c))
        scored_cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        top8 = [
            {
                "id": c["id"],
                "version": c["version"],
                "base_name": c["base_name"],
                "cas": c["cas"],
                "sub": c["sub"],
                "dim": c["dim"],
                "lcia_hits": c["lcia_hits"],
                "jaccard": jacc,
            }
            for jacc, _, _, _, c in scored_cands[:8]
        ]
        stats["tier4_ai_or_private_queue"] += 1
        ai_queue.append({
            "source_flow_id": fid,
            "source_name": src_name,
            "source_category": src_cat,
            "source_cas": src_cas,
            "source_med": src_med,
            "source_sub": src_sub,
            "source_dim": src_dim,
            "source_orig": src_orig,
            "usage_exchanges": freq,
            "v6_rejected_reason": v6_rejected_reason or "",
            "top_candidates": top8,
        })

    with (out_dir / "ef_decisions_deterministic.jsonl").open("w", encoding="utf-8") as fh:
        for row in decisions:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (out_dir / "ef_ai_review_queue.jsonl").open("w", encoding="utf-8") as fh:
        for row in sorted(ai_queue, key=lambda x: -x["usage_exchanges"]):
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    if fixes_log:
        with (out_dir / "ef_ghg_and_unit_fixes.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(fixes_log[0].keys()))
            w.writeheader()
            w.writerows(fixes_log)

    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_used_elementary_flows": len(used_freq),
        "resolved_deterministically_public_st100": len(decisions),
        "remaining_ai_or_private_queue": len(ai_queue),
        "ai_queue_with_candidates": sum(1 for x in ai_queue if x["top_candidates"]),
        "ai_queue_zero_candidates": sum(1 for x in ai_queue if not x["top_candidates"]),
        "v6_repairs_total": len(fixes_log),
        "stats": dict(stats),
        "resolved_exchange_coverage_pct": round(
            100.0 * sum(d["usage_exchanges"] for d in decisions) / max(sum(used_freq.values()), 1), 2
        ),
    }
    _common.write_json_atomic(out_dir / "ef_resolution_summary.json", summary)
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
