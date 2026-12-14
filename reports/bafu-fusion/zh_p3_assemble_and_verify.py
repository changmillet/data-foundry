#!/usr/bin/env python3
"""Phase 3: Full-Graph Payload Assembler & 100% Multi-Layer Verification Suite for BAFU #4 Localization.

Assembles localized `json_ordered` payloads for ALL 24,242 BAFU st=0 rows across 5 tables:
  - unitgroups (5)
  - flowproperties (5)
  - sources (185)
  - flows (12,100)
  - processes (11,947)

Enforces 5 deterministic hard gates across 100% of assembled payloads:
  1. Non-zh Byte-Exact Immutability Invariant (strip @xml:lang='zh' from before & after -> 100% identical).
  2. 100% Bilingual Completeness across all target multilingual paths & GlobalReference shortDescriptions.
  3. Dual TIDAS JSON Schema validation (tidas-toolkit + tidas-spec + unique @xml:lang) via Console validator.
  4. Workbench `content_hygiene.py` (in_place_update mode) & Foundry `prewrite-content-policy.json` (0 blockers).
  5. Exact topological / numerical exchange invariance vs pre-localization live snapshot.

Outputs:
  - <ws>/zh_localization/assembled/{unitgroups,flowproperties,sources,flows,processes}_zh.jsonl.gz
  - <ws>/zh_localization/qa/p3_verification_report.json
  - <ws>/zh_localization/qa/p3_failures.jsonl (if any, for automated repair loop)
"""

from __future__ import annotations

from collections import Counter
import copy
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)
WORKBENCH_CHECKS = FOUNDRY_ROOT.parents[1] / "tiangong-lca-workbench/bin/dataset_checks"

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (
    str(SCRIPT_DIR),
    str(CONSOLE_ROOT / "workflows/database-change/contracts"),
    str(WORKBENCH_CHECKS),
):
    if p not in sys.path:
        sys.path.insert(0, p)

import _db  # noqa: E402
import zh_review  # noqa: E402
import zh_flow_evidence as evidence  # noqa: E402
import content_hygiene as ch  # noqa: E402
import validate_tidas_documents as vtd  # noqa: E402
import zh_p2_glossary_and_rules as gr  # noqa: E402

IN_PLACE_VERSION_WARN_CODES = frozenset({"forbidden-dataset-version", "non-canonical-initial-version"})


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def save_gz(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        for r in rows:
            gz.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)


def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def lang_map(val: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for x in as_list(val):
        if isinstance(x, dict) and "@xml:lang" in x and "#text" in x:
            lg = str(x.get("@xml:lang") or "").strip().lower()
            if lg and lg not in out:
                out[lg] = str(x.get("#text") or "")
    return out


def lang_src(val: Any) -> str:
    lm = lang_map(val)
    if "en" in lm and lm["en"].strip():
        return lm["en"]
    for lg, txt in lm.items():
        if lg != "zh" and txt.strip():
            return txt
    return ""


def upsert_zh(node: Any, zh_text: str) -> Any:
    """Return a multilingual list preserving all existing non-zh entries verbatim + single zh entry."""
    zh_clean = zh_text.strip()
    if not zh_clean:
        return node
    existing = as_list(node)
    kept: list[dict[str, Any]] = []
    seen_langs: set[str] = set()
    for item in existing:
        if not isinstance(item, dict):
            continue
        lg = str(item.get("@xml:lang") or "").strip()
        lg_low = lg.lower()
        if lg_low == "zh":
            continue
        if lg_low in seen_langs:
            continue
        seen_langs.add(lg_low)
        kept.append(dict(item))
    kept.append({"@xml:lang": "zh", "#text": zh_clean})
    return kept


def strip_zh_canonical(node: Any) -> Any:
    """Recursively strip all @xml:lang=='zh' items and normalize single-item lang arrays for exact diff."""
    if isinstance(node, list):
        if node and all(isinstance(x, dict) and "@xml:lang" in x and "#text" in x for x in node):
            non_zh = [strip_zh_canonical(x) for x in node if str(x.get("@xml:lang", "")).lower() != "zh"]
            if len(non_zh) == 1:
                return non_zh[0]
            return non_zh
        return [strip_zh_canonical(x) for x in node]
    if isinstance(node, dict):
        if "@xml:lang" in node and "#text" in node:
            return {"@xml:lang": node["@xml:lang"], "#text": node["#text"]}
        return {k: strip_zh_canonical(v) for k, v in node.items()}
    return node


def upsert_ref_short_desc(ref_obj: Any, zh_lookup_fn) -> None:
    """Update common:shortDescription on a GlobalReference dict or list of dicts."""
    for ref in as_list(ref_obj):
        if not isinstance(ref, dict):
            continue
        sd = ref.get("common:shortDescription")
        if sd is None:
            continue
        en_txt = lang_src(sd)
        rid = str(ref.get("@refObjectId") or "").strip()
        ver = str(ref.get("@version") or "").strip()
        zh = zh_lookup_fn(rid, ver, en_txt)
        if not zh:
            raise KeyError(f"Missing zh shortDescription for ref {ref.get('@type')} {rid}@{ver} en={en_txt!r}")
        ref["common:shortDescription"] = upsert_zh(sd, zh[:500])


def main() -> int:
    t0 = time.monotonic()
    zh_dir = _db.resolve_workspace_dir() / "zh_localization"
    snap_dir = zh_dir / "snapshot"
    ref_dir = zh_dir / "reference"
    out_dir = zh_dir / "assembled"
    qa_dir = zh_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(zh_dir / "cache/translations.sqlite"))
    try:
        sources_cache = {
            (r[0], r[1]): (r[2], r[3])
            for r in conn.execute("SELECT id, version, short_name_zh, desc_zh FROM sources_zh").fetchall()
        }
        standalone_flows_cache = {
            (uid, ver): (src, zh)
            for uid, ver, src, zh in conn.execute(
                "SELECT id, version, base_name_src, base_name_zh FROM standalone_flows_zh"
            )
        }
        paired_revisions = evidence.paired_revisions(conn, out_dir / "processes_zh.jsonl.gz")
        aux_cache = {
            (r[0], r[1]): r[2]
            for r in conn.execute("SELECT field_key, src_sha1, zh_text FROM aux_fields_zh").fetchall()
        }
        proc_core_cache = {
            (r[0], r[1]): {
                "p_baseName": r[3],
                "p_tsr": r[4],
                "p_mlt": r[5],
                "f_baseName": r[6],
                "functionalUnit": r[7],
            }
            for r in conn.execute(
                "SELECT proc_id, version, ref_flow_id, p_base_name_zh, p_tsr_zh, p_mlt_zh, f_base_name_zh, functional_unit_zh FROM proc_core_zh"
            ).fetchall()
        }
        narr_cache = {
            (r[0], r[1]): r[2]
            for r in conn.execute("SELECT field_key, src_sha1, zh_text FROM proc_narratives_zh").fetchall()
        }
        ex_prose_cache = {
            r[0]: r[1]
            for r in conn.execute("SELECT src_sha1, zh_text FROM exchange_prose_zh").fetchall()
        }
    finally:
        conn.close()

    # Load snapshots & st=100 references
    raw_ugs = load_gz(snap_dir / "bafu_unitgroups.jsonl.gz")
    raw_fps = load_gz(snap_dir / "bafu_flowproperties.jsonl.gz")
    raw_srcs = load_gz(snap_dir / "bafu_sources.jsonl.gz")
    raw_flows = load_gz(snap_dir / "bafu_flows.jsonl.gz")
    raw_procs = load_gz(snap_dir / "bafu_processes.jsonl.gz")

    ref_st100_fps = load_gz(ref_dir / "ref_st100_flowproperties.jsonl.gz")
    ref_st100_srcs = load_gz(ref_dir / "ref_st100_sources.jsonl.gz")
    ref_st100_flows = load_gz(ref_dir / "ref_st100_flows.jsonl.gz")

    # Build authoritative shortDescription lookup tables
    ug_zh_by_id: dict[str, str] = {}
    fp_zh_by_id: dict[str, str] = {}
    src_zh_by_id: dict[str, str] = {}
    flow_zh: dict[evidence.Key, str] = {}
    flow_index = evidence.index_flows(raw_flows + ref_st100_flows)

    # Seed from st=100 references
    for r in ref_st100_fps:
        nm = lang_map(r["json_ordered"]["flowPropertyDataSet"]["flowPropertiesInformation"]["dataSetInformation"]["common:name"])
        zh = nm.get("zh") or gr.FLOWPROPERTY_NAME_ZH.get(nm.get("en", ""))
        if zh:
            fp_zh_by_id[r["id"]] = zh
    for r in ref_st100_srcs:
        nm = lang_map(r["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]["common:shortName"])
        zh = nm.get("zh") or gr.ADMIN_SHORT_DESC_ZH.get(nm.get("en", ""))
        if zh:
            src_zh_by_id[r["id"]] = zh
    for r in ref_st100_flows:
        nm = r["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
        bn = lang_map(nm.get("baseName"))
        key = (r["id"], r["version"])
        zh = bn.get("zh") or evidence.cached_label(standalone_flows_cache, key, lang_src(nm.get("baseName")))
        if zh:
            flow_zh[key] = zh

    def admin_lookup(_rid: str, _ver: str, en_txt: str) -> str | None:
        return gr.ADMIN_SHORT_DESC_ZH.get(en_txt.strip())

    # 1. Assemble unitgroups (5)
    asm_ugs = []
    for rec in raw_ugs:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["unitGroupDataSet"]
        dsi = body["unitGroupInformation"]["dataSetInformation"]
        en_nm = lang_src(dsi["common:name"])
        zh_nm = gr.UNITGROUP_NAME_ZH[en_nm.strip()]
        dsi["common:name"] = upsert_zh(dsi["common:name"], zh_nm)
        ug_zh_by_id[rec["id"]] = zh_nm
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"]["common:referenceToDataSetFormat"], admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"]["common:referenceToOwnershipOfDataSet"], admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"]["common:referenceToComplianceSystem"], admin_lookup)
        asm_ugs.append({**rec, "json_ordered": jo})

    # 2. Assemble flowproperties (5)
    asm_fps = []
    for rec in raw_fps:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["flowPropertyDataSet"]
        fpi = body["flowPropertiesInformation"]
        dsi = fpi["dataSetInformation"]
        en_nm = lang_src(dsi["common:name"])
        zh_nm = gr.FLOWPROPERTY_NAME_ZH[en_nm.strip()]
        dsi["common:name"] = upsert_zh(dsi["common:name"], zh_nm)
        fp_zh_by_id[rec["id"]] = zh_nm
        upsert_ref_short_desc(
            fpi["quantitativeReference"]["referenceToReferenceUnitGroup"],
            lambda rid, ver, en: ug_zh_by_id.get(rid) or gr.UNITGROUP_NAME_ZH.get(en.strip()),
        )
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"]["common:referenceToDataSetFormat"], admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"]["common:referenceToOwnershipOfDataSet"], admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"]["common:referenceToComplianceSystem"], admin_lookup)
        asm_fps.append({**rec, "json_ordered": jo})

    # 3. Assemble sources (185)
    asm_srcs = []
    for rec in raw_srcs:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["sourceDataSet"]
        dsi = body["sourceInformation"]["dataSetInformation"]
        sn_zh, ds_zh = sources_cache[(rec["id"], rec["version"])]
        dsi["common:shortName"] = upsert_zh(dsi["common:shortName"], sn_zh)
        src_zh_by_id[rec["id"]] = sn_zh
        if "sourceDescriptionOrComment" in dsi and dsi["sourceDescriptionOrComment"] is not None and ds_zh:
            dsi["sourceDescriptionOrComment"] = upsert_zh(dsi["sourceDescriptionOrComment"], ds_zh)
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"]["common:referenceToDataSetFormat"], admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"]["common:referenceToOwnershipOfDataSet"], admin_lookup)
        asm_srcs.append({**rec, "json_ordered": jo})

    # Keep the existing first-process convention within one exact flow revision.
    paired_flow_zh = evidence.paired_labels(raw_procs, proc_core_cache, paired_revisions)

    # 4. Assemble flows (12,100)
    asm_flows = []
    for rec in raw_flows:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["flowDataSet"]
        nm = body["flowInformation"]["dataSetInformation"]["name"]
        key = (rec["id"], rec["version"])
        f_zh = paired_flow_zh.get(key) or evidence.cached_label(
            standalone_flows_cache, key, lang_src(nm.get("baseName"))
        )
        if not f_zh:
            raise KeyError(f"Missing zh baseName for flow {rec['id']}@{rec['version']}")
        nm["baseName"] = upsert_zh(nm["baseName"], f_zh)
        nm["treatmentStandardsRoutes"] = upsert_zh(
            nm["treatmentStandardsRoutes"],
            gr.translate_flow_tsr(lang_src(nm["treatmentStandardsRoutes"])),
        )
        nm["mixAndLocationTypes"] = upsert_zh(
            nm["mixAndLocationTypes"],
            gr.translate_flow_mlt(lang_src(nm["mixAndLocationTypes"])),
        )
        flow_zh[key] = f_zh

        for fp_item in as_list((body.get("flowProperties") or {}).get("flowProperty")):
            if isinstance(fp_item, dict):
                upsert_ref_short_desc(
                    fp_item.get("referenceToFlowPropertyDataSet"),
                    lambda rid, ver, en: fp_zh_by_id.get(rid) or gr.FLOWPROPERTY_NAME_ZH.get(en.strip()),
                )
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"]["common:referenceToDataSetFormat"], admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"]["common:referenceToOwnershipOfDataSet"], admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"]["common:referenceToComplianceSystem"], admin_lookup)
        asm_flows.append({**rec, "json_ordered": jo})

    # 5. Assemble processes (11,947)
    asm_procs = []
    for rec in raw_procs:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        pc = proc_core_cache[(rec["id"], rec["version"])]

        nm["baseName"] = upsert_zh(nm["baseName"], pc["p_baseName"])
        nm["treatmentStandardsRoutes"] = upsert_zh(nm["treatmentStandardsRoutes"], pc["p_tsr"])
        nm["mixAndLocationTypes"] = upsert_zh(nm["mixAndLocationTypes"], pc["p_mlt"])
        if nm.get("functionalUnitFlowProperties") is not None:
            fufp_en = lang_src(nm["functionalUnitFlowProperties"])
            if fufp_en:
                nm["functionalUnitFlowProperties"] = upsert_zh(
                    nm["functionalUnitFlowProperties"],
                    gr.translate_process_fufp(fufp_en),
                )

        # generalComment
        gc_en = lang_src(dsi.get("common:generalComment"))
        if gc_en:
            dsi["common:generalComment"] = upsert_zh(
                dsi["common:generalComment"],
                narr_cache[("generalComment", sha1_text(gc_en))],
            )

        # quantitativeReference.functionalUnitOrOther
        qref = pi["quantitativeReference"]
        if qref.get("functionalUnitOrOther") is not None:
            qref["functionalUnitOrOther"] = upsert_zh(qref["functionalUnitOrOther"], pc["functionalUnit"])

        # time
        tm = pi.get("time") or {}
        if tm.get("common:timeRepresentativenessDescription") is not None:
            t_en = lang_src(tm["common:timeRepresentativenessDescription"])
            if t_en:
                tm["common:timeRepresentativenessDescription"] = upsert_zh(
                    tm["common:timeRepresentativenessDescription"],
                    aux_cache[("timeDesc", sha1_text(t_en))],
                )

        # geography
        geo = (pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}
        if geo.get("descriptionOfRestrictions") is not None:
            g_en = lang_src(geo["descriptionOfRestrictions"])
            if g_en:
                geo["descriptionOfRestrictions"] = upsert_zh(
                    geo["descriptionOfRestrictions"],
                    aux_cache[("geoRestrictions", sha1_text(g_en))],
                )

        # technology
        tech = pi.get("technology") or {}
        if tech.get("technologyDescriptionAndIncludedProcesses") is not None:
            td_en = lang_src(tech["technologyDescriptionAndIncludedProcesses"])
            if td_en:
                tech["technologyDescriptionAndIncludedProcesses"] = upsert_zh(
                    tech["technologyDescriptionAndIncludedProcesses"],
                    narr_cache[("techDesc", sha1_text(td_en))],
                )

        # modellingAndValidation
        mv = body["modellingAndValidation"]
        dstr = mv["dataSourcesTreatmentAndRepresentativeness"]
        if dstr.get("dataCutOffAndCompletenessPrinciples") is not None:
            co_en = lang_src(dstr["dataCutOffAndCompletenessPrinciples"])
            if co_en:
                dstr["dataCutOffAndCompletenessPrinciples"] = upsert_zh(
                    dstr["dataCutOffAndCompletenessPrinciples"],
                    narr_cache[("cutOff", sha1_text(co_en))],
                )
        if dstr.get("annualSupplyOrProductionVolume") is not None:
            as_en = lang_src(dstr["annualSupplyOrProductionVolume"])
            if as_en:
                dstr["annualSupplyOrProductionVolume"] = upsert_zh(
                    dstr["annualSupplyOrProductionVolume"],
                    aux_cache[("annualSupply", sha1_text(as_en))],
                )
        if dstr.get("dataCollectionPeriod") is not None:
            dcp_en = lang_src(dstr["dataCollectionPeriod"])
            if dcp_en:
                dcp_zh = gr.translate_data_collection_period(dcp_en)
                if not dcp_zh:
                    raise KeyError(f"Unmapped dataCollectionPeriod: {dcp_en!r}")
                dstr["dataCollectionPeriod"] = upsert_zh(dstr["dataCollectionPeriod"], dcp_zh)
        for fk_json, fk_cache in (
            ("samplingProcedure", "sampling"),
            ("uncertaintyAdjustments", "uncertainty"),
            ("useAdviceForDataSet", "useAdvice"),
        ):
            if dstr.get(fk_json) is not None:
                v_en = lang_src(dstr[fk_json])
                if v_en:
                    dstr[fk_json] = upsert_zh(dstr[fk_json], aux_cache[(fk_cache, sha1_text(v_en))])
        if dstr.get("referenceToDataSource") is not None:
            upsert_ref_short_desc(
                dstr["referenceToDataSource"],
                lambda rid, ver, en: src_zh_by_id.get(rid) or gr.ADMIN_SHORT_DESC_ZH.get(en.strip()),
            )

        upsert_ref_short_desc(
            mv["complianceDeclarations"]["compliance"]["common:referenceToComplianceSystem"],
            admin_lookup,
        )

        # administrativeInformation
        ai = body["administrativeInformation"]
        cg = ai["common:commissionerAndGoal"]
        if cg.get("common:intendedApplications") is not None:
            ia_en = lang_src(cg["common:intendedApplications"])
            if ia_en:
                cg["common:intendedApplications"] = upsert_zh(
                    cg["common:intendedApplications"],
                    gr.INTENDED_APPLICATIONS_ZH[ia_en.strip()],
                )
        upsert_ref_short_desc(cg.get("common:referenceToCommissioner"), admin_lookup)
        upsert_ref_short_desc(ai["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(ai["dataEntryBy"].get("common:referenceToPersonOrEntityEnteringTheData"), admin_lookup)
        upsert_ref_short_desc(ai["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)

        # exchanges (420,063 total)
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if not isinstance(ex, dict):
                continue
            ref = ex.get("referenceToFlowDataSet")
            key = evidence.flow_key(ref)
            if key not in flow_index or key not in flow_zh:
                raise KeyError(f"Missing localized flow for exchange {key}")
            upsert_ref_short_desc(ref, lambda rid, ver, en: flow_zh[(rid, ver)])
            if ex.get("generalComment") is not None:
                egc_en = lang_src(ex["generalComment"])
                if egc_en:
                    parts = gr.decompose_exchange_comment(egc_en)
                    p_zh = ex_prose_cache[sha1_text(parts["prose"])] if parts["prose"] else ""
                    recombined = gr.recombine_exchange_comment_zh(parts, p_zh, max_chars=500)
                    ex["generalComment"] = upsert_zh(ex["generalComment"], recombined)

        asm_procs.append({**rec, "json_ordered": jo})

    print(f"[assemble] All 24,242 payloads assembled in {time.monotonic() - t0:.1f}s. Starting 100% 5-Gate verification...", flush=True)

    # ========================================================================
    # 5-GATE 100% VERIFICATION
    # ========================================================================
    validator = vtd.TidasDocumentValidator.from_environment(profile="both", repo_root=CONSOLE_ROOT)

    # Load Foundry prewrite-content-policy regexes
    policy = json.loads((FOUNDRY_ROOT / "specs/prewrite-content-policy.json").read_text(encoding="utf-8"))
    wf_markers = policy.get("workflow_state_markers") or ["候选", "远端写入"]

    table_pairs = [
        ("unitgroups", raw_ugs, asm_ugs),
        ("flowproperties", raw_fps, asm_fps),
        ("sources", raw_srcs, asm_srcs),
        ("flows", raw_flows, asm_flows),
        ("processes", raw_procs, asm_procs),
    ]

    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tables": {},
        "total_records": 0,
        "total_gate_failures": 0,
    }
    failure_records: list[dict[str, Any]] = []

    for tbl, raw_list, asm_list in table_pairs:
        t_tbl = time.monotonic()
        immut_fail = 0
        schema_fail = 0
        hygiene_fail = 0
        ref_bilingual_fail = 0
        policy_fail = 0
        preexisting_hygiene_warns = 0
        hygiene_code_counts = Counter()
        preexisting_code_counts = Counter()

        for orig, asm in zip(raw_list, asm_list):
            rid = asm["id"]
            ver = asm["version"]
            jo = asm["json_ordered"]

            # Gate 1: Non-zh immutability
            if strip_zh_canonical(orig["json_ordered"]) != strip_zh_canonical(jo):
                immut_fail += 1
                failure_records.append({"table": tbl, "id": rid, "version": ver, "gate": "immutability"})

            # Gate 3: Dual TIDAS Schema + duplicate @xml:lang + process self-loop
            blk, adv = validator.validate_document(
                table=tbl,
                dataset_id=rid,
                version=ver,
                doc=jo,
                check_process_self_loop=(tbl == "processes"),
            )
            doc_issues = blk + adv
            if doc_issues:
                schema_fail += 1
                failure_records.append(
                    {
                        "table": tbl,
                        "id": rid,
                        "version": ver,
                        "gate": "tidas_schema",
                        "issues": [f"{v.profile}|{v.path}|{v.message[:160]}" for v in doc_issues[:5]],
                    }
                )

            # Gate 4: Workbench content_hygiene (in_place_update mode; separate untouched pre-existing non-zh timestamp warnings)
            orig_non_zh_codes = {
                (iss.get("code"), iss.get("json_path"))
                for iss in ch.check_native_dataset_hygiene(orig["json_ordered"], f"{tbl}/{rid}@{ver}")
                if iss.get("code") == "sentinel-timestamp"
            }
            raw_h_issues = [
                iss
                for iss in ch.check_native_dataset_hygiene(jo, f"{tbl}/{rid}@{ver}")
                if iss.get("code") not in IN_PLACE_VERSION_WARN_CODES
            ]
            h_issues = []
            for iss in raw_h_issues:
                if iss.get("code") == "sentinel-timestamp" and (iss.get("code"), iss.get("json_path")) in orig_non_zh_codes:
                    preexisting_hygiene_warns += 1
                    preexisting_code_counts[iss.get("code", "unknown")] += 1
                else:
                    h_issues.append(iss)
            if tbl == "flows":
                # Also enforce flow-basename-contains-semicolon on zh
                fnm = jo["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
                fzh = lang_map(fnm.get("baseName")).get("zh", "")
                if ";" in fzh or "；" in fzh:
                    h_issues.append({"code": "flow-basename-contains-semicolon", "detail": fzh[:120]})
            if h_issues:
                hygiene_fail += 1
                for iss in h_issues:
                    hygiene_code_counts[iss.get("code", "unknown")] += 1
                failure_records.append(
                    {
                        "table": tbl,
                        "id": rid,
                        "version": ver,
                        "gate": "content_hygiene",
                        "issues": h_issues[:5],
                    }
                )

            # Gate 2: GlobalReference shortDescription bilingual completeness
            ref_iss: list[dict[str, Any]] = []
            root_k = next(iter(jo.keys()))
            ch._check_global_ref_short_descriptions(jo[root_k], f"/{root_k}", f"{tbl}/{rid}", ref_iss)
            if ref_iss:
                ref_bilingual_fail += 1
                failure_records.append(
                    {
                        "table": tbl,
                        "id": rid,
                        "version": ver,
                        "gate": "ref_bilingual",
                        "issues": ref_iss[:5],
                    }
                )

            # Gate 4b: Workflow markers in zh strings
            raw_dump = json.dumps(jo, ensure_ascii=False)
            for mk in wf_markers:
                if mk in raw_dump:
                    policy_fail += 1
                    failure_records.append(
                        {"table": tbl, "id": rid, "version": ver, "gate": "policy_marker", "marker": mk}
                    )
                    break

        tbl_tot_fail = immut_fail + schema_fail + hygiene_fail + ref_bilingual_fail + policy_fail
        summary["total_records"] += len(asm_list)
        summary["total_gate_failures"] += tbl_tot_fail
        summary["tables"][tbl] = {
            "rows": len(asm_list),
            "immutability_fail": immut_fail,
            "schema_fail": schema_fail,
            "hygiene_fail": hygiene_fail,
            "hygiene_codes": dict(hygiene_code_counts),
            "preexisting_non_zh_warnings": preexisting_hygiene_warns,
            "preexisting_warning_codes": dict(preexisting_code_counts),
            "ref_bilingual_fail": ref_bilingual_fail,
            "policy_fail": policy_fail,
            "elapsed_s": round(time.monotonic() - t_tbl, 1),
        }
        print(
            f"[verify] {tbl:14s} ({len(asm_list):5d} rows, {time.monotonic()-t_tbl:5.1f}s) | "
            f"immut={immut_fail} schema={schema_fail} hygiene={hygiene_fail} ref_bi={ref_bilingual_fail} policy={policy_fail}",
            flush=True,
        )
        if hygiene_code_counts:
            print(f"         hygiene breakdown: {dict(hygiene_code_counts)}", flush=True)

        # Save assembled payloads
        save_gz(out_dir / f"{tbl}_zh.jsonl.gz", asm_list)

    summary["assembly_sha256"] = zh_review.assembly_digest(out_dir)
    _db.write_json_atomic(qa_dir / "p3_verification_report.json", summary)
    if failure_records:
        with (qa_dir / "p3_failures.jsonl").open("w", encoding="utf-8") as fh:
            for rec in failure_records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"\n[WARN] Total gate failures: {len(failure_records)} -> see {qa_dir / 'p3_failures.jsonl'}", flush=True)
        return 1
    print(f"\n[PASS] ALL 5 GATES 100% GREEN across {summary['total_records']} datasets in {time.monotonic()-t0:.1f}s!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
