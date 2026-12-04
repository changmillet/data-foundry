#!/usr/bin/env python3
"""P2 Analysis for Dimension D3: Public Library Fusion & Canonical Reuse.

Purely offline/read-only over local frozen P1 snapshots.
Measures:
1. BAFU process exchanges classified by target flow ownership/state:
   BAFU private (dab05739, st=0) vs Public (st=100) vs Other/Unresolved,
   both by distinct flow count and by exchange instance count, split by flow type.
2. Private BAFU Elementary Flows matched against public st=100 canonical EF pool
   by CAS + compartment + reference FP/unit + normalized name (name match alone != equivalence).
3. FP/UG, Source, and Contact canonical reuse rates.
4. Overlap/duplicate candidates between BAFU processes & public st=100 processes
   (by normalized baseName + location) and between BAFU private flows & public st=100 flows.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import re
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
SNAP_DIR = WS_OUT / "snapshot"
BAFU_USER_ID = "dab05739-1a42-421b-8170-3b77146d1d64"


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def lang_map(val: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in ensure_list(val):
        if isinstance(item, dict):
            lg = str(item.get("@xml:lang") or "").strip().lower()
            txt = str(item.get("#text") or "").strip()
            if lg and txt:
                out[lg] = txt
        elif isinstance(item, str) and item.strip():
            out["<bare>"] = item.strip()
    return out


def norm_str(s: Any) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def norm_cas(s: Any) -> str:
    raw = str(s or "").strip()
    if not raw:
        return ""
    # Normalize leading zeros like 000124-38-9 -> 124-38-9
    parts = raw.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0])}-{parts[1]}-{parts[2]}"
    return raw.lower()


def extract_compartment(cls_info: Any) -> str:
    if not isinstance(cls_info, dict):
        return ""
    # Elementary flows use common:elementaryFlowCategorization; product/waste use common:classification
    ef_cat = cls_info.get("common:elementaryFlowCategorization")
    cats = []
    for block in ensure_list(ef_cat):
        if isinstance(block, dict):
            items = sorted(
                [c for c in ensure_list(block.get("common:category")) if isinstance(c, dict)],
                key=lambda x: int(x.get("@level") or 0),
            )
            cats = [norm_str(c.get("#text")) for c in items if c.get("#text")]
            if cats:
                break
    if cats:
        return " / ".join(cats)
    cls_block = cls_info.get("common:classification")
    for block in ensure_list(cls_block):
        if isinstance(block, dict):
            items = sorted(
                [c for c in ensure_list(block.get("common:class")) if isinstance(c, dict)],
                key=lambda x: int(x.get("@level") or 0),
            )
            cats = [norm_str(c.get("#text")) for c in items if c.get("#text")]
            if cats:
                break
    return " / ".join(cats)


def extract_ref_fp(flow_doc: dict[str, Any]) -> tuple[str, str]:
    fds = flow_doc.get("flowDataSet") or {}
    fi = fds.get("flowInformation") or {}
    q_iid = str((fi.get("quantitativeReference") or {}).get("referenceToReferenceFlowProperty") or "").strip()
    for fp in ensure_list((fds.get("flowProperties") or {}).get("flowProperty")):
        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID") or "").strip() == q_iid:
            ref = fp.get("referenceToFlowPropertyDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").strip().lower()
            sd = lang_map(ref.get("common:shortDescription"))
            return fid, sd.get("en") or next(iter(sd.values()), "")
    return "", ""


def extract_ref_fp_from_pool(rec: dict[str, Any]) -> tuple[str, str]:
    q_iid = str(rec.get("ref_fp_iid") or "").strip()
    for fp in ensure_list(rec.get("flow_properties")):
        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID") or "").strip() == q_iid:
            ref = fp.get("referenceToFlowPropertyDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").strip().lower()
            sd = lang_map(ref.get("common:shortDescription"))
            return fid, sd.get("en") or next(iter(sd.values()), "")
    return "", ""


def main() -> int:
    t0 = time.monotonic()
    # Load 2026 source UUIDs to separate 11,947 BAFU processes vs 7 extra Oct test processes
    source_uuids: set[str] = set()
    with gzip.open(WS_OUT / "source_2026_index.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            source_uuids.add(json.loads(line)["process_uuid"])

    # Index all BAFU flows + referenced non-BAFU flows
    flows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    flows_by_uuid: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def _load_flows(path: Path, origin: str) -> None:
        if not path.is_file():
            return
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                uid = rec["id"].lower()
                ver = str(rec["version"]).strip()
                doc = rec.get("json_ordered") or {}
                fds = doc.get("flowDataSet") or {}
                fi = fds.get("flowInformation") or {}
                dsi = fi.get("dataSetInformation") or {}
                ft = (fds.get("modellingAndValidation") or {}).get("LCIMethod", {}).get("typeOfDataSet") or "<MISSING>"
                bn = lang_map((dsi.get("name") or {}).get("baseName"))
                fp_id, fp_name = extract_ref_fp(doc)
                entry = {
                    "id": uid,
                    "version": ver,
                    "state_code": rec.get("state_code"),
                    "user_id": rec.get("user_id"),
                    "origin": origin,
                    "flow_type": ft,
                    "base_name_en": bn.get("en") or next(iter(bn.values()), ""),
                    "cas": norm_cas(dsi.get("CASNumber")),
                    "compartment": extract_compartment(dsi.get("classificationInformation")),
                    "ref_fp_id": fp_id,
                    "ref_fp_name": fp_name,
                }
                flows_by_key[(uid, ver)] = entry
                flows_by_uuid[uid].append(entry)

    _load_flows(SNAP_DIR / "bafu_flows.jsonl.gz", "bafu_private")
    _load_flows(SNAP_DIR / "non_bafu_referenced_flows.jsonl.gz", "non_bafu")

    # Scan all 11,947 BAFU processes: exchange->flow ownership/state & support reuse
    ex_by_origin_type: Counter[tuple[str, str]] = Counter()
    distinct_flows_by_origin_type: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    flow_ref_counts: Counter[tuple[str, str]] = Counter()

    src_refs_by_origin: Counter[str] = Counter()
    src_distinct_by_origin: dict[str, set[str]] = defaultdict(set)
    cnt_refs_by_origin: Counter[str] = Counter()
    cnt_distinct_by_origin: dict[str, set[str]] = defaultdict(set)

    # Load source/contact/FP/UG ownership maps
    support_owner: dict[tuple[str, str], str] = {}
    for tbl in ("sources", "contacts", "flowproperties", "unitgroups"):
        for fname in (f"bafu_{tbl}.jsonl.gz", f"non_bafu_referenced_{tbl}.jsonl.gz"):
            fp = SNAP_DIR / fname
            if not fp.is_file():
                continue
            with gzip.open(fp, "rt", encoding="utf-8") as fh:
                for line in fh:
                    r = json.loads(line)
                    uid = r["id"].lower()
                    st = r.get("state_code")
                    u = r.get("user_id")
                    if st == 100 and u == BAFU_USER_ID:
                        label = "bafu_owned_public_st100"
                    elif st == 100:
                        label = "public_st100"
                    elif u == BAFU_USER_ID:
                        label = "bafu_private_st0"
                    else:
                        label = f"other_owner_st{st}"
                    # Prefer st=100 classification if multiple versions exist
                    if (tbl, uid) not in support_owner or st == 100:
                        support_owner[(tbl, uid)] = label

    fpug_pub = json.loads((SNAP_DIR / "public_canonical_fp_ug.json").read_text(encoding="utf-8"))
    for tbl in ("flowproperties", "unitgroups"):
        for r in fpug_pub.get(tbl, []):
            support_owner[(tbl, r["id"].lower())] = "public_st100"

    # Also evaluate BAFU flows -> FP reuse, and BAFU FP -> UG reuse
    flow_fp_reuse: Counter[str] = Counter()
    flow_fp_distinct: dict[str, set[str]] = defaultdict(set)
    bafu_private_efs: list[dict[str, Any]] = []
    for (uid, ver), fm in flows_by_key.items():
        if fm["origin"] == "bafu_private":
            fpid = fm["ref_fp_id"]
            lbl = support_owner.get(("flowproperties", fpid), "unresolved") if fpid else "missing"
            flow_fp_reuse[lbl] += 1
            if fpid:
                flow_fp_distinct[lbl].add(fpid)
            if fm["flow_type"] == "Elementary flow":
                bafu_private_efs.append(fm)

    fp_ug_reuse: Counter[str] = Counter()
    with gzip.open(SNAP_DIR / "bafu_flowproperties.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            ug_id = (
                (r.get("json_ordered") or {})
                .get("flowPropertyDataSet", {})
                .get("flowPropertiesInformation", {})
                .get("quantitativeReference", {})
                .get("referenceToReferenceUnitGroup", {})
                .get("@refObjectId", "")
            ).lower()
            lbl = support_owner.get(("unitgroups", ug_id), "unresolved") if ug_id else "missing"
            fp_ug_reuse[lbl] += 1

    # Walk 11,947 BAFU processes for exchange->flow, source, contact stats + name/loc index
    bafu_proc_name_loc: dict[tuple[str, str], list[str]] = defaultdict(list)
    with gzip.open(SNAP_DIR / "bafu_processes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            uid = rec["id"].lower()
            if uid not in source_uuids:
                continue
            pds = (rec.get("json_ordered") or {}).get("processDataSet") or {}
            pi = pds.get("processInformation") or {}
            bn = lang_map(((pi.get("dataSetInformation") or {}).get("name") or {}).get("baseName"))
            loc = norm_str(((pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}).get("@location"))
            en_name = norm_str(bn.get("en") or next(iter(bn.values()), ""))
            if en_name:
                bafu_proc_name_loc[(en_name, loc)].append(uid)

            # Exchanges -> flows
            for ex in ensure_list((pds.get("exchanges") or {}).get("exchange")):
                if not isinstance(ex, dict):
                    continue
                ref = ex.get("referenceToFlowDataSet") or {}
                fid = str(ref.get("@refObjectId") or "").strip().lower()
                fver = str(ref.get("@version") or "").strip()
                fm = flows_by_key.get((fid, fver))
                if fm is None and fid in flows_by_uuid:
                    # Pick st=100 if any, else first
                    cands = flows_by_uuid[fid]
                    st100 = [c for c in cands if c["state_code"] == 100]
                    fm = st100[0] if st100 else cands[0]
                if fm is None:
                    origin_lbl = "unresolved"
                    ft = "<UNKNOWN>"
                elif fm["origin"] == "bafu_private":
                    origin_lbl = "bafu_private_st0"
                    ft = fm["flow_type"]
                elif fm["state_code"] == 100:
                    origin_lbl = "public_st100"
                    ft = fm["flow_type"]
                else:
                    origin_lbl = f"other_owner_st{fm['state_code']}"
                    ft = fm["flow_type"]
                ex_by_origin_type[(origin_lbl, ft)] += 1
                distinct_flows_by_origin_type[(origin_lbl, ft)].add((fid, fver))
                flow_ref_counts[(fid, fver)] += 1

            # Sources & contacts referenced in process
            def _scan_sc(obj: Any) -> None:
                if isinstance(obj, dict):
                    oid = str(obj.get("@refObjectId") or "").strip().lower()
                    rt = str(obj.get("@type") or "").strip().lower()
                    if oid and rt == "source data set":
                        lbl = support_owner.get(("sources", oid), "unresolved")
                        src_refs_by_origin[lbl] += 1
                        src_distinct_by_origin[lbl].add(oid)
                    elif oid and rt == "contact data set":
                        lbl = support_owner.get(("contacts", oid), "unresolved")
                        cnt_refs_by_origin[lbl] += 1
                        cnt_distinct_by_origin[lbl].add(oid)
                    for v in obj.values():
                        if isinstance(v, (dict, list)):
                            _scan_sc(v)
                elif isinstance(obj, list):
                    for x in obj:
                        if isinstance(x, (dict, list)):
                            _scan_sc(x)

            _scan_sc(pds)

    # Load public st=100 Elementary Flow candidate pool & match private BAFU EFs
    print("[D3] Matching private BAFU elementary flows against public st=100 EF pool...", flush=True)
    pub_ef_by_cas_comp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_ef_by_name_comp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_ef_by_cas: dict[str, list[dict[str, Any]]] = defaultdict(list)
    pub_ef_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)

    pub_ef_total = 0
    with gzip.open(SNAP_DIR / "public_canonical_ef_pool.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            pub_ef_total += 1
            bn = lang_map(r.get("base_name"))
            en = norm_str(bn.get("en") or next(iter(bn.values()), ""))
            cas = norm_cas(r.get("cas_number"))
            comp = extract_compartment(r.get("classification"))
            fpid, fpname = extract_ref_fp_from_pool(r)
            item = {
                "id": r["id"].lower(),
                "version": r["version"],
                "base_name_en": bn.get("en") or next(iter(bn.values()), ""),
                "cas": cas,
                "compartment": comp,
                "ref_fp_id": fpid,
                "ref_fp_name": fpname,
            }
            if cas:
                pub_ef_by_cas[cas].append(item)
                if comp:
                    pub_ef_by_cas_comp[(cas, comp)].append(item)
            if en:
                pub_ef_by_name[en].append(item)
                if comp:
                    pub_ef_by_name_comp[(en, comp)].append(item)

    ef_match_tier_counts: Counter[str] = Counter()
    ef_match_ex_counts: Counter[str] = Counter()
    ef_cand_rows: list[dict[str, Any]] = []

    for ef in sorted(bafu_private_efs, key=lambda x: flow_ref_counts[(x["id"], x["version"])], reverse=True):
        rc = flow_ref_counts[(ef["id"], ef["version"])]
        en_norm = norm_str(ef["base_name_en"])
        cas = ef["cas"]
        comp = ef["compartment"]
        fpid = ef["ref_fp_id"]

        tier = "no_public_candidate"
        best: dict[str, Any] | None = None
        cand_count = 0

        # Tier 1: exact CAS + compartment + same ref FP
        cands = pub_ef_by_cas_comp.get((cas, comp), []) if (cas and comp) else []
        same_fp = [c for c in cands if c["ref_fp_id"] == fpid]
        if same_fp:
            tier = "high_cas_compartment_fp_match"
            best = same_fp[0]
            cand_count = len(same_fp)
        elif cands:
            tier = "medium_cas_compartment_fp_diff"
            best = cands[0]
            cand_count = len(cands)
        else:
            # Tier 2: exact name + compartment
            cands = pub_ef_by_name_comp.get((en_norm, comp), []) if (en_norm and comp) else []
            same_fp = [c for c in cands if c["ref_fp_id"] == fpid]
            if same_fp:
                tier = "medium_name_compartment_fp_match"
                best = same_fp[0]
                cand_count = len(same_fp)
            elif cands:
                tier = "low_name_compartment_fp_diff"
                best = cands[0]
                cand_count = len(cands)
            else:
                # Tier 3: CAS only or Name only (strictly candidate_needs_review, never equivalence)
                cands = pub_ef_by_cas.get(cas, []) if cas else []
                if cands:
                    tier = "review_cas_only_compartment_diff"
                    best = cands[0]
                    cand_count = len(cands)
                else:
                    cands = pub_ef_by_name.get(en_norm, []) if en_norm else []
                    if cands:
                        tier = "review_name_only_compartment_diff"
                        best = cands[0]
                        cand_count = len(cands)

        ef_match_tier_counts[tier] += 1
        ef_match_ex_counts[tier] += rc
        ef_cand_rows.append(
            {
                "bafu_flow_id": ef["id"],
                "bafu_flow_version": ef["version"],
                "bafu_name": ef["base_name_en"],
                "bafu_cas": cas,
                "bafu_compartment": comp,
                "bafu_ref_fp": ef["ref_fp_name"],
                "bafu_exchange_refs": rc,
                "match_tier": tier,
                "candidate_count": cand_count,
                "candidate_public_id": best["id"] if best else "",
                "candidate_public_version": best["version"] if best else "",
                "candidate_public_name": best["base_name_en"] if best else "",
                "candidate_public_compartment": best["compartment"] if best else "",
                "candidate_public_ref_fp": best["ref_fp_name"] if best else "",
            }
        )

    with (WS_OUT / "private-ef-canonical-candidates.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(
            fh,
            fieldnames=[
                "bafu_flow_id",
                "bafu_flow_version",
                "bafu_name",
                "bafu_cas",
                "bafu_compartment",
                "bafu_ref_fp",
                "bafu_exchange_refs",
                "match_tier",
                "candidate_count",
                "candidate_public_id",
                "candidate_public_version",
                "candidate_public_name",
                "candidate_public_compartment",
                "candidate_public_ref_fp",
            ],
        )
        w.writeheader()
        w.writerows(ef_cand_rows)

    # Check overlap between BAFU processes & public st=100 processes by normalized (baseName, location)
    pub_proc_overlap_exact = 0
    pub_proc_overlap_name_only = 0
    bafu_names_only = {k[0] for k in bafu_proc_name_loc}
    pub_proc_overlap_samples: list[dict[str, Any]] = []
    with gzip.open(SNAP_DIR / "public_st100_processes_qref.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            bn = lang_map(r.get("base_name"))
            en = norm_str(bn.get("en") or next(iter(bn.values()), ""))
            loc = norm_str(r.get("location"))
            if (en, loc) in bafu_proc_name_loc:
                pub_proc_overlap_exact += 1
                if len(pub_proc_overlap_samples) < 30:
                    pub_proc_overlap_samples.append(
                        {
                            "public_id": r["id"],
                            "public_version": r["version"],
                            "name": bn.get("en") or "",
                            "location": r.get("location"),
                            "matching_bafu_ids": bafu_proc_name_loc[(en, loc)][:5],
                        }
                    )
            elif en and en in bafu_names_only:
                pub_proc_overlap_name_only += 1

    # Summarize EF reuse rates explicitly
    ef_pub_ex = ex_by_origin_type[("public_st100", "Elementary flow")]
    ef_priv_ex = ex_by_origin_type[("bafu_private_st0", "Elementary flow")]
    ef_tot_ex = ef_pub_ex + ef_priv_ex + sum(
        c for (o, ft), c in ex_by_origin_type.items() if ft == "Elementary flow" and o not in ("public_st100", "bafu_private_st0")
    )
    ef_pub_dist = len(distinct_flows_by_origin_type[("public_st100", "Elementary flow")])
    ef_priv_dist = len(distinct_flows_by_origin_type[("bafu_private_st0", "Elementary flow")])
    ef_tot_dist = ef_pub_dist + ef_priv_dist + sum(
        len(s) for (o, ft), s in distinct_flows_by_origin_type.items() if ft == "Elementary flow" and o not in ("public_st100", "bafu_private_st0")
    )

    pf_pub_ex = ex_by_origin_type[("public_st100", "Product flow")]
    pf_priv_ex = ex_by_origin_type[("bafu_private_st0", "Product flow")]
    pf_tot_ex = pf_pub_ex + pf_priv_ex + sum(
        c for (o, ft), c in ex_by_origin_type.items() if ft == "Product flow" and o not in ("public_st100", "bafu_private_st0")
    )

    summary = {
        "schema_version": "bafu.fusion_d3_public_fusion.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "exchange_refs_by_origin_and_flow_type": {
            f"{o}|{ft}": {
                "exchange_instances": cnt,
                "distinct_flow_versions": len(distinct_flows_by_origin_type[(o, ft)]),
            }
            for (o, ft), cnt in sorted(ex_by_origin_type.items(), key=lambda kv: kv[1], reverse=True)
        },
        "headline_reuse_rates": {
            "elementary_flow_public_reuse_by_exchanges_pct": round(100.0 * ef_pub_ex / ef_tot_ex, 2) if ef_tot_ex else 0.0,
            "elementary_flow_public_reuse_by_distinct_flows_pct": round(100.0 * ef_pub_dist / ef_tot_dist, 2) if ef_tot_dist else 0.0,
            "elementary_flow_public_exchanges": ef_pub_ex,
            "elementary_flow_private_exchanges": ef_priv_ex,
            "elementary_flow_total_exchanges": ef_tot_ex,
            "elementary_flow_public_distinct": ef_pub_dist,
            "elementary_flow_private_distinct_referenced": ef_priv_dist,
            "elementary_flow_private_total_owned": len(bafu_private_efs),
            "product_flow_public_reuse_by_exchanges_pct": round(100.0 * pf_pub_ex / pf_tot_ex, 2) if pf_tot_ex else 0.0,
            "product_flow_public_exchanges": pf_pub_ex,
            "product_flow_private_exchanges": pf_priv_ex,
        },
        "private_ef_canonical_matching": {
            "public_st100_ef_pool_size": pub_ef_total,
            "private_ef_total_owned": len(bafu_private_efs),
            "by_tier_flow_count": dict(ef_match_tier_counts),
            "by_tier_exchange_refs": dict(ef_match_ex_counts),
            "top_20_private_efs": ef_cand_rows[:20],
        },
        "support_reuse": {
            "bafu_flows_to_flowproperty": dict(flow_fp_reuse),
            "bafu_flows_distinct_flowproperties": {k: len(v) for k, v in flow_fp_distinct.items()},
            "bafu_flowproperties_to_unitgroup": dict(fp_ug_reuse),
            "bafu_processes_to_sources_instances": dict(src_refs_by_origin),
            "bafu_processes_to_sources_distinct": {k: len(v) for k, v in src_distinct_by_origin.items()},
            "bafu_processes_to_contacts_instances": dict(cnt_refs_by_origin),
            "bafu_processes_to_contacts_distinct": {k: len(v) for k, v in cnt_distinct_by_origin.items()},
        },
        "public_process_overlap_candidates": {
            "exact_normalized_name_and_location_matches": pub_proc_overlap_exact,
            "normalized_name_only_different_location": pub_proc_overlap_name_only,
            "samples": pub_proc_overlap_samples,
        },
    }
    (WS_OUT / "d3_public_fusion_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary["headline_reuse_rates"], ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
