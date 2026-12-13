#!/usr/bin/env python3
"""P3 Complete Cleaning Design & Full-Graph Offline Verification (Sim-All).

Strictly offline and read-only over frozen P1 snapshots in:
  foundry/.foundry/workspaces/bafu-fusion-20261204/

Implements deterministic cleaning transformations across all approved waves:
  - Wave 0 (T2):  7 non-source Oct test drafts (+ 3 parent st=0 rehearsal models) & DummyWasteTreatment
  - Wave 1A (T1/T3): Option R13-A distinct geographic product flow restoration (100% ordinal-aligned
                     to BAFU 2026 v1 XML exchange@location; reuses original 2025 v2 UUIDs when unique,
                     0 live collisions) + Hot rolling (410bb294) QRef Redline-1 fix
  - Wave 1B (T6 + T7): Complete physical unit alignment:
                     * Freight tkm -> t*km (838aaa20): revert 6,166 Sep-14 x1000 over-scaled exchanges (/1000)
                     * Electricity kWh -> MJ: scale 22,366 unscaled exchanges (x3.6)
                     * Length km -> m: scale 1,966 unscaled exchanges (x1000)
                     * Area ha -> m2: scale 674 unscaled exchanges (x10000)
                     * Time hr -> h (T7): rewire 113 flows da11d28f(a) -> public 8f403f24(h) & scale 653 exchanges (x8760)
                     * Private FP c0348b87 (tkm, 2 flows) -> public 838aaa20 (t*km, x1)
                     * Private FP e28b6b3e (km, 2 flows) -> public 838aaa23 (m, x1000)
                     * Elementary Bq -> kBq (3,171 exchanges /1000), km -> m (54 x1000), kWh -> MJ (3 x3.6)
  - Wave 2A (T4/T5): True source-XML compartment recovery for all 3,329 private BAFU EFs +
                     high-precision matching to public st=100 canonical EFs (prioritizing non-regional
                     EF 3.1 characterized defaults; R3 Water kg->m3 /1000; zero cross-medium mismatch)
  - Wave 2B (T8):  Dual-schema zero-violation cleanup (11,297 flow + 207 process sentinel timestamps,
                   5 CPC 18000 Natural water classification fixes, 1 DummyWasteTreatment name.flowProperties)
  - Wave 3 (T9/T10/T11):
                   * T9: 142 .foundry paths -> portable archive locator, 11,573 redundant terminal UUIDs,
                     31 truncated comments check, 2 reinforcing steel publication source refs (64d973ef)
                   * T10: Reviewed public st=100 bilingual ZH baseName inheritance (zero machine translation)
                     + preservation of all 11,179 DE synonyms + T10 curation queue
                   * T11: Exact post-cleaning zero-inbound orphan deletion inventory (for separate approval)

Then runs FULL-GRAPH Sim-All verification:
  1. validate_matrix_readiness (exact worker semantics)
  2. 100% dual-schema check (tidas-toolkit + tidas-spec + methodology + self-loop) on all 11,947 processes & all flows
  3. 100% referential closure over (BAFU st=0 U Public st=100)
  4. Public EF reuse % & DB st=100 / Platform Cache LCIA CF coverage %
  5. Full 16-category EF 3.1 cradle-to-gate LCIA benchmark vs BAFU-2025 version2_LCIA Results.xlsx
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
import copy
import csv
from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
import time
from typing import Any
import uuid

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

SCRIPT_DIR = Path(__file__).resolve().parent
REPORTS_DIR = SCRIPT_DIR.parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"
P3_DIR = WS_OUT / "p3_plan"
CMP_DIR = FOUNDRY_ROOT / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715"
CLIMATE_METHOD_ID = "6209b35f-9447-40b5-b68c-a1099e3674a0"
PLATFORM_LCIA_DIR = WS_ROOT / "platform/public/lciamethods"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)

os.environ.setdefault(
    "TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas")
)
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (str(SCRIPT_DIR), str(REPORTS_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from _fusion_lib import ef_guards, verify  # noqa: E402

try:
    import analyze_d4_d5_d6_matrix_lcia as d456  # noqa: E402
except ImportError:  # pragma: no cover - optional in standalone CI checkouts
    d456 = None  # type: ignore[assignment]
try:
    import validate_matrix_readiness as vmr  # noqa: E402
except ImportError:  # pragma: no cover - optional in standalone CI checkouts
    vmr = None  # type: ignore[assignment]
try:
    import validate_tidas_documents as vtd  # noqa: E402
except ImportError:  # pragma: no cover - optional in standalone CI checkouts
    vtd = None  # type: ignore[assignment]

BAFU_USER_ID = "dab05739-1a42-421b-8170-3b77146d1d64"
CLEAN_IMPORT_TS = "2026-07-25T00:00:00.000Z"
SENTINEL_TS = "1900-01-01T00:00:00.000Z"

# Public canonical FlowProperty UUIDs
FP_MASS = "93a60a56-a3c8-11da-a746-0800200b9a66"         # kg
FP_VOLUME = "93a60a56-a3c8-22da-a746-0800200c9a66"       # m3
FP_ENERGY_NCV = "93a60a56-a3c8-11da-a746-0800200c9a66"   # MJ
FP_AREA = "93a60a56-a3c8-19da-a746-0800200c9a66"         # m2
FP_AREA_TIME = "93a60a56-a3c8-21da-a746-0800200c9a66"    # m2*a
FP_LENGTH = "838aaa23-0117-11db-92e3-0800200c9a66"       # m
FP_GOODS_TKM = "838aaa20-0117-11db-92e3-0800200c9a66"    # t*km
FP_RADIO = "93a60a56-a3c8-17da-a746-0800200c9a66"        # kBq
FP_TIME_H = "8f403f24-ce42-5081-a667-f8af0b830254"       # h (01.01.000)

# Private BAFU FPs being converged in T7
PRIV_FP_TIME_A = "da11d28f-4db8-51eb-b3a9-8784b26771e6"
PRIV_FP_AMT_TKM = "c0348b87-5a33-56bd-8c6a-8faa24fac042"
PRIV_FP_AMT_KM = "e28b6b3e-93e5-58ba-a0be-b29b07610122"

# Valid CPC 18000 Natural water classification for the 5 "Water, embodied in product" flows
CPC_NATURAL_WATER = {
    "common:classification": {
        "common:class": [
            {"@level": "0", "@classId": "1", "#text": "Ores and minerals; electricity, gas and water"},
            {"@level": "1", "@classId": "18", "#text": "Natural water"},
            {"@level": "2", "@classId": "180", "#text": "Natural water"},
            {"@level": "3", "@classId": "1800", "#text": "Natural water"},
            {"@level": "4", "@classId": "18000", "#text": "Natural water"},
        ]
    }
}

# EcoSpold1 (direction, category, sub_category) -> ordered list of target ILCD compartments (same medium ONLY!)
ECOSPOLD1_TO_ILCD_COMPARTMENTS: dict[tuple[str, str, str], list[str]] = {
    # Air
    ("output", "emissions to air", "low. pop."): [
        "emissions / emissions to air / emissions to non-urban air or from high stacks",
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    ("output", "emissions to air", "high. pop."): [
        "emissions / emissions to air / emissions to urban air close to ground",
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    ("output", "emissions to air", "unspecified"): [
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    ("output", "emissions to air", "low. pop., long-term"): [
        "emissions / emissions to air / emissions to air, unspecified (long-term)",
        "emissions / emissions to air / emissions to non-urban air or from high stacks",
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    ("output", "emissions to air", "stratosphere + troposphere"): [
        "emissions / emissions to air / emissions to lower stratosphere and upper troposphere",
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    ("output", "emissions to air", "indoor"): [
        "emissions / emissions to air / emissions to air, indoor",
        "emissions / emissions to air / emissions to air, unspecified",
    ],
    # Water
    ("output", "emissions to water", "river"): [
        "emissions / emissions to water / emissions to fresh water",
        "emissions / emissions to water / emissions to water, unspecified",
    ],
    ("output", "emissions to water", "lake"): [
        "emissions / emissions to water / emissions to fresh water",
        "emissions / emissions to water / emissions to water, unspecified",
    ],
    ("output", "emissions to water", "unspecified"): [
        "emissions / emissions to water / emissions to water, unspecified",
        "emissions / emissions to water / emissions to fresh water",
    ],
    ("output", "emissions to water", "ocean"): [
        "emissions / emissions to water / emissions to sea water",
        "emissions / emissions to water / emissions to water, unspecified",
    ],
    ("output", "emissions to water", "groundwater, long-term"): [
        "emissions / emissions to water / emissions to water, unspecified (long-term)",
        "emissions / emissions to water / emissions to fresh water",
        "emissions / emissions to water / emissions to water, unspecified",
    ],
    ("output", "emissions to water", "groundwater"): [
        "emissions / emissions to water / emissions to fresh water",
        "emissions / emissions to water / emissions to water, unspecified",
    ],
    ("output", "emissions to water", "river, long-term"): [
        "emissions / emissions to water / emissions to water, unspecified (long-term)",
        "emissions / emissions to water / emissions to fresh water",
    ],
    ("output", "emissions to water", "fossilwater"): [
        "emissions / emissions to water / emissions to water, unspecified",
        "emissions / emissions to water / emissions to fresh water",
    ],
    # Soil
    ("output", "emissions to soil", "agricultural"): [
        "emissions / emissions to soil / emissions to agricultural soil",
        "emissions / emissions to soil / emissions to soil, unspecified",
    ],
    ("output", "emissions to soil", "unspecified"): [
        "emissions / emissions to soil / emissions to soil, unspecified",
        "emissions / emissions to soil / emissions to non-agricultural soil",
    ],
    ("output", "emissions to soil", "industrial"): [
        "emissions / emissions to soil / emissions to non-agricultural soil",
        "emissions / emissions to soil / emissions to soil, unspecified",
    ],
    ("output", "emissions to soil", "forestry"): [
        "emissions / emissions to soil / emissions to non-agricultural soil",
        "emissions / emissions to soil / emissions to soil, unspecified",
    ],
    # Resources
    ("input", "resources", "in ground"): [
        "resources / resources from ground / non-renewable element resources from ground",
        "resources / resources from ground / non-renewable material resources from ground",
        "resources / resources from ground / non-renewable energy resources from ground",
        "resources / resources from ground / renewable material resources from ground",
    ],
    ("input", "resources", "in water"): [
        "resources / resources from water / renewable material resources from water",
        "resources / resources from water / non-renewable material resources from water",
        "resources / resources from water / renewable energy resources from water",
    ],
    ("input", "resources", "in air"): [
        "resources / resources from air / renewable material resources from air",
        "resources / resources from air / renewable energy resources from air",
        "resources / resources from air / non-renewable material resources from air",
    ],
    ("input", "resources", "biotic"): [
        "resources / resources from biosphere / renewable material resources from biosphere",
        "resources / resources from biosphere / renewable energy resources from biosphere",
        "resources / resources from biosphere / non-renewable material resources from biosphere",
    ],
    ("input", "resources", "land"): [
        "land use / land occupation",
        "land use / land transformation",
    ],
    ("input", "resources", "unspecified"): [
        "resources / resources from ground / non-renewable material resources from ground",
        "resources / resources from ground / non-renewable energy resources from ground",
        "resources / resources from biosphere / renewable material resources from biosphere",
        "resources / resources from air / renewable energy resources from air",
    ],
}

# Deterministic scientific EcoSpold1 -> ILCD/EF 3.1 exact name equivalences
EXACT_NAME_ALIASES: dict[str, list[str]] = {
    "carbon dioxide, fossil": ["carbon dioxide (fossil)", "carbon dioxide"],
    "carbon dioxide, biogenic": ["carbon dioxide (biogenic)"],
    "carbon dioxide, land transformation": ["carbon dioxide (land use change)"],
    "carbon dioxide, in air": ["carbon dioxide"],
    "methane, fossil": ["methane (fossil)", "methane"],
    "methane, biogenic": ["methane (biogenic)", "methane"],
    "methane, land transformation": ["methane (land use change)", "methane"],
    "carbon monoxide, fossil": ["carbon monoxide (fossil)", "carbon monoxide"],
    "carbon monoxide, biogenic": ["carbon monoxide (biogenic)", "carbon monoxide"],
    "carbon monoxide, land transformation": ["carbon monoxide (land use change)", "carbon monoxide"],
    "dinitrogen monoxide": ["nitrous oxide", "dinitrogen monoxide"],
    "nmvoc, non-methane volatile organic compounds, unspecified origin": [
        "non-methane volatile organic compounds",
        "nmvoc",
    ],
    "nmvoc, non-methane volatile organic compounds": [
        "non-methane volatile organic compounds",
        "nmvoc",
    ],
    "particulates, < 2.5 um": ["particles (pm2.5)", "dust (pm2.5)", "particulate matter (< 2.5 µm)"],
    "particulates, > 2.5 um, and < 10um": ["particles (pm10)", "dust (pm2.5 - pm10)", "particles (pm2.5 - pm10)"],
    "particulates, > 10 um": ["particles (> pm10)", "dust (> pm10)"],
    "sulfur dioxide": ["sulfur dioxide", "sulphur dioxide"],
    "sulphur dioxide": ["sulfur dioxide", "sulphur dioxide"],
    "sulfur oxides": ["sulfur oxides", "sulphur oxides"],
    "nitrogen oxides": ["nitrogen oxides"],
    "ammonia": ["ammonia"],
    "phosphate": ["phosphate"],
    "phosphorus": ["phosphorus"],
    "chromium vi": ["chromium (vi)"],
    "chromium iii": ["chromium (iii)"],
    "iron, ion": ["iron", "iron (ii)", "iron (iii)"],
    "copper, ion": ["copper", "copper (ii)"],
    "zinc, ion": ["zinc", "zinc (ii)"],
    "nickel, ion": ["nickel", "nickel (ii)"],
    "cadmium, ion": ["cadmium", "cadmium (ii)"],
    "cobalt, ion": ["cobalt", "cobalt (ii)"],
    "arsenic, ion": ["arsenic", "arsenic (v)", "arsenic (iii)"],
    "mercury, ion": ["mercury", "mercury (ii)"],
    "lead, ion": ["lead", "lead (ii)"],
    "selenium, ion": ["selenium"],
    "manganese, ion": ["manganese"],
    "barium, ion": ["barium"],
    "silver, ion": ["silver"],
    "antimony, ion": ["antimony"],
    "vanadium, ion": ["vanadium"],
    "strontium, ion": ["strontium"],
    "tin, ion": ["tin"],
    "aluminium, ion": ["aluminium", "aluminum"],
    "water, river": ["river water", "freshwater", "water"],
    "water, lake": ["lake water", "freshwater", "water"],
    "water, well, in ground": ["ground water", "freshwater", "water"],
    "water, unspecified natural origin": ["freshwater", "water"],
    "water, salt, ocean": ["sea water", "salt water"],
    "water, salt, sole": ["water, salt, sole", "sea water"],
    "water, cooling, unspecified natural origin": ["water to cooling", "water, cooling"],
    "water, turbine use, unspecified natural origin": ["water to turbine", "water, turbine"],
    "water": ["water"],
    "ethane, 1,1,1,2-tetrafluoro-, hfc-134a": ["hfc-134a", "1,1,1,2-tetrafluoroethane"],
    "methane, tetrafluoro-, cfc-14": ["cfc-14", "tetrafluoromethane", "pfc-14"],
    "methane, chlorodifluoro-, hcfc-22": ["hcfc-22", "chlorodifluoromethane"],
    "methane, dichlorodifluoro-, cfc-12": ["cfc-12", "dichlorodifluoromethane"],
    "methane, trichlorofluoro-, cfc-11": ["cfc-11", "trichlorofluoromethane"],
    "methane, bromotrifluoro-, halon 1301": ["halon-1301", "halon 1301", "bromotrifluoromethane"],
    "methane, bromochlorodifluoro-, halon 1211": ["halon-1211", "halon 1211", "bromochlorodifluoromethane"],
    "methane, tetrachloro-, cfc-10": ["cfc-10", "tetrachloromethane", "carbon tetrachloride"],
    "butane": ["n-butane", "butane"],
    "ethene": ["ethylene", "ethene"],
    "methane, monochloro-, r-40": ["chloromethane"],
    "methane, dichloro-, hcc-30": ["dichloromethane", "methylene chloride"],
    "methane, trifluoro-, hfc-23": ["hfc-23", "trifluoromethane"],
    "ethane, hexafluoro-, hfc-116": ["pfc-116", "hexafluoroethane"],
    "sulfur hexafluoride": ["sulfur hexafluoride", "sulphur hexafluoride"],
    "hydrogen fluoride": ["hydrogen fluoride"],
    "hydrogen chloride": ["hydrogen chloride"],
    "hydrogen sulfide": ["hydrogen sulfide", "hydrogen sulphide"],
    "nitrate": ["nitrate"],
    "nitrite": ["nitrite"],
    "ammonium, ion": ["ammonium", "ammonium / ammonia"],
    "nitrogen": ["nitrogen"],
    "nitrogen, organic bound": ["nitrogen, organic bound", "nitrogen"],
    "sulfate": ["sulfate", "sulphate"],
    "chloride": ["chloride"],
    "fluoride": ["fluoride"],
    "cyanide": ["cyanide"],
    "benzene": ["benzene"],
    "toluene": ["toluene"],
    "xylene": ["xylene"],
    "formaldehyde": ["formaldehyde"],
    "acetaldehyde": ["acetaldehyde"],
    "phenol": ["phenol"],
    "pah, polycyclic aromatic hydrocarbons": ["polycyclic aromatic hydrocarbons", "pah"],
    "dioxins, measured as 2,3,7,8-tetrachlorodibenzo-p-dioxin": [
        "2,3,7,8-tetrachlorodibenzo-p-dioxin",
        "dioxins",
    ],
    "oil, crude, in ground": ["crude oil"],
    "oil, crude": ["crude oil"],
    "gas, natural, in ground": ["natural gas"],
    "gas, natural/m3": ["natural gas"],
    "gas, natural": ["natural gas"],
    "coal, hard, unspecified, in ground": ["hard coal"],
    "coal, hard": ["hard coal"],
    "coal, brown, in ground": ["brown coal", "lignite"],
    "coal, brown": ["brown coal", "lignite"],
    "uranium, in ground": ["uranium"],
    "uranium": ["uranium"],
    "peat, in ground": ["peat"],
    "peat": ["peat"],
    "energy, from coal, brown": ["brown coal"],
    "energy, from coal, hard": ["hard coal"],
    "energy, from uranium": ["uranium"],
    "energy, from peat": ["peat"],
    "energy, gross calorific value, in biomass": ["biomass", "energy, gross calorific value, in biomass"],
    "energy, potential (in hydropower reservoir), converted": ["potential energy (in hydropower reservoir)"],
    "energy, kinetic (in wind), converted": ["kinetic energy (in wind)"],
    "energy, solar, converted": ["solar energy"],
    "energy, geothermal, converted": ["geothermal energy"],
}

# R3 Ecoinvent/BAFU standard lower heating values (LHV) for the 6 EF 3.1 Resource use, fossils flows (FP = MJ)
R3_FOSSIL_LHV_TO_MJ: dict[tuple[str, str], tuple[float, str]] = {
    ("oil, crude, in ground", "kg"): (42.6, "R3_LHV_crude_oil_42.6_MJ_per_kg"),
    ("oil, crude", "kg"): (42.6, "R3_LHV_crude_oil_42.6_MJ_per_kg"),
    ("gas, natural, in ground", "Nm3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_Nm3"),
    ("gas, natural, in ground", "m3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_m3"),
    ("gas, natural/m3", "Nm3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_Nm3"),
    ("gas, natural/m3", "m3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_m3"),
    ("gas, natural", "Nm3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_Nm3"),
    ("gas, natural", "m3"): (38.3, "R3_LHV_natural_gas_38.3_MJ_per_m3"),
    ("coal, hard, unspecified, in ground", "kg"): (19.1, "R3_LHV_hard_coal_19.1_MJ_per_kg"),
    ("coal, hard", "kg"): (19.1, "R3_LHV_hard_coal_19.1_MJ_per_kg"),
    ("coal, brown, in ground", "kg"): (9.9, "R3_LHV_brown_coal_9.9_MJ_per_kg"),
    ("coal, brown", "kg"): (9.9, "R3_LHV_brown_coal_9.9_MJ_per_kg"),
    ("peat, in ground", "kg"): (9.9, "R3_LHV_peat_9.9_MJ_per_kg"),
    ("peat", "kg"): (9.9, "R3_LHV_peat_9.9_MJ_per_kg"),
    ("uranium, in ground", "kg"): (560000.0, "R3_LHV_uranium_560000_MJ_per_kg"),
    ("uranium", "kg"): (560000.0, "R3_LHV_uranium_560000_MJ_per_kg"),
}

# C-09: Explicit CF-gated (`is_ef31_char=True`) short-name / canonical rules for BAFU's 8 empty-CAS
# high-GWP fluorinated gases + EF-03 split PFC families.
# Every entry enforces `is_ef31_char=True` and blocks known uncharacterized / wrong-CAS EF 3.1 duplicates
# (e.g., literal `CFC-113` CAS 26523-64-8, wrong-isomer `1,1,1-trichloroethane` CAS 79-00-5, unchar `FC-318`).
FLUORINATED_GAS_CF_GATED_RULES: dict[str, dict[str, Any]] = {
    "hfc-152a": {
        "canonical_names": ("hfc-152a", "1,1-difluoroethane"),
        "canonical_cas": "75-37-6",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "hcfc-140": {
        "canonical_names": ("hcfc-140",),
        "canonical_cas": "71-55-6",
        "blocked_cas": frozenset({"79-00-5"}),
        "blocked_uuids": frozenset(),
    },
    "nf3": {
        "canonical_names": ("nitrogen trifluoride", "nf3"),
        "canonical_cas": "7783-54-2",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "hfc-143": {
        "canonical_names": ("hfc-143", "1,1,2-trifluoroethane"),
        "canonical_cas": "430-66-0",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "hcfc-124": {
        "canonical_names": ("hcfc-124", "2-chloro-1,1,1,2-tetrafluoroethane"),
        "canonical_cas": "2837-89-0",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "cfc-113": {
        # CRITICAL: MUST route to characterized 1,1,2-trichlorotrifluoroethane (76-13-1, GWP=6520, ODP=0.81),
        # NEVER to uncharacterized literal `CFC-113` (26523-64-8)!
        "canonical_names": ("1,1,2-trichlorotrifluoroethane",),
        "canonical_cas": "76-13-1",
        "blocked_cas": frozenset({"26523-64-8"}),
        "blocked_uuids": frozenset(
            {
                "08a91e70-3ddc-11dd-98af-0050c2490048",
                "08a91e70-3ddc-11dd-98b0-0050c2490048",
                "08a91e70-3ddc-11dd-98b1-0050c2490048",
                "08a91e70-3ddc-11dd-98b2-0050c2490048",
                "3e4cdb6a-6556-11dd-ad8b-0800200c9a66",
            }
        ),
    },
    "cfc-114": {
        "canonical_names": ("cfc-114", "1,2-dichlorotetrafluoroethane"),
        "canonical_cas": "76-14-2",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "hfc-245fa": {
        "canonical_names": ("1,1,1,3,3-pentafluoropropane", "hfc-245fa"),
        "canonical_cas": "460-73-1",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "pfc-318": {
        # CRITICAL: EF 3.1 `PFC-318` (GWP=10,200) lacks CAS; old `FC-318` (115-25-3) has NO CF!
        "canonical_names": ("pfc-318",),
        "canonical_cas": "",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(
            {
                "4d9a8790-3ddd-11dd-9359-0050c2490048",
                "4d9a8790-3ddd-11dd-935a-0050c2490048",
                "4d9a8790-3ddd-11dd-935b-0050c2490048",
                "4d9a8790-3ddd-11dd-935c-0050c2490048",
                "f2154a66-6555-11dd-ad8b-0800200c9a66",
            }
        ),
    },
    "pfc-218": {
        "canonical_names": ("pfc-218",),
        "canonical_cas": "",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "pfc-31-10": {
        "canonical_names": ("pfc-31-10",),
        "canonical_cas": "",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "pfc-41-12": {
        "canonical_names": ("pfc-41-12",),
        "canonical_cas": "",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "halon-1301": {
        "canonical_names": ("halon-1301", "bromotrifluoromethane"),
        "canonical_cas": "75-63-8",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "halon-1211": {
        "canonical_names": ("halon-1211", "bromochlorodifluoromethane"),
        "canonical_cas": "353-59-3",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "cfc-10": {
        "canonical_names": ("cfc-10", "tetrachloromethane", "carbon tetrachloride"),
        "canonical_cas": "56-23-5",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
    "pfc-51-14": {
        "canonical_names": ("pfc-51-14",),
        "canonical_cas": "",
        "blocked_cas": frozenset(),
        "blocked_uuids": frozenset(),
    },
}

# Audited scientifically exact EcoSpold1 -> EF 3.1 empty-CAS chemical synonym pairs for BAFU.
# Excludes all EF-02/EF-07/EF-14 dirty cross-substance pairs and ambiguous unspecified isomers
# (e.g., `Butane -> hydrocarbons, c3-4`, `Anhydrite -> gypsum`, `Benzene, dichloro- -> 1,2-dichlorobenzene`,
# `Kerosene -> distillates (petroleum), hydrotreated light`, `Carbon -> methane`, `Benzene, 1,2-dichloro- -> dichlorobenzene`).
REVIEWED_BAFU_EMPTY_CAS_SYNONYM_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("1,4-butanediol", "butylene glycol"),
        ("1-butanol", "butanol"),
        ("1-methyl-2-pyrrolidinone", "1-methyl-2-pyrrolidone"),
        ("1-pentanol", "pentan-1-ol"),
        ("1-propanol", "n-propanol"),
        ("2-butene, 2-methyl-", "2-methyl-2-butene"),
        ("2-methyl-1-propanol", "isobutanol"),
        ("2-propanol", "isopropanol"),
        ("3-methyl-1-butanol", "3-methylbutan-1-ol"),
        ("4,4'-biphenol", "biphenyl-4,4'-diol"),
        ("4-methyl-2-pentanol", "4-methylpentan-2-ol"),
        ("4-methyl-2-pentanone", "methyl isobutyl ketone"),
        ("acetylene, dichloro-", "dichloroacetylene"),
        ("acrylonitrile", "acryolonitrile"),
        ("alachlor", "lasso"),
        ("barite", "barium sulfate"),
        ("barite", "barium sulphate"),
        ("benzene, 1,2,4-trimethyl-", "1,2,4-trimethylbenzene"),
        ("benzene, 1,2-dichloro-", "1,2-dichlorobenzene"),
        ("benzene, chloro-", "chlorobenzene"),
        ("benzene, ethyl-", "ethyl benzene"),
        ("benzene, hexachloro-", "hexachlorobenzene"),
        ("benzene, pentachloro-", "pentachlorobenzene"),
        ("benzene, pentachloronitro-", "pentachloronitrobenzene"),
        ("benzo(a)anthracene", "benzo[a]anthracene"),
        ("benzo(a)pyrene", "benzo[a]pyrene"),
        ("benzo(k)fluoranthene", "benzo[k]fluoranthene"),
        ("butane", "n-butane"),
        ("butyl acetate", "n-butyl-acetate"),
        ("butyrolactone", "γ-butyrolactone"),
        ("calcite", "calcium carbonate"),
        ("cerium", "cerium(3+)"),
        ("chloramine", "chloramide"),
        ("chlorosulfonic acid", "chlorosulphuric acid"),
        ("chrysotile", "asbestos (white)"),
        ("dibenz(a,h)anthracene", "dibenz[a,h]anthracene"),
        ("diisobutyl ketone", "2,6-dimethylheptan-4-one"),
        ("dimethyl ether", "methyl ether"),
        ("ethane, 1,1,2,2-tetrachloro-", "1,1,2,2-tetrachloroethane"),
        ("ethane, 1,2-dibromo-", "1,2-dibromoethane"),
        ("ethane, 1,2-dichloro-", "1,2-dichloroethane"),
        ("ethane, chloro-", "chloroethane"),
        ("ethanol, 2-ethoxy-", "2-ethoxyethanol"),
        ("ethene", "ethylene"),
        ("ethene, 1,1-dichloro-", "1,1-dichloroethylene"),
        ("ethene, 1,2-dichloro-", "1,2-dichloroethylene"),
        ("ethene, chloro-", "vinyl chloride"),
        ("ethene, tetrachloro-", "tetrachloroethene"),
        ("ethene, trichloro-", "trichloroethene"),
        ("ethylamine", "ethyl amine"),
        ("ethylene diamine", "ethylenediamine"),
        ("ethyne", "acetylene"),
        ("hydrogen cyanide", "hydrocyanic acid"),
        ("isobutene", "2-methyl-1-propene"),
        ("methyl acrylate", "methacrylate"),
        ("methyl acrylate", "methyl acrylate"),
        ("n-octane", "octane"),
        ("nitrogen", "dinitrogen"),
        ("p-cyanophenol", "4-hydroxybenzonitrile"),
        ("petrol", "gasoline"),
        ("phenol, 2,4-dichloro-", "2,4-dichlorophenol"),
        ("phenol, 2-chloro-", "2-chlorophenol"),
        ("phenol, 4-chloro-", "4-chlorophenol"),
        ("phenol, pentachloro-", "pentachlorophenol"),
        ("propane, 1,2-dichloro-", "1,2-dichloropropane"),
        ("silicon tetrafluoride", "silicium tetrafluoride"),
        ("t-butyl methyl ether", "tert-butyl methyl ether"),
        ("t-butylamine", "tert-butylamine"),
        ("tributylstannane", "tributyltin"),
    }
)

# Legacy retired ELCD flows that must NEVER be selected in BAFU T4 matching.
BLOCKED_LEGACY_ELCD_UUIDS: frozenset[str] = frozenset(
    {
        "fe0acd60-3ddc-11dd-af57-0050c2490048",  # Deleted ELCD carbon dioxide@03.00.000 (CF=0)
    }
)

# EF-16: PR #3 zero-CF duplicate non-agricultural soil flows that must NEVER shadow characterized soil flows.
BLOCKED_EF16_DUPLICATE_SOIL_UUIDS: frozenset[str] = frozenset(
    {
        "7bd57a67-e05a-426a-9b97-16638d41fad9",  # Duplicate Silicon (non-agricultural soil, CF=0)
        "84ae695d-4e87-4e02-9152-261516d4975d",  # Duplicate Phosphorus (non-agricultural soil, CF=0)
        "8d467a31-5ee4-4890-83ea-d7d191034dfc",  # Duplicate Oils, unspecified (non-agricultural soil, CF=0)
    }
)

# EF-05: Water `Nitrogen, organic bound` flows wrongly tagged with N2 CAS 7727-37-9.
BLOCKED_EF05_N2_WRONG_CAS_UUIDS: frozenset[str] = frozenset(
    {
        "0dd1dfef-c22d-4c8d-b21e-5383eb58a2d5",
        "1afb7a07-e05e-4e54-8a19-5605f8801696",
        "3f1a4ec2-37f7-4db2-b91e-1d06d4df6df8",
        "5774987a-dc75-470c-b62c-7e83de19b6fc",
        "d34249fd-517f-4bb5-8a5c-c257254d13e1",
    }
)

_FLUORO_SHORT_SUFFIX_RE = re.compile(
    r"(?:,\s*|\b)(hfc-152a|hcfc-140|nf3|hfc-143|hcfc-124|cfc-113|cfc-114|cfc-10|hfc-245fa|halon[\s-]1301|halon[\s-]1211|pfc-318|fc-318|pfc-218|pfc-31-10|pfc-41-12|pfc-51-14)$",
    re.IGNORECASE,
)


def detect_fluorinated_gas_rule_key(bafu_name: str, cas: str = "") -> str | None:
    """Detect whether a BAFU elementary flow matches one of the CF-gated fluorinated gas / split-PFC rules."""
    nl = norm_name(bafu_name)
    nc = norm_cas(cas)
    if nl in ("nitrogen trifluoride", "nitrogen fluoride") or nc == "7783-54-2":
        return "nf3"
    if nc == "75-63-8" or "bromotrifluoro" in nl:
        return "halon-1301"
    if nc == "353-59-3" or "bromochlorodifluoro" in nl:
        return "halon-1211"
    if nc == "56-23-5" or "methane, tetrachloro" in nl:
        return "cfc-10"
    if nc == "115-25-3" or "octafluorocyclobutane" in nl or "butane, perfluorocyclo" in nl:
        return "pfc-318"
    if nc == "76-19-7" or "perfluoropropane" in nl:
        return "pfc-218"
    if nc == "355-25-9" or "perfluorobutane" in nl:
        return "pfc-31-10"
    if nc == "678-26-2" or "dodecafluoropentane" in nl:
        return "pfc-41-12"
    if nc == "355-42-0" or "perfluorohexane" in nl:
        return "pfc-51-14"
    m = _FLUORO_SHORT_SUFFIX_RE.search(nl)
    if m:
        key = re.sub(r"\s+", "-", m.group(1).lower())
        return "pfc-318" if key == "fc-318" else key
    return None


def build_dataset_number_location_index(
    src2026: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Build exact `dataset_number -> location` and `(dataset_number, norm_name) -> location` indexes (C-08)."""
    locs_by_num: dict[str, set[str]] = defaultdict(set)
    locs_by_num_name: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rec in src2026.values():
        ds_num = str(rec.get("dataset_number") or "").strip()
        loc = str(rec.get("location") or "").strip()
        name = norm_name(str(rec.get("name") or ""))
        if not ds_num or not loc:
            continue
        locs_by_num[ds_num].add(loc)
        if name:
            locs_by_num_name[(ds_num, name)].add(loc)
    ds_num_to_loc = {dn: next(iter(locs)) for dn, locs in locs_by_num.items() if len(locs) == 1}
    ds_num_name_to_loc = {k: next(iter(locs)) for k, locs in locs_by_num_name.items() if len(locs) == 1}
    return ds_num_to_loc, ds_num_name_to_loc


def resolve_r13a_exchange_location(
    sex: Mapping[str, Any],
    *,
    proc_loc: str,
    ds_num_to_loc: Mapping[str, str],
    ds_num_name_to_loc: Mapping[tuple[str, str], str] | None = None,
) -> tuple[str, str]:
    """Resolve R13-A exchange geography: explicit location -> `exchange@number -> dataset_number` -> `proc_loc or GLO`."""
    orig_loc = str(sex.get("location") or "").strip()
    if orig_loc:
        return orig_loc, "exchange_location"
    ex_num = str(sex.get("number") or "").strip()
    ex_name = norm_name(str(sex.get("name") or ""))
    if ex_num:
        if ds_num_name_to_loc and ex_name:
            hit = ds_num_name_to_loc.get((ex_num, ex_name))
            if hit:
                return hit, "dataset_number_name"
        hit = ds_num_to_loc.get(ex_num)
        if hit:
            return hit, "dataset_number"
    return (proc_loc or "GLO"), "proc_loc_fallback"


def get_en(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        return str(val.get("#text", "")).strip()
    if isinstance(val, list):
        for x in val:
            if isinstance(x, dict) and x.get("@xml:lang") == "en":
                return str(x.get("#text", "")).strip()
        if val and isinstance(val[0], dict):
            return str(val[0].get("#text", "")).strip()
    return ""


def get_zh(val: Any) -> str:
    if isinstance(val, list):
        for x in val:
            if isinstance(x, dict) and x.get("@xml:lang") == "zh":
                return str(x.get("#text", "")).strip()
    elif isinstance(val, dict) and val.get("@xml:lang") == "zh":
        return str(val.get("#text", "")).strip()
    return ""


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def norm_cas(cas: str | None) -> str:
    return ef_guards.normalize_cas_number(cas)


def norm_name(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def generate_candidate_names(bafu_name: str, src_cat: str, src_subcat: str) -> list[str]:
    nl = norm_name(bafu_name)
    cat_l = norm_name(src_cat)
    out: list[str] = []
    # C-09: Unqualified air-emission Carbon dioxide -> prefer characterized `carbon dioxide (fossil)`;
    # resource-from-air Carbon dioxide -> prefer `carbon dioxide (biogenic)`.
    if nl == "carbon dioxide":
        if "resource" in cat_l:
            out.extend(["carbon dioxide (biogenic)", "carbon dioxide"])
        elif "air" in cat_l:
            out.extend(["carbon dioxide (fossil)", "carbon dioxide"])
    elif nl == "carbon dioxide, in air" and "resource" in cat_l:
        out.extend(["carbon dioxide (biogenic)", "carbon dioxide"])
    # Normalize BAFU water elementary flow names with "/m3" or trailing ", <GEO>" codes
    if nl.startswith("water, ") or nl == "water":
        w_clean = re.sub(r"/m3$", "", nl).strip()
        w_clean = re.sub(r",\s*(?:[a-z]{2,3}|rer|glo|row|raf|ras|rla|rme|rna|ch|de|fr|it|us|cn|ru|sa|iq|kz|mx|ng|no|gb|az|se)$", "", w_clean).strip()
        if w_clean.startswith("water, cooling"):
            out.extend(["water to cooling", "freshwater", "water"])
        elif w_clean.startswith("water, turbine"):
            out.extend(["water to turbine", "freshwater", "water"])
        elif w_clean.startswith("water, river"):
            out.extend(["river water", "freshwater", "water"])
        elif w_clean.startswith("water, lake"):
            out.extend(["lake water", "freshwater", "water"])
        elif w_clean.startswith("water, well"):
            out.extend(["ground water", "freshwater", "water"])
        elif w_clean.startswith("water, unspecified natural origin"):
            out.extend(["freshwater", "water"])
        elif w_clean == "water":
            out.append("water")
    if nl in EXACT_NAME_ALIASES:
        out.extend(EXACT_NAME_ALIASES[nl])
    out.append(nl)
    # Comma-to-parentheses pattern: "foo, fossil" -> "foo (fossil)"
    for suffix in ("fossil", "biogenic", "land transformation", "ion"):
        if nl.endswith(f", {suffix}"):
            stem = nl[: -(len(suffix) + 2)].strip()
            if suffix == "land transformation":
                out.append(f"{stem} (land use change)")
            elif suffix == "ion":
                out.append(stem)
            else:
                out.append(f"{stem} ({suffix})")
                out.append(stem)
    # Remove ", in ground" / ", in air" / ", in water" resource suffixes
    for rsuf in (", in ground", ", in air", ", in water", ", unspecified, in ground"):
        if nl.endswith(rsuf):
            out.append(nl[: -len(rsuf)].strip())
    # Roman numeral ionization: "chromium vi" -> "chromium (vi)"
    m_rom = re.match(r"^([a-z\s]+?)\s+(i{1,3}|iv|v|vi{0,2})$", nl)
    if m_rom:
        out.append(f"{m_rom.group(1)} ({m_rom.group(2)})")
        out.append(m_rom.group(1))
    # Sulphur <-> Sulfur
    if "sulphur" in nl:
        out.append(nl.replace("sulphur", "sulfur"))
    if "sulfur" in nl:
        out.append(nl.replace("sulfur", "sulphur"))
    if "sulphate" in nl:
        out.append(nl.replace("sulphate", "sulfate"))
    if "aluminium" in nl:
        out.append(nl.replace("aluminium", "aluminum"))
    # Land use normalization: "Occupation, <type>" -> "<type>" and "Transformation, from/to <type>" -> "from/to <type>"
    if nl.startswith("occupation, "):
        out.append(nl[len("occupation, "):].strip())
    elif nl.startswith("transformation, from "):
        out.append("from " + nl[len("transformation, from "):].strip())
    elif nl.startswith("transformation, to "):
        out.append("to " + nl[len("transformation, to "):].strip())
    # Deduplicate preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for x in out:
        xn = norm_name(x)
        if xn and xn not in seen:
            seen.add(xn)
            uniq.append(xn)
    return uniq


def load_valid_tidas_locations() -> set[str]:
    schema = json.loads(
        (WS_ROOT / "tidas-toolkit/assets/tidas/schemas/tidas_locations_category.json").read_text(encoding="utf-8")
    )
    out: set[str] = set()

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "enum" in obj and isinstance(obj["enum"], list):
                out.update(str(x) for x in obj["enum"])
            if "const" in obj:
                out.add(str(obj["const"]))
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    walk(schema)
    return out


def format_amount_str(val: float) -> str:
    if val == 0.0:
        return "0"
    if abs(val - round(val)) < 1e-12 and abs(val) < 1e12:
        return str(int(round(val)))
    return f"{val:.12g}"


def extract_ilcd_compartment(ci: dict[str, Any] | None) -> str:
    if not isinstance(ci, dict):
        return ""
    ec = ci.get("common:elementaryFlowCategorization") or {}
    cats = ensure_list(ec.get("common:category"))
    return " / ".join(
        str(c.get("#text", "")).strip().lower()
        for c in sorted(cats, key=lambda x: int(x.get("@level", 0)))
        if isinstance(c, dict)
    )


def get_flow_ref_fp_id(doc: dict[str, Any]) -> str:
    fds = doc.get("flowDataSet") or {}
    ref_iid = str(
        (fds.get("flowInformation") or {})
        .get("quantitativeReference", {})
        .get("referenceToReferenceFlowProperty", "")
    )
    fps = ensure_list((fds.get("flowProperties") or {}).get("flowProperty"))
    for fp in fps:
        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID")) == ref_iid:
            return str((fp.get("referenceToFlowPropertyDataSet") or {}).get("@refObjectId", "")).lower()
    if fps and isinstance(fps[0], dict):
        return str((fps[0].get("referenceToFlowPropertyDataSet") or {}).get("@refObjectId", "")).lower()
    return ""


def set_flow_ref_fp(doc: dict[str, Any], new_fp_id: str, new_fp_ver: str, new_fp_desc: str) -> None:
    fds = doc.get("flowDataSet") or {}
    ref_iid = str(
        (fds.get("flowInformation") or {})
        .get("quantitativeReference", {})
        .get("referenceToReferenceFlowProperty", "")
    )
    fps = ensure_list((fds.get("flowProperties") or {}).get("flowProperty"))
    for fp in fps:
        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID")) == ref_iid:
            fp["referenceToFlowPropertyDataSet"] = {
                "@type": "flow property data set",
                "@refObjectId": new_fp_id,
                "@version": new_fp_ver,
                "@uri": f"../flowproperties/{new_fp_id}.xml",
                "common:shortDescription": [{"@xml:lang": "en", "#text": new_fp_desc}],
            }
            return


def load_ilcd_elementary_category_lookup() -> dict[tuple[int, str], tuple[str, str]]:
    """Load exact valid (@level, text_lower) -> (@catId, exact_text) from tidas_flows_elementary_category.json."""
    schema_path = WS_ROOT / "tidas-toolkit/assets/tidas/schemas/tidas_flows_elementary_category.json"
    if not schema_path.is_file():
        return {}
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    out: dict[tuple[int, str], tuple[str, str]] = {}
    for item in schema.get("oneOf", []):
        props = item.get("properties") or {}
        lvl = (props.get("@level") or {}).get("const")
        cid = (props.get("@catId") or {}).get("const")
        txt = (props.get("#text") or {}).get("const")
        if lvl is not None and cid is not None and txt is not None:
            out[(int(lvl), str(txt).strip().lower())] = (str(cid), str(txt))
    return out


ILCD_EF_CAT_LOOKUP = load_ilcd_elementary_category_lookup()


def score_bafu_public_candidate(
    cand: Mapping[str, Any],
    *,
    bafu_fp: str,
    bafu_unit: str,
    bafu_dir: str,
    bafu_en: str,
    char_platform_pairs: set[tuple[str, str]],
) -> tuple[int, float, str] | None:
    """Return `(priority_score, unit_scale_factor_from_src_to_pub, scale_rule)` or None if incompatible FP."""
    pub_fp = str(cand.get("fp_id") or "")
    pub_unit = str(cand.get("ref_unit") or "")
    scale = 1.0
    scale_rule = "exact_fp_1to1"
    if pub_fp == bafu_fp:
        if bafu_unit == "Bq" and pub_unit == "kBq":
            scale = 0.001
            scale_rule = "R3_Bq_to_kBq_div1000"
        elif bafu_unit == "km" and pub_unit == "m":
            scale = 1000.0
            scale_rule = "R3_km_to_m_x1000"
        elif bafu_unit == "kWh" and pub_unit == "MJ":
            scale = 3.6
            scale_rule = "R3_kWh_to_MJ_x3.6"
    elif bafu_fp == FP_MASS and pub_fp == FP_VOLUME and "water" in bafu_en.lower():
        scale = 0.001
        scale_rule = "R3_water_kg_to_m3_div1000"
    elif bafu_fp == FP_VOLUME and pub_fp == FP_MASS and "water" in bafu_en.lower():
        scale = 1000.0
        scale_rule = "R3_water_m3_to_kg_x1000"
    elif (norm_name(bafu_en), bafu_unit) in R3_FOSSIL_LHV_TO_MJ and pub_fp == FP_ENERGY_NCV:
        scale, scale_rule = R3_FOSSIL_LHV_TO_MJ[(norm_name(bafu_en), bafu_unit)]
    elif bafu_unit in ("m3", "Nm3") and pub_fp == FP_VOLUME:
        scale = 1.0
        scale_rule = "exact_volume_m3"
    elif bafu_unit == "m2" and pub_fp == FP_AREA:
        scale = 1.0
        scale_rule = "exact_area_m2"
    elif bafu_unit == "m2a" and pub_fp == FP_AREA_TIME:
        scale = 1.0
        scale_rule = "exact_area_time_m2a"
    elif bafu_unit == "MJ" and pub_fp == FP_ENERGY_NCV:
        scale = 1.0
        scale_rule = "exact_energy_MJ"
    elif bafu_unit == "kBq" and pub_fp == FP_RADIO:
        scale = 1.0
        scale_rule = "exact_radio_kBq"
    elif bafu_unit == "Bq" and pub_fp == FP_RADIO:
        scale = 0.001
        scale_rule = "R3_Bq_to_kBq_div1000"
    else:
        return None

    # C-10: `Transformation, to ...` maps to EF 3.1 `Output` land-transformation flows.
    eff_dir = "OUTPUT" if ef_guards.is_land_transformation_to(bafu_en, str(cand.get("en") or ""), str(cand.get("comp") or "")) else bafu_dir.upper()
    score = 0
    if cand.get("is_nonreg_default"):
        score += 1000
    if (str(cand.get("id") or ""), eff_dir) in char_platform_pairs and cand.get("is_ef31_char"):
        score += 500
    elif cand.get("is_ef31_char"):
        score += 300
    elif cand.get("is_platform_char"):
        score += 100
    if pub_fp == bafu_fp:
        score += 50
    if norm_name(str(cand.get("en") or "")) == norm_name(bafu_en):
        score += 20
    return (score, scale, scale_rule)


def _is_candidate_blocked(
    cand: Mapping[str, Any],
    *,
    bafu_en: str,
    cas: str,
    risk_family: str | None,
) -> bool:
    """Block retired uncharacterized legacy ELCD flows, EF-16 duplicate soil flows, EF-05 N2 collisions, and unchar risk-family targets."""
    cid = str(cand.get("id") or "").lower()
    if cid in BLOCKED_LEGACY_ELCD_UUIDS or cid in BLOCKED_EF16_DUPLICATE_SOIL_UUIDS:
        return True
    if ef_guards.is_legacy_uncharacterized_elcd_flow(
        str(cand.get("version") or ""),
        is_ef31_char=bool(cand.get("is_ef31_char")),
        is_platform_char=bool(cand.get("is_platform_char")),
    ):
        return True
    # EF-05 scientific guardrail: N2 (CAS 7727-37-9) must NEVER match `Nitrogen, organic bound` flows,
    # and conversely BAFU `Nitrogen, organic bound` (polluted with CAS 7727-37-9 in EcoSpold1) must
    # NEVER fall through via CAS 7727-37-9 onto `dinitrogen` (CF=0).
    src_is_organic_bound_n = "organic bound" in norm_name(bafu_en)
    cand_en_norm = norm_name(str(cand.get("en") or ""))
    if norm_cas(cas) == ef_guards.SCIENTIFIC_GUARDRAIL_N2_CAS:
        if src_is_organic_bound_n:
            if "dinitrogen" in cand_en_norm or cand_en_norm == "nitrogen":
                return True
        else:
            if cid in BLOCKED_EF05_N2_WRONG_CAS_UUIDS or "organic bound" in cand_en_norm:
                return True
    # EF-03 / EF-11..EF-16 risk families require EF 3.1 characterized targets (`is_ef31_char=True`).
    if risk_family is not None and not bool(cand.get("is_ef31_char")):
        return True
    if ef_guards.classify_ef31_risk_family(
        str(cand.get("en") or ""),
        str(cand.get("cas") or ""),
        compartment=str(cand.get("comp") or ""),
    ) is not None and not bool(cand.get("is_ef31_char")):
        return True
    return False


def evaluate_bafu_stale_multiversion_st100(
    pub_ef_st100_rows: Sequence[Mapping[str, Any]],
    pub_proc_st100_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """C-12 Redline #5: Audit multi-version `state_code=100` residuals across public flows and processes."""
    tables = {
        "flows": {
            **verify.audit_stale_multiversion_st100(pub_ef_st100_rows, table_name="flows"),
            "readonly_check_sql": verify.build_stale_multiversion_st100_sql("flows"),
        },
        "processes": {
            **verify.audit_stale_multiversion_st100(pub_proc_st100_rows, table_name="processes"),
            "readonly_check_sql": verify.build_stale_multiversion_st100_sql("processes"),
        },
    }
    stale_ok = all(t["status"] == "PASS" for t in tables.values())
    return {
        "status": "PASS" if stale_ok else "FAIL",
        "tables": tables,
    }


def match_bafu_elementary_flow(
    *,
    bafu_en: str,
    bafu_fp: str,
    cas: str,
    src_dir: str,
    src_cat: str,
    src_sub: str,
    src_unit: str,
    pub_by_name_comp: Mapping[tuple[str, str], list[dict[str, Any]]],
    pub_by_cas_comp: Mapping[tuple[str, str], list[dict[str, Any]]],
    pub_by_syn_comp: Mapping[tuple[str, str], list[dict[str, Any]]],
    char_platform_pairs: set[tuple[str, str]],
) -> dict[str, Any] | None:
    """Deterministic C-09/C-10 hardened matcher for one BAFU elementary flow against public st=100 EF 3.1."""
    src_dir_norm = (src_dir or "").strip().lower()
    src_cat_norm = (src_cat or "").strip().lower()
    src_sub_norm = (src_sub or "").strip().lower()
    target_comps = ECOSPOLD1_TO_ILCD_COMPARTMENTS.get((src_dir_norm, src_cat_norm, src_sub_norm), [])
    if not target_comps:
        return None
    cand_names = generate_candidate_names(bafu_en, src_cat_norm, src_sub_norm)
    norm_src_cas = norm_cas(cas)
    is_origin_sensitive = ef_guards.is_origin_sensitive_flow(bafu_en)
    src_risk_comp = f"{src_cat_norm} / {src_sub_norm}"
    risk_family = ef_guards.classify_ef31_risk_family(bafu_en, norm_src_cas, compartment=src_risk_comp)
    fluoro_key = detect_fluorinated_gas_rule_key(bafu_en, norm_src_cas)

    best_hit: tuple[int, int, str, dict[str, Any], float, str] | None = None

    # 0. C-09: Explicit CF-gated (`is_ef31_char=True`) fluorinated gas / split-PFC rule FIRST!
    if fluoro_key is not None and fluoro_key in FLUORINATED_GAS_CF_GATED_RULES:
        frule = FLUORINATED_GAS_CF_GATED_RULES[fluoro_key]
        blocked_uuids = frule["blocked_uuids"]
        blocked_cas = frule["blocked_cas"]
        target_cas = norm_cas(frule["canonical_cas"])
        for comp_idx, ilcd_comp in enumerate(target_comps):
            comp_bonus = (10 - comp_idx) * 2000
            pool: list[dict[str, Any]] = []
            for cname in frule["canonical_names"]:
                pool.extend(pub_by_name_comp.get((norm_name(cname), ilcd_comp), []))
            if target_cas:
                pool.extend(pub_by_cas_comp.get((target_cas, ilcd_comp), []))
            seen_ids: set[str] = set()
            for cand in pool:
                cid = str(cand.get("id") or "").lower()
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
                if cid in blocked_uuids or norm_cas(cand.get("cas")) in blocked_cas:
                    continue
                if not bool(cand.get("is_ef31_char")):
                    continue
                if _is_candidate_blocked(cand, bafu_en=bafu_en, cas=norm_src_cas, risk_family="EF-03"):
                    continue
                scored = score_bafu_public_candidate(
                    cand,
                    bafu_fp=bafu_fp,
                    bafu_unit=src_unit,
                    bafu_dir=src_dir,
                    bafu_en=bafu_en,
                    char_platform_pairs=char_platform_pairs,
                )
                if scored is None:
                    continue
                sc, scale, srule = scored
                total_sc = comp_bonus + sc + 500
                if best_hit is None or total_sc > best_hit[0]:
                    best_hit = (total_sc, comp_idx, f"T4_tier1_fluoro_cf_gated:{fluoro_key}", cand, scale, srule)
        if best_hit is not None:
            _, comp_idx, tier_name, cand, scale, srule = best_hit
            return {
                "comp_idx": comp_idx,
                "tier_name": tier_name,
                "cand": cand,
                "scale": scale,
                "scale_rule": srule,
                "target_exchange_direction": "",
            }

    for comp_idx, ilcd_comp in enumerate(target_comps):
        comp_bonus = (10 - comp_idx) * 2000

        # 1. Exact name/alias + exact compartment (verifying CAS compatibility and legacy ELCD / risk-family guards)
        for name_idx, cname in enumerate(cand_names):
            for cand in pub_by_name_comp.get((cname, ilcd_comp), []):
                if _is_candidate_blocked(cand, bafu_en=bafu_en, cas=norm_src_cas, risk_family=risk_family):
                    continue
                cand_cas = norm_cas(cand.get("cas"))
                if norm_src_cas and cand_cas and norm_src_cas != cand_cas:
                    continue
                scored = score_bafu_public_candidate(
                    cand,
                    bafu_fp=bafu_fp,
                    bafu_unit=src_unit,
                    bafu_dir=src_dir,
                    bafu_en=bafu_en,
                    char_platform_pairs=char_platform_pairs,
                )
                if scored is None:
                    continue
                sc, scale, srule = scored
                tier_name = (
                    "T4_tier1_exact_name_cas_comp"
                    if (name_idx == 0 and norm_src_cas and cand_cas == norm_src_cas)
                    else ("T4_tier1_exact_name_comp" if name_idx == 0 else "T4_tier2_canonical_alias_comp")
                )
                total_sc = (
                    comp_bonus
                    + sc
                    + (200 if name_idx == 0 else 150)
                    + (100 if (norm_src_cas and cand_cas == norm_src_cas) else 0)
                )
                if best_hit is None or total_sc > best_hit[0]:
                    best_hit = (total_sc, comp_idx, tier_name, cand, scale, srule)

        # 2. Exact CAS + exact compartment (skip origin-sensitive gases & water; preserve 5 ionic metal CAS!)
        if norm_src_cas and not is_origin_sensitive:
            for cand in pub_by_cas_comp.get((norm_src_cas, ilcd_comp), []):
                if _is_candidate_blocked(cand, bafu_en=bafu_en, cas=norm_src_cas, risk_family=risk_family):
                    continue
                scored = score_bafu_public_candidate(
                    cand,
                    bafu_fp=bafu_fp,
                    bafu_unit=src_unit,
                    bafu_dir=src_dir,
                    bafu_en=bafu_en,
                    char_platform_pairs=char_platform_pairs,
                )
                if scored is None:
                    continue
                sc, scale, srule = scored
                total_sc = comp_bonus + sc + 180
                if best_hit is None or total_sc > best_hit[0]:
                    best_hit = (total_sc, comp_idx, "T4_tier1_exact_cas_comp", cand, scale, srule)

        # 3. Synonym + exact compartment (C-09 hardened: enforce is_origin_sensitive, disallow unreviewed
        #    empty-CAS synonym jumps, block dirty EF-02/EF-07/EF-14 collisions, and block risk families).
        if not is_origin_sensitive and (best_hit is None or best_hit[1] > comp_idx):
            for cname in cand_names[:2]:
                for cand in pub_by_syn_comp.get((cname, ilcd_comp), []):
                    if _is_candidate_blocked(cand, bafu_en=bafu_en, cas=norm_src_cas, risk_family=risk_family):
                        continue
                    if not ef_guards.is_synonym_match_safe(
                        bafu_en,
                        norm_src_cas,
                        str(cand.get("en") or ""),
                        str(cand.get("cas") or ""),
                        allow_unreviewed_empty_cas=False,
                        reviewed_empty_cas_pairs=REVIEWED_BAFU_EMPTY_CAS_SYNONYM_PAIRS,
                    ):
                        continue
                    scored = score_bafu_public_candidate(
                        cand,
                        bafu_fp=bafu_fp,
                        bafu_unit=src_unit,
                        bafu_dir=src_dir,
                        bafu_en=bafu_en,
                        char_platform_pairs=char_platform_pairs,
                    )
                    if scored is None:
                        continue
                    sc, scale, srule = scored
                    total_sc = comp_bonus + sc + 80
                    if best_hit is None or total_sc > best_hit[0]:
                        best_hit = (total_sc, comp_idx, "T4_tier2_synonym_comp", cand, scale, srule)

    if best_hit is None:
        return None
    _, comp_idx, tier_name, cand, scale, srule = best_hit
    target_dir = ""
    if ef_guards.is_land_transformation_to(bafu_en, str(cand.get("en") or ""), str(cand.get("comp") or "")):
        # C-10: EF 3.1 Land use (`b2ad6890`) defines all `Transformation, to` flows as `Output`.
        target_dir = "Output"
    return {
        "comp_idx": comp_idx,
        "tier_name": tier_name,
        "cand": cand,
        "scale": scale,
        "scale_rule": srule,
        "target_exchange_direction": target_dir,
    }


def build_ilcd_categorization_block(comp_path: str) -> dict[str, Any] | None:
    parts = [p.strip() for p in comp_path.split("/") if p.strip()]
    cats = []
    for idx, p in enumerate(parts):
        hit = ILCD_EF_CAT_LOOKUP.get((idx, p.lower()))
        if not hit:
            return None
        cid, exact_txt = hit
        cats.append({"@level": str(idx), "@catId": cid, "#text": exact_txt})
    if not cats:
        return None
    return {"common:elementaryFlowCategorization": {"common:category": cats}}


def build_cleaned_bafu_state() -> dict[str, Any]:
    t0 = time.monotonic()
    P3_DIR.mkdir(parents=True, exist_ok=True)
    valid_locs = load_valid_tidas_locations()

    print("[P3] Loading frozen P1 snapshots, source_2026_index, crosswalk, LCIA, and benchmark...")
    src2026: dict[str, dict[str, Any]] = {}
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            src2026[rec["process_uuid"].lower()] = rec

    bafu_flows_raw: dict[str, dict[str, Any]] = {}
    with gzip.open(SNAP_DIR / "bafu_flows.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            bafu_flows_raw[rec["id"].lower()] = rec

    bafu_procs_raw: dict[str, dict[str, Any]] = {}
    extra_oct_procs: list[dict[str, Any]] = []
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            uid = rec["id"].lower()
            if uid in src2026:
                bafu_procs_raw[uid] = rec
            else:
                extra_oct_procs.append(rec)

    bafu_sources: dict[str, dict[str, Any]] = {}
    with gzip.open(SNAP_DIR / "bafu_sources.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            bafu_sources[rec["id"].lower()] = rec

    bafu_fps: list[dict[str, Any]] = []
    with gzip.open(SNAP_DIR / "bafu_flowproperties.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            bafu_fps.append(json.loads(line))

    bafu_ugs: list[dict[str, Any]] = []
    with gzip.open(SNAP_DIR / "bafu_unitgroups.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            bafu_ugs.append(json.loads(line))

    # Public FP/UG info
    pub_fp_ug = json.loads((SNAP_DIR / "public_canonical_fp_ug.json").read_text(encoding="utf-8"))
    ug_ref_unit: dict[str, str] = {}
    for u in pub_fp_ug["unitgroups"]:
        ref_id = str(u.get("ref_unit_iid", ""))
        for item in ensure_list(u.get("units")):
            if str(item.get("@dataSetInternalID")) == ref_id or str(item.get("iid")) == ref_id:
                ug_ref_unit[u["id"].lower()] = str(item.get("name", ""))
    for u in bafu_ugs:
        ugds = u["json_ordered"]["unitGroupDataSet"]
        ref_id = str(ugds["unitGroupInformation"]["quantitativeReference"]["referenceToReferenceUnit"])
        for item in ensure_list(ugds["units"]["unit"]):
            if str(item.get("@dataSetInternalID")) == ref_id:
                ug_ref_unit[u["id"].lower()] = str(item.get("name", ""))

    fp_ref_unit: dict[str, str] = {}
    for fp in pub_fp_ug["flowproperties"]:
        fp_ref_unit[fp["id"].lower()] = ug_ref_unit.get(str(fp.get("ug_id", "")).lower(), "?")
    for fp in bafu_fps:
        ug_id = str(
            fp["json_ordered"]["flowPropertyDataSet"]["flowPropertiesInformation"]["quantitativeReference"][
                "referenceToReferenceUnitGroup"
            ]["@refObjectId"]
        ).lower()
        fp_ref_unit[fp["id"].lower()] = ug_ref_unit.get(ug_id, "?")

    # Load Platform LCIA nonregional_defaults + flow_factors.json.gz
    nonreg_defaults_data = json.loads((PLATFORM_LCIA_DIR / "nonregional_defaults.json").read_text(encoding="utf-8"))
    nonreg_default_uuids: set[str] = set()
    nonreg_default_cfs: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    for m in nonreg_defaults_data.get("methods") or []:
        mid = str(m.get("method_id", "")).lower()
        for alt in m.get("alternatives") or []:
            fid = str(alt.get("flow_id", "")).lower()
            d = str(alt.get("direction", "")).upper()
            vbits = alt.get("value_bits")
            if fid:
                nonreg_default_uuids.add(fid)
                if mid and d and vbits:
                    val = struct.unpack(">d", bytes.fromhex(vbits))[0]
                    nonreg_default_cfs[(fid, d)][mid] = float(val)

    platform_ff = json.loads(gzip.open(PLATFORM_LCIA_DIR / "flow_factors.json.gz", "rt", encoding="utf-8").read())
    char_platform_pairs: set[tuple[str, str]] = set()
    char_platform_uuids: set[str] = set()
    ef31_method_ids = set(d456.EF31_METHOD_TO_BENCH_COL.keys())
    char_ef31_uuids: set[str] = set()
    for k, entry in platform_ff.items():
        fid, d = k.split(":")
        fidl = fid.lower()
        char_platform_pairs.add((fidl, d.upper()))
        char_platform_uuids.add(fidl)
        for fac in entry.get("factor") or []:
            if str(fac.get("key", "")).lower() in ef31_method_ids and float(fac.get("value") or 0) != 0.0:
                char_ef31_uuids.add(fidl)
                break

    # Load DB st=100 LCIA methods & factors for exact DB coverage comparison
    db_lcia_meta = json.loads((SNAP_DIR / "lciamethods_metadata.json").read_text(encoding="utf-8"))
    meta_list = db_lcia_meta if isinstance(db_lcia_meta, list) else (db_lcia_meta.get("methods") or db_lcia_meta.get("lciamethods") or [])
    db_st100_method_ids = {
        m["id"].lower() for m in meta_list if isinstance(m, dict) and m.get("state_code") == 100
    }
    # Note: also extract DB st=100 method IDs from d5_lcia_coverage_report.json if metadata format differs
    d5_prev = json.loads((WS_OUT / "d5_lcia_coverage_report.json").read_text(encoding="utf-8"))
    if not db_st100_method_ids:
        db_st100_method_ids = {m["method_id"].lower() for m in d5_prev.get("db_st100_method_coverage") or []}

    # Index ALL 94,001 public st=100 elementary flows!
    print("[P3] Indexing 94,001 public st=100 elementary flows...")
    pub_ef_by_id: dict[str, dict[str, Any]] = {}
    pub_ef_st100_rows: list[dict[str, Any]] = []
    pub_by_cas_comp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_by_name_comp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_by_syn_comp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_en_to_zh: dict[str, str] = {}

    with gzip.open(SNAP_DIR / "public_canonical_ef_pool.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            fid = r["id"].lower()
            ver = r["version"].strip()
            pub_ef_st100_rows.append({"id": fid, "version": ver, "state_code": 100})
            en = ef_guards.unescape_synonym_text(get_en(r.get("base_name")))
            zh = get_zh(r.get("base_name"))
            if en and zh:
                pub_en_to_zh.setdefault(norm_name(en), zh)
            cas = norm_cas(r.get("cas_number"))
            comp = extract_ilcd_compartment(r.get("classification"))
            fps = ensure_list(r.get("flow_properties"))
            ref_iid = str(r.get("ref_fp_iid") or "0")
            fpid = ""
            for fp in fps:
                if isinstance(fp, dict) and str(fp.get("@dataSetInternalID")) == ref_iid:
                    fpid = str((fp.get("referenceToFlowPropertyDataSet") or {}).get("@refObjectId", "")).lower()
                    break
            if not fpid and fps and isinstance(fps[0], dict):
                fpid = str((fps[0].get("referenceToFlowPropertyDataSet") or {}).get("@refObjectId", "")).lower()
            entry = {
                "id": fid,
                "version": ver,
                "en": en,
                "zh": zh,
                "cas": cas,
                "comp": comp,
                "fp_id": fpid,
                "ref_unit": fp_ref_unit.get(fpid, "?"),
                "is_nonreg_default": fid in nonreg_default_uuids,
                "is_ef31_char": fid in char_ef31_uuids,
                "is_platform_char": fid in char_platform_uuids,
            }
            pub_ef_by_id[fid] = entry
            if cas and comp:
                pub_by_cas_comp[(cas, comp)].append(entry)
            if en and comp:
                pub_by_name_comp[(norm_name(en), comp)].append(entry)
            # Also index English synonyms (C-09: decode XML entities BEFORE splitting on `;` and strip ECHA tags)
            syns = ensure_list(r.get("synonyms"))
            for s in syns:
                if isinstance(s, dict) and s.get("@xml:lang") == "en":
                    for tn in ef_guards.parse_clean_synonyms(str(s.get("#text", "")), min_len=3):
                        if comp:
                            pub_by_syn_comp[(tn, comp)].append(entry)

    # Also harvest reviewed public st=100 process ZH names for T10
    pub_proc_en_to_zh: dict[str, str] = {}
    pub_proc_st100_rows: list[dict[str, Any]] = []
    with gzip.open(SNAP_DIR / "public_st100_processes_qref.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r.get("id") and r.get("version"):
                pub_proc_st100_rows.append(
                    {"id": str(r["id"]).lower(), "version": str(r["version"]).strip(), "state_code": 100}
                )
            en = get_en(r.get("base_name") or r.get("name"))
            zh = get_zh(r.get("base_name") or r.get("name"))
            if en and zh:
                pub_proc_en_to_zh.setdefault(norm_name(en), zh)

    # -------------------------------------------------------------------------
    # STEP A: Recover TRUE 2026 XML metadata for all 3,329 BAFU private EFs
    # (100% exact 1:1 ordinal alignment proved across all 420,063 exchanges!)
    # -------------------------------------------------------------------------
    ef_ids = {
        fid
        for fid, r in bafu_flows_raw.items()
        if (r["json_ordered"]["flowDataSet"].get("modellingAndValidation", {}).get("LCIMethod", {}).get("typeOfDataSet") == "Elementary flow")
    }
    ef_true_src: dict[str, dict[str, Any]] = {}
    ef_ref_counts: Counter[str] = Counter()
    for uid, prow in bafu_procs_raw.items():
        db_exs = ensure_list(prow["json_ordered"]["processDataSet"]["exchanges"]["exchange"])
        src_exs = src2026[uid]["exchanges"]
        assert len(db_exs) == len(src_exs), f"Exchange count mismatch on {uid}"
        for dex, sex in zip(db_exs, src_exs):
            fid = str(dex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid not in ef_ids:
                continue
            ef_ref_counts[fid] += 1
            if fid not in ef_true_src:
                ef_true_src[fid] = {
                    "direction": (sex.get("direction") or "").strip().lower(),
                    "category": (sex.get("category") or "").strip().lower(),
                    "sub_category": (sex.get("sub_category") or "").strip().lower(),
                    "unit": (sex.get("unit") or "").strip(),
                    "cas": norm_cas(sex.get("cas_number")),
                    "src_name": (sex.get("name") or "").strip(),
                }

    # -------------------------------------------------------------------------
    # STEP B: WAVE 2A (T4) — High-Precision Public st=100 EF Matching (C-09 / C-10 hardened)
    # -------------------------------------------------------------------------
    print("[P3] Running T4 high-precision public st=100 EF matching using true source XML compartments...")

    t4_ef_map: dict[str, dict[str, Any]] = {}  # bafu_ef_id -> mapping record
    t4_tier_flows: Counter[str] = Counter()
    t4_tier_refs: Counter[str] = Counter()

    for fid in sorted(ef_ids):
        frow = bafu_flows_raw[fid]
        fdoc = frow["json_ordered"]
        bafu_en = get_en(fdoc["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        bafu_fp = get_flow_ref_fp_id(fdoc)
        bafu_cas = norm_cas(fdoc["flowDataSet"]["flowInformation"]["dataSetInformation"].get("CASNumber"))
        tsrc = ef_true_src.get(fid, {})
        src_dir = tsrc.get("direction", "output")
        src_cat = tsrc.get("category", "")
        src_sub = tsrc.get("sub_category", "")
        src_unit = tsrc.get("unit", "")
        cas = tsrc.get("cas") or bafu_cas
        refs = ef_ref_counts[fid]

        target_comps = ECOSPOLD1_TO_ILCD_COMPARTMENTS.get((src_dir, src_cat, src_sub), [])
        matched_res = match_bafu_elementary_flow(
            bafu_en=bafu_en,
            bafu_fp=bafu_fp,
            cas=cas,
            src_dir=src_dir,
            src_cat=src_cat,
            src_sub=src_sub,
            src_unit=src_unit,
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_platform_pairs,
        )

        if matched_res is not None:
            comp_idx = matched_res["comp_idx"]
            tier_name = matched_res["tier_name"]
            cand = matched_res["cand"]
            scale = matched_res["scale"]
            srule = matched_res["scale_rule"]
            target_dir = matched_res["target_exchange_direction"]
            t4_tier_flows[tier_name] += 1
            t4_tier_refs[tier_name] += refs
            t4_ef_map[fid] = {
                "bafu_flow_id": fid,
                "bafu_name": bafu_en,
                "bafu_cas": cas,
                "src_dir": src_dir,
                "src_comp": f"{src_cat} / {src_sub}",
                "src_unit": src_unit,
                "bafu_refs": refs,
                "matched": True,
                "match_tier": tier_name,
                "comp_fallback_level": comp_idx,
                "target_public_id": cand["id"],
                "target_public_ver": cand["version"],
                "target_public_name": cand["en"],
                "target_public_zh": cand["zh"],
                "target_public_comp": cand["comp"],
                "target_public_fp": cand["fp_id"],
                "target_public_unit": cand["ref_unit"],
                "target_exchange_direction": target_dir,
                "amount_scale_from_src": scale,
                "scale_rule": srule,
                "is_ef31_char": cand["is_ef31_char"],
                "is_nonreg_default": cand["is_nonreg_default"],
            }
        else:
            t4_tier_flows["T4_unmatched_keep_private_repaired"] += 1
            t4_tier_refs["T4_unmatched_keep_private_repaired"] += refs
            t4_ef_map[fid] = {
                "bafu_flow_id": fid,
                "bafu_name": bafu_en,
                "bafu_cas": cas,
                "src_dir": src_dir,
                "src_comp": f"{src_cat} / {src_sub}",
                "src_unit": src_unit,
                "bafu_refs": refs,
                "matched": False,
                "match_tier": "T4_unmatched_keep_private_repaired",
                "comp_fallback_level": -1,
                "target_public_id": "",
                "target_public_ver": "",
                "target_public_name": "",
                "target_public_zh": "",
                "target_public_comp": target_comps[0] if target_comps else "",
                "target_public_fp": bafu_fp,
                "target_public_unit": fp_ref_unit.get(bafu_fp, "?"),
                "target_exchange_direction": "",
                "amount_scale_from_src": (0.001 if (src_unit == "Bq" and fp_ref_unit.get(bafu_fp) == "kBq") else 1.0),
                "scale_rule": ("R3_Bq_to_kBq_div1000" if (src_unit == "Bq" and fp_ref_unit.get(bafu_fp) == "kBq") else "keep_private"),
                "is_ef31_char": False,
                "is_nonreg_default": False,
            }

    matched_ef_flows = sum(1 for v in t4_ef_map.values() if v["matched"])
    matched_ef_refs = sum(v["bafu_refs"] for v in t4_ef_map.values() if v["matched"])
    total_ef_refs = sum(v["bafu_refs"] for v in t4_ef_map.values())
    print(
        f"[P3] T4 EF Matching Result: {matched_ef_flows}/{len(ef_ids)} flows "
        f"({100.0 * matched_ef_flows / len(ef_ids):.2f}%), "
        f"{matched_ef_refs:,}/{total_ef_refs:,} EF exchanges "
        f"({100.0 * matched_ef_refs / total_ef_refs:.2f}%)"
    )

    # -------------------------------------------------------------------------
    # STEP C: WAVE 1A (T1 R13-A) — Build Exact Geographic Flow Restoration Map
    # -------------------------------------------------------------------------
    print("[P3] Building Wave 1A (R13-A) geographic product flow restoration map...")
    new_to_olds: dict[str, set[str]] = defaultdict(set)
    target_loc_to_old2025: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    with (CMP_DIR / "flow-crosswalk/crosswalk.csv").open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            o = (row.get("old_flow_uuid") or "").strip().lower()
            n = (row.get("new_flow_uuid") or "").strip().lower()
            if o and n:
                new_to_olds[n].add(o)
                # Extract exact 2025 v2 location from old_terminal_name_suffix or old_source_exchange_locations
                loc_raw = (row.get("old_terminal_name_suffix") or row.get("old_source_exchange_locations") or "").strip()
                if loc_raw and ";" not in loc_raw and "|" not in loc_raw:
                    target_loc_to_old2025[(n, loc_raw.lower())][o] += 1

    # R13-A applies strictly to Technosphere (Product / Waste) flows, never Elementary flows
    collapsed_targets = {n for n, olds in new_to_olds.items() if len(olds) > 1 and n not in ef_ids}
    # C-08: Build `exchange@number -> dataset_number` geography lookup BEFORE any proc_loc fallback!
    ds_num_to_loc, ds_num_name_to_loc = build_dataset_number_location_index(src2026)
    # Discover ALL (collapsed_target, orig_loc) pairs actually used in the 11,947 processes (1:1 ordinal!)
    r13a_pair_usage: Counter[tuple[str, str]] = Counter()
    r13a_dataset_number_resolutions: list[dict[str, Any]] = []
    r13a_empty_loc_fallbacks: list[dict[str, Any]] = []

    for uid, prow in bafu_procs_raw.items():
        pds = prow["json_ordered"]["processDataSet"]
        proc_loc = str(
            (pds.get("processInformation") or {})
            .get("geography", {})
            .get("locationOfOperationSupplyOrProduction", {})
            .get("@location", "")
        ).strip()
        db_exs = ensure_list(pds["exchanges"]["exchange"])
        src_exs = src2026[uid]["exchanges"]
        for dex, sex in zip(db_exs, src_exs):
            fid = str(dex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid not in collapsed_targets:
                continue
            orig_loc, loc_source = resolve_r13a_exchange_location(
                sex,
                proc_loc=proc_loc,
                ds_num_to_loc=ds_num_to_loc,
                ds_num_name_to_loc=ds_num_name_to_loc,
            )
            if loc_source in ("dataset_number_name", "dataset_number"):
                r13a_dataset_number_resolutions.append(
                    {
                        "process_uuid": uid,
                        "exchange_iid": str(dex.get("@dataSetInternalID")),
                        "exchange_number": str(sex.get("number") or ""),
                        "collapsed_flow_id": fid,
                        "resolved_loc": orig_loc,
                        "resolution_source": loc_source,
                    }
                )
            elif loc_source == "proc_loc_fallback":
                r13a_empty_loc_fallbacks.append(
                    {
                        "process_uuid": uid,
                        "exchange_iid": str(dex.get("@dataSetInternalID")),
                        "exchange_number": str(sex.get("number") or ""),
                        "collapsed_flow_id": fid,
                        "fallback_loc": orig_loc,
                    }
                )
            r13a_pair_usage[(fid, orig_loc)] += 1

    # Assign deterministic UUIDs for each (collapsed_target, orig_loc):
    # - Prefer unique original 2025 v2 UUID from crosswalk (0 collisions verified in live public.flows!)
    # - Fallback to deterministic UUIDv5 if brand-new 2026 geo or ambiguous old UUID
    r13a_geo_flow_id: dict[tuple[str, str], str] = {}
    used_new_uuids: set[str] = set(bafu_flows_raw.keys()) | set(pub_ef_by_id.keys())
    reused_2025_uuid_cnt = 0
    fresh_uuidv5_cnt = 0

    for fid, loc in sorted(r13a_pair_usage.keys()):
        olds_ctr = target_loc_to_old2025.get((fid, loc.lower()))
        chosen = ""
        if olds_ctr:
            top_old = olds_ctr.most_common(1)[0][0]
            if top_old not in used_new_uuids:
                chosen = top_old
                reused_2025_uuid_cnt += 1
        if not chosen:
            chosen = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tiangong-bafu-r13a:{fid}:{loc}")).lower()
            assert chosen not in used_new_uuids, f"UUIDv5 collision: {chosen}"
            fresh_uuidv5_cnt += 1
        used_new_uuids.add(chosen)
        r13a_geo_flow_id[(fid, loc)] = chosen

    print(
        f"[P3] R13-A Geo Flows to materialize: {len(r13a_geo_flow_id):,} "
        f"(reused 2025 v2 UUIDs={reused_2025_uuid_cnt:,}, new UUIDv5={fresh_uuidv5_cnt:,}, "
        f"empty-loc fallbacks={len(r13a_empty_loc_fallbacks)})"
    )

    # -------------------------------------------------------------------------
    # STEP D: Materialize Cleaned Flows (Wave 0 T2 + Wave 1A R13-A + Wave 2B T8 + Wave 3 T7/T10)
    # -------------------------------------------------------------------------
    print("[P3] Materializing cleaned BAFU flows in memory...")
    cleaned_flows: dict[str, dict[str, Any]] = {}  # flow_id -> {id, version, state_code, user_id, json_ordered}
    flow_change_tags: dict[str, list[str]] = {}
    t7_rewired_flows: list[dict[str, Any]] = []
    t8_fixes_log: list[dict[str, Any]] = []
    t10_flow_zh_added = 0
    r13a_new_flow_records: list[dict[str, Any]] = []

    def sanitize_flow_doc(
        fdoc: dict[str, Any],
        fid: str,
        *,
        is_new_geo: bool = False,
        orig_loc: str = "",
        ef_repair_comp: str = "",
    ) -> tuple[dict[str, Any], list[str]]:
        nonlocal t10_flow_zh_added
        doc = copy.deepcopy(fdoc)
        changes: list[str] = []
        fds = doc["flowDataSet"]
        fi = fds["flowInformation"]
        dsi = fi["dataSetInformation"]
        admin = fds["administrativeInformation"]
        deb = admin["dataEntryBy"]

        if is_new_geo:
            old_uuid = str(dsi.get("common:UUID", "")).strip()
            dsi["common:UUID"] = fid
            pub_own = admin.get("publicationAndOwnership")
            if isinstance(pub_own, dict):
                puri = pub_own.get("common:permanentDataSetURI")
                if isinstance(puri, str) and old_uuid and old_uuid in puri:
                    pub_own["common:permanentDataSetURI"] = puri.replace(old_uuid, fid)
                elif isinstance(puri, str):
                    pub_own["common:permanentDataSetURI"] = re.sub(
                        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                        fid,
                        puri,
                        flags=re.IGNORECASE,
                    )
            changes.append(f"r13a_uuid={fid}")

        # T8: Fix sentinel timestamp
        if deb.get("common:timeStamp") == SENTINEL_TS or not deb.get("common:timeStamp"):
            deb["common:timeStamp"] = CLEAN_IMPORT_TS
            changes.append("t8_fix_sentinel_timestamp")

        # T2/T8: Fix DummyWasteTreatment redundant name.flowProperties
        nm = dsi.get("name") or {}
        if fid == "ce3ed05b-5a70-582f-b09c-8c3d93457b25" and "flowProperties" in nm:
            del nm["flowProperties"]
            changes.append("t2_t8_remove_redundant_name_flowProperties")

        # T8: Fix the 5 "Water, embodied in product, XX" invalid "Other" classification
        ci = dsi.get("classificationInformation") or {}
        if '"@classId": "0"' in json.dumps(ci) and '"#text": "Other"' in json.dumps(ci):
            dsi["classificationInformation"] = copy.deepcopy(CPC_NATURAL_WATER)
            changes.append("t8_fix_cpc_natural_water_18000")

        # T4 fallback: If retained private EF had corrupted DB compartment, restore true ILCD compartment
        if ef_repair_comp:
            cat_blk = build_ilcd_categorization_block(ef_repair_comp)
            if cat_blk is not None:
                dsi["classificationInformation"] = cat_blk
                changes.append(f"t4_repair_private_ef_compartment={ef_repair_comp}")

        # R13-A: Record geography cleanly without violating tidas_locations_category.json enum!
        if is_new_geo and orig_loc:
            if orig_loc in valid_locs:
                fi["geography"] = {"locationOfSupply": orig_loc}
                changes.append(f"r13a_locationOfSupply={orig_loc}")
            else:
                # Preserve schema compliance: remove invalid enum if present, anchor orig_loc in mixAndLocationTypes
                fi.pop("geography", None)
                changes.append(f"r13a_non_enum_loc_in_mixAndLocationTypes={orig_loc}")
            # Append/set mixAndLocationTypes cleanly (preserving existing text if any, no duplicate @xml:lang)
            existing_mix = ensure_list(nm.get("mixAndLocationTypes"))
            en_mix = get_en(existing_mix)
            new_en_mix = f"{en_mix}; Geography: {orig_loc}" if en_mix and orig_loc not in en_mix else (en_mix or f"Geography: {orig_loc}")
            other_langs = [x for x in existing_mix if isinstance(x, dict) and x.get("@xml:lang") != "en"]
            nm["mixAndLocationTypes"] = [{"@xml:lang": "en", "#text": new_en_mix}] + other_langs

        # T7: Converge equivalent private FPs to public st=100 FPs
        cur_fp = get_flow_ref_fp_id(doc)
        if cur_fp == PRIV_FP_TIME_A:
            set_flow_ref_fp(doc, FP_TIME_H, "01.01.000", "Time / Duration (h)")
            changes.append("t7_fp_time_a_to_public_h")
        elif cur_fp == PRIV_FP_AMT_TKM:
            set_flow_ref_fp(doc, FP_GOODS_TKM, "03.00.000", "Goods transport (mass*distance)")
            changes.append("t7_fp_tkm_to_public_838aaa20")
        elif cur_fp == PRIV_FP_AMT_KM:
            set_flow_ref_fp(doc, FP_LENGTH, "03.00.000", "Length")
            changes.append("t7_fp_km_to_public_838aaa23")

        # T10: Add reviewed public ZH baseName ONLY if exact English match exists AND flow has no
        # English-only treatmentStandardsRoutes/mixAndLocationTypes (preventing name_segment_language_mismatch!)
        bn_list = ensure_list(nm.get("baseName"))
        en_bn = get_en(bn_list)
        has_other_name_segs = bool(nm.get("treatmentStandardsRoutes")) or bool(nm.get("mixAndLocationTypes"))
        if en_bn and not get_zh(bn_list) and not has_other_name_segs:
            zh_hit = pub_en_to_zh.get(norm_name(en_bn))
            if zh_hit:
                nm["baseName"] = bn_list + [{"@xml:lang": "zh", "#text": zh_hit}]
                t10_flow_zh_added += 1
                changes.append("t10_add_reviewed_public_zh")

        return doc, changes

    # Build the 3,7xx new R13-A geographic product flows
    for (collapsed_fid, orig_loc), new_fid in sorted(r13a_geo_flow_id.items()):
        base_row = bafu_flows_raw[collapsed_fid]
        new_doc, changes = sanitize_flow_doc(
            base_row["json_ordered"], new_fid, is_new_geo=True, orig_loc=orig_loc
        )
        ver = base_row["version"].strip()
        rec = {
            "id": new_fid,
            "version": ver,
            "state_code": 0,
            "user_id": BAFU_USER_ID,
            "json_ordered": new_doc,
            "parent_collapsed_id": collapsed_fid,
            "orig_loc": orig_loc,
        }
        cleaned_flows[new_fid] = rec
        flow_change_tags[new_fid] = list(changes)
        r13a_new_flow_records.append(rec)

    # Clean all existing retained non-collapsed & unmatched-EF BAFU flows
    # (Collapsed originals & remapped private EFs will become 0-inbound orphans for T11!)
    retired_collapsed_flows = {fid for fid, _ in r13a_pair_usage.keys()}
    retired_remapped_efs = {fid for fid, info in t4_ef_map.items() if info["matched"]}

    for fid, frow in sorted(bafu_flows_raw.items()):
        if fid in retired_collapsed_flows or fid in retired_remapped_efs:
            continue
        ef_repair = ""
        if fid in t4_ef_map and not t4_ef_map[fid]["matched"]:
            ef_repair = t4_ef_map[fid]["target_public_comp"]
        new_doc, changes = sanitize_flow_doc(
            frow["json_ordered"], fid, is_new_geo=False, ef_repair_comp=ef_repair
        )
        cleaned_flows[fid] = {
            "id": fid,
            "version": frow["version"].strip(),
            "state_code": 0,
            "user_id": BAFU_USER_ID,
            "json_ordered": new_doc,
        }
        flow_change_tags[fid] = list(changes)
        if any(c.startswith("t7_") for c in changes):
            t7_rewired_flows.append({"flow_id": fid, "version": frow["version"].strip(), "changes": ";".join(changes)})
        if any(c.startswith("t8_") or c.startswith("t2_") for c in changes):
            t8_fixes_log.append({"table": "flows", "id": fid, "version": frow["version"].strip(), "changes": ";".join(changes)})

    # -------------------------------------------------------------------------
    # STEP E: Transform ALL 11,947 Real BAFU Processes (T1 + T3 + T6 + T7 + T4 + T8 + T9 + T10)
    # -------------------------------------------------------------------------
    print("[P3] Transforming all 11,947 BAFU processes across Waves 1-3...")
    cleaned_procs: dict[str, dict[str, Any]] = {}
    proc_change_tags: dict[str, set[str]] = defaultdict(set)
    r13a_target_procs: dict[tuple[str, str], set[str]] = defaultdict(set)
    t4_ef_procs: dict[str, set[str]] = defaultdict(set)
    t6_rule_procs: dict[str, set[str]] = defaultdict(set)
    t6_counters: Counter[str] = Counter()
    t9_counters: Counter[str] = Counter()
    t10_proc_zh_added = 0
    r13a_exchanges_rewired = 0
    t4_exchanges_remapped = 0

    REDUNDANT_UUID_TAIL_RE = re.compile(
        r"(?:\s*[\[(]?\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s*[\])]?\s*)+$",
        re.IGNORECASE,
    )

    STEEL_BROKEN_SRC_PROCS = {
        "1883bda0-ecf3-34bd-b95b-a7d55e2d5c70",
        "b38bbde0-a4b0-347f-8136-ce520abfa557",
    }
    STEEL_2025_SRC_REF = {
        "@type": "source data set",
        "@refObjectId": "64d973ef-4094-5f0a-9490-739bc8e46b80",
        "@version": "00.00.001",
        "@uri": "../sources/64d973ef-4094-5f0a-9490-739bc8e46b80.xml",
        "common:shortDescription": [
            {"@xml:lang": "en", "#text": "2025 - Update and suppl. LCI reinforcing steel - Zchokke"}
        ],
    }

    for uid, prow in sorted(bafu_procs_raw.items()):
        doc = copy.deepcopy(prow["json_ordered"])
        pds = doc["processDataSet"]
        pinfo = pds["processInformation"]
        dsi = pinfo["dataSetInformation"]
        proc_loc = str(
            (pinfo.get("geography") or {})
            .get("locationOfOperationSupplyOrProduction", {})
            .get("@location", "")
        ).strip()
        admin = pds["administrativeInformation"]
        deb = admin["dataEntryBy"]

        # T8: Fix process sentinel timestamp (207 processes)
        if deb.get("common:timeStamp") == SENTINEL_TS or not deb.get("common:timeStamp"):
            deb["common:timeStamp"] = CLEAN_IMPORT_TS
            t9_counters["t8_proc_sentinel_timestamp_fixed"] += 1
            proc_change_tags[uid].add("t8_proc_sentinel_ts")

        # T1/T3: Fix Hot rolling (410bb294) QRef Redline 1 (EF iid=22 -> Product iid=53)
        if uid == "410bb294-5c41-3954-963d-51e9e00acba1":
            pinfo["quantitativeReference"]["referenceToReferenceFlow"] = "53"
            pinfo["quantitativeReference"]["functionalUnitOrOther"] = [
                {"@xml:lang": "en", "#text": "1 kg Hot rolling, steel"}
            ]
            t6_counters["t1_hot_rolling_qref_fixed"] += 1
            proc_change_tags[uid].add("t1_hot_rolling_qref")

        # T9: Replace .foundry local paths in common:other.tiangongfoundry:sourceExchangeCompleteness
        c_other = dsi.get("common:other")
        if isinstance(c_other, dict):
            sec = c_other.get("tiangongfoundry:sourceExchangeCompleteness")
            for item in ensure_list(sec):
                if isinstance(item, dict) and isinstance(item.get("evidence"), dict):
                    sf = str(item["evidence"].get("source_file", ""))
                    if ".foundry" in sf:
                        item["evidence"]["source_file"] = f"source_archive:BAFU-2026-v1/process_{uid}.xml"
                        t9_counters["t9_foundry_locator_sanitized"] += 1
                        proc_change_tags[uid].add("t9_foundry_locator")

        # T9: Strip redundant trailing UUID tokens in common:generalComment
        gc = dsi.get("common:generalComment")
        if gc is not None:
            for item in ensure_list(gc):
                if isinstance(item, dict) and isinstance(item.get("#text"), str):
                    orig_txt = item["#text"]
                    new_txt = REDUNDANT_UUID_TAIL_RE.sub("", orig_txt).rstrip(" ;|,-")
                    if new_txt and new_txt != orig_txt:
                        item["#text"] = new_txt
                        t9_counters["t9_redundant_terminal_uuid_stripped"] += 1
                        proc_change_tags[uid].add("t9_terminal_uuid")

        # T9: Repair 2 broken steel publication source references
        if uid in STEEL_BROKEN_SRC_PROCS:
            dstr = pds.setdefault("modellingAndValidation", {}).setdefault(
                "dataSourcesTreatmentAndRepresentativeness", {}
            )
            existing_ds = ensure_list(dstr.get("referenceToDataSource"))
            if not any(
                isinstance(x, dict) and str(x.get("@refObjectId", "")).lower() == "64d973ef-4094-5f0a-9490-739bc8e46b80"
                for x in existing_ds
            ):
                dstr["referenceToDataSource"] = existing_ds + [copy.deepcopy(STEEL_2025_SRC_REF)]
                t9_counters["t9_steel_2025_source_ref_added"] += 1
                proc_change_tags[uid].add("t9_steel_source_ref")

        # T10: Reviewed public ZH process baseName (zero machine translation!)
        pnm = dsi.get("name") or {}
        pbn = ensure_list(pnm.get("baseName"))
        p_en = get_en(pbn)
        if p_en and not get_zh(pbn):
            zh_hit = pub_proc_en_to_zh.get(norm_name(p_en))
            if zh_hit:
                pnm["baseName"] = pbn + [{"@xml:lang": "zh", "#text": zh_hit}]
                t10_proc_zh_added += 1
                proc_change_tags[uid].add("t10_proc_zh")

        # Transform ALL exchanges 1:1 with source_2026_index!
        db_exs = ensure_list(pds["exchanges"]["exchange"])
        src_exs = src2026[uid]["exchanges"]
        qref_iid = str(pinfo["quantitativeReference"]["referenceToReferenceFlow"])

        for dex, sex in zip(db_exs, src_exs):
            fid = str(dex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            src_unit = (sex.get("unit") or "").strip()
            src_amt = float(sex.get("mean_value") or 0.0)
            db_amt = float(dex.get("meanAmount") or 0.0)
            is_qref = str(dex.get("@dataSetInternalID")) == qref_iid

            # 1) Elementary flow remapping (Wave 2A T4) + unit normalization (Bq->kBq, Water kg->m3, km->m, kWh->MJ)
            if fid in t4_ef_map:
                m = t4_ef_map[fid]
                target_amt = src_amt * float(m["amount_scale_from_src"])
                if m["matched"]:
                    pub_id = m["target_public_id"]
                    pub_ver = m["target_public_ver"]
                    pub_nm = m["target_public_name"]
                    pub_zh = m["target_public_zh"]
                    sd = [{"@xml:lang": "en", "#text": pub_nm}]
                    if pub_zh:
                        sd.append({"@xml:lang": "zh", "#text": pub_zh})
                    dex["referenceToFlowDataSet"] = {
                        "@type": "flow data set",
                        "@refObjectId": pub_id,
                        "@version": pub_ver,
                        "@uri": f"../flows/{pub_id}.xml",
                        "common:shortDescription": sd,
                    }
                    # C-10: Flip `Transformation, to` land-use exchanges from Input -> Output to match EF 3.1 `b2ad6890`.
                    target_dir = str(m.get("target_exchange_direction") or "").strip()
                    if target_dir and str(dex.get("exchangeDirection") or "") != target_dir:
                        dex["exchangeDirection"] = target_dir
                        t6_counters["t4_land_transformation_to_output_dir_flip"] += 1
                        proc_change_tags[uid].add("t4_land_trans_to_output")
                    t4_exchanges_remapped += 1
                    t4_ef_procs[fid].add(uid)
                    proc_change_tags[uid].add("t4_ef_remap")
                if abs(target_amt - db_amt) > 1e-12 * max(abs(target_amt), abs(db_amt), 1.0):
                    sval = format_amount_str(target_amt)
                    dex["meanAmount"] = sval
                    dex["resultingAmount"] = sval
                    t6_counters[f"ef_unit_fix:{m['scale_rule']}"] += 1
                    t6_rule_procs[f"ef_unit_fix:{m['scale_rule']}"].add(uid)
                    proc_change_tags[uid].add(f"ef_unit_fix:{m['scale_rule']}")
            else:
                # 2) Technosphere / Product / Waste flow:
                #    (a) Wave 1A R13-A geographic flow restoration (C-08: resolve exchange@number -> dataset_number first!)
                orig_loc = (sex.get("location") or "").strip()
                if fid in collapsed_targets:
                    use_loc, _loc_source = resolve_r13a_exchange_location(
                        sex,
                        proc_loc=proc_loc,
                        ds_num_to_loc=ds_num_to_loc,
                        ds_num_name_to_loc=ds_num_name_to_loc,
                    )
                    new_fid = r13a_geo_flow_id[(fid, use_loc)]
                    new_ver = cleaned_flows[new_fid]["version"]
                    ref = dex["referenceToFlowDataSet"]
                    ref["@refObjectId"] = new_fid
                    ref["@version"] = new_ver
                    ref["@uri"] = f"../flows/{new_fid}.xml"
                    dex["location"] = use_loc
                    r13a_exchanges_rewired += 1
                    r13a_target_procs[(fid, use_loc)].add(uid)
                    proc_change_tags[uid].add("r13a_rewire")
                    fid = new_fid
                elif orig_loc and not dex.get("location"):
                    # Preserve non-collapsed exchange location cleanly too!
                    dex["location"] = orig_loc

                #    (b) Wave 1B T6 + T7 exact physical unit alignment against target flow's FINAL refUnit!
                final_fp = get_flow_ref_fp_id(cleaned_flows[fid]["json_ordered"])
                final_unit = fp_ref_unit.get(final_fp, "?")

                desired_factor: float | None = None
                rule_tag = ""
                if src_unit == "tkm" and final_unit == "t*km":
                    desired_factor = 1.0
                    rule_tag = "t6_freight_tkm_fix_div1000"
                elif src_unit == "kWh" and final_unit == "MJ":
                    desired_factor = 3.6
                    rule_tag = "t6_elec_kWh_to_MJ_x3.6"
                elif src_unit == "km" and final_unit == "m":
                    desired_factor = 1000.0
                    rule_tag = "t6_length_km_to_m_x1000"
                elif src_unit == "ha" and final_unit == "m2":
                    desired_factor = 10000.0
                    rule_tag = "t6_area_ha_to_m2_x10000"
                elif src_unit == "hr" and final_unit == "h":
                    desired_factor = 1.0
                    rule_tag = "t6_t7_time_hr_to_public_h"
                elif src_unit == "kmy" and final_unit == "m*a":
                    desired_factor = 1000.0
                    rule_tag = "t6_kmy_to_ma_x1000"

                if desired_factor is not None:
                    target_amt = src_amt * desired_factor
                    if abs(target_amt - db_amt) > 1e-9 * max(abs(target_amt), abs(db_amt), 1.0):
                        sval = format_amount_str(target_amt)
                        dex["meanAmount"] = sval
                        dex["resultingAmount"] = sval
                        t6_counters[rule_tag] += 1
                        t6_rule_procs[rule_tag].add(uid)
                        proc_change_tags[uid].add(rule_tag)
                        if is_qref:
                            t6_counters[f"{rule_tag}:qref"] += 1

        cleaned_procs[uid] = {
            "id": uid,
            "version": prow["version"].strip(),
            "state_code": 0,
            "user_id": BAFU_USER_ID,
            "json_ordered": doc,
        }

    print(
        f"[P3] Processes transformed: {len(cleaned_procs):,}, R13-A exchanges rewired: {r13a_exchanges_rewired:,}, "
        f"T4 EF exchanges remapped: {t4_exchanges_remapped:,}"
    )
    print(f"[P3] T6 unit fixes: {dict(t6_counters)}")
    print(f"[P3] T9 hygiene fixes: {dict(t9_counters)}")
    print(f"[P3] T10 reviewed public ZH added: flows={t10_flow_zh_added:,}, processes={t10_proc_zh_added:,}")
    return {
        "t0": t0,
        "src2026": src2026,
        "bafu_flows_raw": bafu_flows_raw,
        "bafu_procs_raw": bafu_procs_raw,
        "extra_oct_procs": extra_oct_procs,
        "bafu_sources": bafu_sources,
        "bafu_fps": bafu_fps,
        "bafu_ugs": bafu_ugs,
        "pub_fp_ug": pub_fp_ug,
        "fp_ref_unit": fp_ref_unit,
        "nonreg_default_cfs": nonreg_default_cfs,
        "platform_ff": platform_ff,
        "char_platform_pairs": char_platform_pairs,
        "char_ef31_uuids": char_ef31_uuids,
        "pub_ef_by_id": pub_ef_by_id,
        "pub_ef_st100_rows": pub_ef_st100_rows,
        "pub_proc_st100_rows": pub_proc_st100_rows,
        "ds_num_to_loc": ds_num_to_loc,
        "ds_num_name_to_loc": ds_num_name_to_loc,
        "ef_ids": ef_ids,
        "t4_ef_map": t4_ef_map,
        "t4_tier_flows": t4_tier_flows,
        "t4_tier_refs": t4_tier_refs,
        "matched_ef_flows": matched_ef_flows,
        "matched_ef_refs": matched_ef_refs,
        "total_ef_refs": total_ef_refs,
        "r13a_pair_usage": r13a_pair_usage,
        "r13a_dataset_number_resolutions": r13a_dataset_number_resolutions,
        "r13a_empty_loc_fallbacks": r13a_empty_loc_fallbacks,
        "r13a_geo_flow_id": r13a_geo_flow_id,
        "r13a_target_procs": r13a_target_procs,
        "reused_2025_uuid_cnt": reused_2025_uuid_cnt,
        "fresh_uuidv5_cnt": fresh_uuidv5_cnt,
        "cleaned_flows": cleaned_flows,
        "flow_change_tags": flow_change_tags,
        "t7_rewired_flows": t7_rewired_flows,
        "t8_fixes_log": t8_fixes_log,
        "t10_flow_zh_added": t10_flow_zh_added,
        "r13a_new_flow_records": r13a_new_flow_records,
        "retired_collapsed_flows": retired_collapsed_flows,
        "retired_remapped_efs": retired_remapped_efs,
        "cleaned_procs": cleaned_procs,
        "proc_change_tags": proc_change_tags,
        "t4_ef_procs": t4_ef_procs,
        "t6_rule_procs": t6_rule_procs,
        "t6_counters": t6_counters,
        "t9_counters": t9_counters,
        "t10_proc_zh_added": t10_proc_zh_added,
        "r13a_exchanges_rewired": r13a_exchanges_rewired,
        "t4_exchanges_remapped": t4_exchanges_remapped,
    }


def worker_context(processes: dict, factors: dict, cache: dict) -> dict[str, str]:
    methods = json.loads((PLATFORM_LCIA_DIR / "list.json").read_text(encoding="utf-8"))["files"]
    versions = [m["version"] for m in methods if m["id"] == CLIMATE_METHOD_ID]
    return verify.solver_context(
        {uid: (row["version"], row["json_ordered"]) for uid, row in processes.items()},
        CLIMATE_METHOD_ID, versions[0] if len(versions) == 1 else "",
        "process_quantitative_reference",
        sorted((fid, (cache.get(f"{fid}:{direction}") or {}).get("@version", ""), direction,
                values[CLIMATE_METHOD_ID])
               for (fid, direction), values in factors.items() if CLIMATE_METHOD_ID in values),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--attribution-file", default="", help="Optional JSON map of per-process >10% benchmark attributions")
    ap.add_argument("--worker-parity-file", default="", help="JSON with matching solver context and all Worker climate scores per process quantitative reference")
    ap.add_argument("--fail-on-qa-redlines", action="store_true", help="Exit nonzero if any C-12 QA redline fails")
    args = ap.parse_args(argv)
    if d456 is None or vmr is None or vtd is None:
        raise RuntimeError(
            "Missing sibling contracts (analyze_d4_d5_d6_matrix_lcia / validate_matrix_readiness / validate_tidas_documents). "
            "Set LCA_DATA_CONSOLE_ROOT before running full Sim-All."
        )

    attributions: dict[str, dict[str, Any]] = {}
    if args.attribution_file:
        attributions = json.loads(Path(args.attribution_file).read_text(encoding="utf-8"))
    st = build_cleaned_bafu_state()
    t0 = st["t0"]
    src2026 = st["src2026"]
    bafu_flows_raw = st["bafu_flows_raw"]
    bafu_procs_raw = st["bafu_procs_raw"]
    extra_oct_procs = st["extra_oct_procs"]
    bafu_sources = st["bafu_sources"]
    bafu_fps = st["bafu_fps"]
    bafu_ugs = st["bafu_ugs"]
    pub_fp_ug = st["pub_fp_ug"]
    fp_ref_unit = st["fp_ref_unit"]
    nonreg_default_cfs = st["nonreg_default_cfs"]
    platform_ff = st["platform_ff"]
    char_platform_pairs = st["char_platform_pairs"]
    char_ef31_uuids = st["char_ef31_uuids"]
    pub_ef_by_id = st["pub_ef_by_id"]
    ef_ids = st["ef_ids"]
    t4_ef_map = st["t4_ef_map"]
    t4_tier_flows = st["t4_tier_flows"]
    t4_tier_refs = st["t4_tier_refs"]
    matched_ef_flows = st["matched_ef_flows"]
    matched_ef_refs = st["matched_ef_refs"]
    total_ef_refs = st["total_ef_refs"]
    r13a_pair_usage = st["r13a_pair_usage"]
    r13a_dataset_number_resolutions = st.get("r13a_dataset_number_resolutions", [])
    r13a_empty_loc_fallbacks = st["r13a_empty_loc_fallbacks"]
    r13a_geo_flow_id = st["r13a_geo_flow_id"]
    reused_2025_uuid_cnt = st["reused_2025_uuid_cnt"]
    fresh_uuidv5_cnt = st["fresh_uuidv5_cnt"]
    cleaned_flows = st["cleaned_flows"]
    t7_rewired_flows = st["t7_rewired_flows"]
    t8_fixes_log = st["t8_fixes_log"]
    t10_flow_zh_added = st["t10_flow_zh_added"]
    r13a_new_flow_records = st["r13a_new_flow_records"]
    retired_collapsed_flows = st["retired_collapsed_flows"]
    retired_remapped_efs = st["retired_remapped_efs"]
    cleaned_procs = st["cleaned_procs"]
    t6_counters = st["t6_counters"]
    t9_counters = st["t9_counters"]
    t10_proc_zh_added = st["t10_proc_zh_added"]
    r13a_exchanges_rewired = st["r13a_exchanges_rewired"]
    t4_exchanges_remapped = st["t4_exchanges_remapped"]

    # -------------------------------------------------------------------------
    # STEP F: FULL-GRAPH SIM-ALL VERIFICATION SUITE
    # -------------------------------------------------------------------------
    print("\n[SIM-ALL] 1/5 Running validate_matrix_readiness (exact worker semantics)...")
    flow_types_all: dict[str, str] = {}
    for fid, frow in cleaned_flows.items():
        ft = frow["json_ordered"]["flowDataSet"].get("modellingAndValidation", {}).get("LCIMethod", {}).get("typeOfDataSet", "")
        flow_types_all[fid] = ft
    for fid in pub_ef_by_id:
        flow_types_all[fid] = "Elementary flow"

    # Build worker-exact sparse matrix & validate_matrix_readiness
    proc_list = sorted(cleaned_procs.keys())
    proc_idx = {uid: i for i, uid in enumerate(proc_list)}
    n_p = len(proc_list)

    # First index providers per product flow (with geography) for exact worker routing
    flow_providers: dict[str, list[tuple[int, str, float]]] = defaultdict(list)
    proc_qref_info: dict[str, tuple[str, float, str, str]] = {}  # uid -> (qref_fid, qref_amt, proc_loc, qref_unit)
    vmr_processes: list[dict[str, Any]] = []

    for i, uid in enumerate(proc_list):
        prow = cleaned_procs[uid]
        pds = prow["json_ordered"]["processDataSet"]
        pinfo = pds["processInformation"]
        qref_iid = str(pinfo["quantitativeReference"]["referenceToReferenceFlow"])
        proc_loc = str(
            (pinfo.get("geography") or {})
            .get("locationOfOperationSupplyOrProduction", {})
            .get("@location", "")
        ).strip()
        exs = ensure_list(pds["exchanges"]["exchange"])
        qref_fid, qref_amt, qref_dir = "", 0.0, ""
        ex_items_vmr = []
        for ex in exs:
            iid = str(ex.get("@dataSetInternalID"))
            fid = str(ex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            d = str(ex.get("exchangeDirection") or "")
            amt = float(ex.get("meanAmount") or 0.0)
            ft = flow_types_all.get(fid, "Product flow")
            ex_loc = str(ex.get("location") or "").strip()
            if iid == qref_iid:
                qref_fid, qref_amt, qref_dir = fid, amt, d
                fp_id = get_flow_ref_fp_id(cleaned_flows[fid]["json_ordered"]) if fid in cleaned_flows else ""
                proc_qref_info[uid] = (fid, amt, proc_loc, fp_ref_unit.get(fp_id, "?"))
                if amt > 0:
                    flow_providers[fid].append((i, proc_loc, amt))
            ex_items_vmr.append(
                {
                    "iid": iid,
                    "flow_id": fid,
                    "flow_type": ft,
                    "direction": d,
                    "amount": amt,
                    "location": ex_loc,
                    "is_qref": iid == qref_iid,
                }
            )
        vmr_processes.append(
            {
                "id": uid,
                "version": prow["version"],
                "name": get_en(pinfo["dataSetInformation"]["name"].get("baseName")),
                "location": proc_loc,
                "qref_iid": qref_iid,
                "qref_flow_id": qref_fid,
                "qref_direction": qref_dir,
                "qref_amount": qref_amt,
                "exchanges": ex_items_vmr,
            }
        )

    vmr_records = [
        vmr.ProcessRecord(
            process_id=uid,
            version=cleaned_procs[uid]["version"],
            user_id=BAFU_USER_ID,
            doc=cleaned_procs[uid]["json_ordered"],
        )
        for uid in proc_list
    ]
    vmr_res = vmr.evaluate_process_matrix(
        vmr_records,
        check_solve=True,
        solve_limit=200,
        full_solve=False,
    )

    print(
        f"[SIM-ALL] Matrix readiness: status={vmr_res.get('status')}, "
        f"blockers={vmr_res.get('blocking_count')}, advisories={vmr_res.get('advisory_count')}, "
        f"min_diag={(vmr_res.get('metrics') or {}).get('m_min_diagonal')}, "
        f"max_rho={(vmr_res.get('metrics') or {}).get('max_scc_spectral_radius')}, "
        f"solve={(vmr_res.get('solve') or {}).get('status')}"
    )

    # 2/5: 100% Dual-Schema Validation across ALL 11,947 processes AND ALL flows!
    print("[SIM-ALL] 2/5 Running 100% dual-schema check (tidas-toolkit + tidas-spec) on ALL processes & flows...")
    validator = vtd.TidasDocumentValidator.from_environment(profile="both", repo_root=CONSOLE_ROOT)
    proc_schema_pass = 0
    proc_schema_fail = 0
    proc_fail_reasons: Counter[str] = Counter()
    for uid in proc_list:
        blk, adv = validator.validate_document(
            table="processes",
            dataset_id=uid,
            version=cleaned_procs[uid]["version"],
            doc=cleaned_procs[uid]["json_ordered"],
            check_process_self_loop=True,
        )
        if not blk and not adv:
            proc_schema_pass += 1
        else:
            proc_schema_fail += 1
            for v in blk + adv:
                proc_fail_reasons[f"{v.profile}|{v.path}|{v.message[:90]}"] += 1

    flow_schema_pass = 0
    flow_schema_fail = 0
    flow_fail_reasons: Counter[str] = Counter()
    for fid, frow in cleaned_flows.items():
        blk, adv = validator.validate_document(
            table="flows",
            dataset_id=fid,
            version=frow["version"],
            doc=frow["json_ordered"],
        )
        if not blk and not adv:
            flow_schema_pass += 1
        else:
            flow_schema_fail += 1
            for v in blk + adv:
                flow_fail_reasons[f"{v.profile}|{v.path}|{v.message[:90]}"] += 1

    print(
        f"[SIM-ALL] Dual Schema PASS: processes={proc_schema_pass:,}/{len(proc_list):,} (fail={proc_schema_fail}), "
        f"flows={flow_schema_pass:,}/{len(cleaned_flows):,} (fail={flow_schema_fail})"
    )
    if proc_fail_reasons:
        print("  Top process schema failures:", proc_fail_reasons.most_common(5))
    if flow_fail_reasons:
        print("  Top flow schema failures:", flow_fail_reasons.most_common(5))

    # 3/5: 100% Referential Closure over (BAFU st=0 U Public st=100)
    print("[SIM-ALL] 3/5 Verifying 100% referential closure over (BAFU st=0 U Public st=100)...")
    known_flows = set(cleaned_flows.keys()) | set(pub_ef_by_id.keys())
    known_fps = {r["id"].lower() for r in bafu_fps} | {fp["id"].lower() for fp in pub_fp_ug["flowproperties"]}
    known_ugs = {r["id"].lower() for r in bafu_ugs} | {u["id"].lower() for u in pub_fp_ug["unitgroups"]}
    known_sources = set(bafu_sources.keys())
    # Also load non_bafu_referenced_sources + contacts
    for nm, sset in (("non_bafu_referenced_sources.jsonl.gz", known_sources),):
        p_nb = SNAP_DIR / nm
        if p_nb.exists():
            with gzip.open(p_nb, "rt", encoding="utf-8") as fh:
                for line in fh:
                    sset.add(json.loads(line)["id"].lower())

    unres_proc_flows = 0
    unres_flow_fps = 0
    referenced_bafu_flows: set[str] = set()
    referenced_bafu_fps: set[str] = set()
    referenced_bafu_sources: set[str] = set()
    ef_pub_instances = 0
    ef_priv_instances = 0
    ef_char_platform_instances = 0
    ef_char_ef31_instances = 0

    for uid in proc_list:
        pds = cleaned_procs[uid]["json_ordered"]["processDataSet"]
        for ex in ensure_list(pds["exchanges"]["exchange"]):
            fid = str(ex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid not in known_flows:
                unres_proc_flows += 1
            if fid in cleaned_flows:
                referenced_bafu_flows.add(fid)
            ft = flow_types_all.get(fid, "")
            if ft == "Elementary flow":
                d = str(ex.get("exchangeDirection") or "").upper()
                amt = float(ex.get("meanAmount") or 0.0)
                if fid in pub_ef_by_id:
                    ef_pub_instances += 1
                    if amt != 0.0:
                        if (fid, d) in char_platform_pairs:
                            ef_char_platform_instances += 1
                        if fid in char_ef31_uuids and (fid, d) in char_platform_pairs:
                            ef_char_ef31_instances += 1
                else:
                    ef_priv_instances += 1
        dstr = (pds.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}
        for sref in ensure_list(dstr.get("referenceToDataSource")):
            if isinstance(sref, dict) and sref.get("@refObjectId"):
                referenced_bafu_sources.add(str(sref["@refObjectId"]).lower())

    for fid, frow in cleaned_flows.items():
        fp_id = get_flow_ref_fp_id(frow["json_ordered"])
        if fp_id not in known_fps:
            unres_flow_fps += 1
        referenced_bafu_fps.add(fp_id)

    ef_tot_inst = ef_pub_instances + ef_priv_instances
    print(
        f"[SIM-ALL] Closure: unres_proc_flows={unres_proc_flows}, unres_flow_fps={unres_flow_fps} | "
        f"Public EF reuse={ef_pub_instances:,}/{ef_tot_inst:,} ({100.0 * ef_pub_instances / max(ef_tot_inst, 1):.2f}%) | "
        f"Platform LCIA CF hit={ef_char_platform_instances:,}/{ef_tot_inst:,} ({100.0 * ef_char_platform_instances / max(ef_tot_inst, 1):.2f}%)"
    )

    # 4/5 & 5/5: Full 16-Category EF 3.1 Cradle-to-Gate LCIA Benchmark vs BAFU 2025 Official XLSX!
    print("[SIM-ALL] 4/5 Solving full 11,947-process sparse LU technosphere & computing all 16 EF 3.1 categories...")
    # Assemble exact A matrix (worker provider_geography_tier_rank + split_by_process_volume)
    rows_a: list[int] = []
    cols_a: list[int] = []
    vals_a: list[float] = []
    qref_amts = np.zeros(n_p, dtype=np.float64)

    for j, uid in enumerate(proc_list):
        p = vmr_processes[j]
        qref_amt = p["qref_amount"]
        qref_amts[j] = qref_amt
        for e in p["exchanges"]:
            if e["is_qref"] or e["flow_type"] == "Elementary flow":
                continue
            amt = e["amount"]
            if amt == 0.0:
                continue
            # Technosphere input (+amt/qref_amt) or non-QRef product output (-amt/qref_amt)
            sign = 1.0 if e["direction"].lower() == "input" else -1.0
            provs = flow_providers.get(e["flow_id"])
            if not provs:
                continue
            # Worker geography routing
            req_loc = e["location"] or p["location"]
            ranked = [
                (vmr.provider_geography_tier_rank(req_loc, ploc), pidx, pqref)
                for pidx, ploc, pqref in provs
            ]
            best_rank = min(r[0] for r in ranked)
            selected = [(pidx, pqref) for rnk, pidx, pqref in ranked if rnk == best_rank]
            share = 1.0 / len(selected)
            for pidx, _ in selected:
                rows_a.append(pidx)
                cols_a.append(j)
                vals_a.append(sign * (amt / qref_amt) * share)

    A_mat = sparse.csc_matrix((vals_a, (rows_a, cols_a)), shape=(n_p, n_p))
    M_mat = sparse.eye(n_p, format="csc") - A_mat
    lu = splu(M_mat.tocsc())
    lu_T = splu(M_mat.T.tocsc())

    # Assemble direct emission matrix per EF 3.1 method (direct_b[method_id, j] = sum_k (e_kj / qref_j) * cf_k)
    ef31_id_to_label = {mid: col[0] for mid, col in d456.EF31_METHOD_TO_BENCH_COL.items()}
    ef31_id_to_benchcol = {mid: col[1] for mid, col in d456.EF31_METHOD_TO_BENCH_COL.items()}

    # Build fast lookup: (fid, DIR) -> {method_id: float_cf}, overlaying exact global nonregional_defaults.json!
    cf_lookup: dict[tuple[str, str], dict[str, float]] = {}
    for k, entry in platform_ff.items():
        fid, d = k.split(":")
        m_map = {}
        for fac in entry.get("factor") or []:
            mk = str(fac.get("key", "")).lower()
            if mk in ef31_id_to_label:
                fv = float(fac.get("value") or 0.0)
                if fv != 0.0:
                    m_map[mk] = fv
        if m_map:
            cf_lookup[(fid.lower(), d.upper())] = m_map
    for (fid, d), m_overrides in nonreg_default_cfs.items():
        bucket = cf_lookup.setdefault((fid, d), {})
        for mk, fv in m_overrides.items():
            if mk in ef31_id_to_label:
                bucket[mk] = fv

    direct_impacts: dict[str, np.ndarray] = {mid: np.zeros(n_p, dtype=np.float64) for mid in ef31_id_to_label}
    for j, uid in enumerate(proc_list):
        p = vmr_processes[j]
        qref_amt = p["qref_amount"]
        for e in p["exchanges"]:
            if e["flow_type"] != "Elementary flow" or e["amount"] == 0.0:
                continue
            m_map = cf_lookup.get((e["flow_id"], e["direction"].upper()))
            if not m_map:
                continue
            unit_em = e["amount"] / qref_amt
            for mk, fv in m_map.items():
                direct_impacts[mk][j] += unit_em * fv

    # Solve cradle-to-gate impact per 1 DB ref unit: h_m = (M^T)^(-1) * direct_impacts[m]
    # And impact per 1 PROCESS QRef (which equals 1 BAFU 2026 source unit, e.g., 1 kWh = 3.6 MJ, 1 km = 1000 m, 1 ha = 10000 m2, 1 hr = 1 h!)
    # = h_m[j] * qref_amts[j]!
    # Wait: verify! If a process produces QRef = 3.6 MJ (= 1 kWh), then:
    #   h_m[j] = impact per 1 MJ
    #   h_m[j] * 3.6 = impact per 3.6 MJ = impact per 1 kWh (exact apples-to-apples with BAFU 2025 benchmark!)
    print("[SIM-ALL] 5/5 Comparing all 16 EF 3.1 categories vs official BAFU 2025 V2 benchmark (apples-to-apples per QRef)...")
    bench_rows: dict[str, dict[str, Any]] = {}
    with (WS_OUT / "benchmark-bafu2025-lcia.csv").open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            bench_rows[row["process_uuid"].lower()] = row

    sim_all_ef31_summary: dict[str, Any] = {}
    cc_ratios_by_unit: dict[str, list[float]] = defaultdict(list)
    cc_mid = CLIMATE_METHOD_ID
    cc_per_qref: dict[str, float] = {}
    cc_bench_records_all: list[dict[str, Any]] = []
    cc_bench_records_unchanged: list[dict[str, Any]] = []

    for mid, cname in sorted(ef31_id_to_label.items(), key=lambda x: x[1]):
        bcol = ef31_id_to_benchcol[mid]
        h_per_db_unit = lu_T.solve(direct_impacts[mid])
        h_per_qref = h_per_db_unit * qref_amts

        ratios_unchanged: list[float] = []
        ratios_all: list[float] = []
        for j, uid in enumerate(proc_list):
            if mid == cc_mid:
                cc_per_qref[uid] = float(h_per_qref[j])
            brow = bench_rows.get(uid)
            if not brow:
                continue
            braw = brow.get(bcol)
            if braw is None or braw == "":
                continue
            try:
                bval = float(braw)
            except ValueError:
                continue
            # In BAFU 2025 benchmark, all processes are per 1 source QRef unit (1 kg, 1 kWh, 1 tkm, 1 ha, 1 hr, 1 kmy).
            # Check if source QRef amount was != 1.0 (rare): normalize by src_qref_amt!
            src_q = next(
                (x for x in src2026[uid]["exchanges"] if x.get("group_tag") == "outputGroup" and str(x.get("group_code")) in ("0", "2")),
                None,
            )
            src_q_amt = float(src_q.get("mean_value") or 1.0) if src_q else 1.0
            src_q_unit = str(src_q.get("unit") or "").strip() if src_q else ""
            calc_per_1_src_unit = float(h_per_qref[j]) / (src_q_amt if src_q_amt > 0 else 1.0)
            is_changed = str(brow.get("has_2025_to_2026_substantive_change", "")).lower() == "true"
            if mid == cc_mid:
                rec = {
                    "process_id": uid,
                    "process_name": vmr_processes[j]["name"],
                    "benchmark_value": bval,
                    "calculated_value": calc_per_1_src_unit,
                    "benchmark_unit": str(brow.get("Unit") or "").strip(),
                    "calculated_unit": src_q_unit,
                }
                cc_bench_records_all.append(rec)
                if not is_changed:
                    cc_bench_records_unchanged.append(rec)
            if abs(bval) < 1e-18:
                continue
            rat = calc_per_1_src_unit / bval
            ratios_all.append(rat)
            if not is_changed:
                ratios_unchanged.append(rat)
                if mid == cc_mid:
                    cc_ratios_by_unit[brow.get("Unit") or "?"].append(rat)

        arr = np.array(ratios_unchanged, dtype=np.float64) if ratios_unchanged else np.array([], dtype=np.float64)
        if len(arr):
            w5 = float(np.mean((arr >= 0.95) & (arr <= 1.05)) * 100.0)
            w10 = float(np.mean((arr >= 0.90) & (arr <= 1.10)) * 100.0)
            w25 = float(np.mean((arr >= 0.75) & (arr <= 1.25)) * 100.0)
            stats = {
                "p10": round(float(np.percentile(arr, 10)), 4),
                "p25": round(float(np.percentile(arr, 25)), 4),
                "median": round(float(np.percentile(arr, 50)), 4),
                "p75": round(float(np.percentile(arr, 75)), 4),
                "p90": round(float(np.percentile(arr, 90)), 4),
            }
        else:
            w5 = w10 = w25 = 0.0
            stats = {}
        sim_all_ef31_summary[cname] = {
            "method_id": mid,
            "matched_unchanged": len(ratios_unchanged),
            "within_5pct_pct": round(w5, 2),
            "within_10pct_pct": round(w10, 2),
            "within_25pct_pct": round(w25, 2),
            "ratio_stats": stats,
        }
        print(
            f"  EF 3.1 {cname:32s} | n={len(ratios_unchanged):5,d} | ±5%={w5:6.2f}% | ±10%={w10:6.2f}% | "
            f"±25%={w25:6.2f}% | med={stats.get('median')}"
        )

    cc_unit_summary = {}
    print("\n[SIM-ALL] Climate Change ratio by BAFU 2025 Benchmark Unit (per 1 source functional unit):")
    for u, rlist in sorted(cc_ratios_by_unit.items()):
        a = np.array(rlist, dtype=np.float64)
        cc_unit_summary[u] = {
            "count": len(rlist),
            "within_10pct_pct": round(float(np.mean((a >= 0.90) & (a <= 1.10)) * 100.0), 2),
            "p25": round(float(np.percentile(a, 25)), 4),
            "median": round(float(np.percentile(a, 50)), 4),
            "p75": round(float(np.percentile(a, 75)), 4),
        }
        print(f"  unit={u!r:8s} | n={len(rlist):4d} | ±10%={cc_unit_summary[u]['within_10pct_pct']:6.2f}% | med={cc_unit_summary[u]['median']:.4f}")

    # Check the 9 formerly 1000x freight processes specifically!
    d6cf_prev = json.loads((WS_OUT / "d6_counterfactual_and_units.json").read_text(encoding="utf-8"))
    # Verify 87 a->hr processes specifically!
    a_to_hr_ratios = []
    for uid, brow in bench_rows.items():
        if brow.get("Unit") == "y" and uid in cc_per_qref:
            sq = next((x for x in src2026[uid]["exchanges"] if x.get("group_tag") == "outputGroup" and str(x.get("group_code")) in ("0", "2")), None)
            if sq and (sq.get("unit") or "").strip() == "hr":
                bval = float(brow.get(ef31_id_to_benchcol[cc_mid]) or 0)
                if abs(bval) > 1e-18:
                    a_to_hr_ratios.append(cc_per_qref[uid] / bval)
    if a_to_hr_ratios:
        aa = np.array(a_to_hr_ratios)
        print(
            f"\n[SIM-ALL] 87 a->hr QRef verification vs BAFU 2025 benchmark (per 1 h): "
            f"n={len(aa)}, median={float(np.median(aa)):.4f}, p25={float(np.percentile(aa, 25)):.4f}, p75={float(np.percentile(aa, 75)):.4f}, "
            f"within_10pct={float(np.mean((aa>=0.9)&(aa<=1.1))*100):.2f}%"
        )

    # C-12: Mechanical Release QA Redlines (dual-direction EF, negative technosphere, zero-bench/unit-mismatch,
    # >10% per-process attribution gate, and Rust worker-aligned solver parity check)
    qa_dual_ef = verify.audit_dual_direction_elementary_flows(
        list(cleaned_procs.values()),
        flow_types_by_id=flow_types_all,
        characterized_flow_ids=char_ef31_uuids,
    )
    qa_neg_tech = verify.audit_negative_technosphere_exchanges(
        list(cleaned_procs.values()),
        flow_types_by_id=flow_types_all,
    )
    qa_zero_and_unit = verify.audit_zero_benchmark_and_unit_mismatch(
        cc_bench_records_all,
        attributions=attributions,
    )
    qa_gt10_gate = verify.evaluate_benchmark_deviation_gate(
        cc_bench_records_unchanged,
        threshold_pct=10.0,
        attributions=attributions,
        require_nonempty=True,
    )
    qa_stale_st100 = evaluate_bafu_stale_multiversion_st100(
        st.get("pub_ef_st100_rows") or [],
        st.get("pub_proc_st100_rows") or [],
    )
    context = worker_context(cleaned_procs, cf_lookup, platform_ff)
    worker_cc_scores = (
        verify.load_worker_scores(args.worker_parity_file, expected_context=context) if args.worker_parity_file else None
    )
    qa_worker_parity = verify.compare_solver_parity(
        cc_per_qref,
        worker_cc_scores,
        require_worker_scores=bool(args.worker_parity_file),
    )
    qa_worker_parity["context"] = context
    qa_worker_compat = verify.evaluate_worker_aligned_technosphere_compatibility(
        list(cleaned_procs.values()),
        flow_types_by_id=flow_types_all,
        characterized_flow_ids=char_ef31_uuids,
        allow_avoided_burden=True,
    )
    release_qa_redlines = {
        "dual_direction_elementary_flows": qa_dual_ef,
        "negative_technosphere_exchanges": qa_neg_tech,
        "zero_benchmark_and_unit_mismatch": qa_zero_and_unit,
        "gt_10pct_deviation_gate": qa_gt10_gate,
        "stale_multiversion_st100": qa_stale_st100,
        "worker_solver_parity": qa_worker_parity,
        "worker_technosphere_compatibility": qa_worker_compat,
    }
    print(
        f"\n[C-12 QA REDLINES] dual_ef={qa_dual_ef['status']} ({qa_dual_ef['dual_direction_flow_count']}), "
        f"neg_tech={qa_neg_tech['status']} (neg_ex={qa_neg_tech['negative_technosphere_count']}, neg_qref={qa_neg_tech['negative_qref_count']}), "
        f"zero_and_unit={qa_zero_and_unit['status']} (zero_spikes={qa_zero_and_unit['zero_benchmark_spike_count']}, unit_mismatch={qa_zero_and_unit['same_value_unit_mismatch_count']}), "
        f"gt10_gate={qa_gt10_gate['status']} (unattr={qa_gt10_gate['unattributed_count']}/{qa_gt10_gate['gt_threshold_count']}), "
        f"stale_st100={qa_stale_st100['status']}, "
        f"worker_parity={qa_worker_parity['status']}"
    )

    # -------------------------------------------------------------------------
    # STEP G: Compute T11 Post-Cleaning Zero-Inbound Orphan Inventory & Write Ledgers
    # -------------------------------------------------------------------------
    orphan_flows = sorted(set(bafu_flows_raw.keys()) - referenced_bafu_flows)
    orphan_sources = sorted(
        sid
        for sid, srow in bafu_sources.items()
        if srow.get("state_code") == 0 and sid not in referenced_bafu_sources
    )
    orphan_fps = sorted(
        f"{r['id'].lower()}@{r['version'].strip()}"
        for r in bafu_fps
        if r["id"].lower() not in referenced_bafu_fps
        or r["version"].strip() == "00.00.001"
        and r["id"].lower() in {PRIV_FP_TIME_A, PRIV_FP_AMT_TKM, PRIV_FP_AMT_KM, "ccaf6424-b648-51b7-9cba-3c349302c6a3", "fd9d0d42-3655-5f1d-aa2f-e9ae1134fc82", "29fe5495-0024-590a-9ab2-c46b72519e31", "bd69e542-6a50-524c-8d04-195b1ec23150"}
    )
    retained_ug_ids = {"7a8c3137-d442-5022-9c11-4023a5c219fc", "8a1e27de-c1e7-5049-94bd-6c7ba80f52d1"}
    orphan_ugs = sorted(
        f"{r['id'].lower()}@{r['version'].strip()}"
        for r in bafu_ugs
        if not (r["id"].lower() in retained_ug_ids and r["version"].strip() == "01.00.000")
    )

    # Write T4 EF mapping plan CSV
    with (P3_DIR / "t4_ef_mapping_plan.csv").open("w", encoding="utf-8", newline="") as fh:
        cols = [
            "bafu_flow_id", "bafu_name", "bafu_cas", "src_dir", "src_comp", "src_unit", "bafu_refs",
            "matched", "match_tier", "comp_fallback_level", "target_public_id", "target_public_ver",
            "target_public_name", "target_public_comp", "target_public_unit", "target_exchange_direction",
            "amount_scale_from_src", "scale_rule", "is_ef31_char", "is_nonreg_default",
        ]
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for info in sorted(t4_ef_map.values(), key=lambda x: -x["bafu_refs"]):
            w.writerow({c: info.get(c, "") for c in cols})

    # Write R13-A new flows manifest (compressed JSONL for P4 SQL generator!)
    with gzip.open(P3_DIR / "r13a_new_flows_manifest.jsonl.gz", "wt", encoding="utf-8") as fh:
        for rec in r13a_new_flow_records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # Write summary JSON
    summary = {
        "schema_version": "bafu.p3_sim_all_verification.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "wave0_t2": {
            "extra_oct_test_drafts_to_delete": len(extra_oct_procs),
            "parent_st0_rehearsal_lifecyclemodels_to_delete": 3,
            "dummy_waste_treatment_repaired": True,
        },
        "wave1_t1_r13a": {
            "collapsed_target_flows_retired": len(retired_collapsed_flows),
            "new_geo_flows_created": len(r13a_new_flow_records),
            "reused_2025_v2_uuids": reused_2025_uuid_cnt,
            "fresh_uuidv5_count": fresh_uuidv5_cnt,
            "exchanges_rewired": r13a_exchanges_rewired,
            "dataset_number_resolutions": len(r13a_dataset_number_resolutions),
            "dataset_number_resolution_details": r13a_dataset_number_resolutions,
            "empty_loc_fallbacks": len(r13a_empty_loc_fallbacks),
            "empty_loc_fallback_details": r13a_empty_loc_fallbacks,
        },
        "wave1_t6_units": dict(t6_counters),
        "wave2_t4_ef_fusion": {
            "total_bafu_private_efs": len(ef_ids),
            "matched_flows": matched_ef_flows,
            "matched_flows_pct": round(100.0 * matched_ef_flows / len(ef_ids), 2),
            "matched_exchanges": matched_ef_refs,
            "total_ef_exchanges": total_ef_refs,
            "matched_exchanges_pct": round(100.0 * matched_ef_refs / max(total_ef_refs, 1), 2),
            "by_tier_flows": dict(t4_tier_flows),
            "by_tier_exchanges": dict(t4_tier_refs),
            "platform_lcia_cf_hit_exchanges": ef_char_platform_instances,
            "platform_lcia_cf_hit_pct": round(100.0 * ef_char_platform_instances / max(ef_tot_inst, 1), 2),
        },
        "wave3_t7_t9_t10_t11": {
            "t7_rewired_flows_count": len(t7_rewired_flows),
            "t9_hygiene_counts": dict(t9_counters),
            "t10_reviewed_public_zh_added_flows": t10_flow_zh_added,
            "t10_reviewed_public_zh_added_processes": t10_proc_zh_added,
            "t11_post_cleaning_orphans": {
                "flows": len(orphan_flows),
                "sources_st0": len(orphan_sources),
                "flowproperties_st0": len(orphan_fps),
                "unitgroups_st0": len(orphan_ugs),
            },
        },
        "sim_all_gates": {
            "matrix_readiness": {
                "status": vmr_res.get("status"),
                "blocking_count": vmr_res.get("blocking_count"),
                "advisory_count": vmr_res.get("advisory_count"),
                "metrics": vmr_res.get("metrics"),
                "solve": vmr_res.get("solve"),
            },
            "dual_schema_processes": {
                "total": len(proc_list),
                "pass": proc_schema_pass,
                "fail": proc_schema_fail,
                "top_failures": proc_fail_reasons.most_common(10),
            },
            "dual_schema_flows": {
                "total": len(cleaned_flows),
                "pass": flow_schema_pass,
                "fail": flow_schema_fail,
                "top_failures": flow_fail_reasons.most_common(10),
            },
            "referential_closure": {
                "unresolved_process_flow_refs": unres_proc_flows,
                "unresolved_flow_fp_refs": unres_flow_fps,
            },
            "ef31_16_category_benchmark": sim_all_ef31_summary,
            "climate_change_by_bench_unit": cc_unit_summary,
            "a_to_hr_87_qref_verification": {
                "count": len(a_to_hr_ratios),
                "median_ratio": round(float(np.median(a_to_hr_ratios)), 4) if a_to_hr_ratios else None,
                "within_10pct_pct": round(float(np.mean((np.array(a_to_hr_ratios) >= 0.9) & (np.array(a_to_hr_ratios) <= 1.1)) * 100.0), 2) if a_to_hr_ratios else None,
            },
            "release_qa_redlines": release_qa_redlines,
        },
    }
    (P3_DIR / "p3_sim_all_verification.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"\n[SIM-ALL] Completed in {summary['elapsed_seconds']}s -> {P3_DIR / 'p3_sim_all_verification.json'}")
    if args.fail_on_qa_redlines:
        redline_failed = any(
            block.get("status") != "PASS"
            for block in release_qa_redlines.values()
        )
        if redline_failed:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
