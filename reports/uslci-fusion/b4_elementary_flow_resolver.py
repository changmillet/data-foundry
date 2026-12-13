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
from collections.abc import Mapping
import csv
from datetime import datetime, timezone
import glob
import gzip
import json
from pathlib import Path
import re
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPORTS_DIR = _SCRIPT_DIR.parent
for _p in (str(_SCRIPT_DIR), str(_REPORTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import _common  # noqa: E402
from _fusion_lib import ef_guards  # noqa: E402
from _fusion_lib.snapshot import sha256_file  # noqa: E402

FOUNDRY_ROOT = Path(__file__).resolve().parents[2]
HIST_V6 = FOUNDRY_ROOT / ".foundry/workspaces/uslci-full-import-20260612T093202Z/decisions-v6/identity-decisions.jsonl"
CAS_RE = re.compile(r"^[0-9]{2,7}-[0-9]{2}-[0-9]$")

# Freshwater-characterized EF 3.1 UUIDs that MUST NEVER receive saline/brackish, reclaimed, or atmospheric water (C-11).
FRESHWATER_CHAR_UUIDS: frozenset[str] = frozenset(
    {
        "419682fe-60fb-4b43-be89-bf2824b51104",  # water (resources from water, WU CF > 0)
        "a3876d9b-a3e8-4680-861a-4e08642f1392",  # Water (emissions to water, unspecified, WU CF < 0)
    }
)

# Public EF 3.1 CO2 uptake UUIDs (C-11(3) + EF-09): route air CO2 uptake to biogenic `da174fac`, NEVER fossil `e99843b7`/`726a7406`.
PUBLIC_CO2_UPTAKE_BIOGENIC_ID = "da174fac-e567-42d3-99b5-a688913dc88e"
BLOCKED_CO2_UPTAKE_FOSSIL_IDS: frozenset[str] = frozenset(
    {
        "e99843b7-e598-447a-ab73-d01f179f0f8c",  # carbon dioxide (fossil) resource from air (EF-09)
        "726a7406-294b-4da6-b772-5612b0be0014",  # Carbon dioxide (fossil) duplicate resource from air (EF-09)
    }
)

# Legacy retired uncharacterized ELCD / EF-03 uncharacterized / EF-16 PR #3 zero-CF duplicate soil flows blocked from auto-matching.
BLOCKED_PUBLIC_EF_UUIDS: frozenset[str] = frozenset(
    {
        "fe0acd60-3ddc-11dd-af57-0050c2490048",  # Deleted ELCD carbon dioxide@03.00.000 (CF=0)
        "08a91e70-3ddc-11dd-98af-0050c2490048",  # Uncharacterized literal CFC-113 (26523-64-8)
        "08a91e70-3ddc-11dd-98b0-0050c2490048",  # Uncharacterized literal CFC-113 (long-term)
        "08a91e70-3ddc-11dd-98b1-0050c2490048",  # Uncharacterized literal CFC-113 (urban)
        "08a91e70-3ddc-11dd-98b2-0050c2490048",  # Uncharacterized literal CFC-113 (non-urban)
        "3e4cdb6a-6556-11dd-ad8b-0800200c9a66",  # Uncharacterized literal CFC-113 (stratosphere)
        "4d9a8790-3ddd-11dd-9359-0050c2490048",  # Uncharacterized FC-318 (115-25-3)
        "4d9a8790-3ddd-11dd-935a-0050c2490048",  # Uncharacterized FC-318 (long-term)
        "4d9a8790-3ddd-11dd-935b-0050c2490048",  # Uncharacterized FC-318 (urban)
        "4d9a8790-3ddd-11dd-935c-0050c2490048",  # Uncharacterized FC-318 (non-urban)
        "f2154a66-6555-11dd-ad8b-0800200c9a66",  # Uncharacterized FC-318 (stratosphere)
        "7bd57a67-e05a-426a-9b97-16638d41fad9",  # EF-16: PR #3 duplicate Silicon (non-agricultural soil, CF=0)
        "84ae695d-4e87-4e02-9152-261516d4975d",  # EF-16: PR #3 duplicate Phosphorus (non-agricultural soil, CF=0)
        "8d467a31-5ee4-4890-83ea-d7d191034dfc",  # EF-16: PR #3 duplicate Oils, unspecified (non-agricultural soil, CF=0)
    }
)

# C-11(4): Canonical EF 3.1 `land use / land occupation` base_name targets for USLCI private `Land use` (Area*time) categories.
USLCI_LAND_OCCUPATION_BY_CATEGORY: dict[str, tuple[str, str]] = {
    "elementary flows/resource/ground/human-dominated/industrial": ("industrial area", "eb84226d-129f-49d8-8d69-cc484b7a6cbf"),
    "elementary flows/resource/ground/human-dominated/industrial/urban": ("industrial area", "eb84226d-129f-49d8-8d69-cc484b7a6cbf"),
    "elementary flows/resource/ground/human-dominated/agricultural": ("agriculture", "e1d56d4e-afe3-4b92-bd51-0a21f75e50a8"),
    "elementary flows/resource/ground/human-dominated/agricultural/rural": ("agriculture", "e1d56d4e-afe3-4b92-bd51-0a21f75e50a8"),
    "elementary flows/resource/ground/terrestrial/forest": ("forest", "641d3aa1-93d3-4fb2-9bd8-17600536c3c0"),
    "elementary flows/resource/ground": ("unspecified", "be7cc1fe-c49e-4cce-9549-3d547f10c189"),
    "elementary flows/resource/ground/human-dominated": ("unspecified, used", "3b93ab27-c0b5-4376-be16-7946c7dd6d87"),
    "elementary flows/resource/ground/terrestrial/grassland": ("grassland", "82801171-9dd0-428e-9cb5-1e9c4211b2f7"),
    "elementary flows/resource/ground/terrestrial/shrubland": ("shrub land", "8ee82f3b-c2dd-4807-8e65-b33dc05f4aee"),
    "elementary flows/resource/ground/human-dominated/urban": ("urban", "d433f59a-a45d-42a4-88bc-ae8a4f29af39"),
    "elementary flows/resource/ground/human-dominated/commercial": ("artificial areas", "3f52e820-a921-4ddb-a51b-45fdabc77d6e"),
    "elementary flows/resource/water/fresh water body/river": ("rivers", "b0faabc0-67b5-4795-934d-4b01132c9b07"),
    "elementary flows/resource/water/fresh water body/lake": ("lakes", "0cdd51bd-2d06-403b-aa1a-26b8288428f1"),
    "elementary flows/resource/water": ("water bodies", "871a58d9-bbbb-4cdf-bf84-dd4a90fa7c8e"),
    "elementary flows/resource/water/saline water body": ("seabed", "e78d81bf-4ad2-4f9b-b8f5-e94c9359a793"),
}

# Verified legal cross-dimension unit conversions from 2026-10-02--10-07 (Stage A D1 audit) + C-11(2) Uranium:
# Only allow cross-dimension reuse if explicitly listed here with exact physical conversion factor!
APPROVED_CROSS_DIM_CONVERSIONS: dict[tuple[str, str, str], tuple[float, str]] = {
    # (norm_substance_prefix, src_dim, pub_dim): (multiplier, rationale)
    ("water", "Mass", "Volume"): (0.001, "Fresh water density 1000 kg/m3 -> 0.001 m3/kg"),
    ("water, fresh", "Mass", "Volume"): (0.001, "Fresh water density 1000 kg/m3 -> 0.001 m3/kg"),
    ("water, salt", "Mass", "Volume"): (0.000975609756097561, "Saline water density 1025 kg/m3"),
    ("water, saline", "Mass", "Volume"): (0.000975609756097561, "Saline water density 1025 kg/m3"),
    ("water, sea", "Mass", "Volume"): (0.000975609756097561, "Seawater density 1025 kg/m3"),
    ("water, brackish", "Mass", "Volume"): (0.000975609756097561, "Brackish water density 1025 kg/m3"),
    ("uranium", "Mass", "Energy"): (560000.0, "Nuclear fuel uranium LHV 560,000 MJ/kg (EF 3.1 / BAFU standard)"),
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
    return ef_guards.normalize_cas_number(str(raw or ""))


def origin_tag(name: str) -> str:
    nl = name.lower()
    if "biogenic" in nl or "non-fossil" in nl or "non fossil" in nl:
        return "biogenic"
    if "land use" in nl or "lulucf" in nl or "land transformation" in nl or "from soil or biomass" in nl:
        return "lulucf"
    if "fossil" in nl:
        return "fossil"
    return "unqualified"


def is_co2_flow(name: str, cas: str) -> bool:
    """Return True strictly for Carbon dioxide (CAS 124-38-9), excluding Methane/CO."""
    if clean_cas(cas) == "124-38-9":
        return True
    return name.strip().lower().startswith("carbon dioxide")


def is_carbon_ghg(name: str, cas: str) -> bool:
    nl = name.lower()
    if clean_cas(cas) in ("124-38-9", "74-82-8", "630-08-0"):
        return True
    return any(
        nl.startswith(p)
        for p in ("carbon dioxide", "methane", "carbon monoxide")
    ) and not any(k in nl for k in ("methane,", "methanesulf", "dichloromethane", "trichloro", "bromo", "chloro", "fluoro", "nitro"))


def parse_medium_and_sub(cat_str: str, flow_name: str = "") -> tuple[str, str]:
    sl = cat_str.lower()
    nl = (flow_name or "").strip().lower()
    # C-11(4): Recognize USLCI `Land use` (Area*time) and `Ecosystem Services` `Transformation, ...` flows as land resources!
    if nl == "land use" or nl.startswith(("transformation, from ", "transformation, to ", "occupation, ")):
        if "resource" in sl or "land" in sl or "ecosystem services" in sl:
            return "resource", "land"
    if "resource" in sl or "land" in sl:
        if "air" in sl:
            return "resource", "air"
        if "water" in sl:
            if "sea" in sl or "ocean" in sl or "salt" in sl or "saline" in sl or "brackish" in sl:
                return "resource", "water_sea"
            if "fresh" in sl or "surface" in sl or "river" in sl or "lake" in sl:
                return "resource", "water_fresh"
            if "ground" in sl or "subterranean" in sl:
                return "resource", "water_ground"
            return "resource", "water"
        if "biotic" in sl or "biomass" in sl:
            return "resource", "biotic"
        if "land" in sl:
            return "resource", "land"
        if "ground" in sl or "subterranean" in sl or "soil" in sl:
            return "resource", "ground"
        return "resource", "unspecified"
    if "air" in sl or "stratosphere" in sl:
        if re.search(r"\bindoors?\b", sl):
            return "air", "indoor"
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
        if "sea" in sl or "ocean" in sl or "salt" in sl or "saline" in sl or "marine" in sl or "brackish" in sl:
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


def is_water_match_compatible(src_name: str, src_cat: str, cand: Mapping[str, Any]) -> bool:
    """C-11(1): Prevent saline/brackish, reclaimed, atmospheric, and air-emission water from crossing water classes."""
    src_wq = ef_guards.classify_water_quality(src_name, src_cat)
    if src_wq is None:
        return True
    cid = str(cand.get("id") or "").lower()
    cand_wq = ef_guards.classify_water_quality(str(cand.get("base_name") or ""), str(cand.get("cls_str") or ""))
    if src_wq != "fresh" and cid in FRESHWATER_CHAR_UUIDS:
        return False
    return cand_wq == src_wq


_LONG_TERM = re.compile(r"\blong[\s_-]*term\b", re.IGNORECASE)


def identity_conflict(src_name: str, src_cat: str, src_cas: str, cand: Mapping[str, Any]) -> str:
    """Preserve compartment, emission horizon and chemical identifier evidence."""
    src_medium, src_sub = parse_medium_and_sub(src_cat)
    dst_medium, dst_sub = parse_medium_and_sub(str(cand.get("cls_str") or ""))
    if (src_sub == "indoor") != (dst_sub == "indoor"):
        return "indoor_air_mismatch"
    if src_medium == dst_medium == "air":
        if src_sub == "unspecified" and dst_sub != "unspecified":
            return "unsupported_air_subcompartment"
        if {src_sub, dst_sub} == {"urban", "non_urban"}:
            return "air_subcompartment_conflict"
    if src_medium == dst_medium == "water":
        if src_sub == "unspecified" and dst_sub != "unspecified":
            # A water flow can carry its own explicit quality. The classifier
            # defaults to fresh for plain water, which gives no evidence here.
            quality = ef_guards.classify_water_quality(src_name, src_cat)
            if quality == "saline":
                src_sub = "sea"
            elif quality == "fresh" and re.search(r"\bfresh(?:water)?\b", src_name, re.I):
                src_sub = "fresh"
            else:
                return "unsupported_water_subcompartment"
        if {src_sub, dst_sub} == {"fresh", "sea"}:
            return "water_subcompartment_conflict"
    target_cas = clean_cas(cand.get("cas"))
    source_cas = clean_cas(src_cas)
    if source_cas and target_cas and target_cas != source_cas:
        return "cas_mismatch"
    source_long = _LONG_TERM.search(f"{src_cat} {src_name}")
    target_long = _LONG_TERM.search(f"{cand.get('cls_str', '')} {cand.get('base_name', '')}")
    if bool(source_long) != bool(target_long):
        return "time_horizon_mismatch"
    return ""


def is_candidate_guard_compatible(
    src_name: str,
    src_cat: str,
    src_cas: str,
    src_med: str,
    src_orig: str,
    cand: Mapping[str, Any],
) -> bool:
    """Apply C-11, EF-03/EF-09/EF-11..EF-16, and legacy ELCD guards to a public EF candidate."""
    cid = str(cand.get("id") or "").lower()
    if identity_conflict(src_name, src_cat, src_cas, cand):
        return False
    if cid in BLOCKED_PUBLIC_EF_UUIDS:
        return False
    if ef_guards.is_legacy_uncharacterized_elcd_flow(
        str(cand.get("version") or ""),
        is_ef31_char=int(cand.get("lcia_hits") or 0) > 0,
    ):
        return False
    # C-11(3) + EF-09: Resource-from-air CO2 uptake must NEVER map to fossil CO2 uptake (`e99843b7` / `726a7406`).
    if src_med == "resource" and is_co2_flow(src_name, src_cas) and cid in BLOCKED_CO2_UPTAKE_FOSSIL_IDS:
        return False
    if not is_water_match_compatible(src_name, src_cat, cand):
        return False
    if not origin_compatible(src_name, src_cas, src_orig, str(cand.get("orig") or ""), src_med=src_med):
        return False
    # EF-03 / EF-11..EF-16 risk families require LCIA-characterized canonical targets.
    src_risk = ef_guards.classify_ef31_risk_family(src_name, src_cas, compartment=src_cat)
    cand_risk = ef_guards.classify_ef31_risk_family(
        str(cand.get("base_name") or ""),
        str(cand.get("cas") or ""),
        compartment=str(cand.get("cls_str") or ""),
    )
    if (src_risk is not None or cand_risk is not None) and int(cand.get("lcia_hits") or 0) <= 0:
        return False
    return True


def origin_compatible(
    src_name: str,
    src_cas: str,
    src_orig: str,
    pub_orig: str,
    *,
    src_med: str = "",
) -> bool:
    """Strict A-P0-1 + C-11(3) guard.

    - Emissions: unqualified carbon GHGs MUST match fossil or unqualified, NEVER biogenic/lulucf.
    - Resources from air (CO2 uptake ONLY): unqualified CO2 MUST match biogenic (`da174fac`), NEVER fossil (`e99843b7`)!
    """
    if src_med == "resource" and is_co2_flow(src_name, src_cas) and src_orig == "unqualified":
        return pub_orig == "biogenic"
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
    *,
    src_med: str = "",
    src_cas: str = "",
) -> tuple[int, int, int, int, int, str]:
    """Higher tuple = better canonical public st=100 match."""
    sub_exact = 2 if cand["sub"] == src_sub else (1 if cand["sub"] == "unspecified" else 0)
    # Prefer explicit (fossil) for unqualified carbon GHG emissions; explicit (biogenic) for air CO2 resource uptake.
    orig_pref = 0
    if src_med == "resource" and is_co2_flow(src_name, src_cas) and src_orig == "unqualified" and cand["orig"] == "biogenic":
        orig_pref = 3
    elif src_orig == "biogenic" and cand["orig"] == "biogenic":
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


def _match_approved_cross_dim_conversion(
    src_name: str,
    src_cat: str,
    src_med: str,
    src_sub: str,
    src_dim: str,
    pub_dim: str,
) -> tuple[float, str] | None:
    """Resolve an approved cross-dimension physical conversion factor with water-class & uranium medium guards."""
    nn = norm_text(src_name)
    wq = ef_guards.classify_water_quality(src_name, src_cat)
    if wq == "reclaimed":
        return None
    if wq == "saline":
        if src_dim == "Mass" and pub_dim == "Volume":
            return APPROVED_CROSS_DIM_CONVERSIONS[("water, saline", "Mass", "Volume")]
        return None
    if wq == "atmospheric":
        if src_dim == "Mass" and pub_dim == "Volume":
            return (0.001, "Atmospheric water density 1000 kg/m3 -> 0.001 m3/kg")
        return None
    if wq == "air_emission":
        if src_dim == "Mass" and pub_dim == "Volume":
            return (0.001, "Water vapour / air emission density 1000 kg/m3 -> 0.001 m3/kg")
        return None
    # Uranium Mass -> Energy (560,000 MJ/kg) ONLY applies to ground resource extraction inputs (`94f485ec`, `af4664da`).
    if nn == "uranium" and src_dim == "Mass" and pub_dim == "Energy":
        if src_med == "resource" and src_sub == "ground":
            return APPROVED_CROSS_DIM_CONVERSIONS[("uranium", "Mass", "Energy")]
        return None
    exact = APPROVED_CROSS_DIM_CONVERSIONS.get((nn, src_dim, pub_dim))
    if exact is not None:
        return exact
    if wq == "fresh" and src_dim == "Mass" and pub_dim == "Volume":
        return APPROVED_CROSS_DIM_CONVERSIONS[("water", "Mass", "Volume")]
    return None


def resolve_single_uslci_ef(
    *,
    fid: str,
    src_name: str,
    src_cat: str,
    src_cas: str,
    src_dim: str,
    freq: int,
    pub_by_id: Mapping[str, dict[str, Any]],
    pub_by_cas_med: Mapping[tuple[str, str], list[dict[str, Any]]],
    pub_by_name_med: Mapping[tuple[str, str], list[dict[str, Any]]],
    pub_by_med_dim: Mapping[tuple[str, str], list[dict[str, Any]]],
    v6: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve one USLCI elementary flow -> `(decision_or_none, ai_queue_or_none, fix_log_or_none)`."""
    src_med, src_sub = parse_medium_and_sub(src_cat, src_name)
    src_orig = origin_tag(src_name)
    norm_cat = src_cat.strip().lower()

    def _build_decision(
        cand: dict[str, Any],
        *,
        tier: str,
        unit_multiplier: float = 1.0,
        unit_conv_rationale: str = "",
        repaired_from_v6: str = "",
    ) -> dict[str, Any]:
        target_dir = "Output" if ef_guards.is_land_transformation_to(src_name, cand["base_name"], cand["cls_str"]) else ""
        rec: dict[str, Any] = {
            "source_flow_id": fid,
            "source_name": src_name,
            "source_category": src_cat,
            "source_cas": src_cas,
            "source_dim": src_dim,
            "usage_exchanges": freq,
            "decision": "reuse_existing_reference",
            "tier": tier,
            "canonical_id": cand["id"],
            "canonical_version": cand["version"],
            "canonical_name": cand["base_name"],
            "canonical_cas": cand["cas"],
            "canonical_classification": cand["cls_str"],
            "canonical_dim": cand["dim"],
            "unit_multiplier": unit_multiplier,
            "lcia_hits": cand["lcia_hits"],
        }
        if target_dir:
            rec["target_exchange_direction"] = target_dir
        if unit_conv_rationale:
            rec["unit_conv_rationale"] = unit_conv_rationale
        if repaired_from_v6:
            rec["repaired_from_v6"] = repaired_from_v6
        return rec

    def _pick_best(pool: list[dict[str, Any]], target_dim: str) -> dict[str, Any] | None:
        filtered = [
            c
            for c in pool
            if c["dim"] == target_dim
            and is_candidate_guard_compatible(src_name, src_cat, src_cas, src_med, src_orig, c)
        ]
        if not filtered:
            return None
        filtered.sort(
            key=lambda c: rank_candidate(src_name, src_sub, src_orig, c, src_med=src_med, src_cas=src_cas),
            reverse=True,
        )
        return filtered[0]

    # Tier 0: Direct UUID match in public st=100 (same med, dim, origin, water/risk guards)
    if fid in pub_by_id:
        cand = pub_by_id[fid]
        if (
            cand["med"] == src_med
            and cand["dim"] == src_dim
            and is_candidate_guard_compatible(src_name, src_cat, src_cas, src_med, src_orig, cand)
        ):
            return _build_decision(cand, tier="tier0_direct_uuid"), None, None

    # Tier 0b (C-11(4)): Canonical EF 3.1 land-use occupation mapping by FEDEFL category (Area*time)
    if src_name.strip().lower() == "land use" and src_dim == "Area*time" and norm_cat in USLCI_LAND_OCCUPATION_BY_CATEGORY:
        tgt_name, tgt_uuid = USLCI_LAND_OCCUPATION_BY_CATEGORY[norm_cat]
        cand = pub_by_id.get(tgt_uuid)
        if cand is None:
            cand = _pick_best(pub_by_name_med.get((norm_text(tgt_name), "resource"), []), "Area*time")
        if cand is not None and cand["dim"] == "Area*time" and not identity_conflict(src_name, src_cat, src_cas, cand):
            return _build_decision(cand, tier="tier0b_canonical_ef31_land_occupation"), None, None

    # Tier 0c (C-11(4) + C-10): Canonical EF 3.1 `Transformation, from/to ...` (Area) mapping
    if src_dim == "Area" and src_name.strip().lower().startswith(("transformation, from ", "transformation, to ")):
        stripped = src_name.strip().lower()[len("transformation, "):].strip()
        cand = _pick_best(pub_by_name_med.get((norm_text(stripped), "resource"), []), "Area")
        if cand is not None:
            return _build_decision(cand, tier="tier0c_canonical_ef31_land_transformation"), None, None

    # Tier 0d (C-11(3)): Air resource CO2 uptake ONLY -> canonical biogenic `da174fac` (never Methane!)
    if src_med == "resource" and src_sub == "air" and is_co2_flow(src_name, src_cas) and src_orig in ("unqualified", "biogenic"):
        cand = pub_by_id.get(PUBLIC_CO2_UPTAKE_BIOGENIC_ID)
        if cand is not None and cand["dim"] == src_dim and not identity_conflict(src_name, src_cat, src_cas, cand):
            v6_old = str(v6.get("canonical_flow_id") or "") if v6 else ""
            fix = (
                {
                    "source_flow_id": fid,
                    "source_name": src_name,
                    "source_category": src_cat,
                    "usage_exchanges": freq,
                    "rejected_reason": "c11_co2_uptake_biogenic_routing",
                    "old_canonical_id": v6_old,
                    "new_canonical_id": cand["id"],
                    "new_canonical_version": cand["version"],
                    "new_canonical_name": cand["base_name"],
                    "new_lcia_hits": cand["lcia_hits"],
                }
                if v6_old and v6_old.lower() != cand["id"]
                else None
            )
            return _build_decision(cand, tier="tier0d_co2_uptake_biogenic"), None, fix

    # Tier 1: Carry forward verified decisions-v6 ONLY IF it passes ALL A-P0-1/water/medium/dimension/risk guards!
    v6_rejected_reason = None
    if v6 and str(v6.get("decision") or v6.get("identity_decision")) == "reuse_existing_reference":
        cid = str(v6.get("canonical_flow_id") or (v6.get("canonical") or {}).get("ref_object_id") or "").lower()
        cand = pub_by_id.get(cid)
        if not cand:
            v6_rejected_reason = "canonical_not_in_public_st100"
        elif cand["med"] != src_med:
            v6_rejected_reason = f"medium_mismatch:{src_med}->{cand['med']}"
        elif conflict := identity_conflict(src_name, src_cat, src_cas, cand):
            v6_rejected_reason = conflict
        elif not is_water_match_compatible(src_name, src_cat, cand):
            v6_rejected_reason = f"c11_water_purity_mismatch:{src_name}({src_cat})->{cand['id']}({cand['base_name']})"
        elif not is_candidate_guard_compatible(src_name, src_cat, src_cas, src_med, src_orig, cand):
            v6_rejected_reason = f"a_p0_1_or_risk_guard_mismatch:{src_orig}->{cand['orig']}({cand['base_name']})"
        elif cand["dim"] != src_dim:
            conv = _match_approved_cross_dim_conversion(src_name, src_cat, src_med, src_sub, src_dim, cand["dim"])
            if conv:
                return (
                    _build_decision(
                        cand,
                        tier="tier1_v6_verified_with_unit_conv",
                        unit_multiplier=conv[0],
                        unit_conv_rationale=conv[1],
                    ),
                    None,
                    None,
                )
            v6_rejected_reason = f"unapproved_dim_mismatch:{src_dim}->{cand['dim']}({cand['base_name']})"
        else:
            if is_carbon_ghg(src_name, src_cas) and cand["lcia_hits"] == 0 and src_med != "resource":
                v6_rejected_reason = f"ghg_zero_lcia_hits_upgrade({cand['base_name']})"
            else:
                return _build_decision(cand, tier="tier1_v6_verified"), None, None

    # Tier 2: Deterministic CAS + Medium + Dimension + Origin/Water/Risk match
    best = None
    matched_tier = None
    if src_cas and (src_cas, src_med) in pub_by_cas_med:
        best = _pick_best(pub_by_cas_med[(src_cas, src_med)], src_dim)
        if best:
            src_toks = set(norm_text(src_name).split())
            pub_toks = set(best["norm_name"].split())
            if is_carbon_ghg(src_name, src_cas) or (src_toks & pub_toks) or best["cas"] == src_cas:
                matched_tier = "tier2_det_cas_med_dim"

    # Tier 3: Deterministic Normalized Name + Medium + Dimension + Origin/Water/Risk match
    if not best:
        nn = norm_text(src_name)
        alt_names = [nn]
        if src_orig == "biogenic":
            alt_names.append(norm_text(src_name.replace("biogenic", "").strip(" ,;")) + " biogenic")
        elif is_carbon_ghg(src_name, src_cas) and src_orig == "unqualified":
            if src_med == "resource":
                if is_co2_flow(src_name, src_cas):
                    alt_names.insert(0, nn + " biogenic")
            else:
                alt_names.insert(0, nn + " fossil")
        for an in alt_names:
            if (an, src_med) in pub_by_name_med:
                best = _pick_best(pub_by_name_med[(an, src_med)], src_dim)
                if best:
                    matched_tier = "tier3_det_name_med_dim"
                    break

    # Tier 3b: Approved physical cross-dimension match (water Mass->Volume; Uranium resource/ground Mass->Energy 560,000 MJ/kg)
    if not best:
        nn = norm_text(src_name)
        wq = ef_guards.classify_water_quality(src_name, src_cat)
        target_dims: list[str] = []
        if wq in ("fresh", "saline", "atmospheric", "air_emission") and src_dim == "Mass":
            target_dims.append("Volume")
        elif nn == "uranium" and src_dim == "Mass" and src_med == "resource" and src_sub == "ground":
            target_dims.append("Energy")
        elif nn == "hydrogen" and src_dim == "Energy":
            target_dims.append("Mass")
        for pd in target_dims:
            conv = _match_approved_cross_dim_conversion(src_name, src_cat, src_med, src_sub, src_dim, pd)
            if not conv:
                continue
            pool: list[dict[str, Any]] = []
            if src_cas:
                pool.extend(pub_by_cas_med.get((src_cas, src_med), []))
            if wq == "saline":
                for kname in ("sea water", "water salt sole", "water"):
                    pool.extend(pub_by_name_med.get((kname, src_med), []))
            elif wq == "atmospheric":
                for kname in ("water in air", "green water", "water"):
                    pool.extend(pub_by_name_med.get((kname, src_med), []))
            elif wq == "air_emission":
                for kname in ("water", "water vapour"):
                    pool.extend(pub_by_name_med.get((kname, src_med), []))
            else:
                pool.extend(pub_by_name_med.get((nn, src_med), []))
                if wq == "fresh":
                    pool.extend(pub_by_name_med.get(("water", src_med), []))
                    pool.extend(pub_by_name_med.get(("freshwater", src_med), []))
            cand_cd = _pick_best(pool, pd)
            if cand_cd:
                fix = None
                if v6_rejected_reason:
                    fix = {
                        "source_flow_id": fid,
                        "source_name": src_name,
                        "source_category": src_cat,
                        "usage_exchanges": freq,
                        "rejected_reason": v6_rejected_reason,
                        "old_canonical_id": str(v6.get("canonical_flow_id") or "") if v6 else "",
                        "new_canonical_id": cand_cd["id"],
                        "new_canonical_version": cand_cd["version"],
                        "new_canonical_name": cand_cd["base_name"],
                        "new_lcia_hits": cand_cd["lcia_hits"],
                    }
                return (
                    _build_decision(
                        cand_cd,
                        tier="tier3b_approved_cross_dim_conv",
                        unit_multiplier=conv[0],
                        unit_conv_rationale=conv[1],
                        repaired_from_v6=v6_rejected_reason or "",
                    ),
                    None,
                    fix,
                )

    if best and matched_tier:
        fix = None
        if v6_rejected_reason:
            fix = {
                "source_flow_id": fid,
                "source_name": src_name,
                "source_category": src_cat,
                "usage_exchanges": freq,
                "rejected_reason": v6_rejected_reason,
                "old_canonical_id": str(v6.get("canonical_flow_id") or "") if v6 else "",
                "new_canonical_id": best["id"],
                "new_canonical_version": best["version"],
                "new_canonical_name": best["base_name"],
                "new_lcia_hits": best["lcia_hits"],
            }
        return _build_decision(best, tier=matched_tier, repaired_from_v6=v6_rejected_reason or ""), None, fix

    # Tier 4: Export to AI matching / private mint review queue with top-8 ranked guard-compatible candidates
    fix = None
    if v6_rejected_reason:
        fix = {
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
        }
    src_toks = {t for t in norm_text(src_name).split() if len(t) >= 3}
    scored_cands = []
    for c in pub_by_med_dim.get((src_med, src_dim), []):
        ctoks = {t for t in c["norm_name"].split() if len(t) >= 3}
        inter = len(src_toks & ctoks)
        if inter == 0 or not is_candidate_guard_compatible(src_name, src_cat, src_cas, src_med, src_orig, c):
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
            "cls_str": c["cls_str"],
            "dim": c["dim"],
            "lcia_hits": c["lcia_hits"],
            "jaccard": jacc,
        }
        for jacc, _, _, _, c in scored_cands[:8]
    ]
    ai_row = {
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
    }
    return None, ai_row, fix


def reference_pool_key(snap_dir: Path) -> str:
    """Bind decisions to the exact public pool and method snapshot used for ranking."""
    return ":".join(sha256_file(snap_dir / name) for name in (
        "public_st100_flows_meta.jsonl.gz", "public_lciamethods_st100.jsonl.gz"
    ))


def main() -> None:
    ws = _common.resolve_workspace_dir()
    src_dir = ws / "merged_source_09_elci"
    snap_dir = ws / "snapshot_stage_a_03"
    out_dir = ws / "b4_resolution"
    out_dir.mkdir(parents=True, exist_ok=True)

    pool_key = reference_pool_key(snap_dir)

    # 1. Load public LCIA method hit counts keyed by (flow_id, flow_version) aligned with Rust worker BiosphereFlowAxisKey.
    # Factors omitting @version fall back to empty-version key so stale versions (e.g. @03.00.000) never inherit CFs from newer versions.
    lcia_hit_count_ver: Counter[tuple[str, str]] = Counter()
    lcia_hit_count_unver: Counter[str] = Counter()
    with gzip.open(snap_dir / "public_lciamethods_st100.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            m = json.loads(line)
            lds = (m.get("json_ordered") or {}).get("LCIAMethodDataSet") or {}
            facs = (lds.get("characterisationFactors") or {}).get("factor") or []
            if isinstance(facs, dict):
                facs = [facs]
            seen_m_ver: set[tuple[str, str]] = set()
            seen_m_unver: set[str] = set()
            for f in facs:
                ref = f.get("referenceToFlowDataSet") or {}
                fid = str(ref.get("@refObjectId") or "").lower()
                fver = str(ref.get("@version") or "").strip()
                if not fid:
                    continue
                if fver:
                    if (fid, fver) not in seen_m_ver:
                        seen_m_ver.add((fid, fver))
                        lcia_hit_count_ver[(fid, fver)] += 1
                elif fid not in seen_m_unver:
                    seen_m_unver.add(fid)
                    lcia_hit_count_unver[fid] += 1

    # 2. Index 106,340 public st=100 elementary flows (deduplicated to highest version per UUID before building secondary indexes)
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
            ver = str(r["version"]).strip()
            bn = ef_guards.unescape_synonym_text(get_en(r.get("base_name")))
            cls_str = json.dumps(r.get("classification") or "")
            med, sub = parse_medium_and_sub(cls_str, bn)
            dim = fp_dim_from_pub_meta(r)
            cas = clean_cas(r.get("cas"))
            orig = origin_tag(bn)
            syns_raw = r.get("synonyms")
            clean_syns: list[str] = []
            if isinstance(syns_raw, str):
                clean_syns = ef_guards.parse_clean_synonyms(syns_raw)
            elif isinstance(syns_raw, dict):
                clean_syns = ef_guards.parse_clean_synonyms(str(syns_raw.get("#text") or ""))
            elif isinstance(syns_raw, list):
                for s_item in syns_raw:
                    if isinstance(s_item, dict) and str(s_item.get("@xml:lang", "")).lower() == "en":
                        clean_syns.extend(ef_guards.parse_clean_synonyms(str(s_item.get("#text") or "")))
            lcia_hits = lcia_hit_count_ver.get((fid, ver), 0) + lcia_hit_count_unver.get(fid, 0)
            entry = {
                "id": fid,
                "version": ver,
                "base_name": bn,
                "norm_name": norm_text(bn),
                "cas": cas,
                "med": med,
                "sub": sub,
                "dim": dim,
                "orig": orig,
                "lcia_hits": lcia_hits,
                "cls_str": cls_str,
                "clean_synonyms": clean_syns,
            }
            # Keep highest version per UUID (tie-breaking on characterized version if needed)
            prev = pub_by_id.get(fid)
            if prev is None or entry["version"] > prev["version"]:
                pub_by_id[fid] = entry

    for entry in pub_by_id.values():
        if entry["cas"]:
            pub_by_cas_med[(entry["cas"], entry["med"])].append(entry)
        if entry["norm_name"]:
            pub_by_name_med[(entry["norm_name"], entry["med"])].append(entry)
        pub_by_med_dim[(entry["med"], entry["dim"])].append(entry)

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

    # 5. Resolve every used elementary flow via C-10 / C-11 / EF-03..EF-16 hardened resolver
    decisions: list[dict[str, Any]] = []
    ai_queue: list[dict[str, Any]] = []
    fixes_log: list[dict[str, Any]] = []
    stats: Counter[str] = Counter()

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
        src_dim = fp_dim_from_olca_flow(fdoc)
        freq = used_freq[fid]

        dec, ai_row, fix_row = resolve_single_uslci_ef(
            fid=fid,
            src_name=src_name,
            src_cat=src_cat,
            src_cas=src_cas,
            src_dim=src_dim,
            freq=freq,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
            v6=v6_by_src.get(fid),
        )
        if fix_row is not None:
            fixes_log.append(fix_row)
            if dec is not None:
                stats["v6_repaired_deterministically"] += 1
            else:
                stats["v6_rejected_to_ai_queue"] += 1
        if dec is not None:
            stats[dec["tier"]] += 1
            dec["reference_pool"] = pool_key
            decisions.append(dec)
        elif ai_row is not None:
            stats["tier4_ai_or_private_queue"] += 1
            ai_row["reference_pool"] = pool_key
            ai_queue.append(ai_row)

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
