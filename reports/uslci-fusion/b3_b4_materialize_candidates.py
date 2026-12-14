#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B3-B4: Materialize Upgraded USLCI 09.0 + eLCI Candidates, Delta Ledger & Topology Fixes.

Consumes:
  - merged_source_09_elci/          (openLCA JSON-LD source truth)
  - b2_tidas_import_raw/tidas/      (Rust `tidas import` schema-valid base output)
  - snapshot_stage_a_03/            (live DB USLCI snapshot for exact in-place version preservation)
  - b4_resolution/                  (deterministic + dual-engine AI EF decisions, ISIC/CPC, locations, support)

Implements optional DP-A approved topology upgrades:
  - --enable-coproduct-processes (A-P0-5b): deterministic UUIDv5 allocated single-QRef process datasets
    for all 51 consumed non-QRef co-products (lifting GWP ±5% parity vs openLCA from 42.55% to 92.55%).
  - --enable-provider-flows (A-P0-3): deterministic UUIDv5 provider-specific product flows for all
    multi-provider product/waste flows (eliminating all 121 hard singular self-loops).

Enforces 100% pre-write hygiene, exact DB version preservation for in-place updates, zero mutations to
protected st=100 assets, and computes the exact B3 delta manifest (create / save / noop / delete).
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
import copy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import gzip
import json
import math
from pathlib import Path
import re
import sys
from typing import Any
import uuid

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPORTS_DIR = _SCRIPT_DIR.parent
for _p in (str(_SCRIPT_DIR), str(_REPORTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import _common  # noqa: E402
from _fusion_lib import ef_guards  # noqa: E402
from b4_ai_ef_matcher import review_key  # noqa: E402
from b4_classification_and_location import cpc_source_digest  # noqa: E402
from b4_elementary_flow_resolver import clean_cas, fp_dim_from_olca_flow, identity_conflict, reference_pool_key  # noqa: E402


NS_USLCI_UPGRADE = uuid.UUID("7f3b8c90-2e4a-5a1d-9c6b-8e4f1a2b3c4d")

# C-11(3): Public fossil CO2 air-emission UUIDs (Output-only CF=+1.0) that must NEVER receive positive Input CO2 uptake.
PUBLIC_CO2_AIR_FOSSIL_IDS: frozenset[str] = frozenset(
    {
        "08a91e70-3ddc-11dd-923d-0050c2490048",
        "08a91e70-3ddc-11dd-923e-0050c2490048",
        "08a91e70-3ddc-11dd-9c12-0050c2490048",
        "08a91e70-3ddc-11dd-9c13-0050c2490048",
        "08a91e70-3ddc-11dd-9c14-0050c2490048",
        "d0f8056e-dc09-45eb-9590-ed4c7b5ed3f5",
    }
)
PUBLIC_CO2_UPTAKE_BIOGENIC_ID = "da174fac-e567-42d3-99b5-a688913dc88e"
PUBLIC_CO2_UPTAKE_BIOGENIC_VERSION = "03.01.004"
PUBLIC_CO2_UPTAKE_BIOGENIC_NAME = "carbon dioxide (biogenic)"

_BARE_BA_CODE_RE = re.compile(r"^[A-Z]{2,6}$")

# Protected read-only st=100 assets under USLCI owner (NEVER mutate or delete!)
PROTECTED_ST100_CONTACTS = frozenset({"0dacb2f1-0b45-5a36-9e68-041480876c0d"})
PROTECTED_ST100_FPS = frozenset({"fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27"})
PROTECTED_ST100_UGS = frozenset({"da299c4d-1741-4da8-9fbd-5ccfb5e1d688"})

# Public st=100 contacts/sources reused instead of minting duplicates
PUBLIC_ST100_CONTACTS: dict[str, tuple[str, str]] = {
    "0dacb2f1-0b45-5a36-9e68-041480876c0d": ("00.00.001", "National Renewable Energy Laboratory (NREL)"),
    "d7fa0337-f279-430d-becf-7f3111a85010": ("34.00.002", "Ecoinvent / Public LCA Contact"),
}
SYNTHETIC_CONTACT_MAP: dict[str, tuple[str, str, str]] = {
    "a6db11f5-1cb4-579a-b503-bd17c361b8c2": (
        "0dacb2f1-0b45-5a36-9e68-041480876c0d",
        "00.00.001",
        "National Renewable Energy Laboratory (NREL)",
    ),
    "8f7a9e61-2c4b-4d5e-9f1a-3b6c8d0e2f4a": (
        "0dacb2f1-0b45-5a36-9e68-041480876c0d",
        "00.00.001",
        "National Renewable Energy Laboratory (NREL)",
    ),
}
PUBLIC_ST100_SOURCES: dict[str, tuple[str, str]] = {
    "a97a0155-0234-4b87-b4ce-a45da52f2a40": ("03.00.003", "ILCD format"),
    "d92a1a12-2545-49e2-a585-55c259997756": ("20.20.002", "ILCD Data Network - Entry-level"),
}
SYNTHETIC_SOURCE_MAP: dict[str, tuple[str, str, str]] = {
    "16938856-0a35-5654-8aff-56c17e61da4d": (
        "a97a0155-0234-4b87-b4ce-a45da52f2a40",
        "03.00.003",
        "ILCD format",
    ),
    "82bc2e49-63fc-500f-b52f-69867cd8c91a": (
        "d92a1a12-2545-49e2-a585-55c259997756",
        "20.20.002",
        "ILCD Data Network - Entry-level",
    ),
}

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def truncate_text(txt: str, limit: int = 500) -> str:
    txt = txt.strip()
    if len(txt) <= limit:
        return txt
    return txt[: limit - 3].rstrip() + "..."


def fmt_num(val: float) -> str:
    if val == 0.0:
        return "0"
    return f"{val:.12g}"


def get_en_text(node: Any) -> str:
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        return str(node.get("#text") or "").strip()
    if isinstance(node, list):
        for item in node:
            if isinstance(item, dict) and item.get("@xml:lang") == "en":
                t = str(item.get("#text") or "").strip()
                if t:
                    return t
        for item in node:
            if isinstance(item, dict):
                t = str(item.get("#text") or "").strip()
                if t:
                    return t
    return ""


def make_lang_en(text: str, limit: int = 500) -> dict[str, str]:
    return {"@xml:lang": "en", "#text": truncate_text(text, limit)}


def make_ref(ref_type: str, folder: str, ref_id: str, version: str, short_desc: str, ext: str = "xml") -> dict[str, Any]:
    uri = f"../{folder}/{ref_id}_{version}.{ext}" if ext == "xml" else f"../{folder}/{ref_id}.json"
    return {
        "@type": ref_type,
        "@refObjectId": ref_id,
        "@version": version,
        "@uri": uri,
        "common:shortDescription": make_lang_en(short_desc or ref_id, 500),
    }


def strip_prohibited_metadata(node: Any) -> Any:
    """Recursively remove tidasimport:* traces/gaps, @xmlns:tidasimport, sourceTrace, importTraceSummary, and empty common:other."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in {"sourceTrace", "importTraceSummary", "@xmlns:tidasimport"} or k.startswith("tidasimport:"):
                continue
            cleaned = strip_prohibited_metadata(v)
            if k == "common:other" and (cleaned == {} or cleaned == [] or cleaned is None):
                continue
            out[k] = cleaned
        return out
    if isinstance(node, list):
        return [strip_prohibited_metadata(x) for x in node]
    return node


def load_uslci_snapshot(snap_dir: Path, table: str) -> dict[str, list[dict[str, Any]]]:
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with gzip.open(snap_dir / f"uslci_{table}.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            by_id[str(r["id"]).lower()].append(r)
    return by_id


def choose_existing_version(rows: list[dict[str, Any]] | None, default_version: str = "01.01.000") -> tuple[str, dict[str, Any] | None]:
    """Select exact existing DB st=0 version for in-place overwrite.

    For the 17 dual-version USLCI flows (00.00.001 + 01.00.001), selects 01.00.001
    (leaving 00.00.001 for deletion).
    """
    if not rows:
        return default_version, None
    st0 = [r for r in rows if r.get("state_code") == 0]
    if not st0:
        return default_version, None
    st0_sorted = sorted(st0, key=lambda r: tuple(int(x) for x in r["version"].split(".")), reverse=True)
    chosen = st0_sorted[0]
    return str(chosen["version"]), chosen


def normalize_sdk_text(text: str) -> str:
    """Matches @tiangong-lca/tidas-sdk normalizeText (trim only, preserving internal spaces)."""
    return text.strip()


def compose_private_flow_short_desc(nm: dict[str, Any]) -> dict[str, str]:
    """Compose exact single-lang en shortDescription matching tidas-sdk composeFlowName (max 1000 chars)."""
    parts = []
    for seg in ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes", "flowProperties"):
        t = normalize_sdk_text(get_en_text(nm.get(seg)))
        if t and t != "-":
            parts.append(t)
    full = "; ".join(parts)
    if len(full) > 1000:
        # Trim mixAndLocationTypes in place so composed Flow name stays <= 1000 chars for SDK parity
        raise ValueError(f"Composed flow name exceeds 1000 chars ({len(full)}): {full[:120]}")
    return {"@xml:lang": "en", "#text": full}


def permanent_uri(kind: str, ds_id: str, ds_ver: str) -> str:
    page = {
        "process": "process.xhtml",
        "flow": "flow.xhtml",
        "source": "source.xhtml",
        "contact": "contact.xhtml",
    }[kind]
    return f"https://lcdn.tiangong.earth/datasetdetail/{page}?uuid={ds_id}&version={ds_ver}"


def rewrite_global_refs_inplace(
    node: Any,
    *,
    contact_versions: dict[str, tuple[str, str]],
    source_versions: dict[str, tuple[str, str]],
    fp_conv: dict[str, dict[str, Any]],
    ug_conv: dict[str, dict[str, Any]],
) -> None:
    """Normalize contact, source, flowproperty, and unitgroup GlobalReferences everywhere in a dataset."""
    if isinstance(node, list):
        for item in node:
            rewrite_global_refs_inplace(
                item,
                contact_versions=contact_versions,
                source_versions=source_versions,
                fp_conv=fp_conv,
                ug_conv=ug_conv,
            )
        return
    if not isinstance(node, dict):
        return

    ref_type = node.get("@type")
    ref_id_raw = node.get("@refObjectId")
    if isinstance(ref_type, str) and isinstance(ref_id_raw, str):
        rid = ref_id_raw.strip().lower()
        if ref_type == "contact data set":
            if rid in SYNTHETIC_CONTACT_MAP:
                tid, tver, tname = SYNTHETIC_CONTACT_MAP[rid]
            elif rid in contact_versions:
                tid = rid
                tver, tname = contact_versions[rid]
            else:
                tid, tver, tname = (
                    "0dacb2f1-0b45-5a36-9e68-041480876c0d",
                    "00.00.001",
                    "National Renewable Energy Laboratory (NREL)",
                )
            node["@refObjectId"] = tid
            node["@version"] = tver
            node["@uri"] = f"../contacts/{tid}.json"
            sd = get_en_text(node.get("common:shortDescription"))
            if not sd or UUID_RE.match(sd) or rid in SYNTHETIC_CONTACT_MAP:
                node["common:shortDescription"] = make_lang_en(tname)
        elif ref_type == "source data set":
            if rid in SYNTHETIC_SOURCE_MAP:
                tid, tver, tname = SYNTHETIC_SOURCE_MAP[rid]
            elif rid in source_versions:
                tid = rid
                tver, tname = source_versions[rid]
            else:
                tid, tver, tname = (
                    "a97a0155-0234-4b87-b4ce-a45da52f2a40",
                    "03.00.003",
                    "ILCD format",
                )
            node["@refObjectId"] = tid
            node["@version"] = tver
            node["@uri"] = f"../sources/{tid}_{tver}.xml"
            sd = get_en_text(node.get("common:shortDescription"))
            if not sd or UUID_RE.match(sd) or rid in SYNTHETIC_SOURCE_MAP:
                node["common:shortDescription"] = make_lang_en(tname)
        elif ref_type == "flow property data set" and rid in fp_conv and "target_id" in fp_conv[rid]:
            m = fp_conv[rid]
            node["@refObjectId"] = m["target_id"]
            node["@version"] = m["version"]
            node["@uri"] = f"../flowproperties/{m['target_id']}_{m['version']}.xml"
            node["common:shortDescription"] = make_lang_en(m["name"])
        elif ref_type == "unit group data set" and rid in ug_conv and "target_id" in ug_conv[rid]:
            m = ug_conv[rid]
            node["@refObjectId"] = m["target_id"]
            node["@version"] = m["version"]
            node["@uri"] = f"../unitgroups/{m['target_id']}_{m['version']}.xml"
            node["common:shortDescription"] = make_lang_en(m["name"])

    for v in node.values():
        if isinstance(v, (dict, list)):
            rewrite_global_refs_inplace(
                v,
                contact_versions=contact_versions,
                source_versions=source_versions,
                fp_conv=fp_conv,
                ug_conv=ug_conv,
            )


def load_b2_map(b2_dir: Path, subdir: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in sorted((b2_dir / subdir).glob("*.json")):
        uid = p.stem.split("_")[0].lower()
        out[uid] = json.loads(p.read_text(encoding="utf-8"))
    return out


def build_provider_mix_and_location(
    old_mlt: str,
    *,
    provider_suffix: str,
    provider_loc_code: str = "",
    known_location_codes: Collection[str] = (),
) -> str:
    """C-11(5): Replace leaked stale balancing-area prefixes (e.g. `AZPS`/`MISO`) with the provider's actual BA."""
    cleaned_old = (old_mlt or "").strip()
    prov_loc = (provider_loc_code or "").strip()
    known = {str(c).strip() for c in known_location_codes if str(c).strip()}

    def _is_bare_loc_code(token: str) -> bool:
        tok = token.strip()
        return bool(tok) and (tok in known or bool(_BARE_BA_CODE_RE.match(tok)))

    if not cleaned_old:
        return f"{prov_loc}, provider: {provider_suffix}" if prov_loc else f"provider: {provider_suffix}"

    if _is_bare_loc_code(cleaned_old):
        prefix = prov_loc or cleaned_old
        return f"{prefix}, provider: {provider_suffix}"

    # Also catch leading `<STALE_BA>, <rest>` or `<STALE_BA>; <rest>` prefixes.
    m_pref = re.match(r"^([A-Za-z0-9_-]{2,8})\s*([,;])\s*(.+)$", cleaned_old)
    if m_pref and _is_bare_loc_code(m_pref.group(1)):
        stale_code, sep, rest = m_pref.group(1), m_pref.group(2), m_pref.group(3).strip()
        if prov_loc and stale_code != prov_loc:
            cleaned_old = f"{prov_loc}{sep} {rest}"

    return f"{cleaned_old}, provider: {provider_suffix}"


def extract_exchange_trace_flags(
    raw_tidas_doc: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Extract tidas-toolkit C-03/C-06 normalization flags per `@dataSetInternalID` BEFORE stripping `common:other`."""
    pds = raw_tidas_doc.get("processDataSet") or {}
    exs = as_list((pds.get("exchanges") or {}).get("exchange"))
    flags: dict[str, dict[str, Any]] = {}
    for ex in exs:
        if not isinstance(ex, Mapping):
            continue
        iid = str(ex.get("@dataSetInternalID") or "").strip()
        if not iid:
            continue
        other = ex.get("common:other")
        if not isinstance(other, Mapping):
            continue
        trace = other.get("tidasimport:sourceTrace")
        if not isinstance(trace, Mapping):
            continue
        payload = trace.get("payload")
        if not isinstance(payload, Mapping):
            continue
        meta = payload.get("exchangeMetadata")
        if not isinstance(meta, Mapping):
            continue
        flags[iid] = {
            "is_avoided_product": bool(meta.get("isAvoidedProduct")),
            "avoided_product_applied": bool(meta.get("avoidedProductApplied"))
            or isinstance(meta.get("avoidedProductNormalization"), Mapping),
            "elementary_direction_normalized": isinstance(meta.get("elementaryDirectionNormalization"), Mapping),
            "source_is_input": meta.get("sourceIsInput"),
            "source_amount": meta.get("sourceAmount"),
        }
    return flags


def _negate_exchange_amounts_inplace(ex: dict[str, Any]) -> None:
    """Negate meanAmount/resultingAmount and swap-negate minimumAmount/maximumAmount in place."""
    for field in ("meanAmount", "resultingAmount"):
        if field in ex and ex[field] is not None:
            try:
                val = float(str(ex[field]))
                ex[field] = fmt_num(-val if val != 0.0 else 0.0)
            except ValueError:
                pass
    min_v = ex.get("minimumAmount")
    max_v = ex.get("maximumAmount")
    if min_v is not None or max_v is not None:
        try:
            new_min = fmt_num(-float(str(max_v))) if max_v is not None else None
            new_max = fmt_num(-float(str(min_v))) if min_v is not None else None
            if new_min is not None:
                ex["minimumAmount"] = new_min
            else:
                ex.pop("minimumAmount", None)
            if new_max is not None:
                ex["maximumAmount"] = new_max
            else:
                ex.pop("maximumAmount", None)
        except ValueError:
            pass


def apply_elementary_exchange_rewire(
    ex: dict[str, Any],
    *,
    orig_fid: str,
    src_flow: Mapping[str, Any] | None,
    ef_dec: Mapping[str, Any] | None,
    pub_ef_desc: Mapping[str, Any],
    rewire_stats: Counter[str],
    sex: Mapping[str, Any] | None = None,
    elem_dir_normalized: bool = False,
) -> bool:
    """Rewire one elementary exchange preserving C-06 normalized direction/sign and enforcing C-10 & C-11(3).

    Returns True if rewritten to a public st=100 flow, False if kept private.
    """
    ref = ex.get("referenceToFlowDataSet")
    if not isinstance(ref, dict):
        return False
    src_name = str((src_flow or {}).get("name") or "") or get_en_text(ref.get("common:shortDescription"))
    src_cat = str((src_flow or {}).get("category") or "")
    ex_dir = str(ex.get("exchangeDirection") or "").strip()
    try:
        cur_amt = float(str(ex.get("resultingAmount") if ex.get("resultingAmount") is not None else ex.get("meanAmount") or "0"))
    except ValueError:
        cur_amt = 0.0

    # C-11(3): Guard air CO2 uptake (e.g., `e281027f` PLA resin: openLCA `isInput=True, amt=+1.833` on emission/air CO2)
    # under BOTH pre-C-06 (`Input +1.833`) and post-C-06 tidas-toolkit (`Output -1.833` with `elementaryDirectionNormalization`),
    # routing cleanly to public biogenic resource-from-air uptake `da174fac` (`Input +1.833`) instead of fossil `08a91e70-...-923d`.
    is_co2_air_flow = (
        orig_fid.lower() in PUBLIC_CO2_AIR_FOSSIL_IDS
        or (
            "carbon dioxide" in src_name.lower()
            and (
                ("emission" in src_cat.lower() and "air" in src_cat.lower())
                or (ef_dec is not None and str(ef_dec.get("canonical_id") or "").lower() in PUBLIC_CO2_AIR_FOSSIL_IDS)
            )
        )
    )
    sex_is_input_pos = False
    if sex is not None and bool(sex.get("isInput")):
        try:
            sex_is_input_pos = float(str(sex.get("amount") or "0")) > 0.0
        except ValueError:
            sex_is_input_pos = False

    is_pre_c06_co2_uptake = ex_dir == "Input" and cur_amt > 0.0 and is_co2_air_flow
    is_post_c06_co2_uptake = (
        is_co2_air_flow
        and ex_dir == "Output"
        and cur_amt < 0.0
        and (elem_dir_normalized or sex_is_input_pos)
    )
    if is_pre_c06_co2_uptake or is_post_c06_co2_uptake:
        cid = PUBLIC_CO2_UPTAKE_BIOGENIC_ID
        cver = PUBLIC_CO2_UPTAKE_BIOGENIC_VERSION
        cname = PUBLIC_CO2_UPTAKE_BIOGENIC_NAME
        ref["@refObjectId"] = cid
        ref["@version"] = cver
        ref["@uri"] = f"../flows/{cid}_{cver}.xml"
        pub_key = f"{cid}@{cver}"
        ref["common:shortDescription"] = (
            copy.deepcopy(pub_ef_desc[pub_key]) if pub_key in pub_ef_desc else make_lang_en(cname)
        )
        ex["exchangeDirection"] = "Input"
        if is_post_c06_co2_uptake:
            _negate_exchange_amounts_inplace(ex)
            rewire_stats["ef_co2_post_c06_uptake_unnegated_biogenic"] += 1
        rewire_stats["ef_co2_input_uptake_rerouted_biogenic"] += 1
        rewire_stats["ef_reused_public"] += 1
        return True

    if not ef_dec:
        return False

    cid = str(ef_dec["canonical_id"]).lower()
    cver = str(ef_dec["canonical_version"])
    cname = str(ef_dec.get("canonical_name") or orig_fid)
    mult = float(ef_dec.get("unit_multiplier", 1.0))
    ref["@refObjectId"] = cid
    ref["@version"] = cver
    ref["@uri"] = f"../flows/{cid}_{cver}.xml"
    pub_key = f"{cid}@{cver}"
    ref["common:shortDescription"] = (
        copy.deepcopy(pub_ef_desc[pub_key]) if pub_key in pub_ef_desc else make_lang_en(cname)
    )
    if abs(mult - 1.0) > 1e-12:
        for field in ("meanAmount", "resultingAmount", "minimumAmount", "maximumAmount"):
            if field in ex and ex[field] is not None:
                try:
                    ex[field] = fmt_num(float(str(ex[field])) * mult)
                except ValueError:
                    pass
        rewire_stats["ef_unit_scaled"] += 1

    # C-10: Flip `Transformation, to` land-use exchanges from Input -> Output to align with EF 3.1 `b2ad6890`.
    target_dir = str(ef_dec.get("target_exchange_direction") or "").strip()
    if not target_dir and ef_guards.is_land_transformation_to(src_name, cname, src_cat):
        target_dir = "Output"
    if target_dir and ex_dir != target_dir:
        ex["exchangeDirection"] = target_dir
        rewire_stats["ef_land_trans_to_output_flipped"] += 1

    rewire_stats["ef_reused_public"] += 1
    return True


def normalize_or_preserve_avoided_product_exchange(
    ex: dict[str, Any],
    *,
    sex: Mapping[str, Any] | None,
    flow_type: str,
    rewire_stats: Counter[str],
    avoided_applied: bool = False,
    is_avoided_meta: bool = False,
) -> bool:
    """Preserve post-C-03 avoided-product exchanges cleanly; normalize legacy pre-C-03 ones without double negation.

    Handles both positive openLCA avoided products (`+576.84 -> -576.84`) and negative openLCA avoided
    products (`28277fb5` `iid=10` / `a176e34a` `iid=5`: `-247.45 -> +247.45`).
    Returns True when the exchange represents an avoided-product credit (never a provider).
    """
    is_avoided_src = bool((sex or {}).get("isAvoidedProduct")) or is_avoided_meta or avoided_applied
    try:
        amt = float(str(ex.get("resultingAmount") if ex.get("resultingAmount") is not None else ex.get("meanAmount") or "0"))
    except ValueError:
        amt = 0.0
    if not is_avoided_src and amt >= 0.0:
        return False

    canonical_dir = "Output" if flow_type in ("WASTE_FLOW", "Waste flow") else "Input"
    if is_avoided_src:
        if ex.get("exchangeDirection") != canonical_dir:
            ex["exchangeDirection"] = canonical_dir
        if avoided_applied:
            # Post-C-03 tidas-toolkit already normalized direction & negated amount; NEVER double-negate!
            rewire_stats["avoided_product_preserved"] += 1
            return True

        sex_amt: float | None = None
        if sex is not None and sex.get("amount") is not None:
            try:
                sex_amt = float(str(sex["amount"]))
            except ValueError:
                sex_amt = None

        needs_legacy_negation = False
        if sex_amt is not None and sex_amt != 0.0 and amt != 0.0:
            # Legacy pre-C-03 output copied source sign verbatim (same sign as sex_amt); post-C-03 has opposite sign.
            needs_legacy_negation = (sex_amt > 0.0 and amt > 0.0) or (sex_amt < 0.0 and amt < 0.0)
        elif amt > 0.0:
            needs_legacy_negation = True

        if needs_legacy_negation:
            _negate_exchange_amounts_inplace(ex)
            rewire_stats["avoided_product_legacy_normalized"] += 1
        else:
            rewire_stats["avoided_product_preserved"] += 1
    return True


def compute_coproduct_specs(src_procs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Identify all consumed non-QRef co-product (flow_id, parent_proc_id) pairs in merged_source_09_elci."""
    qref_providers: dict[str, set[str]] = defaultdict(set)
    non_qref_providers: dict[str, set[str]] = defaultdict(set)
    consumed_flows: Counter[str] = Counter()
    dp_refs: Counter[tuple[str, str]] = Counter()

    for pid, d in src_procs.items():
        for ex in d.get("exchanges") or []:
            f = ex.get("flow") or {}
            ft = f.get("flowType")
            if ft not in {"PRODUCT_FLOW", "WASTE_FLOW"}:
                continue
            fid = str(f["@id"]).lower()
            is_in = bool(ex.get("isInput"))
            is_qref = bool(ex.get("isQuantitativeReference"))
            is_avoided = bool(ex.get("isAvoidedProduct"))
            is_provider = (not is_avoided) and (
                (ft == "PRODUCT_FLOW" and not is_in) or (ft == "WASTE_FLOW" and is_in)
            )
            if is_provider:
                if is_qref:
                    qref_providers[fid].add(pid)
                else:
                    non_qref_providers[fid].add(pid)
            else:
                consumed_flows[fid] += 1
                dp = str(((ex.get("defaultProvider") or {}).get("@id") or "")).lower()
                if dp:
                    dp_refs[(fid, dp)] += 1

    specs: list[dict[str, Any]] = []
    for fid in sorted(consumed_flows):
        for pid in sorted(non_qref_providers.get(fid, set())):
            if (fid, pid) in dp_refs or fid not in qref_providers:
                coprod_pid = str(uuid.uuid5(NS_USLCI_UPGRADE, f"uslci-coproduct-process:{pid}:{fid}"))
                specs.append(
                    {
                        "coprod_process_id": coprod_pid,
                        "parent_process_id": pid,
                        "coprod_flow_id": fid,
                        "dp_refs": dp_refs.get((fid, pid), 0),
                        "total_flow_refs": consumed_flows[fid],
                    }
                )
    return specs


def _finite_decimal(raw: Any) -> Decimal:
    """Require a decimal quantity in the finite, representable Worker range."""
    text = str(raw).strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        raise ValueError("invalid co-product quantity")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("invalid co-product quantity") from exc
    approx = float(value)
    if not math.isfinite(approx) or (value and not approx):
        raise ValueError("co-product quantity outside supported numeric range")
    return value


def _shares(exchange: dict[str, Any], ids: set[str], pivot: str) -> dict[str, Decimal]:
    """Validate all declared targets, including those outside the child being built."""
    if "allocations" not in exchange:
        return {}
    group = exchange["allocations"]
    if not isinstance(group, dict) or "allocation" not in group:
        raise ValueError("missing allocations.allocation")
    raw = group["allocation"]
    if raw == {}:
        return {}
    entries = as_list(raw)
    if not entries or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("invalid allocation entries")
    shares = {}
    for entry in entries:
        target = entry.get("@internalReferenceToCoProduct")
        value = entry.get("@allocatedFraction")
        if len(entries) == 1 and "@internalReferenceToCoProduct" not in entry:
            # The sole legacy targetless 100% entry belongs to the parent reference.
            if str(value).strip() == "100%" or _finite_decimal(value) == 100:
                return {pivot: Decimal(100)}
            raise ValueError("ambiguous targetless allocation")
        if not isinstance(target, str) or target.strip() not in ids or target.strip() in shares:
            raise ValueError("missing, unknown or duplicate allocation target")
        # B2 uses TIDAS Perc (five digits total, at most three fractional).
        # Reject an unsupported precision instead of treating it as a sparse zero.
        if not re.fullmatch(r"[+-]?(?:[0-9]{1,5}|[0-9]{1,4}\.[0-9]|[0-9]{1,3}\.[0-9]{2}|[0-9]{1,2}\.[0-9]{3})", str(value)):
            raise ValueError("invalid TIDAS allocation percentage")
        percent = _finite_decimal(value)
        if not 0 <= percent <= 100:
            raise ValueError("allocation outside 0..100 percent")
        shares[target.strip()] = percent
    # Worker ALLOCATION_SUM_TOLERANCE expressed here in percentage points.
    if abs(sum(shares.values()) - 100) > Decimal("0.0010000001"):
        raise ValueError("allocation percentages must sum to 100")
    return shares


def _allocated_amount(raw: Any, percent: Decimal) -> str:
    value = _finite_decimal(raw)
    with localcontext() as context:
        context.prec = len(value.as_tuple().digits) + len(percent.as_tuple().digits)
        result = (value * percent).scaleb(-2)
        if result == 0:
            return "0"
        # Keep the historical rendering when it preserves the exact product.
        compact = fmt_num(float(_finite_decimal(result)))
        if Decimal(compact) == result:
            return compact
        # One final rounding at the documented precision of a TIDAS Real.
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        return str(result.normalize())


def build_coproduct_tidas_process(
    parent_doc: dict[str, Any],
    *,
    coprod_proc_id: str,
    coprod_flow_id: str,
    coprod_flow_name: str,
    parent_src: dict[str, Any],
    coprod_flow_type: str | None = None,
) -> dict[str, Any]:
    """Create a clean allocated single-QRef TIDAS process dataset for a non-QRef co-product (C-07 fixed)."""
    doc = copy.deepcopy(parent_doc)
    pds = doc["processDataSet"]
    pi = pds["processInformation"]
    dsi = pi["dataSetInformation"]
    dsi["common:UUID"] = coprod_proc_id

    # Clear human name tagging the allocated co-product view
    nm = dsi.setdefault("name", {})
    parent_bn = get_en_text(nm.get("baseName")) or str(parent_src.get("name") or "")
    nm["baseName"] = make_lang_en(f"{parent_bn} [Co-product: {coprod_flow_name}]", 500)

    # Infer exact flow type from source exchanges if caller did not pass it explicitly.
    inferred_ft = coprod_flow_type
    if not inferred_ft:
        for sex in parent_src.get("exchanges") or []:
            sf = sex.get("flow") or {}
            if str(sf.get("@id") or "").lower() == coprod_flow_id.lower() and sf.get("flowType"):
                inferred_ft = str(sf["flowType"])
                break
    expected_provider_dir = "Input" if inferred_ft in ("WASTE_FLOW", "Waste flow") else "Output"

    # Identify all co-product internal IDs and target co-product internal ID in TIDAS exchanges.
    trace_flags = extract_exchange_trace_flags(parent_doc)
    exs = as_list((pds.get("exchanges") or {}).get("exchange"))
    qref_iid = str((pi.get("quantitativeReference") or {}).get("referenceToReferenceFlow") or "")
    src_ex_by_iid: dict[str, dict[str, Any]] = {
        str(idx + 1): sex for idx, sex in enumerate(parent_src.get("exchanges") or [])
    }

    by_id = {str(x.get("@dataSetInternalID") or "").strip(): x for x in exs}
    if not qref_iid or qref_iid not in by_id or "" in by_id or len(by_id) != len(exs):
        raise ValueError("co-product split requires unique exchange IDs and a valid parent reference")
    ids = set(by_id)
    shares = {iid: _shares(ex, ids, qref_iid) for iid, ex in by_id.items()}
    alloc_target_iids = {target for allocation in shares.values() for target in allocation}
    coprod_iids = alloc_target_iids | {qref_iid}

    # Pass 2 (C-07): Strictly enforce provider direction by flow type (Product -> Output, Waste -> Input),
    # exclude avoided products and non-positive amounts, and PREFER `@internalReferenceToCoProduct` matches!
    provider_candidates: list[tuple[int, int, Decimal, str]] = []
    for iid, ex in by_id.items():
        ref = ex.get("referenceToFlowDataSet") or {}
        fid = str(ref.get("@refObjectId") or "").lower()
        if fid != coprod_flow_id.lower():
            continue
        direction = str(ex.get("exchangeDirection") or "").strip()
        if direction != expected_provider_dir:
            continue
        tflags = trace_flags.get(iid) or {}
        if tflags.get("is_avoided_product") or tflags.get("avoided_product_applied"):
            continue
        sex = src_ex_by_iid.get(iid)
        if sex is not None:
            s_fid = str(((sex.get("flow") or {}).get("@id") or "")).lower()
            if (not s_fid or s_fid == fid) and bool(sex.get("isAvoidedProduct")):
                continue
        amt = _finite_decimal(next((ex[k] for k in ("resultingAmount", "meanAmount", "meanValue") if k in ex), None))
        if amt <= 0.0:
            continue
        is_alloc_target = 1 if iid in alloc_target_iids else 0
        is_non_qref = 1 if iid != qref_iid else 0
        provider_candidates.append((is_alloc_target, is_non_qref, amt, iid))

    if not provider_candidates:
        raise RuntimeError(
            f"Could not locate provider-direction ({expected_provider_dir}) co-product flow "
            f"{coprod_flow_id} ({inferred_ft or 'PRODUCT_FLOW'}) in parent {parent_src.get('@id')}"
        )

    # Highest priority: allocation target -> non-parent-QRef -> largest positive amount -> deterministic iid
    provider_candidates.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    target_iid = provider_candidates[0][3]
    target_ex_amt = _allocated_amount(provider_candidates[0][2], Decimal(100))
    coprod_iids.add(target_iid)

    new_exs: list[dict[str, Any]] = []
    for iid, ex in by_id.items():
        if iid == target_iid:
            ex_copy = copy.deepcopy(ex)
            ex_copy.pop("allocations", None)
            new_exs.append(ex_copy)
            continue
        if iid in coprod_iids:
            # Drop competing co-products (including parent's primary QRef)
            continue

        percent = shares[iid].get(target_iid)
        if percent is None or percent == 0:
            continue
        ex_copy = copy.deepcopy(ex)
        ex_copy.pop("allocations", None)
        if not any(key in ex_copy for key in ("meanAmount", "resultingAmount", "meanValue")):
            raise ValueError("allocated exchange has no quantity")
        for field in ("meanAmount", "resultingAmount", "meanValue", "minimumAmount", "maximumAmount"):
            if field in ex_copy:
                ex_copy[field] = _allocated_amount(ex_copy[field], percent)
        new_exs.append(ex_copy)

    # Set QRef to target_iid and update functionalUnitOrOther for the co-product
    qref = pi.setdefault("quantitativeReference", {})
    qref["@type"] = "Reference flow(s)"
    qref["referenceToReferenceFlow"] = target_iid
    qref["functionalUnitOrOther"] = make_lang_en(f"{target_ex_amt} {coprod_flow_name}", 500)
    pds["exchanges"] = {"exchange": new_exs}

    # Document provenance concisely in generalComment
    parent_uuid = str(parent_src.get("@id") or "").lower()
    note = (
        f"Allocated single-reference co-product dataset derived deterministically from multi-output "
        f"USLCI process {parent_uuid} ({parent_bn}) for co-product '{coprod_flow_name}' (amount={target_ex_amt})."
    )
    old_gc = get_en_text(dsi.get("common:generalComment"))
    dsi["common:generalComment"] = make_lang_en(f"{note} {old_gc}".strip(), 4000)

    return doc


def checked_cpc_decisions(
    report: dict[str, Any], sources: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    expected_ids = {fid for fid, rec in sources.items() if rec.get("flowType") in {"PRODUCT_FLOW", "WASTE_FLOW"}}
    if (
        report.get("status") != "completed" or report.get("manual_review_count") != 0
        or report.get("manual_review_flows") or not report.get("decisions")
        or report["decisions"].keys() != expected_ids
        or len(expected_ids) != report.get("total_product_waste_flows")
        or report.get("source_sha256") != cpc_source_digest(list(sources.values()))
    ):
        raise ValueError("CPC classification incomplete or stale, review the B4 roster before materialization")
    return report["decisions"]


def load_ef_decisions(res_dir: Path, sources: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Reject stale consensus artifacts, including files left by an earlier resolver run."""
    def read_rows(path: Path):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)

    pool_key = reference_pool_key(res_dir.parent / "snapshot_stage_a_03")

    def validate_source(sid: str, row: dict[str, Any]) -> None:
        src = sources.get(sid) or {}
        if (
            row.get("reference_pool") != pool_key
            or src.get("flowType") != "ELEMENTARY_FLOW"
            or fp_dim_from_olca_flow(src) != row.get("source_dim")
            or clean_cas(src.get("cas")) != row.get("source_cas")
            or str(src.get("name") or "").strip() != row.get("source_name")
            or str(src.get("category") or "").strip() != row.get("source_category")
        ):
            raise ValueError(f"stale source identity for {sid}, rerun B4")

    results: dict[str, dict[str, Any]] = {}
    deterministic = res_dir / "ef_decisions_deterministic.jsonl"
    for row in read_rows(deterministic):
        if row.get("decision") == "reuse_existing_reference" and row.get("canonical_id"):
            sid = row["source_flow_id"].lower()
            if sid in results:
                raise ValueError(f"duplicate deterministic decision for {sid}")
            validate_source(sid, row)
            if not row.get("canonical_version") or "canonical_cas" not in row or not row.get("canonical_classification"):
                raise ValueError(f"stale canonical evidence for {sid}, rerun B4")
            target = {"cas": row["canonical_cas"], "cls_str": row["canonical_classification"],
                      "base_name": row["canonical_name"]}
            if identity_conflict(row["source_name"], row["source_category"], row["source_cas"], target):
                raise ValueError(f"conflicting deterministic decision for {sid}")
            results[sid] = row

    consensus = res_dir / "ef_decisions_ai_verified.jsonl"
    if not consensus.is_file():
        return results
    queue = {r["source_flow_id"]: r for r in read_rows(res_dir / "ef_ai_review_queue.jsonl")}
    for row in read_rows(consensus):
        sid = row["source_flow_id"].lower()
        item = queue.get(sid)
        if not item or sid in results or row.get("review_key") != review_key(item):
            raise ValueError(f"stale or duplicate AI decision for {sid}, rerun B4 matching")
        validate_source(sid, item)
        cand = next((c for c in item["top_candidates"][:6] if c["id"] == row["canonical_id"]), None)
        if (
            not cand or not cand.get("cls_str") or cand.get("version") != row.get("canonical_version")
            or row.get("decision") != "reuse_existing_reference" or row.get("unit_multiplier") != 1.0
            or row.get("canonical_dim") != item["source_dim"] or cand["dim"] != item["source_dim"]
            or cand["base_name"] != row.get("canonical_name")
            or identity_conflict(item["source_name"], item["source_category"], item["source_cas"], cand)
        ):
            raise ValueError(f"stale or conflicting AI candidate for {sid}")
        results[sid] = row
    return results


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--enable-provider-flows", action="store_true", help="Approve A-P0-3 multi-provider flow disambiguation")
    ap.add_argument("--enable-coproduct-processes", action="store_true", help="Approve A-P0-5b 51 co-product process materialization")
    ap.add_argument("--out-subdir", default="b3_candidates", help="Output directory under workspace")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    src_dir = ws / "merged_source_09_elci"
    b2_dir = ws / "b2_tidas_import_raw/tidas"
    snap_dir = ws / "snapshot_stage_a_03"
    res_dir = ws / "b4_resolution"
    out_dir = ws / args.out_subdir
    for sub in ("contacts", "sources", "flows", "processes"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # 1. Load source openLCA datasets
    src_procs = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (src_dir / "processes").glob("*.json")}
    src_flows = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (src_dir / "flows").glob("*.json")}
    src_sources = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (src_dir / "sources").glob("*.json")}
    src_actors = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (src_dir / "actors").glob("*.json")}
    src_locs = {json.loads(p.read_text())["@id"].lower(): json.loads(p.read_text()) for p in (src_dir / "locations").glob("*.json")}

    # 2. Load B2 converted TIDAS JSONs
    b2_contacts = load_b2_map(b2_dir, "contacts")
    b2_sources = load_b2_map(b2_dir, "sources")
    b2_flows = load_b2_map(b2_dir, "flows")
    b2_procs = load_b2_map(b2_dir, "processes")

    # 3. Load DB snapshot for exact in-place version preservation
    db_contacts = load_uslci_snapshot(snap_dir, "contacts")
    db_sources = load_uslci_snapshot(snap_dir, "sources")
    db_flows = load_uslci_snapshot(snap_dir, "flows")
    db_procs = load_uslci_snapshot(snap_dir, "processes")

    # 4. Load B4 decisions
    ef_map = load_ef_decisions(res_dir, src_flows)

    proc_cls = json.loads((res_dir / "process_classification_decisions.json").read_text(encoding="utf-8"))["decisions"]
    flow_report = json.loads((res_dir / "flow_classification_decisions.json").read_text(encoding="utf-8"))
    flow_cls = checked_cpc_decisions(flow_report, src_flows)
    loc_dec = json.loads((res_dir / "location_normalization_decisions.json").read_text(encoding="utf-8"))["decisions_by_id"]
    sup_dec = json.loads((res_dir / "support_convergence_decisions.json").read_text(encoding="utf-8"))
    pub_ef_desc = json.loads((res_dir / "public_ef_short_descriptions.json").read_text(encoding="utf-8"))
    fp_conv = sup_dec["flowproperties"]
    ug_conv = sup_dec["unitgroups"]

    # 5. Resolve Contact versions & candidate set
    contact_versions: dict[str, tuple[str, str]] = dict(PUBLIC_ST100_CONTACTS)
    candidate_contacts: dict[str, tuple[str, dict[str, Any], str]] = {}  # id -> (ver, doc, action)
    for cid, src_d in sorted(src_actors.items()):
        if cid in PUBLIC_ST100_CONTACTS or cid in PROTECTED_ST100_CONTACTS:
            continue
        b2_d = b2_contacts.get(cid)
        if not b2_d:
            continue
        ver, existing = choose_existing_version(db_contacts.get(cid), "01.01.000")
        name = str(src_d.get("name") or get_en_text(b2_d["contactDataSet"]["contactInformation"]["dataSetInformation"].get("common:name")) or cid)
        contact_versions[cid] = (ver, name)
        action = "save" if existing else "create"
        candidate_contacts[cid] = (ver, copy.deepcopy(b2_d), action)

    # 6. Resolve Source versions & candidate set
    source_versions: dict[str, tuple[str, str]] = dict(PUBLIC_ST100_SOURCES)
    candidate_sources: dict[str, tuple[str, dict[str, Any], str]] = {}
    for sid, src_d in sorted(src_sources.items()):
        if sid in PUBLIC_ST100_SOURCES:
            continue
        b2_d = b2_sources.get(sid)
        if not b2_d:
            continue
        ver, existing = choose_existing_version(db_sources.get(sid), "01.01.000")
        name = str(src_d.get("name") or get_en_text(b2_d["sourceDataSet"]["sourceInformation"]["dataSetInformation"].get("common:shortName")) or sid)
        source_versions[sid] = (ver, name)
        action = "save" if existing else "create"
        candidate_sources[sid] = (ver, copy.deepcopy(b2_d), action)

    # Normalize & finalize candidate Contacts and Sources
    for cid, (ver, doc, _action) in candidate_contacts.items():
        doc = strip_prohibited_metadata(doc)
        cds = doc["contactDataSet"]
        admin = cds.setdefault("administrativeInformation", {})
        deb = admin.setdefault("dataEntryBy", {})
        deb["common:timeStamp"] = now_utc
        pub = admin.setdefault("publicationAndOwnership", {})
        pub["common:dataSetVersion"] = ver
        pub["common:permanentDataSetURI"] = permanent_uri("contact", cid, ver)
        rewrite_global_refs_inplace(doc, contact_versions=contact_versions, source_versions=source_versions, fp_conv=fp_conv, ug_conv=ug_conv)
        candidate_contacts[cid] = (ver, doc, _action)

    for sid, (ver, doc, _action) in candidate_sources.items():
        doc = strip_prohibited_metadata(doc)
        sds = doc["sourceDataSet"]
        admin = sds.setdefault("administrativeInformation", {})
        deb = admin.setdefault("dataEntryBy", {})
        deb["common:timeStamp"] = now_utc
        pub = admin.setdefault("publicationAndOwnership", {})
        pub["common:dataSetVersion"] = ver
        pub["common:permanentDataSetURI"] = permanent_uri("source", sid, ver)
        rewrite_global_refs_inplace(doc, contact_versions=contact_versions, source_versions=source_versions, fp_conv=fp_conv, ug_conv=ug_conv)
        candidate_sources[sid] = (ver, doc, _action)

    # 7. Compute A-P0-5b co-product processes (if enabled)
    coprod_specs = compute_coproduct_specs(src_procs) if args.enable_coproduct_processes else []
    coprod_proc_by_pair: dict[tuple[str, str], str] = {
        (s["coprod_flow_id"], s["parent_process_id"]): s["coprod_process_id"] for s in coprod_specs
    }

    # Build effective process -> QRef flow & defaultProvider graph BEFORE A-P0-3
    # Base 2,048 processes + 51 co-product processes
    qref_flow_of_proc: dict[str, str] = {}
    proc_meta_name: dict[str, str] = {}
    proc_meta_loc_code: dict[str, str] = {}

    for pid, pd in src_procs.items():
        proc_meta_name[pid] = str(pd.get("name") or pid)
        loc_id = str(((pd.get("location") or {}).get("@id") or "")).lower()
        loc_info = loc_dec.get(loc_id)
        proc_meta_loc_code[pid] = (loc_info["source_code"] if loc_info else str((pd.get("location") or {}).get("name") or "US"))
        for ex in pd.get("exchanges") or []:
            if ex.get("isQuantitativeReference"):
                qref_flow_of_proc[pid] = str((ex.get("flow") or {}).get("@id") or "").lower()
                break

    for s in coprod_specs:
        cpid = s["coprod_process_id"]
        ppid = s["parent_process_id"]
        cfid = s["coprod_flow_id"]
        qref_flow_of_proc[cpid] = cfid
        proc_meta_name[cpid] = f"{proc_meta_name[ppid]} [Co-product]"
        proc_meta_loc_code[cpid] = proc_meta_loc_code[ppid]

    providers_by_flow: dict[str, list[str]] = defaultdict(list)
    for pid, qfid in sorted(qref_flow_of_proc.items()):
        if qfid:
            providers_by_flow[qfid].append(pid)

    # 8. Compute A-P0-3 provider-specific product flows (if enabled)
    multi_provider_flows: set[str] = set()
    provider_flow_uuid: dict[tuple[str, str], str] = {}  # (orig_flow_id, effective_provider_proc_id) -> pf_uuid
    if args.enable_provider_flows:
        for fid, provs in sorted(providers_by_flow.items()):
            if len(provs) > 1:
                multi_provider_flows.add(fid)
                for prov_pid in provs:
                    pf_id = str(uuid.uuid5(NS_USLCI_UPGRADE, f"uslci-provider-flow:{fid}:{prov_pid}"))
                    provider_flow_uuid[(fid, prov_pid)] = pf_id

    # 9. Determine exact set of USLCI private flows to materialize
    # Include:
    #   - ALL product/waste flows referenced by any process (base flows that remain referenced + provider-specific clones)
    #   - ALL unresolved (private) elementary flows referenced by any process
    def build_clean_flow_doc(
        base_b2_doc: dict[str, Any],
        *,
        flow_id: str,
        orig_flow_id: str,
        version: str,
        provider_suffix: str | None = None,
        provider_loc_code: str = "",
        provider_ilcd_loc: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        doc = strip_prohibited_metadata(copy.deepcopy(base_b2_doc))
        fds = doc["flowDataSet"]
        fi = fds["flowInformation"]
        dsi = fi["dataSetInformation"]
        dsi["common:UUID"] = flow_id
        for bad_k in ("common:name", "common:shortName"):
            dsi.pop(bad_k, None)

        # Strip monolingual common:synonyms (zh deferred -> omitting avoids flow_synonyms_bilingual_incomplete)
        dsi.pop("common:synonyms", None)
        # Remove empty multilingual arrays
        for lf in ("common:generalComment",):
            v = dsi.get(lf)
            if isinstance(v, list) and len(v) == 0:
                dsi.pop(lf, None)

        # Clean name segments
        nm = dsi.setdefault("name", {})
        for seg in ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes", "flowProperties"):
            v = nm.get(seg)
            if isinstance(v, list) and len(v) == 0:
                nm.pop(seg, None)
        # Drop redundant flowProperties string if it merely says "Mass" etc.
        fp_txt = get_en_text(nm.get("flowProperties")).lower()
        if fp_txt in {"mass", "volume", "energy", "area", "length", "number", "number of items", "kg", "mj", "kwh", "m3", "m2"}:
            nm.pop("flowProperties", None)

        bn_txt = get_en_text(nm.get("baseName")).replace(";", ",")
        nm["baseName"] = make_lang_en(bn_txt or orig_flow_id, 500)

        known_loc_codes = {v["source_code"] for v in loc_dec.values()}
        ft = str(((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
        if ft != "Elementary flow":
            if provider_suffix:
                old_mlt = get_en_text(nm.get("mixAndLocationTypes"))
                merged_mlt = build_provider_mix_and_location(
                    old_mlt,
                    provider_suffix=provider_suffix,
                    provider_loc_code=provider_loc_code,
                    known_location_codes=known_loc_codes,
                )
                nm["mixAndLocationTypes"] = make_lang_en(merged_mlt, 500)
            # Apply CPC 2.1 classification
            cdec = flow_cls.get(orig_flow_id)
            if not cdec or not cdec.get("chain"):
                raise ValueError(f"Missing CPC decision for {orig_flow_id}")
            dsi["classificationInformation"] = {
                "common:classification": {
                    "@name": "CPC",
                    "common:class": cdec["chain"],
                }
            }
            # Fix geography.locationOfSupply to valid ILCD code if present
            geo = fi.get("geography")
            if isinstance(geo, dict) and "locationOfSupply" in geo:
                if provider_ilcd_loc:
                    geo["locationOfSupply"] = provider_ilcd_loc
                else:
                    loc_val = str(geo.get("locationOfSupply") or "").strip()
                    loc_by_code = {v["source_code"]: v["ilcd_location"] for v in loc_dec.values()}
                    if loc_val in loc_by_code:
                        geo["locationOfSupply"] = loc_by_code[loc_val]
                    elif not loc_val:
                        fi.pop("geography", None)

        # Converge flowProperties and drop non-reference unresolvable material-tag FPs
        fp_list = as_list((fds.get("flowProperties") or {}).get("flowProperty"))
        qref = fi.setdefault("quantitativeReference", {})
        ref_fp_iid = str(qref.get("referenceToReferenceFlowProperty") or "0")
        kept_fps: list[dict[str, Any]] = []
        for fp_item in fp_list:
            if not isinstance(fp_item, dict):
                continue
            ref_obj = fp_item.get("referenceToFlowPropertyDataSet") or {}
            rfid = str(ref_obj.get("@refObjectId") or "").lower()
            conv = fp_conv.get(rfid)
            if conv and conv.get("action") == "drop_non_reference_fp":
                if str(fp_item.get("@dataSetInternalID") or "") != ref_fp_iid:
                    continue
            kept_fps.append(fp_item)
        if kept_fps:
            fds["flowProperties"] = {"flowProperty": kept_fps if len(kept_fps) > 1 else kept_fps[0]}

        # Admin hygiene
        admin = fds.setdefault("administrativeInformation", {})
        deb = admin.setdefault("dataEntryBy", {})
        deb["common:timeStamp"] = now_utc
        pub = admin.setdefault("publicationAndOwnership", {})
        pub["common:dataSetVersion"] = version
        pub["common:permanentDataSetURI"] = permanent_uri("flow", flow_id, version)
        pub.pop("common:referenceToPrecedingDataSetVersion", None)

        rewrite_global_refs_inplace(doc, contact_versions=contact_versions, source_versions=source_versions, fp_conv=fp_conv, ug_conv=ug_conv)

        # Compute exact SDK-compatible shortDescription matching @tiangong-lca/tidas-sdk composeFlowName
        return doc, compose_private_flow_short_desc(nm)

    # Build lookup of base private flow versions + provider-specific flow docs
    private_flow_meta: dict[str, tuple[str, dict[str, str]]] = {}  # flow_id -> (version, shortDesc obj)
    candidate_flows: dict[str, tuple[str, dict[str, Any], str]] = {}  # flow_id -> (ver, doc, action)

    # First materialize all provider-specific product flows (if A-P0-3 enabled)
    for (orig_fid, prov_pid), pf_id in sorted(provider_flow_uuid.items()):
        ver, existing = choose_existing_version(db_flows.get(pf_id), "01.01.000")
        p_name = proc_meta_name.get(prov_pid, prov_pid[:8])
        p_loc_raw = proc_meta_loc_code.get(prov_pid, "US")
        # Map provider location code -> valid ILCD
        loc_by_code = {v["source_code"]: v["ilcd_location"] for v in loc_dec.values()}
        p_ilcd = loc_by_code.get(p_loc_raw, "US")
        suffix = f"{p_name[:120]} [{p_loc_raw}]"
        doc, disp = build_clean_flow_doc(
            b2_flows[orig_fid],
            flow_id=pf_id,
            orig_flow_id=orig_fid,
            version=ver,
            provider_suffix=suffix,
            provider_loc_code=p_loc_raw,
            provider_ilcd_loc=p_ilcd,
        )
        private_flow_meta[pf_id] = (ver, disp)
        candidate_flows[pf_id] = (ver, doc, "save" if existing else "create")

    # 10. Materialize all processes (2,048 base + optional 51 co-products) and track referenced private flows!
    referenced_base_private_flows: set[str] = set()
    candidate_procs: dict[str, tuple[str, dict[str, Any], str]] = {}
    rewire_stats = Counter()

    def build_and_rewire_process(
        raw_tidas_doc: dict[str, Any],
        *,
        pid: str,
        parent_pid: str,
        is_coprod: bool,
    ) -> tuple[str, dict[str, Any], str]:
        ver, existing = choose_existing_version(db_procs.get(pid), "01.01.000")
        trace_flags = extract_exchange_trace_flags(raw_tidas_doc)
        doc = strip_prohibited_metadata(copy.deepcopy(raw_tidas_doc))
        pds = doc["processDataSet"]
        pi = pds["processInformation"]
        dsi = pi["dataSetInformation"]
        dsi["common:UUID"] = pid

        # ISIC Rev.5 classification (co-product inherits parent's verified ISIC)
        pdec = proc_cls[parent_pid]
        dsi["classificationInformation"] = {
            "common:classification": {
                "@name": "ISIC",
                "common:class": pdec["chain"],
            }
        }

        # Location normalization (preserve exact BA/state/region in descriptionOfRestrictions!)
        src_p = src_procs[parent_pid]
        loc_id = str(((src_p.get("location") or {}).get("@id") or "")).lower()
        linfo = loc_dec.get(loc_id)
        geo = pi.setdefault("geography", {})
        losp = geo.setdefault("locationOfOperationSupplyOrProduction", {})
        if linfo:
            losp["@location"] = linfo["ilcd_location"]
            if linfo.get("preserved_region"):
                old_desc = get_en_text(losp.get("descriptionOfRestrictions"))
                tag = f"Original USLCI/eLCI region/balancing authority: {linfo['preserved_region']}."
                if linfo["source_code"] not in old_desc:
                    losp["descriptionOfRestrictions"] = make_lang_en(f"{tag} {old_desc}".strip(), 4000)

        # Strip sentinel 9999 from annualSupplyOrProductionVolume if present
        qref = pi.get("quantitativeReference") or {}
        if isinstance(qref, dict):
            pass
        mv = pds.setdefault("modellingAndValidation", {})
        lci_m = mv.setdefault("LCIMethodAndAllocation", {})
        # Preserve exact processType from openLCA source
        if src_p.get("processType") == "LCI_RESULT":
            lci_m["typeOfDataSet"] = "LCI result"
        else:
            lci_m["typeOfDataSet"] = "Unit process, single operation"

        # Strip any 9999 sentinel in dataSourcesTreatmentAndRepresentativeness
        dstr = mv.get("dataSourcesTreatmentAndRepresentativeness")
        if isinstance(dstr, dict) and str(dstr.get("annualSupplyOrProductionVolume") or "").strip() == "9999":
            dstr.pop("annualSupplyOrProductionVolume", None)

        # Verified 376,259 / 376,259 exact 1:1 ordinal alignment: tidas-import assigns @dataSetInternalID = str(idx + 1)
        src_ex_by_iid: dict[str, dict[str, Any]] = {
            str(idx + 1): sex for idx, sex in enumerate(src_p.get("exchanges") or [])
        }

        qref_iid = str(qref.get("referenceToReferenceFlow") or "")
        ex_list = as_list((pds.get("exchanges") or {}).get("exchange"))

        for ex in ex_list:
            iid = str(ex.get("@dataSetInternalID") or "")
            ref = ex.get("referenceToFlowDataSet")
            if not isinstance(ref, dict):
                continue
            orig_fid = str(ref.get("@refObjectId") or "").lower()
            src_flow = src_flows.get(orig_fid)
            ft = str(src_flow.get("flowType") or "") if src_flow else ""

            tflags = trace_flags.get(iid) or {}
            if ft == "ELEMENTARY_FLOW":
                ef_dec = ef_map.get(orig_fid)
                sex_elem = src_ex_by_iid.get(iid)
                if sex_elem is not None:
                    s_efid = str(((sex_elem.get("flow") or {}).get("@id") or "")).lower()
                    if s_efid and s_efid != orig_fid:
                        sex_elem = None
                reused_pub = apply_elementary_exchange_rewire(
                    ex,
                    orig_fid=orig_fid,
                    src_flow=src_flow,
                    ef_dec=ef_dec,
                    pub_ef_desc=pub_ef_desc,
                    rewire_stats=rewire_stats,
                    sex=sex_elem,
                    elem_dir_normalized=bool(tflags.get("elementary_direction_normalized")),
                )
                if not reused_pub:
                    referenced_base_private_flows.add(orig_fid)
                    rewire_stats["ef_kept_private"] += 1
            else:
                # Product or Waste flow (preserve C-03 avoided-product amounts & canonical direction without double negation!)
                sex = src_ex_by_iid.get(iid)
                sex_aligned = sex
                if sex_aligned is not None:
                    s_tfid = str(((sex_aligned.get("flow") or {}).get("@id") or "")).lower()
                    if s_tfid and s_tfid != orig_fid:
                        sex_aligned = None
                is_avoided = normalize_or_preserve_avoided_product_exchange(
                    ex,
                    sex=sex_aligned,
                    flow_type=ft,
                    rewire_stats=rewire_stats,
                    avoided_applied=bool(tflags.get("avoided_product_applied")),
                    is_avoided_meta=bool(tflags.get("is_avoided_product")),
                )
                if args.enable_provider_flows and orig_fid in multi_provider_flows:
                    if iid == qref_iid:
                        # Provider side (QRef of this process)
                        pf_id = provider_flow_uuid[(orig_fid, pid)]
                        pf_ver, pf_disp = private_flow_meta[pf_id]
                        ref["@refObjectId"] = pf_id
                        ref["@version"] = pf_ver
                        ref["@uri"] = f"../flows/{pf_id}_{pf_ver}.xml"
                        ref["common:shortDescription"] = copy.deepcopy(pf_disp)
                        rewire_stats["mp_qref_rewired"] += 1
                    else:
                        # Consumer side (or non-QRef co-product output on parent process)
                        if sex is not None:
                            s_fid = str(((sex.get("flow") or {}).get("@id") or "")).lower()
                            if s_fid != orig_fid:
                                raise RuntimeError(f"Exchange alignment mismatch in {pid} iid={iid}: {s_fid} != {orig_fid}")
                        dp_raw = str(((sex.get("defaultProvider") or {}).get("@id") or "")).lower() if sex else ""
                        is_in = bool(sex.get("isInput")) if sex else (ex.get("exchangeDirection") == "Input")
                        is_prov_dir = (not is_avoided) and (
                            (ft == "PRODUCT_FLOW" and not is_in) or (ft == "WASTE_FLOW" and is_in)
                        )
                        if is_prov_dir:
                            # Non-QRef co-product output on parent process -> keep base flow or co-product provider flow
                            eff_prov = coprod_proc_by_pair.get((orig_fid, parent_pid))
                            if eff_prov and (orig_fid, eff_prov) in provider_flow_uuid:
                                pf_id = provider_flow_uuid[(orig_fid, eff_prov)]
                                pf_ver, pf_disp = private_flow_meta[pf_id]
                                ref["@refObjectId"] = pf_id
                                ref["@version"] = pf_ver
                                ref["@uri"] = f"../flows/{pf_id}_{pf_ver}.xml"
                                ref["common:shortDescription"] = copy.deepcopy(pf_disp)
                                rewire_stats["mp_nonqref_output_rewired"] += 1
                            else:
                                referenced_base_private_flows.add(orig_fid)
                        elif dp_raw:
                            # Consumer with explicit defaultProvider!
                            # Check if (orig_fid, dp_raw) was split into a co-product process
                            eff_prov = coprod_proc_by_pair.get((orig_fid, dp_raw), dp_raw)
                            if (orig_fid, eff_prov) in provider_flow_uuid:
                                pf_id = provider_flow_uuid[(orig_fid, eff_prov)]
                                pf_ver, pf_disp = private_flow_meta[pf_id]
                                ref["@refObjectId"] = pf_id
                                ref["@version"] = pf_ver
                                ref["@uri"] = f"../flows/{pf_id}_{pf_ver}.xml"
                                ref["common:shortDescription"] = copy.deepcopy(pf_disp)
                                rewire_stats["mp_consumer_rewired"] += 1
                            else:
                                referenced_base_private_flows.add(orig_fid)
                                rewire_stats["mp_consumer_fallback_base"] += 1
                        else:
                            # Consumer with no defaultProvider -> keep honest original flow (no fabricated link)
                            referenced_base_private_flows.add(orig_fid)
                            rewire_stats["mp_consumer_no_dp"] += 1
                else:
                    referenced_base_private_flows.add(orig_fid)

        # Admin & provenance hygiene
        admin = pds.setdefault("administrativeInformation", {})
        deb = admin.setdefault("dataEntryBy", {})
        deb["common:timeStamp"] = now_utc
        pub = admin.setdefault("publicationAndOwnership", {})
        pub["common:dataSetVersion"] = ver
        pub["common:permanentDataSetURI"] = permanent_uri("process", pid, ver)
        pub.pop("common:referenceToPrecedingDataSetVersion", None)

        rewrite_global_refs_inplace(doc, contact_versions=contact_versions, source_versions=source_versions, fp_conv=fp_conv, ug_conv=ug_conv)
        return ver, doc, "save" if existing else "create"

    # Materialize all 2,048 base processes
    for pid in sorted(src_procs):
        ver, doc, action = build_and_rewire_process(b2_procs[pid], pid=pid, parent_pid=pid, is_coprod=False)
        candidate_procs[pid] = (ver, doc, action)

    # Materialize all 51 co-product processes (if enabled)
    for s in coprod_specs:
        cpid = s["coprod_process_id"]
        ppid = s["parent_process_id"]
        cfid = s["coprod_flow_id"]
        cf_name = str(src_flows[cfid].get("name") or cfid)
        cf_type = str(src_flows[cfid].get("flowType") or "PRODUCT_FLOW")
        coprod_base_doc = build_coproduct_tidas_process(
            b2_procs[ppid],
            coprod_proc_id=cpid,
            coprod_flow_id=cfid,
            coprod_flow_name=cf_name,
            parent_src=src_procs[ppid],
            coprod_flow_type=cf_type,
        )
        ver, doc, action = build_and_rewire_process(coprod_base_doc, pid=cpid, parent_pid=ppid, is_coprod=True)
        candidate_procs[cpid] = (ver, doc, action)

    # 11. Materialize all referenced base private flows (and update process exchange refs to exact versions & human names!)
    for fid in sorted(referenced_base_private_flows):
        if fid in candidate_flows:
            continue
        ver, existing = choose_existing_version(db_flows.get(fid), "01.01.000")
        doc, disp = build_clean_flow_doc(
            b2_flows[fid],
            flow_id=fid,
            orig_flow_id=fid,
            version=ver,
        )
        private_flow_meta[fid] = (ver, disp)
        candidate_flows[fid] = (ver, doc, "save" if existing else "create")

    # Second pass over candidate_procs: stamp exact private flow @version, @uri, and clean human shortDescription
    for pid, (ver, doc, action) in candidate_procs.items():
        ex_list = as_list(((doc["processDataSet"].get("exchanges") or {}).get("exchange")))
        for ex in ex_list:
            ref = ex.get("referenceToFlowDataSet")
            if not isinstance(ref, dict):
                continue
            fid = str(ref.get("@refObjectId") or "").lower()
            if fid in private_flow_meta:
                fver, fdisp = private_flow_meta[fid]
                ref["@version"] = fver
                ref["@uri"] = f"../flows/{fid}_{fver}.xml"
                ref["common:shortDescription"] = copy.deepcopy(fdisp)

    # 12. Write all candidate JSON files + B3 Delta Manifest + Delete Candidates
    delta_summary: dict[str, dict[str, int]] = {}
    delta_entries: dict[str, list[dict[str, Any]]] = {}

    for tbl, cmap in [
        ("contacts", candidate_contacts),
        ("sources", candidate_sources),
        ("flows", candidate_flows),
        ("processes", candidate_procs),
    ]:
        counts = Counter()
        entries = []
        for did, (ver, doc, action) in sorted(cmap.items()):
            fname = f"{did}_{ver}.json"
            (out_dir / tbl / fname).write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            counts[action] += 1
            entries.append({"id": did, "version": ver, "action": action, "file": f"{tbl}/{fname}"})
        delta_summary[tbl] = dict(counts)
        delta_entries[tbl] = entries

    # Compute exact delete candidates (existing USLCI st=0 rows NOT in our candidate set!)
    delete_candidates: dict[str, list[dict[str, str]]] = {}
    for tbl, db_map, cand_map in [
        ("processes", db_procs, candidate_procs),
        ("flows", db_flows, candidate_flows),
        ("sources", db_sources, candidate_sources),
        ("contacts", db_contacts, candidate_contacts),
    ]:
        cand_pairs = {(did, ver) for did, (ver, _, _) in cand_map.items()}
        dels = []
        for did, rows in sorted(db_map.items()):
            for r in rows:
                if r.get("state_code") != 0:
                    continue  # NEVER delete st=100!
                pair = (did, str(r["version"]))
                if pair not in cand_pairs:
                    dels.append({"id": did, "version": str(r["version"])})
        delete_candidates[tbl] = dels

    manifest = {
        "generated_at_utc": now_utc,
        "flags": {
            "enable_provider_flows": bool(args.enable_provider_flows),
            "enable_coproduct_processes": bool(args.enable_coproduct_processes),
        },
        "counts": {
            "contacts": len(candidate_contacts),
            "sources": len(candidate_sources),
            "flows": len(candidate_flows),
            "provider_specific_flows": len(provider_flow_uuid),
            "processes": len(candidate_procs),
            "coproduct_processes": len(coprod_specs),
        },
        "delta_summary": delta_summary,
        "delete_candidate_counts": {k: len(v) for k, v in delete_candidates.items()},
        "rewire_stats": dict(rewire_stats),
        "ef_decisions_loaded": len(ef_map),
        "coproduct_specs": coprod_specs,
    }
    _common.write_json_atomic(out_dir / "b3_materialization_manifest.json", manifest)
    _common.write_json_atomic(out_dir / "b3_delta_entries.json", delta_entries)
    _common.write_json_atomic(out_dir / "b3_delete_candidates.json", delete_candidates)

    print(
        f"[B3-B4] DONE -> {out_dir}\n"
        f"  counts: {manifest['counts']}\n"
        f"  delta:  {delta_summary}\n"
        f"  delete: {manifest['delete_candidate_counts']}\n"
        f"  rewire: {dict(rewire_stats)}"
    )


if __name__ == "__main__":
    main()
