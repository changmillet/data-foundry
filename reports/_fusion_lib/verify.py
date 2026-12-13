"""Strictly read-only stratified readback verification and report rendering helpers."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path
import random
import re
from typing import Any
import uuid

from .db import ALL_DATASET_TABLES, assert_readonly_sql, validate_sql_identifier
from .snapshot import ensure_list

DEFAULT_READBACK_QUOTAS: tuple[tuple[str, int], ...] = (
    ("processes", 60),
    ("flows", 40),
    ("sources", 10),
    ("contacts", 10),
)


def canon_sha(obj: Any) -> str:
    """Compute canonical JSON SHA-256 (sorted keys, UTF-8, compact separators)."""
    encoded = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_stratified_sample_plan(
    entries_by_table: Mapping[str, Sequence[Any]],
    *,
    quotas: Sequence[tuple[str, int]] = DEFAULT_READBACK_QUOTAS,
    seed: int = 20261206,
) -> dict[str, list[Any]]:
    """Deterministically sample up to each table's quota (default 120 rows total)."""
    rng = random.Random(seed)
    plan: dict[str, list[Any]] = {}
    for table, quota in quotas:
        if quota < 0:
            raise ValueError(f"Quota for {table!r} must be >= 0, got {quota}")
        items = list(entries_by_table.get(table, ()))
        rng.shuffle(items)
        plan[table] = items[: min(quota, len(items))]
    return plan


def verify_stratified_readback(
    pool: Any,
    *,
    owner_uid: str,
    entries_by_table: Mapping[str, Sequence[Mapping[str, Any]]],
    load_local_doc: Callable[[str, Mapping[str, Any]], Any],
    state_code: int = 0,
    quotas: Sequence[tuple[str, int]] = DEFAULT_READBACK_QUOTAS,
    seed: int = 20261206,
    max_diff_samples: int = 25,
) -> dict[str, Any]:
    """Run a strictly read-only stratified bit-exact readback against live `json_ordered`."""
    norm_owner = str(uuid.UUID(owner_uid.strip())).lower()
    sample_plan = build_stratified_sample_plan(entries_by_table, quotas=quotas, seed=seed)

    checked = 0
    matched = 0
    diffs: list[dict[str, Any]] = []
    per_table: dict[str, dict[str, int]] = {}

    for table, picked in sample_plan.items():
        safe_table = validate_sql_identifier(table, allowlist=ALL_DATASET_TABLES)
        if not picked:
            per_table[safe_table] = {"checked": 0, "matched": 0, "diffs": 0}
            continue

        ids = sorted({str(entry["id"]).strip().lower() for entry in picked})
        rows = pool.query(
            f"""
            SELECT id::text, btrim(version::text), json_ordered
            FROM public.{safe_table}
            WHERE user_id = %s::uuid AND state_code = %s AND id::text = ANY(%s)
            """,
            (norm_owner, int(state_code), ids),
        )
        db_map: dict[tuple[str, str], Any] = {
            (str(r[0]).strip().lower(), str(r[1]).strip()): r[2] for r in rows
        }

        tbl_checked = 0
        tbl_matched = 0
        tbl_diffs = 0
        for entry in picked:
            checked += 1
            tbl_checked += 1
            key = (str(entry["id"]).strip().lower(), str(entry["version"]).strip())
            local_doc = load_local_doc(safe_table, entry)
            live_doc = db_map.get(key)
            if live_doc is None:
                tbl_diffs += 1
                diffs.append(
                    {
                        "table": safe_table,
                        "id": key[0],
                        "version": key[1],
                        "reason": "missing_in_db",
                    }
                )
                continue
            local_sha = canon_sha(local_doc)
            live_sha = canon_sha(live_doc)
            if local_sha != live_sha:
                tbl_diffs += 1
                diffs.append(
                    {
                        "table": safe_table,
                        "id": key[0],
                        "version": key[1],
                        "reason": "sha_mismatch",
                        "local_sha256": local_sha,
                        "live_sha256": live_sha,
                    }
                )
            else:
                matched += 1
                tbl_matched += 1

        per_table[safe_table] = {
            "checked": tbl_checked,
            "matched": tbl_matched,
            "diffs": tbl_diffs,
        }

    return {
        "status": "PASS" if len(diffs) == 0 else "FAIL",
        "owner_user_id": norm_owner,
        "state_code": int(state_code),
        "seed": seed,
        "checked": checked,
        "matched": matched,
        "diffs_count": len(diffs),
        "per_table": per_table,
        "sample_diffs": diffs[:max_diff_samples],
    }


def _escape_md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def render_markdown_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    alignments: Sequence[str] | None = None,
) -> str:
    """Render a GFM Markdown table with optional column alignments (`left|center|right`)."""
    if not headers:
        raise ValueError("Markdown table requires at least one header column.")
    sep_cells: list[str] = []
    for idx in range(len(headers)):
        align = alignments[idx].strip().lower() if alignments and idx < len(alignments) else "left"
        if align == "right":
            sep_cells.append("---:")
        elif align == "center":
            sep_cells.append(":---:")
        else:
            sep_cells.append("---")

    lines = [
        "| " + " | ".join(_escape_md_cell(h) for h in headers) + " |",
        "| " + " | ".join(sep_cells) + " |",
    ]
    for row in rows:
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        lines.append("| " + " | ".join(_escape_md_cell(c) for c in padded[: len(headers)]) + " |")
    return "\n".join(lines)


def render_report_skeleton(
    title: str,
    *,
    metadata: Mapping[str, Any],
    sections: Sequence[tuple[str, str]],
) -> str:
    """Render a deterministic Markdown report skeleton with metadata table and named sections."""
    parts: list[str] = [f"# {title.strip()}", ""]
    if metadata:
        meta_rows = [(k, v) for k, v in metadata.items()]
        parts.append(render_markdown_table(["Field", "Value"], meta_rows))
        parts.append("")
    for heading, body in sections:
        parts.append(f"## {heading.strip()}")
        parts.append("")
        parts.append(body.strip())
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# C-12 Mechanical Release QA Redlines (Strictly Read-Only, Zero UUIDs)
# ---------------------------------------------------------------------------

# Canonical physical unit -> (dimension_family, scale_to_base_unit) for unit-mismatch redlines.
_UNIT_DIMENSION_SCALE: dict[str, tuple[str, float]] = {
    # Time (base: hour)
    "h": ("time", 1.0),
    "hr": ("time", 1.0),
    "hour": ("time", 1.0),
    "hours": ("time", 1.0),
    "d": ("time", 24.0),
    "day": ("time", 24.0),
    "y": ("time", 8760.0),
    "yr": ("time", 8760.0),
    "a": ("time", 8760.0),
    "year": ("time", 8760.0),
    # Mass (base: kg)
    "g": ("mass", 0.001),
    "kg": ("mass", 1.0),
    "t": ("mass", 1000.0),
    "ton": ("mass", 1000.0),
    "tonne": ("mass", 1000.0),
    "sh tn": ("mass", 907.18474),
    "lb": ("mass", 0.45359237),
    # Energy (base: MJ)
    "mj": ("energy", 1.0),
    "gj": ("energy", 1000.0),
    "kwh": ("energy", 3.6),
    "mwh": ("energy", 3600.0),
    # Length (base: m)
    "m": ("length", 1.0),
    "km": ("length", 1000.0),
    # Area (base: m2)
    "m2": ("area", 1.0),
    "ha": ("area", 10000.0),
    # Area*time (base: m2*a)
    "m2a": ("area_time", 1.0),
    "m2*a": ("area_time", 1.0),
    "m2*y": ("area_time", 1.0),
    # Volume (base: m3)
    "l": ("volume", 0.001),
    "m3": ("volume", 1.0),
    "nm3": ("volume", 1.0),
    # Freight (base: t*km)
    "kg*km": ("freight", 0.001),
    "kgkm": ("freight", 0.001),
    "t*km": ("freight", 1.0),
    "tkm": ("freight", 1.0),
    # Length*time (base: m*a)
    "my": ("length_time", 1.0),
    "m*a": ("length_time", 1.0),
    "kmy": ("length_time", 1000.0),
    "km*a": ("length_time", 1000.0),
    # Count (base: item)
    "p": ("items", 1.0),
    "unit": ("items", 1.0),
    "item(s)": ("items", 1.0),
    "items": ("items", 1.0),
}

_VERSION_NUM_RE = re.compile(r"\d+")


def _normalize_unit_token(unit: str | None) -> str:
    return re.sub(r"\s+", " ", (unit or "").strip().lower())


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(str(val).strip())
    except (ValueError, TypeError):
        return None
    return out if math.isfinite(out) else None


def _extract_process_exchanges(
    proc_entry: Mapping[str, Any],
) -> tuple[str, str, str, list[dict[str, Any]]]:
    """Extract `(process_id, process_version, qref_iid, exchanges)` from either a TIDAS doc or summary dict."""
    doc = proc_entry.get("json_ordered") or proc_entry.get("doc") or proc_entry
    if isinstance(doc, Mapping) and isinstance(doc.get("processDataSet"), Mapping):
        pds = doc["processDataSet"]
        pinfo = pds.get("processInformation") or {}
        dsi = pinfo.get("dataSetInformation") or {}
        pid = str(proc_entry.get("id") or proc_entry.get("process_id") or dsi.get("common:UUID") or "").strip().lower()
        pver = str(
            proc_entry.get("version")
            or (((pds.get("administrativeInformation") or {}).get("publicationAndOwnership") or {}).get("common:dataSetVersion"))
            or ""
        ).strip()
        qref_iid = str((pinfo.get("quantitativeReference") or {}).get("referenceToReferenceFlow") or "").strip()
        raw_exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        parsed: list[dict[str, Any]] = []
        for ex in raw_exs:
            if not isinstance(ex, Mapping):
                continue
            ref = ex.get("referenceToFlowDataSet") or {}
            amt = _safe_float(ex.get("resultingAmount"))
            if amt is None:
                amt = _safe_float(ex.get("meanAmount"))
            parsed.append(
                {
                    "iid": str(ex.get("@dataSetInternalID") or "").strip(),
                    "flow_id": str(ref.get("@refObjectId") or "").strip().lower(),
                    "flow_version": str(ref.get("@version") or "").strip(),
                    "direction": str(ex.get("exchangeDirection") or "").strip(),
                    "amount": amt if amt is not None else 0.0,
                    "flow_type": str(ex.get("flow_type") or "").strip(),
                }
            )
        return pid, pver, qref_iid, parsed

    pid = str(proc_entry.get("id") or proc_entry.get("process_id") or "").strip().lower()
    pver = str(proc_entry.get("version") or "").strip()
    qref_iid = str(proc_entry.get("qref_iid") or "").strip()
    raw_exs = ensure_list(proc_entry.get("exchanges"))
    parsed = []
    for ex in raw_exs:
        if not isinstance(ex, Mapping):
            continue
        amt = _safe_float(ex.get("amount"))
        if amt is None:
            amt = _safe_float(ex.get("meanAmount"))
        parsed.append(
            {
                "iid": str(ex.get("iid") or ex.get("@dataSetInternalID") or "").strip(),
                "flow_id": str(ex.get("flow_id") or "").strip().lower(),
                "flow_version": str(ex.get("flow_version") or "").strip(),
                "direction": str(ex.get("direction") or ex.get("exchangeDirection") or "").strip(),
                "amount": amt if amt is not None else 0.0,
                "flow_type": str(ex.get("flow_type") or "").strip(),
                "is_qref": bool(ex.get("is_qref")),
            }
        )
    return pid, pver, qref_iid, parsed


def _normalize_flow_type(ft: str | None) -> str:
    low = (ft or "").strip().lower()
    if low in ("elementary flow", "elementary_flow", "elementary"):
        return "Elementary flow"
    if low in ("waste flow", "waste_flow", "waste"):
        return "Waste flow"
    if low in ("product flow", "product_flow", "product"):
        return "Product flow"
    return (ft or "").strip()


def audit_dual_direction_elementary_flows(
    processes: Sequence[Mapping[str, Any]],
    *,
    flow_types_by_id: Mapping[str, str] | None = None,
    characterized_flow_ids: Collection[str] | None = None,
    ignore_zero_amount: bool = True,
    require_nonempty: bool = False,
    max_samples: int = 50,
) -> dict[str, Any]:
    """Mechanical redline: detect any `(flow_id, flow_version)` elementary flow appearing in both Input and Output."""
    ft_map = {k.strip().lower(): _normalize_flow_type(v) for k, v in (flow_types_by_id or {}).items()}
    char_set = {fid.strip().lower() for fid in (characterized_flow_ids or ())}

    seen: dict[tuple[str, str], dict[str, Any]] = {}
    scanned_exchanges = 0

    for proc in processes:
        pid, _pver, _qref_iid, exchanges = _extract_process_exchanges(proc)
        for ex in exchanges:
            fid = ex["flow_id"]
            if not fid:
                continue
            ft = _normalize_flow_type(ex.get("flow_type")) or ft_map.get(fid, "")
            if ft != "Elementary flow":
                continue
            amt = ex["amount"]
            if ignore_zero_amount and amt == 0.0:
                continue
            direction = ex["direction"].strip().capitalize()
            if direction not in ("Input", "Output"):
                continue
            scanned_exchanges += 1
            key = (fid, ex["flow_version"])
            bucket = seen.setdefault(
                key,
                {
                    "flow_id": fid,
                    "flow_version": ex["flow_version"],
                    "input_count": 0,
                    "output_count": 0,
                    "input_sample_processes": [],
                    "output_sample_processes": [],
                },
            )
            if direction == "Input":
                bucket["input_count"] += 1
                if pid and len(bucket["input_sample_processes"]) < 5 and pid not in bucket["input_sample_processes"]:
                    bucket["input_sample_processes"].append(pid)
            else:
                bucket["output_count"] += 1
                if pid and len(bucket["output_sample_processes"]) < 5 and pid not in bucket["output_sample_processes"]:
                    bucket["output_sample_processes"].append(pid)

    conflicts: list[dict[str, Any]] = []
    for key, info in sorted(seen.items()):
        if info["input_count"] > 0 and info["output_count"] > 0:
            conflicts.append(
                {
                    **info,
                    "is_characterized": info["flow_id"] in char_set if characterized_flow_ids is not None else None,
                    "total_exchanges": info["input_count"] + info["output_count"],
                }
            )
    conflicts.sort(key=lambda item: (-item["total_exchanges"], item["flow_id"], item["flow_version"]))
    char_conflicts = sum(1 for c in conflicts if c["is_characterized"] is True)

    passed = len(conflicts) == 0 and (not require_nonempty or scanned_exchanges > 0)
    return {
        "status": "PASS" if passed else "FAIL",
        "elementary_exchanges_scanned": scanned_exchanges,
        "unique_elementary_flow_versions": len(seen),
        "dual_direction_flow_count": len(conflicts),
        "characterized_dual_direction_count": char_conflicts,
        "sample_conflicts": conflicts[:max_samples],
    }


def audit_negative_technosphere_exchanges(
    processes: Sequence[Mapping[str, Any]],
    *,
    flow_types_by_id: Mapping[str, str] | None = None,
    max_samples: int = 50,
) -> dict[str, Any]:
    """Inventory and sign-audit all negative technosphere (Product/Waste) exchanges and QRefs."""
    ft_map = {k.strip().lower(): _normalize_flow_type(v) for k, v in (flow_types_by_id or {}).items()}
    negative_qrefs: list[dict[str, Any]] = []
    negative_non_qrefs: list[dict[str, Any]] = []
    bucket_counts: Counter[str] = Counter()
    net_merged_positive_count = 0
    net_negative_avoided_count = 0

    for proc in processes:
        pid, pver, qref_iid, exchanges = _extract_process_exchanges(proc)
        # Aggregate net exchanges per (flow_id, flow_version, direction) to match worker C-02 net balancing.
        net_by_key: dict[tuple[str, str, str], float] = defaultdict(float)
        has_neg_key: set[tuple[str, str, str]] = set()
        for ex in exchanges:
            fid = ex["flow_id"]
            if not fid:
                continue
            ft = _normalize_flow_type(ex.get("flow_type")) or ft_map.get(fid, "Product flow")
            if ft == "Elementary flow":
                continue
            amt = ex["amount"]
            is_qref = bool(ex.get("is_qref")) or (bool(qref_iid) and ex["iid"] == qref_iid)
            direction = ex["direction"].strip().capitalize() or "Unknown"
            if is_qref:
                if amt <= 0.0:
                    negative_qrefs.append(
                        {
                            "process_id": pid,
                            "process_version": pver,
                            "exchange_iid": ex["iid"],
                            "flow_id": fid,
                            "flow_type": ft,
                            "direction": direction,
                            "amount": amt,
                        }
                    )
                continue

            net_key = (fid, ex["flow_version"], direction)
            net_by_key[net_key] += amt
            if amt < 0.0:
                has_neg_key.add(net_key)
                if (ft == "Product flow" and direction == "Input") or (ft == "Waste flow" and direction == "Output"):
                    classification = "avoided_burden_credit"
                else:
                    classification = "negative_provider_or_other"
                bucket_counts[f"{ft}:{direction}:{classification}"] += 1
                negative_non_qrefs.append(
                    {
                        "process_id": pid,
                        "process_version": pver,
                        "exchange_iid": ex["iid"],
                        "flow_id": fid,
                        "flow_version": ex["flow_version"],
                        "flow_type": ft,
                        "direction": direction,
                        "amount": amt,
                        "classification": classification,
                    }
                )

        for nkey in has_neg_key:
            if net_by_key[nkey] >= 0.0:
                net_merged_positive_count += 1
            else:
                net_negative_avoided_count += 1

    unexpected_non_avoided = [
        item for item in negative_non_qrefs if item["classification"] != "avoided_burden_credit"
    ]
    passed = len(negative_qrefs) == 0 and len(unexpected_non_avoided) == 0
    return {
        "status": "PASS" if passed else "FAIL",
        "negative_qref_count": len(negative_qrefs),
        "negative_technosphere_count": len(negative_non_qrefs),
        "unexpected_negative_non_avoided_count": len(unexpected_non_avoided),
        "same_flow_net_nonnegative_count": net_merged_positive_count,
        "net_negative_avoided_channel_count": net_negative_avoided_count,
        "by_bucket": dict(bucket_counts),
        "sample_negative_qrefs": negative_qrefs[:max_samples],
        "sample_negative_technosphere": negative_non_qrefs[:max_samples],
    }


def audit_zero_benchmark_and_unit_mismatch(
    records: Sequence[Mapping[str, Any]],
    *,
    zero_bench_abs_tol: float = 1e-12,
    zero_calc_alert_tol: float = 1e-6,
    unit_mismatch_ratio_low: float = 0.85,
    unit_mismatch_ratio_high: float = 1.15,
    attributions: Mapping[str, Mapping[str, Any]] | None = None,
    max_samples: int = 50,
) -> dict[str, Any]:
    """Catch zero-benchmark false-positive spikes (e.g. `e19204bc`) and same-value/unit-mismatch traps (e.g. `67a9453e`).

    Each record accepts keys: `process_id`, `benchmark_value`, `calculated_value`, and optional
    `benchmark_unit`, `calculated_unit`, `process_name`.
    """
    attr_map = {k.strip().lower(): v for k, v in (attributions or {}).items()}
    zero_bench_spikes: list[dict[str, Any]] = []
    same_value_unit_mismatches: list[dict[str, Any]] = []

    for rec in records:
        pid = str(rec.get("process_id") or "").strip().lower()
        bval = _safe_float(rec.get("benchmark_value"))
        cval = _safe_float(rec.get("calculated_value"))
        if bval is None or cval is None:
            continue
        pname = str(rec.get("process_name") or "").strip()
        bunit_raw = str(rec.get("benchmark_unit") or "").strip()
        cunit_raw = str(rec.get("calculated_unit") or "").strip()

        # 1) Zero-benchmark spike check: benchmark ~= 0 while calculated is materially non-zero.
        if abs(bval) <= zero_bench_abs_tol:
            if abs(cval) > zero_calc_alert_tol:
                attributed = _is_valid_attribution(attr_map.get(pid))
                zero_bench_spikes.append(
                    {
                        "process_id": pid,
                        "process_name": pname,
                        "benchmark_value": bval,
                        "calculated_value": cval,
                        "attributed": attributed,
                    }
                )
            continue

        # 2) Same-value / unit-mismatch disguise check (e.g., `y` vs `hr`, or cross-dimension `kg` vs `m3`, while ratio stays ~1.0).
        bu_info = _UNIT_DIMENSION_SCALE.get(_normalize_unit_token(bunit_raw))
        cu_info = _UNIT_DIMENSION_SCALE.get(_normalize_unit_token(cunit_raw))
        if bu_info and cu_info:
            if bu_info[0] != cu_info[0]:
                ratio = cval / bval
                if unit_mismatch_ratio_low <= ratio <= unit_mismatch_ratio_high:
                    attributed = _is_valid_attribution(attr_map.get(pid))
                    same_value_unit_mismatches.append(
                        {
                            "process_id": pid,
                            "process_name": pname,
                            "benchmark_unit": bunit_raw,
                            "calculated_unit": cunit_raw,
                            "benchmark_dimension": bu_info[0],
                            "calculated_dimension": cu_info[0],
                            "expected_unit_scale_factor": None,
                            "observed_ratio": round(ratio, 6),
                            "benchmark_value": bval,
                            "calculated_value": cval,
                            "attributed": attributed,
                        }
                    )
            else:
                scale_factor = bu_info[1] / cu_info[1]
                if abs(scale_factor - 1.0) > 0.05:
                    ratio = cval / bval
                    if unit_mismatch_ratio_low <= ratio <= unit_mismatch_ratio_high:
                        attributed = _is_valid_attribution(attr_map.get(pid))
                        same_value_unit_mismatches.append(
                            {
                                "process_id": pid,
                                "process_name": pname,
                                "benchmark_unit": bunit_raw,
                                "calculated_unit": cunit_raw,
                                "benchmark_dimension": bu_info[0],
                                "calculated_dimension": cu_info[0],
                                "expected_unit_scale_factor": round(scale_factor, 6),
                                "observed_ratio": round(ratio, 6),
                                "benchmark_value": bval,
                                "calculated_value": cval,
                                "attributed": attributed,
                            }
                        )

    zero_bench_spikes.sort(key=lambda item: (-abs(item["calculated_value"]), item["process_id"]))
    same_value_unit_mismatches.sort(
        key=lambda item: (
            0 if item["expected_unit_scale_factor"] is None else 1,
            -abs(item["expected_unit_scale_factor"] or 0.0),
            item["process_id"],
        )
    )

    unattributed_zero = [item for item in zero_bench_spikes if not item["attributed"]]
    unattributed_unit = [item for item in same_value_unit_mismatches if not item["attributed"]]
    passed = len(unattributed_zero) == 0 and len(unattributed_unit) == 0

    return {
        "status": "PASS" if passed else "FAIL",
        "zero_benchmark_spike_count": len(zero_bench_spikes),
        "unattributed_zero_benchmark_spike_count": len(unattributed_zero),
        "same_value_unit_mismatch_count": len(same_value_unit_mismatches),
        "unattributed_same_value_unit_mismatch_count": len(unattributed_unit),
        "sample_zero_benchmark_spikes": zero_bench_spikes[:max_samples],
        "sample_same_value_unit_mismatches": same_value_unit_mismatches[:max_samples],
    }


def _is_valid_attribution(entry: Mapping[str, Any] | None) -> bool:
    """Reject blanket or empty waivers; require explicit root_cause_category and evidence."""
    if not isinstance(entry, Mapping):
        return False
    cat = str(entry.get("root_cause_category") or "").strip()
    ev = str(entry.get("evidence") or "").strip()
    if not cat or not ev:
        return False
    if cat.lower() in {"waived", "blanket", "unknown", "tbd", "none", "n/a"}:
        return False
    return len(ev) >= 8


def evaluate_benchmark_deviation_gate(
    records: Sequence[Mapping[str, Any]],
    *,
    threshold_pct: float = 10.0,
    min_benchmark_abs: float = 1e-12,
    attributions: Mapping[str, Mapping[str, Any]] | None = None,
    require_nonempty: bool = False,
    max_samples: int = 50,
) -> dict[str, Any]:
    """Fail-closed `>threshold_pct` benchmark deviation gate requiring explicit per-process attribution."""
    if threshold_pct < 0.0:
        raise ValueError(f"threshold_pct must be >= 0, got {threshold_pct}")
    attr_map = {k.strip().lower(): v for k, v in (attributions or {}).items()}
    tol = threshold_pct / 100.0

    evaluated = 0
    outliers: list[dict[str, Any]] = []
    unattributed: list[dict[str, Any]] = []
    attributed_count = 0

    for rec in records:
        pid = str(rec.get("process_id") or "").strip().lower()
        bval = _safe_float(rec.get("benchmark_value"))
        cval = _safe_float(rec.get("calculated_value"))
        if bval is None or cval is None or abs(bval) <= min_benchmark_abs:
            continue
        evaluated += 1
        ratio = cval / bval
        rel_err = abs(ratio - 1.0)
        if not math.isfinite(ratio) or rel_err > tol:
            attr = attr_map.get(pid)
            is_attr = _is_valid_attribution(attr)
            item = {
                "process_id": pid,
                "process_name": str(rec.get("process_name") or "").strip(),
                "benchmark_value": bval,
                "calculated_value": cval,
                "ratio": round(ratio, 6),
                "deviation_pct": round(rel_err * 100.0, 3),
                "attributed": is_attr,
                "root_cause_category": str(attr.get("root_cause_category") or "") if isinstance(attr, Mapping) else "",
            }
            outliers.append(item)
            if is_attr:
                attributed_count += 1
            else:
                unattributed.append(item)

    outliers.sort(key=lambda item: (-item["deviation_pct"], item["process_id"]))
    unattributed.sort(key=lambda item: (-item["deviation_pct"], item["process_id"]))

    passed = len(unattributed) == 0 and (not require_nonempty or evaluated > 0)
    return {
        "status": "PASS" if passed else "FAIL",
        "threshold_pct": threshold_pct,
        "evaluated_count": evaluated,
        "gt_threshold_count": len(outliers),
        "attributed_count": attributed_count,
        "unattributed_count": len(unattributed),
        "sample_unattributed_outliers": unattributed[:max_samples],
        "sample_all_outliers": outliers[:max_samples],
    }


def _version_sort_key(version: str) -> tuple[int, ...]:
    nums = [int(m) for m in _VERSION_NUM_RE.findall(version or "")]
    return tuple(nums) if nums else (0,)


def audit_stale_multiversion_st100(
    rows: Sequence[Mapping[str, Any]],
    *,
    table_name: str = "processes",
    max_samples: int = 50,
) -> dict[str, Any]:
    """Detect `state_code=100` datasets where multiple versions of the same UUID remain simultaneously active."""
    safe_table = validate_sql_identifier(table_name, allowlist=ALL_DATASET_TABLES)
    versions_by_id: dict[str, set[str]] = defaultdict(set)
    st100_rows = 0
    for row in rows:
        sc = row.get("state_code")
        if sc is not None and int(sc) != 100:
            continue
        did = str(row.get("id") or "").strip().lower()
        ver = str(row.get("version") or "").strip()
        if not did or not ver:
            continue
        st100_rows += 1
        versions_by_id[did].add(ver)

    residuals: list[dict[str, Any]] = []
    stale_row_total = 0
    for did, vers in sorted(versions_by_id.items()):
        if len(vers) > 1:
            ordered = sorted(vers, key=_version_sort_key, reverse=True)
            stale = ordered[1:]
            stale_row_total += len(stale)
            residuals.append(
                {
                    "id": did,
                    "latest_version": ordered[0],
                    "stale_versions": stale,
                    "version_count": len(ordered),
                }
            )
    residuals.sort(key=lambda item: (-item["version_count"], item["id"]))

    return {
        "status": "PASS" if len(residuals) == 0 else "FAIL",
        "table": safe_table,
        "st100_rows_scanned": st100_rows,
        "unique_st100_ids": len(versions_by_id),
        "multiversion_id_count": len(residuals),
        "stale_version_row_count": stale_row_total,
        "sample_multiversion_ids": residuals[:max_samples],
    }


def build_stale_multiversion_st100_sql(table_name: str = "processes") -> str:
    """Build a strictly read-only SQL query to detect multi-version `state_code=100` residuals."""
    safe_table = validate_sql_identifier(table_name, allowlist=ALL_DATASET_TABLES)
    sql = (
        f"SELECT id::text, count(*) AS version_count, "
        f"array_agg(btrim(version::text) ORDER BY version DESC) AS versions "
        f"FROM public.{safe_table} "
        f"WHERE state_code = 100 "
        f"GROUP BY id "
        f"HAVING count(*) > 1 "
        f"ORDER BY version_count DESC, id"
    )
    return assert_readonly_sql(sql)


def _score_map(pairs: Iterable[tuple[Any, Any]]) -> dict[str, float]:
    scores = {}
    for raw_key, value in pairs:
        key = raw_key.strip().lower() if isinstance(raw_key, str) else ""
        score = _safe_float(value)
        if not key or key in scores or score is None:
            raise ValueError("Solver scores require unique nonempty process IDs and finite values")
        scores[key] = score
    return scores


def solver_context(
    processes: Mapping[str, tuple[str, Any]], method_id: str, version: str, demand_basis: str, factors: Any,
) -> dict[str, str]:
    """Identify the numerical inputs independently of the resulting scores."""
    return {
        "method_id": method_id,
        "method_version": version,
        "demand_basis": demand_basis,
        "processes_sha256": canon_sha({pid: canon_sha(row) for pid, row in processes.items()}),
        "factors_sha256": canon_sha(factors),
    }


def load_worker_scores(
    path: str | Path, *, expected_context: Mapping[str, str] | None = None,
) -> dict[str, float]:
    """Accept a process map, a scores envelope, or process_id/value rows without dropping evidence."""
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError("Duplicate key in Worker evidence")
        return obj

    raw = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if expected_context is not None:
        if (not isinstance(raw, dict) or set(raw) != {"context", "scores"}
                or not expected_context.get("method_version") or raw["context"] != expected_context):
            raise ValueError("Worker score context missing or does not match the frozen solver inputs")
        raw = raw["scores"]
    elif isinstance(raw, dict) and "scores" in raw:
        if set(raw) != {"scores"}:
            raise ValueError("Worker score metadata requires an expected context")
        raw = raw["scores"]
    if isinstance(raw, dict):
        return _score_map(raw.items())
    if isinstance(raw, list) and all(isinstance(row, dict) for row in raw):
        return _score_map((row.get("process_id"), row.get("value")) for row in raw)
    raise ValueError("Invalid Worker score file")


def compare_solver_parity(
    python_scores: Mapping[str, float],
    worker_scores: Mapping[str, float] | None,
    *,
    rel_tol: float = 1e-4,
    abs_tol: float = 1e-9,
    require_worker_scores: bool = False,
    max_samples: int = 50,
) -> dict[str, Any]:
    """Compare offline Python `scipy` LCIA results against Rust `worker` snapshot/solver outputs."""
    try:
        py_norm = _score_map(python_scores.items())
        wk_norm = _score_map((worker_scores or {}).items())
    except ValueError as exc:
        return {
            "status": "FAIL", "error": str(exc), "compared_count": 0,
            "python_count": len(python_scores), "worker_count": len(worker_scores or {}),
        }
    if not worker_scores:
        return {
            "status": "FAIL" if require_worker_scores else "SKIPPED_NO_WORKER_SCORES",
            "python_count": len(py_norm),
            "worker_count": 0,
            "compared_count": 0,
            "mismatch_count": 0,
            "missing_in_worker_count": len(py_norm),
            "max_rel_diff": None,
            "max_abs_diff": None,
            "sample_mismatches": [],
        }

    common_keys = sorted(set(py_norm) & set(wk_norm))
    missing_in_worker = sorted(set(py_norm) - set(wk_norm))
    missing_in_python = sorted(set(wk_norm) - set(py_norm))

    mismatches: list[dict[str, Any]] = []
    max_rel_diff = 0.0
    max_abs_diff = 0.0

    for key in common_keys:
        pv = py_norm[key]
        wv = wk_norm[key]
        adiff = abs(pv - wv)
        denom = max(abs(pv), abs(wv), abs_tol)
        rdiff = adiff / denom if denom else 0.0
        if adiff > max_abs_diff:
            max_abs_diff = adiff
        if rdiff > max_rel_diff:
            max_rel_diff = rdiff
        if adiff > abs_tol and rdiff > rel_tol:
            mismatches.append(
                {
                    "key": key,
                    "python_value": pv,
                    "worker_value": wv,
                    "abs_diff": adiff,
                    "rel_diff": round(rdiff, 8),
                }
            )

    mismatches.sort(key=lambda item: (-item["rel_diff"], -item["abs_diff"], item["key"]))
    passed = bool(common_keys) and not (mismatches or missing_in_worker or missing_in_python)
    return {
        "status": "PASS" if passed else "FAIL",
        "python_count": len(py_norm),
        "worker_count": len(wk_norm),
        "compared_count": len(common_keys),
        "mismatch_count": len(mismatches),
        "missing_in_worker_count": len(missing_in_worker),
        "missing_in_python_count": len(missing_in_python),
        "max_rel_diff": round(max_rel_diff, 8),
        "max_abs_diff": max_abs_diff,
        "sample_mismatches": mismatches[:max_samples],
        "sample_missing_in_worker": missing_in_worker[:max_samples],
        "sample_missing_in_python": missing_in_python[:max_samples],
    }


def evaluate_worker_aligned_technosphere_compatibility(
    processes: Sequence[Mapping[str, Any]],
    *,
    flow_types_by_id: Mapping[str, str] | None = None,
    characterized_flow_ids: Collection[str] | None = None,
    allow_avoided_burden: bool = True,
) -> dict[str, Any]:
    """Bundle Rust `worker` C-01/C-02 compatibility checks (directional biosphere + signed technosphere)."""
    dual_ef = audit_dual_direction_elementary_flows(
        processes,
        flow_types_by_id=flow_types_by_id,
        characterized_flow_ids=characterized_flow_ids,
    )
    neg_tech = audit_negative_technosphere_exchanges(
        processes,
        flow_types_by_id=flow_types_by_id,
    )
    avoided_blocked = (
        not allow_avoided_burden and neg_tech["net_negative_avoided_channel_count"] > 0
    )
    passed = (
        dual_ef["status"] == "PASS"
        and neg_tech["status"] == "PASS"
        and not avoided_blocked
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "allow_avoided_burden": allow_avoided_burden,
        "avoided_burden_blocked": avoided_blocked,
        "dual_direction_elementary_flows": dual_ef,
        "negative_technosphere_exchanges": neg_tech,
    }
