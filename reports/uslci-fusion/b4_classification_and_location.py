#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B4c: Deterministic ISIC Rev.5, CPC 2.1, ILCD Location & Support Convergence Decisions.

Generates four schema-verified B4 decision artifacts under
`.foundry/workspaces/uslci-fusion-20261205/b4_resolution/`:
  1. `process_classification_decisions.json` (all 2,048 processes -> exact ISIC Rev.5 L0..L3 chain)
  2. `flow_classification_decisions.json` (all 1,817 product/waste flows -> exact CPC 2.1 L0..L4 chain)
  3. `location_normalization_decisions.json` (all 97 locations -> valid ILCD @location + preserved region tag)
  4. `support_convergence_decisions.json` (all 21 FPs & 14 UGs -> live DB public/USLCI canonical refs)
"""

from __future__ import annotations

from collections import Counter
import gzip
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


CANADIAN_BA_CODES: frozenset[str] = frozenset({"IESO", "HQT", "MHEB", "BCHA", "NBSO"})


def build_hierarchy_index(schema_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]]:
    """Build code -> full ancestor chain [L0, L1, ..., leaf] from TIDAS flat ordered oneOf schema."""
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    stack: list[dict[str, str]] = []
    meta_by_code: dict[str, dict[str, Any]] = {}
    chain_by_code: dict[str, list[dict[str, str]]] = {}
    for entry in raw.get("oneOf") or []:
        props = entry.get("properties") or {}
        level = int(props["@level"]["const"])
        cid = str(props["@classId"]["const"])
        text = str(props["#text"]["const"])
        node = {"@level": str(level), "@classId": cid, "#text": text}
        while len(stack) > level:
            stack.pop()
        if len(stack) == level:
            stack.append(node)
        else:
            stack = stack[:level] + [node]
        meta_by_code[cid] = {"level": level, "code": cid, "text": text}
        chain_by_code[cid] = [dict(x) for x in stack]
    return meta_by_code, chain_by_code


def map_net_new_process_isic(name: str, category: str) -> tuple[str, str]:
    """Deterministic NAICS/eLCI -> TIDAS ISIC Rev.5 leaf code mapping for net-new processes."""
    cat = (category or "").strip()
    nm = (name or "").strip().lower()

    if cat.startswith("22: Utilities/2211:"):
        leaf = cat.split("/")[-1].strip().upper()
        if leaf in {"SOLAR", "HYDRO", "WIND", "BIOMASS", "GEOTHERMAL", "SOLARTHERMAL"}:
            return "3512", f"eLCI renewable electricity generation ({leaf})"
        if leaf in {"GAS", "COAL", "OIL", "NUCLEAR", "OTHF", "MIXED"}:
            return "3511", f"eLCI thermal/nuclear/mixed electricity generation ({leaf})"
        if any(k in nm for k in ("transmission", "distribution", "consumption mix", "trade")):
            return "3513", "eLCI electricity transmission, distribution, or BA consumption mix"
        return "3511", "eLCI electricity generation mix"

    if cat == "Bridge Processes/USLCI to US Electricity Baseline":
        return "3513", "USLCI-to-eLCI electricity supply bridge"
    if cat == "Bridge Processes/USLCI to USFS":
        return "0220", "USLCI-to-USFS forestry bridge"
    if cat.startswith("23: Construction/2371:"):
        return "4220", "NAICS 2371 Utility System Construction -> ISIC 4220"
    if cat.startswith("23: Construction/2362:"):
        return "4100", "NAICS 2362 Nonresidential Building Construction -> ISIC 4100"
    if cat.startswith("21: Mining, Quarrying, and Oil and Gas Extraction/2121:"):
        if "lignite" in nm:
            return "0520", "NAICS 2121 Coal Mining (lignite) -> ISIC 0520"
        return "0510", "NAICS 2121 Coal Mining (hard/bituminous/subbituminous) -> ISIC 0510"
    if cat.startswith("21: Mining, Quarrying, and Oil and Gas Extraction/2111:"):
        if "crude" in nm and "natural gas" not in nm:
            return "0610", "NAICS 2111 Crude oil extraction -> ISIC 0610"
        return "0620", "NAICS 2111 Natural gas extraction -> ISIC 0620"
    if cat == "Equipment":
        if "flaring" in nm or "combustion" in nm:
            return "0910", "Oil & gas field equipment / flaring -> ISIC 0910"
        return "3511", "Power/fuel equipment operation -> ISIC 3511"
    if cat.startswith("22: Utilities/2212:"):
        return "3520", "NAICS 2212 Natural Gas Distribution -> ISIC 3520"
    if cat.startswith("48-49: Transportation and Warehousing/4862:"):
        return "4930", "NAICS 4862 Pipeline Transportation of Natural Gas -> ISIC 4930"
    if cat.startswith("31-33: Manufacturing/3241:"):
        return "1920", "NAICS 3241 Petroleum and Coal Products Manufacturing -> ISIC 1920"
    if cat.startswith("11: Agriculture, Forestry, Fishing and Hunting/1122:"):
        return "0145", "NAICS 1122 Hog and Pig Farming -> ISIC 0145"
    if cat.startswith("11: Agriculture, Forestry, Fishing and Hunting/1121:"):
        return "0141", "NAICS 1121 Cattle Ranching and Farming -> ISIC 0141"
    if cat.startswith("11: Agriculture, Forestry, Fishing and Hunting/1111:"):
        return "0111", "NAICS 1111 Oilseed and Grain Farming -> ISIC 0111"
    if cat.startswith("11: Agriculture, Forestry, Fishing and Hunting/1119:"):
        return "0119", "NAICS 1119 Other Crop Farming -> ISIC 0119"
    if cat.startswith("11: Agriculture, Forestry, Fishing and Hunting/1151:"):
        return "0161", "NAICS 1151 Support Activities for Crop Production -> ISIC 0161"
    if cat.startswith("31-33: Manufacturing/3111:"):
        return "1080", "NAICS 3111 Animal Food Manufacturing -> ISIC 1080"
    if cat.startswith("31-33: Manufacturing/3112:"):
        return "1061", "NAICS 3112 Grain and Oilseed Milling -> ISIC 1061"
    if cat.startswith("31-33: Manufacturing/3115:"):
        return "1050", "NAICS 3115 Dairy Product Manufacturing -> ISIC 1050"
    if cat.startswith("31-33: Manufacturing/3117:"):
        return "1020", "NAICS 3117 Seafood Product Preparation and Packaging -> ISIC 1020"
    if cat.startswith("31-33: Manufacturing/3251:"):
        return "2011", "NAICS 3251 Basic Chemical Manufacturing -> ISIC 2011"
    if cat.startswith("31-33: Manufacturing/3253:"):
        if any(k in nm for k in ("pesticide", "herbicide", "fungicide", "insecticide")):
            return "2021", "NAICS 3253 Pesticide manufacturing -> ISIC 2021"
        return "2012", "NAICS 3253 Fertilizer manufacturing -> ISIC 2012"
    if cat.startswith("31-33: Manufacturing/3254:"):
        return "2100", "NAICS 3254 Pharmaceutical and Medicine Manufacturing -> ISIC 2100"
    if cat.startswith("31-33: Manufacturing/3261:"):
        return "2220", "NAICS 3261 Plastics Product Manufacturing -> ISIC 2220"
    if cat.startswith("31-33: Manufacturing/3313:"):
        return "2420", "NAICS 3313 Alumina and Aluminum Production -> ISIC 2420"

    raise ValueError(f"Unmapped net-new process category: {cat!r} (name={name!r})")


def map_net_new_flow_cpc(name: str, flow_type: str, category: str) -> tuple[str, str]:
    """Deterministic CPC 2.1 leaf code mapping for net-new product/waste flows."""
    cat = (category or "").strip()
    nm = (name or "").strip().lower()

    if flow_type == "WASTE_FLOW" or "CUTOFF Waste Flows" in cat or "5622:" in cat:
        if any(k in nm for k in ("solvent", "acetone", "toluene", "benzene", "xylene", "methyl ethyl ketone", "methanol", "alcohol")):
            return "39940", "Waste organic solvents"
        if any(k in nm for k in ("cyanide", "corrosive", "acid", "alkali", "metal salt", "chemical", "reactive", "pesticide", "formaldehyde", "mercury", "cadmium", "chromium", "lead", "arsenic", "lab pack")):
            return "39950", "Wastes from chemical or allied industries"
        if any(k in nm for k in ("ash", "slag", "dross")):
            return "39320", "Ash and residue"
        if "sludge" in nm:
            return "39920", "Sludge waste"
        return "39990", "Other wastes n.e.c."

    if "2211:" in cat or nm.startswith("electricity"):
        return "17100", "Electrical energy"
    if "2371:" in cat:
        return "53242", "Long-distance communication and power lines (cables)"
    if "2362:" in cat:
        return "53129", "Other non-residential buildings"
    if "2121:" in cat or nm.startswith("coal"):
        return "11012", "Bituminous Coal"
    if "2111:" in cat or "2212:" in cat or "4862:" in cat or "natural gas" in nm:
        if "4862:" in cat and "transport" in nm:
            return "65131", "Pipeline transport of natural gas"
        return "12020", "Natural gas, liquefied or in the gaseous state"
    if "Equipment" in cat:
        return "43121", "Internal combustion / oil & gas field equipment service"
    if "1122:" in cat or "pig" in nm or "swine" in nm or "hog" in nm:
        return "02140", "Swine / pigs"
    if "1121:" in cat or "cattle" in nm or "calves" in nm or "calf" in nm:
        return "02111", "Cattle"
    if "1111:" in cat:
        if "soy" in nm:
            return "01412", "Soya beans, other"
        return "01122", "Maize (corn), other"
    if "1119:" in cat:
        return "01499", "Other oleaginous/crop products n.e.c."
    if "1151:" in cat or "drying;" in nm:
        return "86119", "Other support services to crop production"
    if "3111:" in cat or "feed" in nm or "fishmeal" in nm or "plasma;" in nm or "lysine" in nm:
        return "23319", "Preparations used in animal feeding n.e.c."
    if "3112:" in cat:
        if "soybean meal" in nm or "meal" in nm:
            return "21910", "Oil-cake and other solid residues of vegetable fats/oils"
        return "23130", "Groats, meal and pellets of wheat and other cereals"
    if "3115:" in cat or "milk" in nm or "dairy" in nm or "whey" in nm:
        return "22290", "Dairy products n.e.c."
    if "3117:" in cat or "fish" in nm:
        return "23319", "Fishmeal / feed preparation"
    if "3211:" in cat or "wood" in nm or "lumber" in nm:
        return "31101", "Sawn wood"
    if "2123:" in cat or "sand" in nm or "gravel" in nm or "limestone" in nm:
        return "15310", "Natural sands / quarried minerals"
    if "3261:" in cat or "plastic" in nm:
        return "36330", "Plastic sheets/film"
    if "3254:" in cat or "pharma" in nm or "antibiotic" in nm or "vaccine" in nm:
        return "35260", "Medicaments"
    if "3313:" in cat or "aluminum" in nm or "aluminium" in nm:
        return "41532", "Aluminium products"
    if "3241:" in cat or "residual oil" in nm or "fuel oil" in nm or "diesel" in nm or "gasoline" in nm:
        return "33370", "Fuel oils n.e.c."
    if "asphalt" in nm or "bitumen" in nm or "petroleum coke" in nm:
        return "33500", "Petroleum bitumen/asphalt/petroleum coke"
    if "liquefied petroleum gas" in nm or nm == "lpg":
        return "33410", "Propane and butanes, liquefied (LPG)"
    if "water, reclaimed" in nm or nm.startswith("water"):
        return "18000", "Natural/reclaimed water"
    if "soybean seed" in nm:
        return "01411", "Soya beans, seed for planting"
    if "soybean meal" in nm:
        return "21910", "Oil-cake and other solid residues of vegetable fats/oils"
    if "tallow" in nm:
        return "21512", "Cattle fat / tallow"
    if "sugar" in nm:
        return "23520", "Refined sugar"
    if "dolomite" in nm:
        return "16330", "Chalk and dolomite"
    if "rubber" in nm:
        return "34800", "Synthetic rubber"
    if nm == "zinc":
        return "41442", "Zinc, unwrought"
    if nm == "copper":
        return "41413", "Refined copper, unwrought"
    if "cast iron" in nm:
        return "41111", "Pig iron / cast iron primary forms"
    if "nuclear fuel" in nm or "uranium" in nm:
        return "33620", "Enriched uranium nuclear fuel"
    if "manure" in nm:
        return "34654", "Animal manure fertilizer"
    if "potash" in nm or "potassium chloride" in nm:
        return "34639", "Potassic fertilizers"
    if "ammonium nitrate" in nm:
        return "34613", "Ammonium nitrate"
    if "urea" in nm:
        return "34611", "Urea"
    if "3253:" in cat or "fertilizer" in nm:
        return "34619", "Mineral or chemical fertilizers"
    if any(k in nm for k in ("fungicide", "herbicide", "insecticide", "pesticide", "dicamba", "parathion", "pyridazine", "acetamide", "triazine", "glyphosate", "atrazine", "2,4-d", "organophosphorus", "pyrethroid", "bipyridylium", "carbamate", "sulfonylurea", "dinitroaniline", "phenoxy", "benzonitrile", "nitrile-compound", "cyclic n-compound", "dimethenamide", "carbofuran")):
        if "fungicide" in nm:
            return "34662", "Fungicides"
        if "herbicide" in nm or "dicamba" in nm or "atrazine" in nm or "glyphosate" in nm or "dimethenamide" in nm:
            return "34663", "Herbicides"
        if "insecticide" in nm or "parathion" in nm or "pyrethroid" in nm or "carbofuran" in nm:
            return "34661", "Insecticides"
        return "34669", "Other agrochemical pesticides"
    if "3251:" in cat or any(k in nm for k in ("hydroxide", "chloride", "selenite", "sulfate", "sulphate", "carbonate", "phosphate", "oxide", "acid", "ammonia", "sodium", "potassium", "calcium", "lime", "salt", "selenium", "boron", "silicon carbide", "hydrogen cyanide", "hydrogen sulphide", "hydrogen sulfide")):
        return "34231", "Basic inorganic chemicals / elements n.e.c."
    if any(k in nm for k in ("oil", "lubricant", "grease", "wax")):
        return "33380", "Lubricants"
    if any(k in nm for k in ("chemical", "compound", "organic", "ethanol", "methanol", "glycol", "urea", "resin", "polymer")):
        return "34110", "Basic organic chemicals"
    return "34231", f"Fallback CUTOFF industrial chemical/material ({cat})"


def main() -> None:
    ws = _common.resolve_workspace_dir()
    src_dir = ws / "merged_source_09_elci"
    res_dir = ws / "b4_resolution"
    res_dir.mkdir(parents=True, exist_ok=True)
    schema_dir = _common.resolve_workspace_root() / "tidas-toolkit/assets/tidas/schemas"

    proc_meta, proc_chains = build_hierarchy_index(schema_dir / "tidas_processes_category.json")
    cpc_meta, cpc_chains = build_hierarchy_index(schema_dir / "tidas_flows_product_category.json")
    ilcd_locs = {
        str(x["const"])
        for x in json.loads((schema_dir / "tidas_locations_category.json").read_text(encoding="utf-8")).get("oneOf", [])
        if "const" in x
    }

    # Load verified v6 classification decisions
    v6_cls_path = (
        _common.resolve_foundry_root()
        / ".foundry/workspaces/uslci-full-import-20260612T093202Z/decisions-v6/classification-decisions.jsonl"
    )
    v6_proc: dict[str, dict[str, Any]] = {}
    v6_flow: dict[str, dict[str, Any]] = {}
    for line in v6_cls_path.open("r", encoding="utf-8"):
        if not line.strip():
            continue
        r = json.loads(line)
        did = str(r.get("dataset_id") or "").lower()
        code = str(r.get("code") or "")
        if r.get("category_type") == "process" and code in proc_chains:
            v6_proc[did] = {"code": code, "basis": r.get("basis", "v6 verified")}
        elif r.get("category_type") == "flow-product" and code in cpc_chains:
            v6_flow[did] = {"code": code, "basis": r.get("basis", "v6 verified")}

    # 1. Process classifications (all 2,048)
    proc_decisions: dict[str, dict[str, Any]] = {}
    proc_stats = Counter()
    for f in sorted((src_dir / "processes").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        pid = str(d["@id"]).lower()
        name = str(d.get("name") or "")
        cat = str(d.get("category") or "")
        if pid in v6_proc:
            code = v6_proc[pid]["code"]
            source = "v6_verified"
            basis = v6_proc[pid]["basis"]
        else:
            code, basis = map_net_new_process_isic(name, cat)
            source = "b4_naics_elci_deterministic"
        assert code in proc_chains, f"Invalid ISIC code {code!r} for process {pid}"
        proc_decisions[pid] = {
            "code": code,
            "source": source,
            "basis": basis,
            "chain": proc_chains[code],
        }
        proc_stats[source] += 1

    _common.write_json_atomic(
        res_dir / "process_classification_decisions.json",
        {
            "total_processes": len(proc_decisions),
            "stats": dict(proc_stats),
            "decisions": proc_decisions,
        },
    )

    # 2. Product/Waste flow classifications (all 1,817)
    flow_decisions: dict[str, dict[str, Any]] = {}
    flow_stats = Counter()
    fallback_flows: list[dict[str, str]] = []
    for f in sorted((src_dir / "flows").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        ft = str(d.get("flowType") or "")
        if ft not in {"PRODUCT_FLOW", "WASTE_FLOW"}:
            continue
        fid = str(d["@id"]).lower()
        name = str(d.get("name") or "")
        cat = str(d.get("category") or "")
        if fid in v6_flow:
            code = v6_flow[fid]["code"]
            source = "v6_verified"
            basis = v6_flow[fid]["basis"]
        else:
            code, basis = map_net_new_flow_cpc(name, ft, cat)
            source = "b4_deterministic_cpc"
            if basis.startswith("Fallback"):
                fallback_flows.append({"id": fid, "name": name, "category": cat, "code": code})
        assert code in cpc_chains, f"Invalid CPC code {code!r} for flow {fid}"
        flow_decisions[fid] = {
            "code": code,
            "source": source,
            "basis": basis,
            "chain": cpc_chains[code],
        }
        flow_stats[source] += 1

    _common.write_json_atomic(
        res_dir / "flow_classification_decisions.json",
        {
            "total_product_waste_flows": len(flow_decisions),
            "stats": dict(flow_stats),
            "fallback_count": len(fallback_flows),
            "fallback_flows": fallback_flows,
            "decisions": flow_decisions,
        },
    )

    # 3. Location normalization (all 97 locations)
    loc_decisions: dict[str, dict[str, Any]] = {}
    loc_stats = Counter()
    for f in sorted((src_dir / "locations").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        lid = str(d["@id"]).lower()
        code = str(d.get("code") or "").strip()
        name = str(d.get("name") or "").strip()
        if code in ilcd_locs:
            ilcd_code = code
            preserved_region = None
            rule = "native_ilcd"
        elif code in CANADIAN_BA_CODES:
            ilcd_code = "CA"
            preserved_region = f"{code} ({name})" if name and name != code else code
            rule = "canadian_ba_to_CA"
        else:
            ilcd_code = "US"
            preserved_region = f"{code} ({name})" if name and name != code else code
            rule = "us_ba_state_region_to_US"
        assert ilcd_code in ilcd_locs, f"Invalid ILCD location {ilcd_code!r}"
        loc_decisions[lid] = {
            "source_code": code,
            "source_name": name,
            "ilcd_location": ilcd_code,
            "preserved_region": preserved_region,
            "rule": rule,
        }
        loc_stats[rule] += 1

    _common.write_json_atomic(
        res_dir / "location_normalization_decisions.json",
        {
            "total_locations": len(loc_decisions),
            "stats": dict(loc_stats),
            "decisions_by_id": loc_decisions,
            "decisions_by_code": {v["source_code"]: v for v in loc_decisions.values()},
        },
    )

    # 4. Support convergence decisions (FPs & UGs against verified live DB rows)
    # Verified directly against live DB public st=100 + USLCI st=0/100 rows:
    fp_convergence = {
        "01846770-4cfe-4a25-8ad9-919d8d378345": {"target_id": "01846770-4cfe-4a25-8ad9-919d8d378345", "version": "03.00.004", "state_code": 100, "name": "Number of items"},
        "3bf53920-157c-4c2f-bddd-7c92c9d35f10": {"target_id": "3bf53920-157c-4c2f-bddd-7c92c9d35f10", "version": "00.00.001", "state_code": 0, "name": "Producer price, USD 2012"},
        "441238a3-ba09-46ec-b35b-c30cfba746d1": {"target_id": "441238a3-ba09-46ec-b35b-c30cfba746d1", "version": "02.00.003", "state_code": 100, "name": "Volume*time"},
        "730ff828-c278-4986-a25b-31436adf5d09": {"target_id": "730ff828-c278-4986-a25b-31436adf5d09", "version": "00.00.001", "state_code": 0, "name": "Jobs"},
        "838aaa20-0117-11db-92e3-0800200c9a66": {"target_id": "838aaa20-0117-11db-92e3-0800200c9a66", "version": "03.00.000", "state_code": 100, "name": "Goods transport (mass*distance)"},
        "838aaa23-0117-11db-92e3-0800200c9a66": {"target_id": "838aaa23-0117-11db-92e3-0800200c9a66", "version": "03.00.000", "state_code": 100, "name": "Length"},
        "8766e10f-9f41-4db0-8173-ad0d002a5b98": {"target_id": "8766e10f-9f41-4db0-8173-ad0d002a5b98", "version": "00.00.001", "state_code": 0, "name": "Person transport"},
        "93a60a56-a3c8-11da-a746-0800200b9a66": {"target_id": "93a60a56-a3c8-11da-a746-0800200b9a66", "version": "03.00.003", "state_code": 100, "name": "Mass"},
        "93a60a56-a3c8-11da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-11da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Net calorific value"},
        "93a60a56-a3c8-14da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-14da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Gross calorific value"},
        "93a60a56-a3c8-17da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-17da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Radioactivity"},
        "93a60a56-a3c8-19da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-19da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Area"},
        "93a60a56-a3c8-21da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-21da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Area*time"},
        "93a60a56-a3c8-22da-a746-0800200c9a66": {"target_id": "93a60a56-a3c8-22da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Volume"},
        "a1040c82-c3ac-4de0-8ac2-5aef733752b3": {"target_id": "a1040c82-c3ac-4de0-8ac2-5aef733752b3", "version": "00.00.001", "state_code": 0, "name": "Taxes"},
        "a564e6b0-84b1-4f2e-a67f-5502dd9bf124": {"target_id": "a564e6b0-84b1-4f2e-a67f-5502dd9bf124", "version": "00.00.001", "state_code": 0, "name": "Wages"},
        "c0447923-0e60-4b3c-97c2-a86dddd9eea5": {"target_id": "c0447923-0e60-4b3c-97c2-a86dddd9eea5", "version": "00.00.001", "state_code": 0, "name": "Duration"},
        "f6811440-ee37-11de-8a39-0800200c9a66": {"target_id": "93a60a56-a3c8-11da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Net calorific value"},
        "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27": {"target_id": "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27", "version": "00.00.001", "state_code": 100, "name": "Market value, bulk prices", "protected_st100": True},
        # Non-reference secondary material-composition tags absent in live DB (drop from secondary flowProperties list; ref FP Mass is preserved):
        "6b2d044b-73e8-49e9-a6b9-3c0e1a950f2f": {"action": "drop_non_reference_fp", "reason": "Secondary non-ref composition tag not in live DB; flowproperty read-only in CLI 0.4.0"},
        "be398f23-c812-4e51-97ff-0d92c2407f7a": {"action": "drop_non_reference_fp", "reason": "Secondary non-ref composition tag not in live DB; flowproperty read-only in CLI 0.4.0"},
    }
    ug_convergence = {
        "01d54e11-f5a6-43e2-a7d9-ec307ae96c1b": {"target_id": "01d54e11-f5a6-43e2-a7d9-ec307ae96c1b", "version": "00.00.001", "state_code": 0, "name": "Currencies"},
        "11d161f0-37e3-4d49-bf7a-ff4f31a9e5c7": {"target_id": "11d161f0-37e3-4d49-bf7a-ff4f31a9e5c7", "version": "00.00.001", "state_code": 0, "name": "Units of person*length"},
        "5beb6eed-33a9-47b8-9ede-1dfe8f679159": {"target_id": "5beb6eed-33a9-47b8-9ede-1dfe8f679159", "version": "03.00.003", "state_code": 100, "name": "Units of items"},
        "838aaa21-0117-11db-92e3-0800200c9a66": {"target_id": "838aaa21-0117-11db-92e3-0800200c9a66", "version": "03.00.000", "state_code": 100, "name": "Units of mass*length"},
        "838aaa22-0117-11db-92e3-0800200c9a66": {"target_id": "838aaa22-0117-11db-92e3-0800200c9a66", "version": "03.00.000", "state_code": 100, "name": "Units of length"},
        "93a60a57-a3c8-11da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-11da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of energy"},
        "93a60a57-a3c8-12da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-12da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of volume"},
        "93a60a57-a3c8-16da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-16da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of radioactivity"},
        "93a60a57-a3c8-18da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-18da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of area"},
        "93a60a57-a3c8-20da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-20da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of area*time"},
        "93a60a57-a3c8-23da-a746-0800200c9a66": {"target_id": "93a60a57-a3c8-23da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of volume*time"},
        "93a60a57-a4c8-11da-a746-0800200c9a66": {"target_id": "93a60a57-a4c8-11da-a746-0800200c9a66", "version": "03.00.003", "state_code": 100, "name": "Units of mass"},
        "af638906-3ec7-4314-8de7-f76039f2dd01": {"target_id": "af638906-3ec7-4314-8de7-f76039f2dd01", "version": "00.00.001", "state_code": 0, "name": "Units of time"},
        "da299c4d-1741-4da8-9fbd-5ccfb5e1d688": {"target_id": "da299c4d-1741-4da8-9fbd-5ccfb5e1d688", "version": "00.00.001", "state_code": 100, "name": "Units of currency", "protected_st100": True},
    }
    _common.write_json_atomic(
        res_dir / "support_convergence_decisions.json",
        {
            "flowproperties": fp_convergence,
            "unitgroups": ug_convergence,
            "protected_st100_contacts": {
                "0dacb2f1-0b45-5a36-9e68-041480876c0d": {
                    "version": "00.00.001",
                    "state_code": 100,
                    "name": "National Renewable Energy Laboratory (NREL)",
                }
            },
            "dangling_contact_replacement": {
                "8f7a9e61-2c4b-4d5e-9f1a-3b6c8d0e2f4a": {
                    "target_id": "0dacb2f1-0b45-5a36-9e68-041480876c0d",
                    "version": "00.00.001",
                    "name": "National Renewable Energy Laboratory (NREL)",
                }
            },
        },
    )

    print(
        f"[B4c] DONE: procs={len(proc_decisions)} {dict(proc_stats)} | "
        f"flows={len(flow_decisions)} {dict(flow_stats)} (fallback={len(fallback_flows)}) | "
        f"locs={len(loc_decisions)} {dict(loc_stats)}"
    )
    if fallback_flows:
        print("Fallback CUTOFF product flows to inspect:")
        for row in fallback_flows[:25]:
            print(" ", row["code"], "|", row["name"], "|", row["category"])


if __name__ == "__main__":
    main()
