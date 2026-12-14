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
            if uid in catalog:
                raise ValueError(f"Duplicate ecoSpold process UUID {uid}")
            raw = zf.read(info)
            catalog[uid] = reference_identity(ET.fromstring(raw))
            catalog[uid]["sha256"] = hashlib.sha256(raw).hexdigest()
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
                if u in flags:
                    raise ValueError(f"Duplicate process change identity {u}")
                flags[u] = {
                    "source_member_new": row.get("source_member_new", ""),
                    "raw_sha256_old": row.get("raw_sha256_old", ""),
                    "raw_sha256_new": row.get("raw_sha256_new", ""),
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


# These pairs identify workbook column labels in the 2025 export. They do
# not define physical conversion factors or authorize a unit substitution.
EXPORT_UNITS = {("Nm3", "m3"), ("personkm", "pkm"), ("unit", "p"), ("a", "y"), ("hr", "h")}


def reference_identity(root: ET.Element) -> dict[str, str]:
    dataset = root.find("dataset")
    if dataset is None:
        raise ValueError("Missing ecoSpold dataset")
    rf = dataset.find(".//processInformation/referenceFunction")
    geo = dataset.find(".//processInformation/geography")
    if rf is None or geo is None:
        raise ValueError("Missing reference function or geography")
    number = dataset.get("number", "")
    refs = [e for e in dataset.iter("exchange") if e.findtext("outputGroup") == "0"]
    consistent = (
        number.isdigit()
        and len(refs) == 1
        and refs[0].get("number") == number
        and refs[0].get("location") == geo.get("location")
        and all(refs[0].get(key) == rf.get(key) for key in ("name", "unit"))
    )
    return {
        "name": rf.get("name", ""),
        "unit": rf.get("unit", "").strip(),
        "category": rf.get("category", ""),
        "sub_category": rf.get("subCategory", ""),
        "location": geo.get("location", ""),
        "reference_number": number if consistent else "",
    }


def marker_candidates(product: str) -> tuple[list[str], str, str]:
    """Only a final uppercase U and an optional repeated region are removable."""
    if not product.endswith(" U") or product.endswith(" U U"):
        return [], "", ""
    stem = product[:-2].strip()
    region = re.fullmatch(r"(.+?) \{([A-Z]{2,3})\} - \2", stem)
    if region:
        name, loc = region.groups()
        return [stem, f"{name} {{{loc}}} U - {loc}"], name, loc
    if stem and "{" not in stem and "}" not in stem and " - " not in stem:
        return [stem], stem, "GLO"
    return [], "", ""


def confirm_marker(
    uid: str, old: dict[str, str], change: dict[str, Any], archive: zipfile.ZipFile,
    name: str, location: str,
) -> bool:
    # A suffix alone is weak evidence. Require both releases and their
    # quantitative reference exchanges to corroborate the identity.
    member = change.get("source_member_new", "")
    match = UUID_RE.search(member)
    if not (
        match and match[1].lower() == uid and old["reference_number"]
        and old["location"] == location and change.get("raw_sha256_old") == old["sha256"]
    ):
        return False
    try:
        raw = archive.read(member)
    except KeyError:
        return False
    if hashlib.sha256(raw).hexdigest() != change.get("raw_sha256_new"):
        return False
    new = reference_identity(ET.fromstring(raw))
    return norm_text(new["name"]) == norm_text(name) and all(
        old[key] == new[key] for key in ("reference_number", "location", "unit", "category", "sub_category")
    )


def match_rows(
    catalog: dict[str, dict[str, str]],
    changes: dict[str, dict[str, Any]],
    rows: list[tuple[int, list[Any]]],
    archive: zipfile.ZipFile,
):
    """Resolve the entire sheet before assigning an identity to any row."""
    names = defaultdict(list)
    for uid, rec in catalog.items():
        names[norm_text(rec["name"])].append(uid)

    proposals = []
    claims = defaultdict(list)
    for ridx, row in rows:
        product, unit, category, *parts = (str(v or "").strip() for v in row[:7])
        sub = [norm_text(p) for p in parts if p]
        candidates = defaultdict(list)
        if product and unit and category and sub:
            for uid in names.get(norm_text(product), []):
                rec = catalog[uid]
                if norm_text(rec["category"]) != norm_text(category):
                    continue
                original = norm_text(rec["sub_category"]).split("\\")
                if sub == original and rec["unit"] == unit:
                    candidates[0, "exact_name_unit_cat_subcat"].append(uid)
                elif sub == original and (rec["unit"], unit) in EXPORT_UNITS:
                    candidates[1, "export_unit_label"].append(uid)
                elif sub == original + [original[-1]] and rec["unit"] == unit:
                    candidates[1, "repeated_subcategory"].append(uid)
            if not names.get(norm_text(product)):
                variants, name, location = marker_candidates(product)
                for variant in variants:
                    for uid in names.get(norm_text(variant), []):
                        rec = catalog[uid]
                        if (rec["unit"] == unit and norm_text(rec["category"]) == norm_text(category)
                                and norm_text(rec["sub_category"]).split("\\") == sub
                                and confirm_marker(uid, rec, changes.get(uid, {}), archive, name, location)):
                            candidates[2, "verified_export_marker"].append(uid)

        if not candidates:
            proposals.append(("", "unmatched", 0))
            continue
        rank = min(tier for tier, _ in candidates)
        hits = [(uid, method) for (tier, method), group in candidates.items() if tier == rank for uid in group]
        if len(hits) != 1:
            proposals.append(("", "ambiguous_source", len(hits)))
            continue
        uid, method = hits[0]
        claims[uid].append((rank, ridx))
        proposals.append((uid, method, 1))

    for (ridx, row), (uid, method, count) in zip(rows, proposals, strict=True):
        if uid and len(claims[uid]) > 1:
            best = min(rank for rank, _ in claims[uid])
            preferred = [i for rank, i in claims[uid] if rank == best]
            if preferred != [ridx]:
                uid, method, count = "", "ambiguous_workbook", len(claims[uid])
        yield ridx, row, uid, method, count


def build_benchmark_table(out_csv: Path, report_json: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    cat25 = load_2025_xml_catalog()
    added_2026, change_flags = load_2025_to_2026_change_flags()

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
    geography_conflicts: list[int] = []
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

    try:
        rows = [(i, list(row)) for i, row in enumerate(it, start=3)
                if any(v is not None and str(v).strip() for v in row[:7])]
    finally:
        wb.close()
    tmp_csv = out_csv.with_suffix(".csv.tmp")
    with zipfile.ZipFile(ZIP_2026) as archive, tmp_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(out_fields)
        for ridx, row, uid, method, amb in match_rows(cat25, change_flags, rows, archive):
            total_rows += 1
            match_stats[method] += 1
            if uid:
                matched_rows += 1
                used_uids.add(uid)
                # Keep the explicit workbook/XML identity and surface source
                # geography disagreement separately for scientific review.
                token = re.search(r"\{([^{}]+)\}\s*$", cat25[uid]["name"])
                if token and norm_text(token[1]) != norm_text(cat25[uid]["location"]):
                    geography_conflicts.append(ridx)
            else:
                sample = {"xlsx_row": ridx, "product": row[0], "unit": row[1], "cat": row[2],
                          "sub": "\\".join(str(v) for v in row[3:7] if v)}
                if len(unmatched_samples) < 30:
                    unmatched_samples.append(sample)
                if amb > 1 and len(ambiguous_samples) < 20:
                    ambiguous_samples.append({**sample, "cand_count": amb, "reason": method})

            cf = change_flags.get(uid, {})
            if uid and not cf:
                raise ValueError(f"Missing source change evidence for {uid}")
            substantive = bool(cf.get("review_required") or cf.get("has_amount_or_unit_change"))
            amt_unit_chg = bool(cf.get("has_amount_or_unit_change"))
            unit_chg = bool(uid and cf and cf.get("unit_old") != cf.get("unit_new"))

            writer.writerow(
                [ridx, uid, method or "unmatched", amb, substantive, amt_unit_chg, unit_chg]
                + [("" if v is None else v) for v in row]
            )

    if matched_rows != len(used_uids):
        raise ValueError("Repeated benchmark identity")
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
        "geography_label_conflict_rows": geography_conflicts,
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
