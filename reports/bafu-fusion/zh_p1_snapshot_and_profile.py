#!/usr/bin/env python3
"""Phase 1: Read-only full snapshot & 100% multilingual corpus profiler for BAFU #4 Chinese localization.

Strictly read-only (BEGIN TRANSACTION READ ONLY via _db.open_readonly_pool).
Produces:
  - <ws>/zh_localization/snapshot/bafu_{processes,flows,sources,flowproperties,unitgroups}.jsonl.gz
  - <ws>/zh_localization/reference/ref_st100_{flows,sources,contacts,flowproperties,unitgroups}.jsonl.gz
  - <ws>/zh_localization/reference/tiangong_st100_bilingual_glossary.jsonl.gz
  - <ws>/zh_localization/profile/multilingual_corpus_profile.json
  - <ws>/zh_localization/profile/process_flow_pairing.json
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sys
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _db  # noqa: E402

BAFU_TABLES: tuple[str, ...] = (
    "unitgroups",
    "flowproperties",
    "sources",
    "flows",
    "processes",
)

REF_TYPE_TO_TABLE: dict[str, str] = {
    "flow data set": "flows",
    "source data set": "sources",
    "contact data set": "contacts",
    "flow property data set": "flowproperties",
    "unit group data set": "unitgroups",
    "process data set": "processes",
}


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def iter_lang_entries(val: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in as_list(val):
        if isinstance(item, dict) and "@xml:lang" in item and "#text" in item:
            lang = str(item.get("@xml:lang") or "").strip().lower()
            text = str(item.get("#text") or "")
            out.append((lang, text))
    return out


def is_lang_container(val: Any) -> bool:
    if isinstance(val, dict):
        return "@xml:lang" in val and "#text" in val
    if isinstance(val, list) and val:
        return all(isinstance(x, dict) and "@xml:lang" in x and "#text" in x for x in val)
    return False


def walk_multilang(node: Any, path: str, out: list[tuple[str, list[tuple[str, str]]]]) -> None:
    if is_lang_container(node):
        out.append((path, iter_lang_entries(node)))
        return
    if isinstance(node, dict):
        for k, v in node.items():
            walk_multilang(v, f"{path}.{k}" if path else k, out)
    elif isinstance(node, list):
        for item in node:
            walk_multilang(item, f"{path}[]", out)


def walk_refs(node: Any, out: set[tuple[str, str, str]]) -> None:
    if isinstance(node, dict):
        if "@refObjectId" in node and "@type" in node:
            ref_type = str(node.get("@type") or "").strip().lower()
            tbl = REF_TYPE_TO_TABLE.get(ref_type)
            rid = str(node.get("@refObjectId") or "").strip()
            ver = str(node.get("@version") or "").strip()
            if tbl and rid:
                out.add((tbl, rid, ver))
        for v in node.values():
            walk_refs(v, out)
    elif isinstance(node, list):
        for item in node:
            walk_refs(item, out)


def snapshot_bafu_table(pool: Any, table: str, out_path: Path, page_size: int = 500) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    rows_out: list[dict[str, Any]] = []
    last_id = ""
    last_ver = ""
    while True:
        if not last_id:
            sql = f"""
                SELECT
                    id::text,
                    version::text,
                    modified_at::text,
                    rule_verification,
                    md5(json_ordered::text) AS md5_json_ordered,
                    json_ordered::text
                FROM public.{table}
                WHERE user_id = %s::uuid AND state_code = %s
                ORDER BY id::text, version::text
                LIMIT %s
            """
            batch = pool.query(sql, (_db.BAFU_USER_ID, _db.BAFU_STATE_CODE, page_size))
        else:
            sql = f"""
                SELECT
                    id::text,
                    version::text,
                    modified_at::text,
                    rule_verification,
                    md5(json_ordered::text) AS md5_json_ordered,
                    json_ordered::text
                FROM public.{table}
                WHERE user_id = %s::uuid AND state_code = %s
                  AND (id::text, version::text) > (%s, %s)
                ORDER BY id::text, version::text
                LIMIT %s
            """
            batch = pool.query(sql, (_db.BAFU_USER_ID, _db.BAFU_STATE_CODE, last_id, last_ver, page_size))
        if not batch:
            break
        for rid, ver, mod_at, rv, md5_hex, jo_text in batch:
            rec = {
                "id": str(rid),
                "version": str(ver),
                "modified_at": str(mod_at),
                "rule_verification": bool(rv) if rv is not None else None,
                "md5_json_ordered": str(md5_hex),
                "json_ordered": json.loads(jo_text),
            }
            rows_out.append(rec)
            last_id = str(rid)
            last_ver = str(ver)
        if len(batch) < page_size:
            break

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        for rec in rows_out:
            gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(out_path)
    print(f"[snapshot] public.{table}: {len(rows_out)} rows saved in {time.monotonic() - t0:.1f}s -> {out_path.name}", flush=True)
    return rows_out


def snapshot_referenced_st100(
    pool: Any,
    refs_by_table: dict[str, set[str]],
    ref_dir: Path,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    ref_dir.mkdir(parents=True, exist_ok=True)
    for table in ("unitgroups", "flowproperties", "contacts", "sources", "flows"):
        ids = sorted(refs_by_table.get(table, set()))
        out_path = ref_dir / f"ref_st100_{table}.jsonl.gz"
        if not ids:
            counts[table] = 0
            continue
        rows_out: list[dict[str, Any]] = []
        chunk_sz = 500
        for i in range(0, len(ids), chunk_sz):
            sub = ids[i : i + chunk_sz]
            sql = f"""
                SELECT
                    id::text,
                    version::text,
                    state_code::int,
                    user_id::text,
                    json_ordered::text
                FROM public.{table}
                WHERE id::text = ANY(%s) AND state_code = 100
                ORDER BY id::text, version::text
            """
            batch = pool.query(sql, (sub,))
            for rid, ver, sc, uid, jo_text in batch:
                rows_out.append(
                    {
                        "id": str(rid),
                        "version": str(ver),
                        "state_code": int(sc),
                        "user_id": str(uid),
                        "json_ordered": json.loads(jo_text),
                    }
                )
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
            for rec in rows_out:
                gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
        tmp.replace(out_path)
        counts[table] = len(rows_out)
        print(f"[ref_st100] public.{table}: {len(rows_out)} rows (requested {len(ids)} unique ids)", flush=True)
    return counts


def extract_st100_bilingual_glossary(pool: Any, out_path: Path) -> dict[str, int]:
    """Extract official TianGong st=100 bilingual name/label records for glossary calibration."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    records: list[dict[str, Any]] = []

    # 1. unitgroups, flowproperties, contacts, sources (small tables)
    queries = [
        (
            "unitgroups",
            """
            SELECT id::text, version::text,
                   json->'unitGroupDataSet'->'unitGroupInformation'->'dataSetInformation'->'common:name' AS nm
            FROM public.unitgroups
            WHERE state_code = 100
            """,
        ),
        (
            "flowproperties",
            """
            SELECT id::text, version::text,
                   json->'flowPropertyDataSet'->'flowPropertiesInformation'->'dataSetInformation'->'common:name' AS nm
            FROM public.flowproperties
            WHERE state_code = 100
            """,
        ),
        (
            "contacts",
            """
            SELECT id::text, version::text,
                   jsonb_build_object(
                     'name', json->'contactDataSet'->'contactInformation'->'dataSetInformation'->'common:name',
                     'shortName', json->'contactDataSet'->'contactInformation'->'dataSetInformation'->'common:shortName'
                   ) AS nm
            FROM public.contacts
            WHERE state_code = 100
            """,
        ),
        (
            "sources",
            """
            SELECT id::text, version::text,
                   json->'sourceDataSet'->'sourceInformation'->'dataSetInformation'->'common:shortName' AS nm
            FROM public.sources
            WHERE state_code = 100
              AND (json->'sourceDataSet'->'sourceInformation'->'dataSetInformation'->'common:shortName')::text LIKE '%"zh"%'
            """,
        ),
        (
            "processes",
            """
            SELECT id::text, version::text,
                   json->'processDataSet'->'processInformation'->'dataSetInformation'->'name' AS nm
            FROM public.processes
            WHERE state_code = 100
              AND (json->'processDataSet'->'processInformation'->'dataSetInformation'->'name')::text LIKE '%"zh"%'
            """,
        ),
    ]
    for tbl, sql in queries:
        rows = pool.query(sql)
        counts[tbl] = len(rows)
        for rid, ver, nm in rows:
            records.append({"table": tbl, "id": str(rid), "version": str(ver), "name": nm})
        print(f"[st100_glossary] {tbl}: {len(rows)} rows", flush=True)

    # 2. flows (large table — page cleanly, only rows with zh in name)
    flow_count = 0
    last_id = ""
    last_ver = ""
    while True:
        if not last_id:
            sql = """
                SELECT id::text, version::text,
                       json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' AS ftype,
                       json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name' AS nm
                FROM public.flows
                WHERE state_code = 100
                  AND (json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name')::text LIKE '%"zh"%'
                ORDER BY id::text, version::text
                LIMIT 5000
            """
            batch = pool.query(sql)
        else:
            sql = """
                SELECT id::text, version::text,
                       json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' AS ftype,
                       json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name' AS nm
                FROM public.flows
                WHERE state_code = 100
                  AND (json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name')::text LIKE '%%"zh"%%'
                  AND (id::text, version::text) > (%s, %s)
                ORDER BY id::text, version::text
                LIMIT 5000
            """
            batch = pool.query(sql, (last_id, last_ver))
        if not batch:
            break
        for rid, ver, ftype, nm in batch:
            records.append(
                {
                    "table": "flows",
                    "id": str(rid),
                    "version": str(ver),
                    "flow_type": str(ftype or ""),
                    "name": nm,
                }
            )
            last_id = str(rid)
            last_ver = str(ver)
            flow_count += 1
        if len(batch) < 5000:
            break
    counts["flows"] = flow_count
    print(f"[st100_glossary] flows: {flow_count} rows", flush=True)

    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        for rec in records:
            gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(out_path)
    return counts


def profile_table_multilang(table: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    path_nodes = Counter()
    path_has_zh = Counter()
    path_missing_zh = Counter()
    path_langs: dict[str, Counter[str]] = defaultdict(Counter)
    path_unique_src: dict[str, Counter[str]] = defaultdict(Counter)
    path_lengths: dict[str, list[int]] = defaultdict(list)

    for rec in rows:
        entries: list[tuple[str, list[tuple[str, str]]]] = []
        walk_multilang(rec["json_ordered"], "", entries)
        for jpath, lang_pairs in entries:
            path_nodes[jpath] += 1
            langs_seen = set()
            src_text = None
            for lang, text in lang_pairs:
                path_langs[jpath][lang] += 1
                langs_seen.add(lang)
                if lang == "en" and src_text is None:
                    src_text = text
            if src_text is None and lang_pairs:
                for lang, text in lang_pairs:
                    if lang != "zh":
                        src_text = text
                        break
            if "zh" in langs_seen:
                path_has_zh[jpath] += 1
            else:
                path_missing_zh[jpath] += 1
            if src_text is not None:
                path_unique_src[jpath][src_text] += 1
                path_lengths[jpath].append(len(src_text))

    summary_paths: dict[str, Any] = {}
    for jpath in sorted(path_nodes):
        lens = sorted(path_lengths[jpath])
        n_len = len(lens)
        p50 = lens[n_len // 2] if n_len else 0
        p95 = lens[min(n_len - 1, int(n_len * 0.95))] if n_len else 0
        mx = lens[-1] if n_len else 0
        tot_chars_all = sum(lens)
        tot_chars_unique = sum(len(t) for t in path_unique_src[jpath])
        top10 = [
            {"count": cnt, "len": len(txt), "text": txt[:200]}
            for txt, cnt in path_unique_src[jpath].most_common(10)
        ]
        summary_paths[jpath] = {
            "total_nodes": int(path_nodes[jpath]),
            "has_zh": int(path_has_zh[jpath]),
            "missing_zh": int(path_missing_zh[jpath]),
            "langs": dict(path_langs[jpath]),
            "unique_source_texts": len(path_unique_src[jpath]),
            "total_source_chars": tot_chars_all,
            "unique_source_chars": tot_chars_unique,
            "len_p50": p50,
            "len_p95": p95,
            "len_max": mx,
            "top10_texts": top10,
        }
    return {
        "table": table,
        "row_count": len(rows),
        "multilang_path_count": len(summary_paths),
        "paths": summary_paths,
    }


def analyze_process_flow_pairing(
    proc_rows: list[dict[str, Any]],
    flow_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    bafu_flows_by_id: dict[str, dict[str, Any]] = {}
    flow_types = Counter()
    for fr in flow_rows:
        jo = fr["json_ordered"]
        body = jo.get("flowDataSet") or {}
        ftype = (
            ((body.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet")
            or "UNKNOWN"
        )
        flow_types[ftype] += 1
        bafu_flows_by_id[fr["id"]] = {
            "id": fr["id"],
            "version": fr["version"],
            "flow_type": ftype,
            "name": ((body.get("flowInformation") or {}).get("dataSetInformation") or {}).get("name"),
        }

    ref_flow_to_procs: dict[str, list[str]] = defaultdict(list)
    proc_to_ref_flow: dict[str, dict[str, Any]] = {}
    multi_qref = 0
    missing_qref = 0
    st100_ref_procs = 0
    bafu_ref_procs = 0

    for pr in proc_rows:
        body = pr["json_ordered"].get("processDataSet") or {}
        qref = (body.get("processInformation") or {}).get("quantitativeReference") or {}
        ref_ids_raw = qref.get("referenceToReferenceFlow")
        ref_ids = [str(x).strip() for x in as_list(ref_ids_raw) if str(x).strip()]
        if len(ref_ids) != 1:
            if not ref_ids:
                missing_qref += 1
            else:
                multi_qref += 1
        exs = as_list((body.get("exchanges") or {}).get("exchange"))
        ex_by_iid = {str(ex.get("@dataSetInternalID") or "").strip(): ex for ex in exs if isinstance(ex, dict)}
        matched_flow_id = None
        matched_flow_ver = None
        for iid in ref_ids:
            ex = ex_by_iid.get(iid)
            if isinstance(ex, dict):
                rf = ex.get("referenceToFlowDataSet")
                if isinstance(rf, dict):
                    matched_flow_id = str(rf.get("@refObjectId") or "").strip()
                    matched_flow_ver = str(rf.get("@version") or "").strip()
                    break
        if matched_flow_id:
            in_bafu = matched_flow_id in bafu_flows_by_id
            if in_bafu:
                bafu_ref_procs += 1
                ref_flow_to_procs[matched_flow_id].append(pr["id"])
            else:
                st100_ref_procs += 1
            proc_to_ref_flow[pr["id"]] = {
                "ref_flow_id": matched_flow_id,
                "ref_flow_version": matched_flow_ver,
                "in_bafu_st0": in_bafu,
            }

    referenced_bafu_flow_ids = set(ref_flow_to_procs.keys())
    unpaired_bafu_flows_by_type = Counter()
    for fid, info in bafu_flows_by_id.items():
        if fid not in referenced_bafu_flow_ids:
            unpaired_bafu_flows_by_type[info["flow_type"]] += 1

    card_hist = Counter(len(v) for v in ref_flow_to_procs.values())
    return {
        "total_processes": len(proc_rows),
        "total_bafu_flows": len(flow_rows),
        "bafu_flow_types": dict(flow_types),
        "procs_with_bafu_ref_flow": bafu_ref_procs,
        "procs_with_public_ref_flow": st100_ref_procs,
        "procs_missing_qref": missing_qref,
        "procs_multi_qref": multi_qref,
        "unique_bafu_ref_flows": len(referenced_bafu_flow_ids),
        "ref_flow_to_proc_cardinality": {str(k): int(v) for k, v in sorted(card_hist.items())},
        "unpaired_bafu_flows_by_type": dict(unpaired_bafu_flows_by_type),
    }


def load_jsonl_gz(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with gzip.open(path, "rt", encoding="utf-8") as gz:
        for line in gz:
            s = line.strip()
            if s:
                rows.append(json.loads(s))
    return rows


def main() -> int:
    force_snapshot = "--force-snapshot" in sys.argv[1:]
    ws_dir = _db.resolve_workspace_dir()
    zh_dir = ws_dir / "zh_localization"
    snap_dir = zh_dir / "snapshot"
    ref_dir = zh_dir / "reference"
    prof_dir = zh_dir / "profile"

    t_all = time.monotonic()
    pool, console_root = _db.open_readonly_pool(workers=3, statement_timeout_ms=120_000)
    ro_proof = _db.collect_readonly_proof(pool)
    print(f"[readonly] verified: {ro_proof}", flush=True)

    # Verify st=0 counts across all 6 tables (including contacts=0)
    census_rows = pool.query(
        """
        SELECT 'processes', count(*) FROM public.processes WHERE user_id=%s::uuid AND state_code=0
        UNION ALL SELECT 'flows', count(*) FROM public.flows WHERE user_id=%s::uuid AND state_code=0
        UNION ALL SELECT 'sources', count(*) FROM public.sources WHERE user_id=%s::uuid AND state_code=0
        UNION ALL SELECT 'flowproperties', count(*) FROM public.flowproperties WHERE user_id=%s::uuid AND state_code=0
        UNION ALL SELECT 'unitgroups', count(*) FROM public.unitgroups WHERE user_id=%s::uuid AND state_code=0
        UNION ALL SELECT 'contacts', count(*) FROM public.contacts WHERE user_id=%s::uuid AND state_code=0
        """,
        (_db.BAFU_USER_ID,) * 6,
    )
    census = {str(t): int(c) for t, c in census_rows}
    print(f"[census] live BAFU st=0: {census}", flush=True)

    all_data: dict[str, list[dict[str, Any]]] = {}
    all_refs: set[tuple[str, str, str]] = set()
    for tbl in BAFU_TABLES:
        snap_path = snap_dir / f"bafu_{tbl}.jsonl.gz"
        if snap_path.is_file() and not force_snapshot:
            rows = load_jsonl_gz(snap_path)
            if len(rows) == census[tbl]:
                print(f"[snapshot] reused cached {snap_path.name} ({len(rows)} rows == live census)", flush=True)
            else:
                rows = snapshot_bafu_table(pool, tbl, snap_path)
        else:
            rows = snapshot_bafu_table(pool, tbl, snap_path)
        all_data[tbl] = rows
        for rec in rows:
            walk_refs(rec["json_ordered"], all_refs)

    refs_by_table: dict[str, set[str]] = defaultdict(set)
    for tbl, rid, _ver in all_refs:
        refs_by_table[tbl].add(rid)
    print(
        "[refs] unique referenced object IDs across all BAFU st=0 rows:",
        {k: len(v) for k, v in sorted(refs_by_table.items())},
        flush=True,
    )

    if not force_snapshot and all(
        (ref_dir / f"ref_st100_{t}.jsonl.gz").is_file()
        for t in ("flowproperties", "contacts", "sources", "flows")
    ):
        ref_st100_counts = {}
        for t in ("unitgroups", "flowproperties", "contacts", "sources", "flows"):
            p = ref_dir / f"ref_st100_{t}.jsonl.gz"
            ref_st100_counts[t] = len(load_jsonl_gz(p)) if p.is_file() else 0
        print(f"[ref_st100] reused cached references: {ref_st100_counts}", flush=True)
    else:
        ref_st100_counts = snapshot_referenced_st100(pool, refs_by_table, ref_dir)

    glossary_counts = extract_st100_bilingual_glossary(
        pool, ref_dir / "tiangong_st100_bilingual_glossary.jsonl.gz"
    )

    # Profile 100% of every table
    profiles: dict[str, Any] = {}
    for tbl in BAFU_TABLES:
        t0 = time.monotonic()
        profiles[tbl] = profile_table_multilang(tbl, all_data[tbl])
        print(f"[profile] {tbl}: {profiles[tbl]['multilang_path_count']} paths profiled in {time.monotonic() - t0:.1f}s", flush=True)

    pairing = analyze_process_flow_pairing(all_data["processes"], all_data["flows"])
    print(f"[pairing] {json.dumps(pairing, ensure_ascii=False)}", flush=True)

    # Print full path breakdown table
    print("\n================ 100% EXACT MULTILINGUAL CORPUS PROFILE ================", flush=True)
    for tbl in BAFU_TABLES:
        print(f"\n--- {tbl} ({profiles[tbl]['row_count']} rows) ---", flush=True)
        for jpath, info in profiles[tbl]["paths"].items():
            short_path = jpath.split(".", 1)[1] if "." in jpath else jpath
            print(
                f"  {short_path:92s} | tot={info['total_nodes']:7d} | zh={info['has_zh']:7d} "
                f"| miss={info['missing_zh']:7d} | uniq={info['unique_source_texts']:6d} "
                f"| uniq_ch={info['unique_source_chars']:8d} | max={info['len_max']:4d}",
                flush=True,
            )

    # Save full profile JSONs
    full_profile = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "readonly_proof": ro_proof,
        "census": census,
        "ref_st100_counts": ref_st100_counts,
        "st100_glossary_counts": glossary_counts,
        "tables": profiles,
    }
    _db.write_json_atomic(prof_dir / "multilingual_corpus_profile.json", full_profile)
    _db.write_json_atomic(prof_dir / "process_flow_pairing.json", pairing)

    # Dump full details of the 5 unitgroups & 5 flowproperties + 5 sample sources for direct inspection
    small_inspect = {
        "unitgroups": all_data["unitgroups"],
        "flowproperties": all_data["flowproperties"],
        "sources_sample_10": all_data["sources"][:10],
    }
    _db.write_json_atomic(prof_dir / "small_entities_inspect.json", small_inspect)
    print(f"\n[DONE] Phase 1 completed in {time.monotonic() - t_all:.1f}s -> {prof_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
