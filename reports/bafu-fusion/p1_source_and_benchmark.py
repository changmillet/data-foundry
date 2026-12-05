#!/usr/bin/env python3
"""P1.5 Source archive alignment index (BAFU 2026 v1) + Official 2025 LCIA benchmark mapping.

Purely local/offline (zero DB queries):
1. Parses all 11,947 ecoSpold1 XMLs in `inputs/BAFU-2026 v1_ecoSpold v1.zip` to build a
   deterministic (process_uuid, exchange_number, occurrence) source alignment index.
2. Checks both 2026 v1 and 2025 V2 archives for official LCIA results, extracts all
   11,747 rows from `BAFU-2025 version2_LCIA Results.xlsx` (inside 2025 V2 zip),
   matches them to process UUIDs via 2025 V2 XML metadata + 2026/2025 raw-diff, and
   flags processes with 2025->2026 numeric/unit/structural exchange changes.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import openpyxl

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
ZIP_2026 = FOUNDRY_ROOT / "inputs/BAFU-2026 v1_ecoSpold v1.zip"
ZIP_2025 = FOUNDRY_ROOT / "inputs/BAFU-2025 Version 2 - ecoSpold1 2026-03-09.zip"
COMPARE_DIR = FOUNDRY_ROOT / ".foundry/workspaces/bafu-2026-v1-vs-2025-v2-local-compare-20260715"
LCIA_XLSX_MEMBER = (
    "BAFU-2025 Version 2 - Package (ecoSpold1) 2026-03-09/"
    "BAFU-2025 version2_LCIA Results.xlsx"
)
UUID_RE = re.compile(
    r"process_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.xml$",
    re.I,
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def norm_text(s: Any) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def norm_unit(u: Any) -> str:
    s = norm_text(u)
    return {"unit": "unit", "p": "p", "items": "p", "kg": "kg"}.get(s, s)


def parse_2026_source_zip(out_gz: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    total_procs = 0
    total_exchanges = 0
    impact_result_true = 0
    broken_source_refs: list[dict[str, Any]] = []

    tmp = out_gz.with_suffix(".gz.tmp")
    with zipfile.ZipFile(ZIP_2026) as zf, gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as gz:
        members = sorted(
            i.filename for i in zf.infolist() if i.filename.lower().endswith(".xml")
        )
        for member in members:
            m = UUID_RE.search(member)
            if not m:
                raise RuntimeError(f"Unexpected XML filename without UUID: {member}")
            proc_uuid = m.group(1).lower()
            root = ET.fromstring(zf.read(member))
            ds = root.find("dataset") or root
            rf = ds.find(".//processInformation/referenceFunction")
            geo = ds.find(".//processInformation/geography")
            tp = ds.find(".//processInformation/timePeriod")
            dsi = ds.find(".//processInformation/dataSetInformation")

            if dsi is not None and str(dsi.attrib.get("impactAssessmentResult", "")).lower() == "true":
                impact_result_true += 1

            # Declared sources & source references
            declared_sources = set()
            for src in ds.findall(".//modellingAndValidation/source"):
                num = (src.attrib.get("number") or "").strip()
                if num:
                    declared_sources.add(num)
            pub = ds.find(".//administrativeInformation/publication")
            pub_src_ref = (pub.attrib.get("referenceToPublishedSource") or "").strip() if pub is not None else ""
            if pub_src_ref and pub_src_ref not in declared_sources:
                broken_source_refs.append(
                    {
                        "process_uuid": proc_uuid,
                        "referenceToPublishedSource": pub_src_ref,
                        "declared_sources": sorted(declared_sources),
                    }
                )

            occ_counter: Counter[str] = Counter()
            exchanges_out = []
            for idx, ex in enumerate(ds.findall(".//flowData/exchange")):
                num = (ex.attrib.get("number") or "").strip()
                occ_counter[num] += 1
                occ = occ_counter[num]

                ig = ex.find("inputGroup")
                og = ex.find("outputGroup")
                if ig is not None:
                    direction = "Input"
                    group_tag = "inputGroup"
                    group_code = (ig.text or "").strip()
                elif og is not None:
                    direction = "Output"
                    group_tag = "outputGroup"
                    group_code = (og.text or "").strip()
                else:
                    direction = "Unknown"
                    group_tag = ""
                    group_code = ""

                exchanges_out.append(
                    {
                        "ordinal": idx,
                        "number": num,
                        "occurrence": occ,
                        "name": ex.attrib.get("name") or "",
                        "local_name": ex.attrib.get("localName") or "",
                        "location": ex.attrib.get("location") or "",
                        "unit": ex.attrib.get("unit") or "",
                        "mean_value": ex.attrib.get("meanValue") or "",
                        "direction": direction,
                        "group_tag": group_tag,
                        "group_code": group_code,
                        "category": ex.attrib.get("category") or "",
                        "sub_category": ex.attrib.get("subCategory") or "",
                        "cas_number": ex.attrib.get("CASNumber") or "",
                        "general_comment": ex.attrib.get("generalComment") or "",
                    }
                )
                total_exchanges += 1

            start_el = tp.find("startDate") if tp is not None else None
            end_el = tp.find("endDate") if tp is not None else None
            rec = {
                "process_uuid": proc_uuid,
                "dataset_number": (ds.attrib.get("number") or "").strip(),
                "name": (rf.attrib.get("name") or "") if rf is not None else "",
                "local_name": (rf.attrib.get("localName") or "") if rf is not None else "",
                "unit": (rf.attrib.get("unit") or "") if rf is not None else "",
                "amount": (rf.attrib.get("amount") or "") if rf is not None else "",
                "category": (rf.attrib.get("category") or "") if rf is not None else "",
                "sub_category": (rf.attrib.get("subCategory") or "") if rf is not None else "",
                "location": (geo.attrib.get("location") or "") if geo is not None else "",
                "general_comment": (rf.attrib.get("generalComment") or "") if rf is not None else "",
                "included_processes": (rf.attrib.get("includedProcesses") or "") if rf is not None else "",
                "language_code": (dsi.attrib.get("languageCode") or "") if dsi is not None else "",
                "local_language_code": (dsi.attrib.get("localLanguageCode") or "") if dsi is not None else "",
                "start_date": (start_el.text or "").strip() if start_el is not None else "",
                "end_date": (end_el.text or "").strip() if end_el is not None else "",
                "declared_source_numbers": sorted(declared_sources),
                "pub_source_ref": pub_src_ref,
                "exchanges": exchanges_out,
            }
            gz.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            total_procs += 1
    tmp.replace(out_gz)

    return {
        "zip_path": str(ZIP_2026),
        "zip_sha256": sha256_file(ZIP_2026),
        "total_processes": total_procs,
        "total_exchanges": total_exchanges,
        "impact_assessment_result_true_count": impact_result_true,
        "broken_pub_source_refs": broken_source_refs,
        "output_file": str(out_gz),
        "output_sha256": sha256_file(out_gz),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }


def load_2025_xml_catalog() -> dict[str, dict[str, str]]:
    """Extract process metadata from 2025 V2 ecoSpold1 zip for exact benchmark matching."""
    catalog: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(ZIP_2025) as zf:
        for info in zf.infolist():
            if not info.filename.lower().endswith(".xml"):
                continue
            m = UUID_RE.search(info.filename)
            if not m:
                continue
            uid = m.group(1).lower()
            root = ET.fromstring(zf.read(info.filename))
            rf = root.find(".//processInformation/referenceFunction")
            geo = root.find(".//processInformation/geography")
            catalog[uid] = {
                "uuid": uid,
                "name": (rf.attrib.get("name") or "") if rf is not None else "",
                "local_name": (rf.attrib.get("localName") or "") if rf is not None else "",
                "unit": (rf.attrib.get("unit") or "") if rf is not None else "",
                "category": (rf.attrib.get("category") or "") if rf is not None else "",
                "sub_category": (rf.attrib.get("subCategory") or "") if rf is not None else "",
                "location": (geo.attrib.get("location") or "") if geo is not None else "",
            }
    return catalog


def load_2025_to_2026_change_flags() -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Load 2026 added processes + 2025->2026 exchange change flags from raw-diff."""
    added_uuids: set[str] = set()
    added_csv = COMPARE_DIR / "raw-diff/added-processes.csv"
    if added_csv.is_file():
        with added_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                u = (row.get("process_uuid") or "").strip().lower()
                if u:
                    added_uuids.add(u)

    flags: dict[str, dict[str, Any]] = {}
    pc_csv = COMPARE_DIR / "raw-diff/process-changes.csv"
    if pc_csv.is_file():
        with pc_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                u = (row.get("process_uuid") or "").strip().lower()
                if not u:
                    continue
                flags[u] = {
                    "structure_changed": row.get("structure_changed", "").lower() == "true",
                    "exchange_added": int(row.get("exchange_added") or 0),
                    "exchange_removed": int(row.get("exchange_removed") or 0),
                    "exchange_review_required": int(row.get("exchange_review_required") or 0),
                    "review_required": row.get("review_required", "").lower() == "true",
                    "unit_old": row.get("unit_old") or "",
                    "unit_new": row.get("unit_new") or "",
                    "has_amount_or_unit_change": False,
                }

    # Scan exchange-changes.jsonl to mark exact numeric/unit/add/remove changes
    ec_jsonl = COMPARE_DIR / "raw-diff/exchange-changes.jsonl"
    if ec_jsonl.is_file():
        with ec_jsonl.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                obj = json.loads(line)
                u = str(obj.get("process_uuid") or "").strip().lower()
                if u not in flags:
                    continue
                status = str(obj.get("status") or "")
                codes = set(obj.get("review_codes") or [])
                if status in ("added", "removed") or any(
                    c in codes
                    for c in (
                        "exchange_amount_changed",
                        "exchange_unit_changed",
                        "exchange_direction_changed",
                        "amount_changed",
                        "unit_changed",
                    )
                ) or obj.get("mean_value_old") != obj.get("mean_value_new") or obj.get("unit_old") != obj.get("unit_new"):
                    flags[u]["has_amount_or_unit_change"] = True

    return added_uuids, flags


def build_benchmark_table(out_csv: Path, report_json: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    cat25 = load_2025_xml_catalog()
    added_2026, change_flags = load_2025_to_2026_change_flags()

    # Build multi-tier lookup indexes from 2025 XML catalog
    idx_exact_full: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    idx_name_unit_cat: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    idx_name_unit: dict[tuple[str, str], list[str]] = defaultdict(list)
    idx_name_only: dict[str, list[str]] = defaultdict(list)
    # Also variant where "{LOC}" suffix is ensured or stripped
    idx_name_loc_unit: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    def strip_loc_suffix(n: str) -> str:
        return re.sub(r"\s*\{[^}]+\}\s*$", "", n).strip()

    def extract_loc_suffix(n: str) -> str:
        m = re.search(r"\{([^}]+)\}\s*$", n)
        return m.group(1).strip().lower() if m else ""

    for uid, rec in cat25.items():
        n = norm_text(rec["name"])
        u = norm_unit(rec["unit"])
        c = norm_text(rec["category"])
        sc = norm_text(rec["sub_category"])
        loc = norm_text(rec["location"])
        idx_exact_full[(n, u, c, sc)].append(uid)
        idx_name_unit_cat[(n, u, c)].append(uid)
        idx_name_unit[(n, u)].append(uid)
        idx_name_only[n].append(uid)
        idx_name_loc_unit[(norm_text(strip_loc_suffix(rec["name"])), loc, u)].append(uid)

    with zipfile.ZipFile(ZIP_2025) as zf:
        xlsx_bytes = zf.read(LCIA_XLSX_MEMBER)

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    ws = wb["BAFU_2025"]
    it = ws.iter_rows(values_only=True)
    hdr0 = list(next(it))
    hdr1 = list(next(it))

    # Build clean column headers combining method group (hdr0 carry-forward) + indicator (hdr1)
    col_names: list[str] = []
    cur_group = ""
    for i, (g, sub) in enumerate(zip(hdr0, hdr1)):
        if g is not None and str(g).strip():
            cur_group = str(g).strip()
        sub_s = str(sub).strip() if sub is not None else f"col_{i}"
        if i < 7:
            col_names.append(sub_s)
        else:
            col_names.append(f"{cur_group} | {sub_s}" if cur_group else sub_s)

    used_uids: set[str] = set()
    match_stats: Counter[str] = Counter()
    unmatched_samples: list[dict[str, Any]] = []
    ambiguous_samples: list[dict[str, Any]] = []

    out_fields = [
        "xlsx_row_index",
        "process_uuid",
        "match_method",
        "match_ambiguous_count",
        "has_2025_to_2026_substantive_change",
        "has_2025_to_2026_amount_or_unit_change",
        "is_2026_unit_changed",
    ] + col_names

    total_rows = 0
    matched_rows = 0

    tmp_csv = out_csv.with_suffix(".csv.tmp")
    with tmp_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(out_fields)

        for ridx, raw_row in enumerate(it, start=3):
            row = list(raw_row)
            if not any(v is not None and str(v).strip() != "" for v in row[:7]):
                continue
            total_rows += 1
            prod = str(row[0] or "").strip()
            unit = str(row[1] or "").strip()
            cat = str(row[2] or "").strip()
            sub1 = str(row[3] or "").strip()
            sub2 = str(row[4] or "").strip()
            sub3 = str(row[5] or "").strip()
            sub4 = str(row[6] or "").strip()
            # Reconstruct ecoSpold subCategory from sub1..sub4 joined by '\'
            sub_parts = [s for s in (sub1, sub2, sub3, sub4) if s]
            sub_joined = "\\".join(sub_parts)

            np_ = norm_text(prod)
            nu = norm_unit(unit)
            nc = norm_text(cat)
            nsc = norm_text(sub_joined)
            n_base = norm_text(strip_loc_suffix(prod))
            n_loc = extract_loc_suffix(prod)

            def pick(cands: list[str], method: str) -> tuple[str, str, int]:
                if not cands:
                    return "", "", 0
                if len(cands) == 1:
                    return cands[0], method, 1
                # Prefer unused candidate
                unused = [u for u in cands if u not in used_uids]
                if len(unused) == 1:
                    return unused[0], method + "_dedup_unused", len(cands)
                # Disambiguate by sub_category prefix if available
                if sub1:
                    s1 = norm_text(sub1)
                    by_sub = [u for u in (unused or cands) if norm_text(cat25[u]["sub_category"]).startswith(s1)]
                    if len(by_sub) == 1:
                        return by_sub[0], method + "_sub1", len(cands)
                # Deterministic tie-break only if identical metadata, flag ambiguity
                return (unused[0] if unused else cands[0]), method + "_ambiguous", len(cands)

            uid, method, amb = pick(idx_exact_full.get((np_, nu, nc, nsc), []), "exact_name_unit_cat_subcat")
            if not uid:
                uid, method, amb = pick(idx_name_unit_cat.get((np_, nu, nc), []), "exact_name_unit_cat")
            if not uid:
                uid, method, amb = pick(idx_name_unit.get((np_, nu), []), "exact_name_unit")
            if not uid and n_loc:
                uid, method, amb = pick(idx_name_loc_unit.get((n_base, n_loc, nu), []), "base_loc_unit")
            if not uid:
                uid, method, amb = pick(idx_name_only.get(np_, []), "exact_name_only")

            if uid:
                matched_rows += 1
                used_uids.add(uid)
                match_stats[method] += 1
                if "ambiguous" in method and len(ambiguous_samples) < 20:
                    ambiguous_samples.append(
                        {"xlsx_row": ridx, "product": prod, "unit": unit, "cat": cat, "sub": sub_joined, "picked_uuid": uid, "cand_count": amb}
                    )
            else:
                match_stats["unmatched"] += 1
                if len(unmatched_samples) < 30:
                    unmatched_samples.append(
                        {"xlsx_row": ridx, "product": prod, "unit": unit, "cat": cat, "sub": sub_joined}
                    )

            cf = change_flags.get(uid, {})
            substantive = bool(cf.get("review_required") or cf.get("has_amount_or_unit_change"))
            amt_unit_chg = bool(cf.get("has_amount_or_unit_change"))
            unit_chg = bool(uid and cf and cf.get("unit_old") != cf.get("unit_new"))

            writer.writerow(
                [ridx, uid, method or "unmatched", amb, substantive, amt_unit_chg, unit_chg]
                + [("" if v is None else v) for v in row]
            )

    tmp_csv.replace(out_csv)

    match_rate = round((matched_rows / total_rows) * 100.0, 4) if total_rows else 0.0
    rep = {
        "schema_version": "bafu.fusion_p1_benchmark_match.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_zip": str(ZIP_2025),
        "source_zip_sha256": sha256_file(ZIP_2025),
        "xlsx_member": LCIA_XLSX_MEMBER,
        "total_xlsx_rows": total_rows,
        "total_2025_xml_processes": len(cat25),
        "total_2026_added_processes": len(added_2026),
        "matched_rows": matched_rows,
        "unique_matched_uuids": len(used_uids),
        "unmatched_rows": total_rows - matched_rows,
        "match_rate_percent": match_rate,
        "match_method_breakdown": dict(match_stats),
        "substantive_2025_to_2026_changed_process_count": sum(
            1 for v in change_flags.values() if v.get("review_required") or v.get("has_amount_or_unit_change")
        ),
        "amount_or_unit_changed_process_count": sum(
            1 for v in change_flags.values() if v.get("has_amount_or_unit_change")
        ),
        "unmatched_samples": unmatched_samples,
        "ambiguous_samples": ambiguous_samples,
        "columns": col_names,
        "output_csv": str(out_csv),
        "output_csv_sha256": sha256_file(out_csv),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    report_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rep


def main() -> int:
    WS_OUT.mkdir(parents=True, exist_ok=True)
    print("[P1.5] parsing BAFU 2026 v1 ecoSpold1 zip...", flush=True)
    idx_rep = parse_2026_source_zip(WS_OUT / "source_2026_index.jsonl.gz")
    (WS_OUT / "source_2026_index_report.json").write_text(
        json.dumps(idx_rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[P1.5] 2026 source index done: {idx_rep}", flush=True)

    print("[P1.5] mapping BAFU 2025 version2_LCIA Results.xlsx to process UUIDs...", flush=True)
    bm_rep = build_benchmark_table(
        WS_OUT / "benchmark-bafu2025-lcia.csv",
        WS_OUT / "benchmark-bafu2025-match-report.json",
    )
    print(
        json.dumps(
            {
                k: bm_rep[k]
                for k in (
                    "total_xlsx_rows",
                    "matched_rows",
                    "unique_matched_uuids",
                    "unmatched_rows",
                    "match_rate_percent",
                    "match_method_breakdown",
                    "amount_or_unit_changed_process_count",
                    "elapsed_seconds",
                )
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
