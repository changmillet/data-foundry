#!/usr/bin/env python3
"""P1.2 & P1.3 Hybrid Read-only BAFU + Public-side snapshot exporter.

Strictly read-only (BEGIN TRANSACTION READ ONLY + SHOW transaction_read_only = on,
max 3 remote workers, sslmode=verify-full, TCP keepalive).

Hybrid reuse strategy (approved plan):
1. Fetch live metadata for ALL BAFU rows across all 6 dataset tables WITHOUT downloading
   json_ordered payloads (includes modified_at, rule_verification, derivative flags,
   octet_length(json_ordered::text), md5(json_ordered::text)), plus all post-T_snap
   command_audit_log target UUIDs.
2. Determine conservative T_snap from the local 2026-07-25 owner-census capture receipt
   / HTTP ledger (earliest dispatched_at_utc, fallback 2026-07-25T00:00:00Z).
   A row in processes/flows/sources is eligible for local 07-25 payload reuse ONLY when:
     (a) (id, version) exists in local 07-25 snapshot with matching state_code;
     (b) live modified_at <= T_snap;
     (c) zero post-T_snap private.command_audit_log entries touch that target_id.
3. Hard 30+30 Reuse Verification Gate:
   Sample 30 reusable processes (25 random + 5 largest) and 30 reusable flows, download
   their live json_ordered, assert parsed dict equality (==) against local 07-25 JSONL,
   and save reuse_verification.json. If ANY mismatch occurs, abort reuse and switch to
   full live download (exiting with code 42 if full live download > 400 MB).
4. Incremental Byte-Budgeted Download (<= 1.5 MB uncompressed per chunk, 3 workers,
   statement_timeout=300s, resumable checkpoints). Guard: if total uncompressed download
   exceeds 400 MB, exit with code 42 for re-plan. On single-chunk timeout, halve byte
   budget and retry at most twice (exit code 43 if still failing).
5. Stream-merge reused + live-downloaded rows in deterministic (id, version) order into
   snapshot/bafu_<table>.jsonl.gz with explicit payload_origin tagging.
6. Run P1.3 public-side SQL-pushdown extractions (referenced non-BAFU datasets,
   public st=100 FP/UG, canonical st=100 EF pool, lightweight st=100 process QRef index,
   lciamethods metadata, and SQL-filtered st=100 LCIA CFs for BAFU-referenced EFs).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _db import (  # noqa: E402
    BAFU_USER_ID,
    DATASET_TABLES,
    collect_readonly_proof,
    open_readonly_pool,
    resolve_workspace_dir,
    write_json_atomic,
)

OWNER_CENSUS_0725_DIR = Path(
    os.environ.get(
        "BAFU_OWNER_CENSUS_0725_DIR",
        str(
            SCRIPT_DIR.parents[2]
            / ".worktrees/data-foundry-topology-runtime/"
            ".foundry/workspaces/bafu-topology-fast-track-v1-20260724T120645Z/"
            "final-readback-r1/owner-census"
        ),
    )
)
LOCAL_0725_FILES: dict[str, Path] = {
    "processes": OWNER_CENSUS_0725_DIR / "owner-processes.jsonl",
    "flows": OWNER_CENSUS_0725_DIR / "owner-flows.jsonl",
    "sources": OWNER_CENSUS_0725_DIR / "owner-sources.jsonl",
}

MAX_DOWNLOAD_BUDGET_BYTES = 400 * 1024 * 1024  # 400 MB guard -> exit 42
DEFAULT_CHUNK_BYTE_BUDGET = 1_500_000  # 1.5 MB uncompressed JSON per chunk
MAX_ROWS_PER_CHUNK_PROC = 50
MAX_ROWS_PER_CHUNK_OTHER = 150
META_CHUNK = 500
REF_CHUNK = 200
EST_WAN_BYTES_PER_SEC = 85_000  # ~85 KB/s measured across 3 connections

EXIT_REPLAN_SIZE_GUARD = 42
EXIT_REPLAN_TIMEOUT_TWICE = 43


def ensure_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def parse_ts_utc(raw: str | None) -> datetime:
    if not raw:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Postgres text format like "2026-07-24 23:12:34.123456+00"
    if len(s) >= 3 and (s[-3] in ("+", "-")) and s[-2:].isdigit() and ":" not in s[-3:]:
        s = s + ":00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_t_snap() -> tuple[datetime, dict[str, Any]]:
    """Determine conservative T_snap from 07-25 owner-census capture ledger/receipt."""
    receipt_path = OWNER_CENSUS_0725_DIR / "fresh-owner-capture-receipt.json"
    ledger_path = OWNER_CENSUS_0725_DIR / "owner-http-ledger.jsonl"
    fallback_iso = "2026-07-25T00:00:00+00:00"
    info: dict[str, Any] = {
        "receipt_path": str(receipt_path),
        "ledger_path": str(ledger_path),
        "fallback_iso": fallback_iso,
    }
    dispatched_ts: list[datetime] = []
    if ledger_path.is_file():
        with ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("dispatched_at_utc"):
                    dispatched_ts.append(parse_ts_utc(obj["dispatched_at_utc"]))
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        info["receipt_captured_at_utc"] = receipt.get("captured_at_utc")
        info["receipt_status"] = receipt.get("status")
        info["receipt_counts"] = receipt.get("counts")
    if dispatched_ts:
        earliest = min(dispatched_ts)
        info["earliest_http_dispatched_at_utc"] = earliest.isoformat()
        info["t_snap_source"] = "owner-http-ledger.jsonl:min(dispatched_at_utc)"
        info["t_snap_utc"] = earliest.isoformat()
        return earliest, info
    if info.get("receipt_captured_at_utc"):
        dt = parse_ts_utc(info["receipt_captured_at_utc"])
        info["t_snap_source"] = "fresh-owner-capture-receipt.json:captured_at_utc"
        info["t_snap_utc"] = dt.isoformat()
        return dt, info
    dt = parse_ts_utc(fallback_iso)
    info["t_snap_source"] = "fallback"
    info["t_snap_utc"] = dt.isoformat()
    return dt, info


def fetch_live_metadata(
    pool: Any,
    *,
    table: str,
    include_derivatives: bool,
    cache_path: Path,
) -> list[dict[str, Any]]:
    """Fetch live row metadata + uncompressed json_ordered byte size + md5 without downloading payloads."""
    if cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(cached, list) and cached:
            print(f"[Meta] {table}: loaded {len(cached)} cached metadata rows", flush=True)
            return cached

    raw_keys = pool.query(
        f"""
        SELECT id::text, version
        FROM public.{table}
        WHERE user_id = %s::uuid
        ORDER BY id, version
        """,
        (BAFU_USER_ID,),
    )
    key_pairs = [(str(r[0]), str(r[1])) for r in raw_keys]
    if not key_pairs:
        write_json_atomic(cache_path, [])
        return []

    deriv_cols = (
        """
        (t.extracted_md IS NOT NULL AND btrim(t.extracted_md) <> '') AS has_extracted_md,
        (t.embedding_ft IS NOT NULL) AS has_embedding_ft,
        t.embedding_ft_at::text AS embedding_ft_at,
        """
        if include_derivatives
        else """
        NULL::boolean AS has_extracted_md,
        NULL::boolean AS has_embedding_ft,
        NULL::text AS embedding_ft_at,
        """
    )
    sql = f"""
    SELECT
        t.id::text,
        btrim(t.version::text),
        t.state_code,
        t.user_id::text,
        t.created_at::text,
        t.modified_at::text,
        t.rule_verification,
        {deriv_cols}
        COALESCE(octet_length(t.json_ordered::text), 0)::bigint AS json_bytes,
        md5(t.json_ordered::text) AS md5_json_ordered
    FROM public.{table} t
    INNER JOIN unnest(%s::uuid[], %s::varchar[]) AS req(id, version)
        ON t.id = req.id AND t.version = req.version
    ORDER BY t.id, t.version
    """

    batches = chunked(key_pairs, META_CHUNK)
    results: list[dict[str, Any]] = []

    def _run_batch(pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        rows = pool.query(sql, ([p[0] for p in pairs], [p[1] for p in pairs]))
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": str(r[0]).lower(),
                    "version": str(r[1]).strip(),
                    "state_code": int(r[2]) if r[2] is not None else None,
                    "user_id": str(r[3]).lower() if r[3] is not None else None,
                    "created_at": r[4],
                    "modified_at": r[5],
                    "rule_verification": r[6],
                    "has_extracted_md": r[7],
                    "has_embedding_ft": r[8],
                    "embedding_ft_at": r[9],
                    "json_bytes": int(r[10]),
                    "md5_json_ordered": r[11],
                }
            )
        return out

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_run_batch, b) for b in batches]
        for fut in as_completed(futs):
            results.extend(fut.result())

    results.sort(key=lambda x: (x["id"], x["version"]))
    write_json_atomic(cache_path, results)
    total_mb = sum(r["json_bytes"] for r in results) / (1024 * 1024)
    print(
        f"[Meta] {table}: {len(results)} rows ({total_mb:.2f} MB total uncompressed) "
        f"fetched in {time.monotonic() - t0:.1f}s",
        flush=True,
    )
    return results


def fetch_post_tsnap_audited_ids(
    pool: Any,
    t_snap: datetime,
) -> dict[str, set[str]]:
    """Query all BAFU target IDs touched by any command_audit_log entry at/after T_snap."""
    out: dict[str, set[str]] = {}
    ts_iso = t_snap.isoformat()
    for tbl in DATASET_TABLES:
        rows = pool.query(
            f"""
            SELECT DISTINCT a.target_id::text
            FROM private.command_audit_log a
            JOIN public.{tbl} t ON a.target_id = t.id
            WHERE t.user_id = %s::uuid
              AND a.created_at >= %s::timestamptz
            """,
            (BAFU_USER_ID, ts_iso),
        )
        out[tbl] = {str(r[0]).lower() for r in rows if r[0]}
    print(
        "[Audit] post-T_snap audited BAFU IDs: "
        + ", ".join(f"{k}={len(v)}" for k, v in out.items()),
        flush=True,
    )
    return out


def index_local_0725_keys(path: Path) -> dict[tuple[str, str], int]:
    """Scan local 07-25 JSONL to map (id, version) -> state_code without keeping payloads in RAM."""
    idx: dict[tuple[str, str], int] = {}
    if not path.is_file():
        return idx
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            uid = str(obj.get("id") or "").strip().lower()
            ver = str(obj.get("version") or "").strip()
            st = int(obj["state_code"]) if obj.get("state_code") is not None else -1
            if uid and ver:
                idx[(uid, ver)] = st
    return idx


def load_local_0725_payloads(
    path: Path, needed_keys: set[tuple[str, str]]
) -> dict[tuple[str, str], Any]:
    """Load json_ordered from local 07-25 JSONL for a targeted key set."""
    out: dict[tuple[str, str], Any] = {}
    if not needed_keys or not path.is_file():
        return out
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            key = (str(obj.get("id") or "").strip().lower(), str(obj.get("version") or "").strip())
            if key in needed_keys:
                out[key] = obj.get("json_ordered")
                if len(out) == len(needed_keys):
                    break
    return out


def build_byte_budget_chunks(
    rows: list[dict[str, Any]],
    *,
    byte_budget: int,
    max_rows: int,
) -> list[list[dict[str, Any]]]:
    """Pack rows into chunks each <= byte_budget uncompressed bytes and <= max_rows.

    Sorts descending by json_bytes (First-Fit Decreasing) so heavy rows run first
    and chunk byte utilization stays tight and predictable.
    """
    ordered = sorted(rows, key=lambda r: (-int(r["json_bytes"]), r["id"], r["version"]))
    chunks: list[list[dict[str, Any]]] = []
    chunk_bytes: list[int] = []
    for row in ordered:
        sz = max(int(row["json_bytes"]), 1)
        if sz >= byte_budget:
            chunks.append([row])
            chunk_bytes.append(sz)
            continue
        placed = False
        for i, cur_b in enumerate(chunk_bytes):
            if cur_b + sz <= byte_budget and len(chunks[i]) < max_rows:
                chunks[i].append(row)
                chunk_bytes[i] = cur_b + sz
                placed = True
                break
        if not placed:
            chunks.append([row])
            chunk_bytes.append(sz)
    # Sort chunks descending by total byte size so heaviest run first
    paired = sorted(zip(chunk_bytes, chunks), key=lambda x: -x[0])
    return [c for _, c in paired]


def _is_timeout_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        tok in msg
        for tok in (
            "timeout",
            "querycanceled",
            "statement timeout",
            "canceling statement",
            "timed out",
        )
    )


def fetch_payloads_live_with_halving(
    pool: Any,
    *,
    table: str,
    rows: list[dict[str, Any]],
    halving_depth: int = 0,
) -> dict[tuple[str, str], Any]:
    """Fetch json_ordered for a chunk of rows; on timeout, halve and retry up to 2 times."""
    if not rows:
        return {}
    ids = [r["id"] for r in rows]
    vers = [r["version"] for r in rows]
    sql = f"""
    SELECT t.id::text, btrim(t.version::text), t.json_ordered::text
    FROM public.{table} t
    INNER JOIN unnest(%s::uuid[], %s::varchar[]) AS req(id, version)
        ON t.id = req.id AND t.version = req.version
    ORDER BY t.id, t.version
    """
    try:
        db_rows = pool.query(sql, (ids, vers))
        return {
            (str(r[0]).lower(), str(r[1]).strip()): (
                json.loads(r[2]) if isinstance(r[2], str) else r[2]
            )
            for r in db_rows
        }
    except Exception as exc:
        if _is_timeout_error(exc) and halving_depth < 2 and len(rows) > 1:
            mid = len(rows) // 2
            print(
                f"[{table}] TIMEOUT on chunk of {len(rows)} rows "
                f"({sum(r['json_bytes'] for r in rows) / 1024:.0f} KB); "
                f"halving retry #{halving_depth + 1} -> ({mid}, {len(rows) - mid})",
                flush=True,
            )
            left = fetch_payloads_live_with_halving(
                pool, table=table, rows=rows[:mid], halving_depth=halving_depth + 1
            )
            right = fetch_payloads_live_with_halving(
                pool, table=table, rows=rows[mid:], halving_depth=halving_depth + 1
            )
            left.update(right)
            return left
        if _is_timeout_error(exc):
            raise TimeoutError(
                f"Chunk timed out after {halving_depth} halvings "
                f"(table={table}, rows={len(rows)}, bytes={sum(r['json_bytes'] for r in rows)}): {exc}"
            ) from exc
        raise


def verify_reuse_gate(
    pool: Any,
    reusable_by_table: dict[str, list[dict[str, Any]]],
    out_path: Path,
) -> tuple[bool, dict[str, Any]]:
    """Verify 30 reusable processes (25 random + 5 largest) + 30 reusable flows against live DB."""
    rng = random.Random(20261204)
    sample_plan: dict[str, list[dict[str, Any]]] = {}

    procs = list(reusable_by_table.get("processes", []))
    if procs:
        by_size = sorted(procs, key=lambda r: (-int(r["json_bytes"]), r["id"], r["version"]))
        largest5 = by_size[: min(5, len(by_size))]
        largest_keys = {(r["id"], r["version"]) for r in largest5}
        rem = [r for r in procs if (r["id"], r["version"]) not in largest_keys]
        rand25 = rng.sample(rem, min(25, len(rem)))
        sample_plan["processes"] = largest5 + rand25
    else:
        sample_plan["processes"] = []

    flows = list(reusable_by_table.get("flows", []))
    sample_plan["flows"] = rng.sample(flows, min(30, len(flows))) if flows else []

    details: dict[str, list[dict[str, Any]]] = {"processes": [], "flows": []}
    mismatches: list[dict[str, Any]] = []

    for tbl in ("processes", "flows"):
        chosen = sample_plan[tbl]
        if not chosen:
            continue
        needed = {(r["id"], r["version"]) for r in chosen}
        local_map = load_local_0725_payloads(LOCAL_0725_FILES[tbl], needed)
        # Fetch live in gentle <= 1.2 MB chunks
        chunks = build_byte_budget_chunks(chosen, byte_budget=1_200_000, max_rows=20)
        live_map: dict[tuple[str, str], Any] = {}
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [
                ex.submit(fetch_payloads_live_with_halving, pool, table=tbl, rows=ch)
                for ch in chunks
            ]
            for fut in as_completed(futs):
                live_map.update(fut.result())
        print(
            f"[VerifyReuse] {tbl}: fetched {len(live_map)}/{len(chosen)} live samples "
            f"in {time.monotonic() - t0:.1f}s",
            flush=True,
        )
        for row in chosen:
            key = (row["id"], row["version"])
            in_local = key in local_map
            in_live = key in live_map
            eq = in_local and in_live and (live_map[key] == local_map[key])
            rec = {
                "id": row["id"],
                "version": row["version"],
                "modified_at": row["modified_at"],
                "json_bytes": row["json_bytes"],
                "in_local": in_local,
                "in_live": in_live,
                "equal": eq,
            }
            details[tbl].append(rec)
            if not eq:
                mismatches.append({"table": tbl, **rec})

    passed = len(mismatches) == 0
    report = {
        "schema_version": "bafu.fusion_reuse_verification.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "passed": passed,
        "processes_checked": len(details["processes"]),
        "flows_checked": len(details["flows"]),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "samples": details,
    }
    write_json_atomic(out_path, report)
    print(
        f"[VerifyReuse] RESULT: passed={passed} "
        f"(processes={len(details['processes'])}, flows={len(details['flows'])}, "
        f"mismatches={len(mismatches)})",
        flush=True,
    )
    return passed, report


def load_done_set(ckpt_path: Path) -> set[str]:
    if not ckpt_path.is_file():
        return set()
    return {
        ln.strip()
        for ln in ckpt_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }


def append_done(ckpt_path: Path, cid: str) -> None:
    ckpt_path.parent.mkdir(parents=True, exist_ok=True)
    with ckpt_path.open("a", encoding="utf-8") as fh:
        fh.write(cid + "\n")
        fh.flush()


def download_incremental_table(
    pool: Any,
    *,
    table: str,
    rows_to_download: list[dict[str, Any]],
    chunks_dir: Path,
    ckpt_path: Path,
) -> dict[str, Any]:
    """Download non-reused rows using byte-budgeted chunks <= 1.5 MB with resumable checkpoints."""
    chunks_dir.mkdir(parents=True, exist_ok=True)
    max_rows = MAX_ROWS_PER_CHUNK_PROC if table == "processes" else MAX_ROWS_PER_CHUNK_OTHER
    chunks = build_byte_budget_chunks(
        rows_to_download,
        byte_budget=DEFAULT_CHUNK_BYTE_BUDGET,
        max_rows=max_rows,
    )
    done = load_done_set(ckpt_path)

    # Save chunk plan so resume is deterministic
    plan_file = chunks_dir / "_chunk_plan.json"
    if plan_file.is_file():
        old_plan = json.loads(plan_file.read_text(encoding="utf-8"))
        expected_ids = {(r["id"], r["version"]) for r in rows_to_download}
        old_ids = {
            (r["id"], r["version"])
            for ch in old_plan.get("chunks", [])
            for r in ch["rows"]
        }
        if old_ids == expected_ids:
            work_chunks = [(ch["chunk_id"], ch["rows"]) for ch in old_plan["chunks"]]
        else:
            work_chunks = [(f"c_{i:04d}", ch) for i, ch in enumerate(chunks)]
            done = set()
            if ckpt_path.is_file():
                ckpt_path.unlink()
            write_json_atomic(
                plan_file,
                {"chunks": [{"chunk_id": cid, "rows": ch} for cid, ch in work_chunks]},
            )
    else:
        work_chunks = [(f"c_{i:04d}", ch) for i, ch in enumerate(chunks)]
        write_json_atomic(
            plan_file,
            {"chunks": [{"chunk_id": cid, "rows": ch} for cid, ch in work_chunks]},
        )

    def _run_chunk(cid: str, ch_rows: list[dict[str, Any]]) -> tuple[str, int, int, float]:
        cf = chunks_dir / f"{cid}.jsonl.gz"
        ch_bytes = sum(int(r["json_bytes"]) for r in ch_rows)
        if cid in done and cf.is_file():
            return cid, len(ch_rows), ch_bytes, 0.0
        t0 = time.monotonic()
        payloads = fetch_payloads_live_with_halving(pool, table=table, rows=ch_rows)
        if len(payloads) != len(ch_rows):
            raise RuntimeError(
                f"[{table}] chunk {cid} returned {len(payloads)}/{len(ch_rows)} rows"
            )
        tmp = cf.with_suffix(".gz.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as gz:
            for meta in ch_rows:
                key = (meta["id"], meta["version"])
                rec = {
                    "id": meta["id"],
                    "version": meta["version"],
                    "state_code": meta["state_code"],
                    "user_id": meta["user_id"],
                    "created_at": meta["created_at"],
                    "modified_at": meta["modified_at"],
                    "rule_verification": meta["rule_verification"],
                    "md5_json_ordered": meta["md5_json_ordered"],
                    "has_extracted_md": meta["has_extracted_md"],
                    "has_embedding_ft": meta["has_embedding_ft"],
                    "embedding_ft_at": meta["embedding_ft_at"],
                    "payload_origin": "live_download",
                    "json_ordered": payloads[key],
                }
                gz.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        tmp.replace(cf)
        append_done(ckpt_path, cid)
        return cid, len(ch_rows), ch_bytes, round(time.monotonic() - t0, 2)

    t_tbl = time.monotonic()
    downloaded_bytes = 0
    if work_chunks:
        # Run chunk #0 synchronously first as worst-case micro-benchmark
        cid0, cnt0, b0, sec0 = _run_chunk(*work_chunks[0])
        downloaded_bytes += b0
        print(
            f"[Download:{table}] chunk {cid0} (heaviest): {cnt0} rows, "
            f"{b0 / 1024:.0f} KB in {sec0}s (total chunks={len(work_chunks)})",
            flush=True,
        )
        rest = work_chunks[1:]
        if rest:
            completed = 1
            with ThreadPoolExecutor(max_workers=3) as ex:
                futs = {ex.submit(_run_chunk, cid, ch): cid for cid, ch in rest}
                for fut in as_completed(futs):
                    cid, cnt, cb, sec = fut.result()
                    downloaded_bytes += cb
                    completed += 1
                    if completed % 10 == 0 or completed == len(work_chunks):
                        elapsed = time.monotonic() - t_tbl
                        kbps = (downloaded_bytes / 1024) / max(elapsed, 0.1)
                        print(
                            f"[Download:{table}] {completed}/{len(work_chunks)} chunks "
                            f"({downloaded_bytes / (1024 * 1024):.1f} MB, avg {kbps:.1f} KB/s, "
                            f"last={cid} {cnt}r/{cb / 1024:.0f}KB in {sec}s)",
                            flush=True,
                        )

    return {
        "chunks": len(work_chunks),
        "chunk_ids": [cid for cid, _ in work_chunks],
        "rows_downloaded": len(rows_to_download),
        "uncompressed_bytes": sum(int(r["json_bytes"]) for r in rows_to_download),
        "elapsed_seconds": round(time.monotonic() - t_tbl, 2),
    }


def merge_table_snapshot(
    *,
    table: str,
    all_meta: list[dict[str, Any]],
    reusable_keys: set[tuple[str, str]],
    chunks_dir: Path,
    chunk_ids: list[str],
    out_gz: Path,
) -> dict[str, Any]:
    """Stream-merge reused 07-25 payloads + live-downloaded chunks into snapshot/bafu_<table>.jsonl.gz."""
    meta_by_key = {(m["id"], m["version"]): m for m in all_meta}

    # Build temporary file of reused rows (streaming from local 07-25 JSONL)
    reused_written: set[tuple[str, str]] = set()
    live_written: set[tuple[str, str]] = set()
    tmp_out = out_gz.with_suffix(".gz.tmp")

    with gzip.open(tmp_out, "wt", encoding="utf-8", compresslevel=3) as out_fh:
        # 1. Stream reused rows from local 07-25 file
        if reusable_keys:
            local_path = LOCAL_0725_FILES[table]
            with local_path.open("r", encoding="utf-8") as lfh:
                for line in lfh:
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    key = (
                        str(obj.get("id") or "").strip().lower(),
                        str(obj.get("version") or "").strip(),
                    )
                    if key not in reusable_keys or key in reused_written:
                        continue
                    meta = meta_by_key[key]
                    rec = {
                        "id": meta["id"],
                        "version": meta["version"],
                        "state_code": meta["state_code"],
                        "user_id": meta["user_id"],
                        "created_at": meta["created_at"],
                        "modified_at": meta["modified_at"],
                        "rule_verification": meta["rule_verification"],
                        "md5_json_ordered": meta["md5_json_ordered"],
                        "has_extracted_md": meta["has_extracted_md"],
                        "has_embedding_ft": meta["has_embedding_ft"],
                        "embedding_ft_at": meta["embedding_ft_at"],
                        "payload_origin": "reused_0725_snapshot",
                        "json_ordered": obj.get("json_ordered"),
                    }
                    out_fh.write(
                        json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
                    )
                    reused_written.add(key)

        if len(reused_written) != len(reusable_keys):
            raise RuntimeError(
                f"[{table}] reused row count mismatch: wrote {len(reused_written)}/{len(reusable_keys)}"
            )

        # 2. Stream live-downloaded chunks
        for cid in chunk_ids:
            cf = chunks_dir / f"{cid}.jsonl.gz"
            with gzip.open(cf, "rt", encoding="utf-8") as cfh:
                for line in cfh:
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    key = (rec["id"].lower(), str(rec["version"]).strip())
                    if key in reused_written or key in live_written:
                        raise RuntimeError(f"[{table}] duplicate key during merge: {key}")
                    out_fh.write(line if line.endswith("\n") else line + "\n")
                    live_written.add(key)

    total_written = len(reused_written) + len(live_written)
    if total_written != len(all_meta):
        raise RuntimeError(
            f"[{table}] merged row count mismatch: {total_written} != expected {len(all_meta)}"
        )
    tmp_out.replace(out_gz)

    return {
        "table": table,
        "expected_rows": len(all_meta),
        "merged_rows": total_written,
        "reused_0725_rows": len(reused_written),
        "live_downloaded_rows": len(live_written),
        "output_file": str(out_gz),
        "output_bytes": out_gz.stat().st_size,
        "output_sha256": sha256_file(out_gz),
    }


def collect_bafu_references(snap_dir: Path) -> dict[str, set[str]]:
    """Stream BAFU snapshot files to collect all referenced UUIDs by target table."""
    refs: dict[str, set[str]] = {
        "flows": set(),
        "flowproperties": set(),
        "unitgroups": set(),
        "sources": set(),
        "contacts": set(),
        "processes": set(),
    }

    def add_ref(node: Any) -> None:
        if not isinstance(node, dict):
            return
        oid = str(node.get("@refObjectId") or "").strip().lower()
        if not oid:
            return
        rtype = str(node.get("@type") or "").strip().lower()
        tbl = {
            "flow data set": "flows",
            "flow property data set": "flowproperties",
            "unit group data set": "unitgroups",
            "source data set": "sources",
            "contact data set": "contacts",
            "process data set": "processes",
        }.get(rtype)
        if tbl in refs:
            refs[tbl].add(oid)

    def walk_refs(obj: Any) -> None:
        if isinstance(obj, dict):
            if "@refObjectId" in obj:
                add_ref(obj)
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    walk_refs(v)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (dict, list)):
                    walk_refs(item)

    for tbl in DATASET_TABLES:
        p = snap_dir / f"bafu_{tbl}.jsonl.gz"
        if not p.is_file():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                walk_refs(rec.get("json_ordered"))

    return refs


def export_referenced_non_bafu(
    pool: Any,
    *,
    table: str,
    ref_ids: list[str],
    out_gz: Path,
    has_derivatives: bool = True,
) -> dict[str, Any]:
    if not ref_ids:
        with gzip.open(out_gz, "wt", encoding="utf-8"):
            pass
        return {
            "table": table,
            "requested_uuids": 0,
            "fetched_rows": 0,
            "output_file": str(out_gz),
            "output_bytes": out_gz.stat().st_size,
            "output_sha256": sha256_file(out_gz),
        }

    deriv = (
        "(t.extracted_md IS NOT NULL AND btrim(t.extracted_md) <> '') AS has_extracted_md, "
        "(t.embedding_ft IS NOT NULL) AS has_embedding_ft,"
        if has_derivatives
        else "NULL::boolean AS has_extracted_md, NULL::boolean AS has_embedding_ft,"
    )
    sql = f"""
    SELECT
        t.id::text,
        btrim(t.version::text),
        t.state_code,
        t.user_id::text,
        t.modified_at::text,
        t.rule_verification,
        md5(t.json_ordered::text) AS md5_json_ordered,
        {deriv}
        t.json_ordered::text
    FROM public.{table} t
    WHERE t.id = ANY(%s::uuid[])
      AND t.user_id IS DISTINCT FROM %s::uuid
    ORDER BY t.id, t.version
    """
    batches = chunked(sorted(ref_ids), REF_CHUNK)

    def _run_batch(batch: list[str]) -> list[str]:
        rows = pool.query(sql, (batch, BAFU_USER_ID))
        lines: list[str] = []
        for r in rows:
            rec = {
                "id": str(r[0]).lower(),
                "version": str(r[1]).strip(),
                "state_code": int(r[2]) if r[2] is not None else None,
                "user_id": str(r[3]).lower() if r[3] is not None else None,
                "modified_at": r[4],
                "rule_verification": r[5],
                "md5_json_ordered": r[6],
                "has_extracted_md": r[7],
                "has_embedding_ft": r[8],
                "json_ordered": json.loads(r[9]) if isinstance(r[9], str) else r[9],
            }
            lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        return lines

    total = 0
    tmp = out_gz.with_suffix(".gz.tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as gz:
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(_run_batch, b) for b in batches]
            for fut in as_completed(futs):
                for ln in fut.result():
                    gz.write(ln)
                    total += 1
    tmp.replace(out_gz)
    return {
        "table": table,
        "requested_uuids": len(ref_ids),
        "fetched_rows": total,
        "output_file": str(out_gz),
        "output_bytes": out_gz.stat().st_size,
        "output_sha256": sha256_file(out_gz),
    }


def main() -> int:
    t_start = time.monotonic()
    ws_dir = resolve_workspace_dir()
    snap_dir = ws_dir / "snapshot"
    hybrid_dir = snap_dir / "_chunks_hybrid"
    snap_dir.mkdir(parents=True, exist_ok=True)
    hybrid_dir.mkdir(parents=True, exist_ok=True)

    p1_cat_path = ws_dir / "p1_catalog_check.json"
    dataset_cols: dict[str, set[str]] = {}
    if p1_cat_path.is_file():
        cat = json.loads(p1_cat_path.read_text(encoding="utf-8"))
        for tbl, cols in cat.get("dataset_columns", {}).items():
            dataset_cols[tbl] = set(cols)

    t_snap, t_snap_info = resolve_t_snap()
    print(f"[P1.2-Hybrid] T_snap = {t_snap.isoformat()} ({t_snap_info['t_snap_source']})", flush=True)

    pool, _ = open_readonly_pool(workers=3, statement_timeout_ms=300_000, max_retries=5)
    with pool:
        proof_before = collect_readonly_proof(pool)
        print(f"[P1.2-Hybrid] RO proof before: {proof_before}", flush=True)

        # Step A: Live metadata for all 6 tables + post-T_snap audited IDs
        live_meta: dict[str, list[dict[str, Any]]] = {}
        for tbl in DATASET_TABLES:
            has_deriv = (
                "extracted_md" in dataset_cols.get(tbl, {"extracted_md", "embedding_ft"})
                and "embedding_ft" in dataset_cols.get(tbl, {"extracted_md", "embedding_ft"})
            )
            live_meta[tbl] = fetch_live_metadata(
                pool,
                table=tbl,
                include_derivatives=has_deriv,
                cache_path=hybrid_dir / f"live_meta_{tbl}.json",
            )

        audited_after_tsnap = fetch_post_tsnap_audited_ids(pool, t_snap)

        # Step B: Determine reuse eligibility per table
        local_keys: dict[str, dict[tuple[str, str], int]] = {}
        for tbl, lpath in LOCAL_0725_FILES.items():
            local_keys[tbl] = index_local_0725_keys(lpath)
            print(f"[Local0725] {tbl}: {len(local_keys[tbl])} keys in {lpath.name}", flush=True)

        reusable_by_table: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in DATASET_TABLES}
        download_by_table: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in DATASET_TABLES}
        reuse_stats: dict[str, Any] = {}

        for tbl in DATASET_TABLES:
            lmap = local_keys.get(tbl, {})
            aud = audited_after_tsnap.get(tbl, set())
            for row in live_meta[tbl]:
                key = (row["id"], row["version"])
                mod_dt = parse_ts_utc(row["modified_at"])
                can_reuse = (
                    tbl in LOCAL_0725_FILES
                    and key in lmap
                    and lmap[key] == row["state_code"]
                    and mod_dt <= t_snap
                    and row["id"] not in aud
                )
                if can_reuse:
                    reusable_by_table[tbl].append(row)
                else:
                    download_by_table[tbl].append(row)

            re_bytes = sum(int(r["json_bytes"]) for r in reusable_by_table[tbl])
            dl_bytes = sum(int(r["json_bytes"]) for r in download_by_table[tbl])
            reuse_stats[tbl] = {
                "total_rows": len(live_meta[tbl]),
                "reusable_rows": len(reusable_by_table[tbl]),
                "reusable_mb": round(re_bytes / (1024 * 1024), 2),
                "download_rows": len(download_by_table[tbl]),
                "download_mb": round(dl_bytes / (1024 * 1024), 2),
            }
            print(
                f"[Plan:{tbl}] total={len(live_meta[tbl])}, "
                f"reuse={len(reusable_by_table[tbl])} ({re_bytes / (1024 * 1024):.2f} MB), "
                f"download={len(download_by_table[tbl])} ({dl_bytes / (1024 * 1024):.2f} MB)",
                flush=True,
            )

        # Step C: Hard 30+30 Reuse Verification Gate
        reuse_verified, verify_report = verify_reuse_gate(
            pool, reusable_by_table, ws_dir / "reuse_verification.json"
        )
        if not reuse_verified:
            print(
                "[VerifyReuse] MISMATCH DETECTED — aborting reuse and evaluating full download!",
                flush=True,
            )
            full_bytes = sum(
                int(r["json_bytes"]) for rows in live_meta.values() for r in rows
            )
            if full_bytes > MAX_DOWNLOAD_BUDGET_BYTES:
                diag = {
                    "status": "REPLAN_REQUIRED_REUSE_MISMATCH_AND_OVER_400MB",
                    "full_download_bytes": full_bytes,
                    "full_download_mb": round(full_bytes / (1024 * 1024), 2),
                    "guard_mb": MAX_DOWNLOAD_BUDGET_BYTES / (1024 * 1024),
                    "reuse_verification_file": str(ws_dir / "reuse_verification.json"),
                }
                write_json_atomic(ws_dir / "p1_replan_trigger.json", diag)
                print(json.dumps(diag, indent=2), flush=True)
                return EXIT_REPLAN_SIZE_GUARD
            for tbl in DATASET_TABLES:
                reusable_by_table[tbl] = []
                download_by_table[tbl] = list(live_meta[tbl])

        # Step D: Total download byte budget check (400 MB guard) & ETA
        total_dl_bytes = sum(
            int(r["json_bytes"]) for rows in download_by_table.values() for r in rows
        )
        total_dl_mb = total_dl_bytes / (1024 * 1024)
        est_minutes = (total_dl_bytes / EST_WAN_BYTES_PER_SEC) / 60.0
        print(
            f"[P1.2-Hybrid] Incremental download total: {total_dl_mb:.2f} MB uncompressed "
            f"(estimated ~{est_minutes:.1f} min at {EST_WAN_BYTES_PER_SEC / 1024:.0f} KB/s across 3 conns)",
            flush=True,
        )
        if total_dl_bytes > MAX_DOWNLOAD_BUDGET_BYTES:
            diag = {
                "status": "REPLAN_REQUIRED_OVER_400MB",
                "total_download_bytes": total_dl_bytes,
                "total_download_mb": round(total_dl_mb, 2),
                "guard_mb": MAX_DOWNLOAD_BUDGET_BYTES / (1024 * 1024),
                "reuse_stats": reuse_stats,
            }
            write_json_atomic(ws_dir / "p1_replan_trigger.json", diag)
            print(json.dumps(diag, indent=2), flush=True)
            return EXIT_REPLAN_SIZE_GUARD

        # Step D+E: Download incremental chunks & merge into snapshot/bafu_<table>.jsonl.gz
        bafu_exports: dict[str, Any] = {}
        try:
            for tbl in DATASET_TABLES:
                dl_res = download_incremental_table(
                    pool,
                    table=tbl,
                    rows_to_download=download_by_table[tbl],
                    chunks_dir=hybrid_dir / tbl,
                    ckpt_path=hybrid_dir / f"{tbl}.done",
                )
                reusable_keys = {(r["id"], r["version"]) for r in reusable_by_table[tbl]}
                merge_res = merge_table_snapshot(
                    table=tbl,
                    all_meta=live_meta[tbl],
                    reusable_keys=reusable_keys,
                    chunks_dir=hybrid_dir / tbl,
                    chunk_ids=dl_res["chunk_ids"],
                    out_gz=snap_dir / f"bafu_{tbl}.jsonl.gz",
                )
                merge_res["download_detail"] = {
                    k: v for k, v in dl_res.items() if k != "chunk_ids"
                }
                bafu_exports[tbl] = merge_res
                print(
                    f"[Merge:{tbl}] {merge_res['merged_rows']}/{merge_res['expected_rows']} rows "
                    f"(reused={merge_res['reused_0725_rows']}, live={merge_res['live_downloaded_rows']}, "
                    f"gz={merge_res['output_bytes']:,}B)",
                    flush=True,
                )
        except TimeoutError as exc:
            diag = {
                "status": "REPLAN_REQUIRED_CHUNK_TIMEOUT_TWICE",
                "error": str(exc),
            }
            write_json_atomic(ws_dir / "p1_replan_trigger.json", diag)
            print(json.dumps(diag, indent=2), flush=True)
            return EXIT_REPLAN_TIMEOUT_TWICE

        # Step F: P1.3 Public-side SQL pushdown extractions
        print("[P1.3] scanning BAFU snapshot for outgoing references...", flush=True)
        refs = collect_bafu_references(snap_dir)
        print(
            "[P1.3] distinct referenced UUIDs: "
            + ", ".join(f"{k}={len(v)}" for k, v in refs.items()),
            flush=True,
        )

        public_ref_exports: dict[str, Any] = {}
        for tbl in ("flows", "flowproperties", "unitgroups", "sources", "contacts"):
            has_deriv = (
                "extracted_md" in dataset_cols.get(tbl, set())
                and "embedding_ft" in dataset_cols.get(tbl, set())
            )
            res = export_referenced_non_bafu(
                pool,
                table=tbl,
                ref_ids=sorted(refs[tbl]),
                out_gz=snap_dir / f"non_bafu_referenced_{tbl}.jsonl.gz",
                has_derivatives=has_deriv,
            )
            public_ref_exports[tbl] = res
            print(
                f"[P1.3] non-BAFU referenced {tbl}: {res['fetched_rows']} rows "
                f"(from {res['requested_uuids']} UUIDs, gz={res['output_bytes']:,}B)",
                flush=True,
            )

        print("[P1.3] exporting public st=100 flowproperties & unitgroups...", flush=True)
        pub_fp_rows = pool.query(
            """
            SELECT id::text, btrim(version::text), state_code, user_id::text,
                   json->'flowPropertyDataSet'->'flowPropertiesInformation'->'dataSetInformation'->'common:name' AS cname,
                   json->'flowPropertyDataSet'->'flowPropertiesInformation'->'quantitativeReference'->'referenceToReferenceUnitGroup'->>'@refObjectId' AS ug_id,
                   btrim(COALESCE(json->'flowPropertyDataSet'->'flowPropertiesInformation'->'quantitativeReference'->'referenceToReferenceUnitGroup'->>'@version', '')) AS ug_ver
            FROM public.flowproperties
            WHERE state_code = 100
            ORDER BY id, version
            """
        )
        pub_ug_rows = pool.query(
            """
            SELECT id::text, btrim(version::text), state_code, user_id::text,
                   json->'unitGroupDataSet'->'unitGroupInformation'->'dataSetInformation'->'common:name' AS cname,
                   json->'unitGroupDataSet'->'unitGroupInformation'->'quantitativeReference'->>'referenceToReferenceUnit' AS ref_u_iid,
                   json->'unitGroupDataSet'->'units'->'unit' AS units
            FROM public.unitgroups
            WHERE state_code = 100
            ORDER BY id, version
            """
        )
        pub_fp_ug_path = snap_dir / "public_canonical_fp_ug.json"
        write_json_atomic(
            pub_fp_ug_path,
            {
                "flowproperties": [
                    {
                        "id": str(r[0]).lower(),
                        "version": str(r[1]).strip(),
                        "state_code": int(r[2]),
                        "user_id": str(r[3]).lower() if r[3] else None,
                        "name": r[4],
                        "ug_id": str(r[5]).lower() if r[5] else None,
                        "ug_ver": r[6],
                    }
                    for r in pub_fp_rows
                ],
                "unitgroups": [
                    {
                        "id": str(r[0]).lower(),
                        "version": str(r[1]).strip(),
                        "state_code": int(r[2]),
                        "user_id": str(r[3]).lower() if r[3] else None,
                        "name": r[4],
                        "ref_unit_iid": r[5],
                        "units": r[6],
                    }
                    for r in pub_ug_rows
                ],
            },
        )

        print("[P1.3] exporting public st=100 Elementary Flow candidate pool...", flush=True)
        ef_keys = pool.query(
            """
            SELECT id::text, version
            FROM public.flows
            WHERE state_code = 100
              AND json->'flowDataSet'->'modellingAndValidation'->'LCIMethod'->>'typeOfDataSet' = 'Elementary flow'
            ORDER BY id, version
            """
        )
        ef_pool_path = snap_dir / "public_canonical_ef_pool.jsonl.gz"
        ef_sql = """
        SELECT
            f.id::text,
            btrim(f.version::text),
            f.user_id::text,
            f.json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'name'->'baseName' AS base_name,
            f.json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'common:synonyms' AS synonyms,
            f.json->'flowDataSet'->'flowInformation'->'dataSetInformation'->>'CASNumber' AS cas_num,
            f.json->'flowDataSet'->'flowInformation'->'dataSetInformation'->'classificationInformation' AS cls,
            f.json->'flowDataSet'->'flowInformation'->'quantitativeReference'->>'referenceToReferenceFlowProperty' AS ref_fp_iid,
            f.json->'flowDataSet'->'flowProperties'->'flowProperty' AS flow_props
        FROM public.flows f
        INNER JOIN unnest(%s::uuid[], %s::varchar[]) AS req(id, version)
            ON f.id = req.id AND f.version = req.version
        """
        ef_batches = chunked([(str(r[0]), str(r[1])) for r in ef_keys], 500)

        def _fetch_ef_batch(batch: list[tuple[str, str]]) -> list[str]:
            rows = pool.query(ef_sql, ([b[0] for b in batch], [b[1] for b in batch]))
            return [
                json.dumps(
                    {
                        "id": str(r[0]).lower(),
                        "version": str(r[1]).strip(),
                        "user_id": str(r[2]).lower() if r[2] else None,
                        "base_name": r[3],
                        "synonyms": r[4],
                        "cas_number": r[5],
                        "classification": r[6],
                        "ref_fp_iid": r[7],
                        "flow_properties": r[8],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
                for r in rows
            ]

        ef_cnt = 0
        tmp_ef = ef_pool_path.with_suffix(".gz.tmp")
        with gzip.open(tmp_ef, "wt", encoding="utf-8", compresslevel=3) as gz:
            with ThreadPoolExecutor(max_workers=3) as ex:
                for fut in as_completed([ex.submit(_fetch_ef_batch, b) for b in ef_batches]):
                    for ln in fut.result():
                        gz.write(ln)
                        ef_cnt += 1
        tmp_ef.replace(ef_pool_path)
        print(f"[P1.3] canonical st=100 EF pool: {ef_cnt} rows", flush=True)

        print("[P1.3] exporting lightweight public st=100 process QRef index...", flush=True)
        pub_proc_keys = pool.query(
            """
            SELECT id::text, version
            FROM public.processes
            WHERE state_code = 100
            ORDER BY id, version
            """
        )
        pub_proc_sql = """
        SELECT
            p.id::text,
            btrim(p.version::text),
            p.user_id::text,
            p.model_id::text,
            p.json->'processDataSet'->'processInformation'->'dataSetInformation'->'name'->'baseName' AS base_name,
            p.json->'processDataSet'->'processInformation'->'geography'->'locationOfOperationSupplyOrProduction'->>'@location' AS loc,
            p.json->'processDataSet'->'processInformation'->'quantitativeReference'->'referenceToReferenceFlow' AS qref_iid,
            (
                SELECT jsonb_agg(jsonb_build_object(
                    'iid', ex->>'@dataSetInternalID',
                    'dir', ex->>'exchangeDirection',
                    'flow_id', ex->'referenceToFlowDataSet'->>'@refObjectId',
                    'flow_ver', btrim(COALESCE(ex->'referenceToFlowDataSet'->>'@version', '')),
                    'mean', ex->>'meanAmount',
                    'res', ex->>'resultingAmount'
                ))
                FROM jsonb_array_elements(
                    CASE jsonb_typeof(p.json->'processDataSet'->'exchanges'->'exchange')
                        WHEN 'array' THEN p.json->'processDataSet'->'exchanges'->'exchange'
                        WHEN 'object' THEN jsonb_build_array(p.json->'processDataSet'->'exchanges'->'exchange')
                        ELSE '[]'::jsonb
                    END
                ) ex
                WHERE (ex->>'@dataSetInternalID') = (
                    CASE jsonb_typeof(p.json->'processDataSet'->'processInformation'->'quantitativeReference'->'referenceToReferenceFlow')
                        WHEN 'string' THEN p.json->'processDataSet'->'processInformation'->'quantitativeReference'->>'referenceToReferenceFlow'
                        WHEN 'array' THEN p.json->'processDataSet'->'processInformation'->'quantitativeReference'->'referenceToReferenceFlow'->>0
                        ELSE NULL
                    END
                )
            ) AS qref_exchanges
        FROM public.processes p
        INNER JOIN unnest(%s::uuid[], %s::varchar[]) AS req(id, version)
            ON p.id = req.id AND p.version = req.version
        """
        pub_proc_path = snap_dir / "public_st100_processes_qref.jsonl.gz"
        pp_batches = chunked([(str(r[0]), str(r[1])) for r in pub_proc_keys], 300)

        def _fetch_pp_batch(batch: list[tuple[str, str]]) -> list[str]:
            rows = pool.query(pub_proc_sql, ([b[0] for b in batch], [b[1] for b in batch]))
            return [
                json.dumps(
                    {
                        "id": str(r[0]).lower(),
                        "version": str(r[1]).strip(),
                        "user_id": str(r[2]).lower() if r[2] else None,
                        "model_id": r[3],
                        "base_name": r[4],
                        "location": r[5],
                        "qref_iid": r[6],
                        "qref_exchanges": r[7],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
                for r in rows
            ]

        pub_proc_cnt = 0
        tmp_pp = pub_proc_path.with_suffix(".gz.tmp")
        with gzip.open(tmp_pp, "wt", encoding="utf-8", compresslevel=3) as gz:
            with ThreadPoolExecutor(max_workers=3) as ex:
                for fut in as_completed([ex.submit(_fetch_pp_batch, b) for b in pp_batches]):
                    for ln in fut.result():
                        gz.write(ln)
                        pub_proc_cnt += 1
        tmp_pp.replace(pub_proc_path)
        print(f"[P1.3] public st=100 process QRef index: {pub_proc_cnt} rows", flush=True)

        print("[P1.3] identifying BAFU-referenced elementary flow IDs for LCIA pushdown...", flush=True)
        bafu_ef_ids: set[str] = set()
        for fpath in (
            snap_dir / "bafu_flows.jsonl.gz",
            snap_dir / "non_bafu_referenced_flows.jsonl.gz",
        ):
            if not fpath.is_file():
                continue
            with gzip.open(fpath, "rt", encoding="utf-8") as fh:
                for line in fh:
                    rec = json.loads(line)
                    ft = (
                        rec.get("json_ordered", {})
                        .get("flowDataSet", {})
                        .get("modellingAndValidation", {})
                        .get("LCIMethod", {})
                        .get("typeOfDataSet")
                    )
                    if ft == "Elementary flow" and rec["id"].lower() in refs["flows"]:
                        bafu_ef_ids.add(rec["id"].lower())

        print(f"[P1.3] BAFU-referenced elementary flow UUIDs: {len(bafu_ef_ids)}", flush=True)

        lcia_methods_meta = pool.query(
            """
            SELECT
                id::text,
                btrim(version::text),
                state_code,
                json->'LCIAMethodDataSet'->'LCIAMethodInformation'->'dataSetInformation'->'common:name' AS name,
                json->'LCIAMethodDataSet'->'LCIAMethodInformation'->'dataSetInformation'->>'impactCategory' AS impact_cat,
                json->'LCIAMethodDataSet'->'LCIAMethodInformation'->'dataSetInformation'->>'impactIndicator' AS impact_ind,
                json->'LCIAMethodDataSet'->'LCIAMethodInformation'->'quantitativeReference'->'referenceQuantity' AS ref_qty,
                CASE jsonb_typeof(json->'LCIAMethodDataSet'->'characterisationFactors'->'factor')
                    WHEN 'array' THEN jsonb_array_length(json->'LCIAMethodDataSet'->'characterisationFactors'->'factor')
                    WHEN 'object' THEN 1
                    ELSE 0
                END AS total_factor_count
            FROM public.lciamethods
            ORDER BY state_code DESC, id, version
            """
        )
        lcia_meta_path = snap_dir / "lciamethods_metadata.json"
        write_json_atomic(
            lcia_meta_path,
            [
                {
                    "id": str(r[0]).lower(),
                    "version": str(r[1]).strip(),
                    "state_code": int(r[2]) if r[2] is not None else None,
                    "name": r[3],
                    "impact_category": r[4],
                    "impact_indicator": r[5],
                    "reference_quantity": r[6],
                    "total_factor_count": int(r[7]),
                }
                for r in lcia_methods_meta
            ],
        )

        lcia_factors_path = snap_dir / "lcia_factors_bafu_referenced.jsonl.gz"
        sorted_ef_ids = sorted(bafu_ef_ids)
        lcia_factor_rows_cnt = 0
        st100_methods = [(str(r[0]), str(r[1])) for r in lcia_methods_meta if r[2] == 100]

        def _fetch_method_factors(mid: str, mver: str) -> list[str]:
            frows = pool.query(
                """
                SELECT
                    m.id::text,
                    btrim(m.version::text),
                    lower(f->'referenceToFlowDataSet'->>'@refObjectId') AS flow_id,
                    btrim(COALESCE(f->'referenceToFlowDataSet'->>'@version', '')) AS flow_ver,
                    f->>'exchangeDirection' AS ex_dir,
                    f->>'meanValue' AS mean_val,
                    f->>'location' AS loc
                FROM public.lciamethods m,
                LATERAL jsonb_array_elements(
                    CASE jsonb_typeof(m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor')
                        WHEN 'array' THEN m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor'
                        WHEN 'object' THEN jsonb_build_array(m.json->'LCIAMethodDataSet'->'characterisationFactors'->'factor')
                        ELSE '[]'::jsonb
                    END
                ) f
                WHERE m.id = %s::uuid AND btrim(m.version::text) = %s AND m.state_code = 100
                  AND lower(f->'referenceToFlowDataSet'->>'@refObjectId') = ANY(%s::text[])
                """,
                (mid, mver, sorted_ef_ids),
            )
            return [
                json.dumps(
                    {
                        "method_id": str(fr[0]).lower(),
                        "method_version": str(fr[1]).strip(),
                        "flow_id": fr[2],
                        "flow_version": fr[3],
                        "exchange_direction": fr[4],
                        "mean_value": fr[5],
                        "location": fr[6],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
                for fr in frows
            ]

        tmp_lf = lcia_factors_path.with_suffix(".gz.tmp")
        with gzip.open(tmp_lf, "wt", encoding="utf-8", compresslevel=3) as gz:
            if sorted_ef_ids and st100_methods:
                with ThreadPoolExecutor(max_workers=3) as ex:
                    for fut in as_completed(
                        [ex.submit(_fetch_method_factors, mid, mver) for mid, mver in st100_methods]
                    ):
                        for ln in fut.result():
                            gz.write(ln)
                            lcia_factor_rows_cnt += 1
        tmp_lf.replace(lcia_factors_path)
        print(
            f"[P1.3] LCIA factors matched across st=100 methods: {lcia_factor_rows_cnt} rows",
            flush=True,
        )

        proof_after = collect_readonly_proof(pool)

    summary = {
        "schema_version": "bafu.fusion_p1_snapshot_summary.v2_hybrid",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t_start, 2),
        "t_snap_info": t_snap_info,
        "reuse_verification_passed": reuse_verified,
        "reuse_verification_file": str(ws_dir / "reuse_verification.json"),
        "reuse_plan_stats": reuse_stats,
        "read_only_proof_before": proof_before,
        "read_only_proof_after": proof_after,
        "bafu_exports": bafu_exports,
        "outgoing_reference_uuid_counts": {k: len(v) for k, v in refs.items()},
        "public_referenced_exports": public_ref_exports,
        "public_canonical_fp_ug": {
            "flowproperties_count": len(pub_fp_rows),
            "unitgroups_count": len(pub_ug_rows),
            "output_file": str(pub_fp_ug_path),
            "output_sha256": sha256_file(pub_fp_ug_path),
        },
        "public_canonical_ef_pool": {
            "rows": ef_cnt,
            "output_file": str(ef_pool_path),
            "output_sha256": sha256_file(ef_pool_path),
        },
        "public_st100_processes_qref": {
            "rows": pub_proc_cnt,
            "output_file": str(pub_proc_path),
            "output_sha256": sha256_file(pub_proc_path),
        },
        "lcia_pushdown": {
            "bafu_referenced_ef_uuid_count": len(bafu_ef_ids),
            "st100_method_count": len(st100_methods),
            "matched_factor_rows": lcia_factor_rows_cnt,
            "metadata_file": str(lcia_meta_path),
            "factors_file": str(lcia_factors_path),
            "factors_sha256": sha256_file(lcia_factors_path),
        },
    }
    write_json_atomic(ws_dir / "p1_snapshot_summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:4000], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
