#!/usr/bin/env python3
"""Phase 1: Read-only full snapshot, exact scope lock, and multilingual profiler for USLCI T4 (USLCI-C-004).

Strictly read-only (`BEGIN TRANSACTION READ ONLY` via `_common.open_readonly_pool`).
Asserts `PASS_ZERO_USLCI_MUTATIONS` before and after snapshot capture.

Produces under `<ws>/zh_localization/`:
  - `snapshot/uslci_{unitgroups,flowproperties,contacts,sources,flows,processes}.jsonl.gz`
  - `reference/ref_st100_{unitgroups,flowproperties,contacts,sources,flows}.jsonl.gz`
  - `reference/tiangong_st100_bilingual_glossary.jsonl.gz`
  - `profile/active_scope_manifest.json`
  - `profile/multilingual_corpus_profile.json`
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

import _common  # noqa: E402

CAUSAL_TABLES: tuple[str, ...] = (
    "unitgroups",
    "flowproperties",
    "contacts",
    "sources",
    "flows",
    "processes",
)

REF_TYPE_TO_TABLE: dict[str, str] = {
    "unit group data set": "unitgroups",
    "flow property data set": "flowproperties",
    "contact data set": "contacts",
    "source data set": "sources",
    "flow data set": "flows",
    "process data set": "processes",
}

# Exact (table, id, version) tuples locked from live mutation
PROTECTED_ST100_KEYS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("contacts", "0dacb2f1-0b45-5a36-9e68-041480876c0d", "00.00.001"),
        ("flowproperties", "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27", "00.00.001"),
        ("unitgroups", "da299c4d-1741-4da8-9fbd-5ccfb5e1d688", "00.00.001"),
    }
)

EXCLUDED_LEGACY_KEYS: frozenset[tuple[str, str, str]] = frozenset(
    {
        # 2 inbound-protected legacy 03.0 sources (referenced by foreign/st=100 records)
        ("sources", "5abf3a65-636f-3169-9fa5-bb94854edfb8", "00.00.001"),
        ("sources", "66c42882-e8ef-521d-ae4a-a713e79d45a6", "00.00.001"),
        # 3 inbound-protected legacy 03.0 flows (note: flows/4624deff@01.00.001 is ACTIVE and INCLUDED!)
        ("flows", "423e3050-f49a-303a-88a8-1ac428418f9c", "00.00.001"),
        ("flows", "4624deff-2016-41d4-b2bf-3db8dab88779", "00.00.001"),
        ("flows", "95df3205-7c00-3edd-af6e-92ff90f42999", "00.00.001"),
        # 1 Cloudflare Managed WAF HTTP 403 blocked legacy 03.0 process (0 downstream consumers)
        ("processes", "5914757a-e60c-33c7-841c-c8b2ace2bbdc", "01.00.000"),
    }
)

EXPECTED_ACTIVE_COUNTS: dict[str, int] = {
    "unitgroups": 6,
    "flowproperties": 8,
    "contacts": 81,
    "sources": 500,
    "flows": 3541,
    "processes": 2098,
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
            rid = str(node.get("@refObjectId") or "").strip().lower()
            ver = str(node.get("@version") or "").strip()
            if tbl and rid:
                out.add((tbl, rid, ver))
        for v in node.values():
            walk_refs(v, out)
    elif isinstance(node, list):
        for item in node:
            walk_refs(item, out)


def save_gz(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        for rec in rows:
            gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(path)


def snapshot_owner_table(
    pool: Any,
    owner_uid: str,
    table: str,
    out_path: Path,
    page_size: int = 500,
) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    rows_out: list[dict[str, Any]] = []
    last_id = ""
    last_ver = ""
    while True:
        if not last_id:
            sql = f"""
                SELECT
                    id::text,
                    btrim(version::text),
                    state_code::int,
                    user_id::text,
                    modified_at::text,
                    rule_verification,
                    md5(json_ordered::text) AS md5_json_ordered,
                    (json = json_ordered::jsonb) AS json_synced,
                    json_ordered::text
                FROM public.{table}
                WHERE user_id = %s::uuid
                ORDER BY id::text, btrim(version::text)
                LIMIT %s
            """
            batch = pool.query(sql, (owner_uid, page_size))
        else:
            sql = f"""
                SELECT
                    id::text,
                    btrim(version::text),
                    state_code::int,
                    user_id::text,
                    modified_at::text,
                    rule_verification,
                    md5(json_ordered::text) AS md5_json_ordered,
                    (json = json_ordered::jsonb) AS json_synced,
                    json_ordered::text
                FROM public.{table}
                WHERE user_id = %s::uuid
                  AND (id::text, btrim(version::text)) > (%s, %s)
                ORDER BY id::text, btrim(version::text)
                LIMIT %s
            """
            batch = pool.query(sql, (owner_uid, last_id, last_ver, page_size))
        if not batch:
            break
        for rid, ver, sc, uid, mod_at, rv, md5_hex, jsync, jo_text in batch:
            rows_out.append(
                {
                    "id": str(rid).lower(),
                    "version": str(ver),
                    "state_code": int(sc),
                    "user_id": str(uid).lower(),
                    "modified_at": str(mod_at),
                    "rule_verification": bool(rv) if rv is not None else None,
                    "md5_json_ordered": str(md5_hex),
                    "json_synced": bool(jsync),
                    "json_ordered": json.loads(jo_text),
                }
            )
            last_id = str(rid)
            last_ver = str(ver)
        if len(batch) < page_size:
            break
    save_gz(out_path, rows_out)
    st_counts = Counter(r["state_code"] for r in rows_out)
    print(
        f"[snapshot] public.{table:14s}: {len(rows_out):5d} rows {dict(st_counts)} in {time.monotonic() - t0:.1f}s -> {out_path.name}",
        flush=True,
    )
    return rows_out


def snapshot_referenced_st100(
    pool: Any,
    refs_by_table: dict[str, set[str]],
    ref_dir: Path,
) -> dict[str, list[dict[str, Any]]]:
    out_all: dict[str, list[dict[str, Any]]] = {}
    ref_dir.mkdir(parents=True, exist_ok=True)
    for table in ("unitgroups", "flowproperties", "contacts", "sources", "flows"):
        ids = sorted(refs_by_table.get(table, set()))
        out_path = ref_dir / f"ref_st100_{table}.jsonl.gz"
        rows_out: list[dict[str, Any]] = []
        chunk_sz = 500
        for i in range(0, len(ids), chunk_sz):
            sub = ids[i : i + chunk_sz]
            sql = f"""
                SELECT
                    id::text,
                    btrim(version::text),
                    state_code::int,
                    user_id::text,
                    json_ordered::text
                FROM public.{table}
                WHERE id::text = ANY(%s) AND state_code = 100
                ORDER BY id::text, btrim(version::text)
            """
            batch = pool.query(sql, (sub,))
            for rid, ver, sc, uid, jo_text in batch:
                rows_out.append(
                    {
                        "id": str(rid).lower(),
                        "version": str(ver),
                        "state_code": int(sc),
                        "user_id": str(uid).lower(),
                        "json_ordered": json.loads(jo_text),
                    }
                )
        save_gz(out_path, rows_out)
        out_all[table] = rows_out
        print(
            f"[ref_st100] public.{table:14s}: {len(rows_out):5d} rows (requested {len(ids):5d} unique ids)",
            flush=True,
        )
    return out_all


def extract_st100_bilingual_glossary(pool: Any, out_path: Path) -> dict[str, int]:
    """Extract official TianGong st=100 bilingual names for chemical/LCA terminology alignment."""
    counts: dict[str, int] = {}
    records: list[dict[str, Any]] = []
    queries = [
        (
            "unitgroups",
            """
            SELECT id::text, btrim(version::text),
                   json->'unitGroupDataSet'->'unitGroupInformation'->'dataSetInformation'->'common:name' AS nm
            FROM public.unitgroups
            WHERE state_code = 100
            """,
        ),
        (
            "flowproperties",
            """
            SELECT id::text, btrim(version::text),
                   json->'flowPropertyDataSet'->'flowPropertiesInformation'->'dataSetInformation'->'common:name' AS nm
            FROM public.flowproperties
            WHERE state_code = 100
            """,
        ),
        (
            "contacts",
            """
            SELECT id::text, btrim(version::text),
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
            SELECT id::text, btrim(version::text),
                   json->'sourceDataSet'->'sourceInformation'->'dataSetInformation'->'common:shortName' AS nm
            FROM public.sources
            WHERE state_code = 100
              AND (json->'sourceDataSet'->'sourceInformation'->'dataSetInformation'->'common:shortName')::text LIKE '%"zh"%'
            """,
        ),
    ]
    for tbl, sql in queries:
        rows = pool.query(sql)
        counts[tbl] = len(rows)
        for rid, ver, nm in rows:
            records.append({"table": tbl, "id": str(rid).lower(), "version": str(ver), "name": nm})
        print(f"[st100_glossary] {tbl:14s}: {len(rows):5d} rows", flush=True)

    # Bilingual public st=100 flows (keyset paginated)
    flow_count = 0
    last_id = ""
    last_ver = ""
    while True:
        if not last_id:
            sql = """
                SELECT id::text, btrim(version::text),
                       json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' AS ftype,
                       json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name' AS nm
                FROM public.flows
                WHERE state_code = 100
                  AND (json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name')::text LIKE '%"zh"%'
                ORDER BY id::text, btrim(version::text)
                LIMIT 5000
            """
            batch = pool.query(sql)
        else:
            sql = """
                SELECT id::text, btrim(version::text),
                       json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' AS ftype,
                       json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name' AS nm
                FROM public.flows
                WHERE state_code = 100
                  AND (json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name')::text LIKE '%%"zh"%%'
                  AND (id::text, btrim(version::text)) > (%s, %s)
                ORDER BY id::text, btrim(version::text)
                LIMIT 5000
            """
            batch = pool.query(sql, (last_id, last_ver))
        if not batch:
            break
        for rid, ver, ftype, nm in batch:
            records.append(
                {
                    "table": "flows",
                    "id": str(rid).lower(),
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
    print(f"[st100_glossary] {'flows':14s}: {flow_count:5d} rows", flush=True)
    save_gz(out_path, records)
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
            if src_text is not None and src_text.strip():
                path_unique_src[jpath][src_text] += 1
                path_lengths[jpath].append(len(src_text))

    summary_paths: dict[str, Any] = {}
    for jpath in sorted(path_nodes):
        lens = sorted(path_lengths[jpath])
        n_len = len(lens)
        summary_paths[jpath] = {
            "total_nodes": int(path_nodes[jpath]),
            "has_zh": int(path_has_zh[jpath]),
            "missing_zh": int(path_missing_zh[jpath]),
            "langs": dict(path_langs[jpath]),
            "unique_source_texts": len(path_unique_src[jpath]),
            "total_source_chars": sum(lens),
            "unique_source_chars": sum(len(t) for t in path_unique_src[jpath]),
            "len_p50": lens[n_len // 2] if n_len else 0,
            "len_p95": lens[min(n_len - 1, int(n_len * 0.95))] if n_len else 0,
            "len_max": lens[-1] if n_len else 0,
        }
    return {
        "table": table,
        "row_count": len(rows),
        "multilang_path_count": len(summary_paths),
        "paths": summary_paths,
    }


def extract_process_ref_flow(pr: dict[str, Any]) -> tuple[str, str]:
    body = pr["json_ordered"]["processDataSet"]
    ref_iid = str(
        (body["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""
    ).strip()
    for ex in as_list((body.get("exchanges") or {}).get("exchange")):
        if isinstance(ex, dict) and str(ex.get("@dataSetInternalID") or "").strip() == ref_iid:
            ref = ex.get("referenceToFlowDataSet") or {}
            return str(ref.get("@refObjectId") or "").strip().lower(), str(ref.get("@version") or "").strip()
    return "", ""


def main() -> int:
    t0 = time.monotonic()
    owner_uid = _common.resolve_owner_user_id()
    zh_dir = _common.resolve_workspace_dir("zh_localization")
    snap_dir = zh_dir / "snapshot"
    ref_dir = zh_dir / "reference"
    prof_dir = zh_dir / "profile"
    prof_dir.mkdir(parents=True, exist_ok=True)

    pool, _ = _common.open_readonly_pool(workers=3, statement_timeout_ms=120_000)
    ro_before = _common.collect_readonly_proof(pool)
    print(f"[P1] Read-only start proof: {json.dumps(ro_before)}", flush=True)

    all_owner_rows: dict[str, list[dict[str, Any]]] = {}
    active_rows: dict[str, list[dict[str, Any]]] = {}
    protected_locks: list[dict[str, Any]] = []
    excluded_locks: list[dict[str, Any]] = []

    for tbl in CAUSAL_TABLES:
        rows = snapshot_owner_table(pool, owner_uid, tbl, snap_dir / f"uslci_{tbl}.jsonl.gz")
        all_owner_rows[tbl] = rows
        act: list[dict[str, Any]] = []
        for r in rows:
            key = (tbl, r["id"], r["version"])
            if r["state_code"] == 100:
                if key not in PROTECTED_ST100_KEYS:
                    raise RuntimeError(f"FAIL-CLOSED: unexpected owner st=100 row {key}")
                protected_locks.append(
                    {
                        "table": tbl,
                        "id": r["id"],
                        "version": r["version"],
                        "state_code": 100,
                        "md5_json_ordered": r["md5_json_ordered"],
                        "modified_at": r["modified_at"],
                    }
                )
            elif r["state_code"] == 0:
                if key in EXCLUDED_LEGACY_KEYS:
                    excluded_locks.append(
                        {
                            "table": tbl,
                            "id": r["id"],
                            "version": r["version"],
                            "state_code": 0,
                            "md5_json_ordered": r["md5_json_ordered"],
                            "modified_at": r["modified_at"],
                        }
                    )
                else:
                    act.append(r)
            else:
                raise RuntimeError(f"FAIL-CLOSED: unexpected state_code={r['state_code']} on {key}")
        if len(act) != EXPECTED_ACTIVE_COUNTS[tbl]:
            raise RuntimeError(
                f"FAIL-CLOSED: active target count drift on {tbl}: got {len(act)}, expected {EXPECTED_ACTIVE_COUNTS[tbl]}"
            )
        active_rows[tbl] = act

    if len(protected_locks) != len(PROTECTED_ST100_KEYS):
        raise RuntimeError(f"FAIL-CLOSED: protected st=100 lock mismatch: {len(protected_locks)}")
    if len(excluded_locks) != len(EXCLUDED_LEGACY_KEYS):
        raise RuntimeError(f"FAIL-CLOSED: excluded legacy lock mismatch: {len(excluded_locks)}")

    # Collect all external references across active rows
    refs_all: set[tuple[str, str, str]] = set()
    for tbl in CAUSAL_TABLES:
        for r in active_rows[tbl]:
            walk_refs(r["json_ordered"], refs_all)
    refs_by_table: dict[str, set[str]] = defaultdict(set)
    for tbl, rid, _ver in refs_all:
        refs_by_table[tbl].add(rid)

    st100_refs = snapshot_referenced_st100(pool, refs_by_table, ref_dir)
    glossary_counts = extract_st100_bilingual_glossary(pool, ref_dir / "tiangong_st100_bilingual_glossary.jsonl.gz")

    # Enumerate referenced st=100 flows lacking zh (MUST remain en-only on process exchanges!)
    active_flow_keys = {(r["id"], r["version"]) for r in active_rows["flows"]}
    st100_flow_by_key = {(r["id"], r["version"]): r for r in st100_refs["flows"]}
    en_only_st100_flows: list[dict[str, Any]] = []
    seen_en_only: set[tuple[str, str]] = set()
    ex_ref_counts = Counter()
    for pr in active_rows["processes"]:
        for ex in as_list((pr["json_ordered"]["processDataSet"].get("exchanges") or {}).get("exchange")):
            ref = ex.get("referenceToFlowDataSet") or {}
            fid = str(ref.get("@refObjectId") or "").strip().lower()
            fver = str(ref.get("@version") or "").strip()
            ex_ref_counts[(fid, fver)] += 1
    for (fid, fver), occ in sorted(ex_ref_counts.items()):
        if (fid, fver) in active_flow_keys:
            continue
        rf = st100_flow_by_key.get((fid, fver))
        if not rf:
            continue
        nm = rf["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
        bn_langs = {lg for lg, txt in iter_lang_entries(nm.get("baseName")) if txt.strip()}
        if "zh" not in bn_langs and (fid, fver) not in seen_en_only:
            seen_en_only.add((fid, fver))
            en_txt = next((txt for lg, txt in iter_lang_entries(nm.get("baseName")) if lg == "en"), "")
            en_only_st100_flows.append(
                {
                    "id": fid,
                    "version": fver,
                    "baseName_en": en_txt,
                    "exchange_occurrences": int(occ),
                }
            )

    # Process -> reference flow pairing
    pairing: list[dict[str, str]] = []
    for pr in active_rows["processes"]:
        rfid, rfver = extract_process_ref_flow(pr)
        pairing.append(
            {
                "proc_id": pr["id"],
                "proc_version": pr["version"],
                "ref_flow_id": rfid,
                "ref_flow_version": rfver,
            }
        )

    ro_after = _common.collect_readonly_proof(pool)
    zero_mut = _common.verify_zero_uslci_mutations(
        pool,
        before_audit_id=ro_before["max_command_audit_log_id"],
        after_audit_id=ro_after["max_command_audit_log_id"],
        owner_uid=owner_uid,
    )
    if zero_mut["status"] != "PASS_ZERO_USLCI_MUTATIONS":
        raise RuntimeError(f"FAIL-CLOSED: {zero_mut}")

    manifest = {
        "schema": "tiangong-foundry.uslci-t4-scope-manifest.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "owner_user_id": owner_uid,
        "readonly_proof_before": ro_before,
        "readonly_proof_after": ro_after,
        "zero_mutation_proof": zero_mut,
        "active_counts": {tbl: len(active_rows[tbl]) for tbl in CAUSAL_TABLES},
        "total_active_targets": sum(len(active_rows[tbl]) for tbl in CAUSAL_TABLES),
        "active_keys": {
            tbl: [{"id": r["id"], "version": r["version"], "md5": r["md5_json_ordered"]} for r in active_rows[tbl]]
            for tbl in CAUSAL_TABLES
        },
        "protected_st100_locks": protected_locks,
        "excluded_legacy_locks": excluded_locks,
        "st100_en_only_referenced_flows": en_only_st100_flows,
        "st100_en_only_referenced_flow_count": len(en_only_st100_flows),
        "st100_en_only_exchange_occurrences": sum(x["exchange_occurrences"] for x in en_only_st100_flows),
        "st100_glossary_counts": glossary_counts,
        "process_flow_pairing_count": len(pairing),
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    _common.write_json_atomic(prof_dir / "active_scope_manifest.json", manifest)
    _common.write_json_atomic(prof_dir / "process_flow_pairing.json", pairing)

    corpus_profile = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "owner_user_id": owner_uid,
        "tables": {tbl: profile_table_multilang(tbl, active_rows[tbl]) for tbl in CAUSAL_TABLES},
    }
    _common.write_json_atomic(prof_dir / "multilingual_corpus_profile.json", corpus_profile)

    print(
        f"\n[P1 PASS] Frozen {manifest['total_active_targets']} active targets ({manifest['active_counts']}), "
        f"locked {len(protected_locks)} st=100 + {len(excluded_locks)} legacy rows, "
        f"identified {len(en_only_st100_flows)} en-only st=100 flows ({manifest['st100_en_only_exchange_occurrences']} exchanges), "
        f"zero_mutations={zero_mut['status']} in {manifest['elapsed_s']}s.",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
