"""Source-bound Stage C openLCA comparisons and their exclusions."""

from __future__ import annotations

from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import io
import math
from pathlib import Path
from typing import Any

Row = dict[str, Any]
MIN_ABS = 1e-12  # Same ratio floor as _fusion_lib.verify.evaluate_benchmark_deviation_gate.
METRICS = {
    "ipcc": ("IPCC:AR6-100", "olca_ipcc_ar6_100", "ratio_db_vs_ipcc", "db_ef31_gwp"),
    "traci": ("TRACI:Global warming", "olca_traci_gwp", "ratio_db_vs_traci", "db_ef31_gwp"),
    "co2": ("LCI:CO2_air_kg", "olca_co2_air", "ratio_co2", "db_co2_air"),
}
COLUMNS = (
    "process_id", "process_name", "process_type", "ref_amount_tidas", "olca_ref_amount", "olca_ref_unit",
    "db_ef31_gwp", "olca_ipcc_ar6_100", "olca_traci_gwp", "ratio_db_vs_ipcc", "ratio_db_vs_traci",
    "db_co2_air", "olca_co2_air", "ratio_co2", "ipcc_status", "traci_status", "co2_status", "ref_flow_id",
)


def read_benchmarks(path: Path) -> dict[str, Row]:
    records: dict[str, Row] = {}
    with path.open(encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp)
        columns = reader.fieldnames or []
        if len(columns) != len(set(columns)) or not {"process_id", "status"} <= set(columns):
            raise ValueError("invalid benchmark header")
        for row in reader:
            pid = (row.get("process_id") or "").strip().lower()
            if not pid or pid in records or None in row or None in row.values():
                raise ValueError("missing or duplicate benchmark identity or malformed row")
            records[pid] = row
    return records


def _number(raw: Any) -> tuple[float | None, str]:
    if raw is None or not str(raw).strip():
        return None, "missing"
    text = str(raw).strip()
    if not text.isascii() or "_" in text:
        return None, "invalid"
    try:
        exact = Decimal(text)
        value = float(exact)
    except (ValueError, InvalidOperation, OverflowError):
        return None, "invalid"
    if not math.isfinite(value) or (exact != 0 and value == 0):
        return None, "invalid"
    return value, "ok"


def _demand_status(row: Row, source: Row | None, quantity: float | None) -> str:
    if row.get("status") != "ok":
        return "benchmark_failed"
    if not source:
        return "missing_source"
    if str(source.get("@id") or "").lower() != row["process_id"].strip().lower():
        return "process_mismatch"
    refs = [x for x in source.get("exchanges", []) if x.get("isQuantitativeReference") is True]
    if len(refs) != 1 or not row.get("ref_flow_id"):
        return "missing_reference"
    original = refs[0]
    if (original.get("flow") or {}).get("@id", "").lower() != row["ref_flow_id"].strip().lower():
        return "reference_mismatch"
    unit = str((original.get("unit") or {}).get("name") or "").strip()
    if not unit or unit != str(row.get("ref_unit") or "").strip():
        return "reference_unit_mismatch"
    expected, _ = _number(original.get("amount"))
    if not quantity or not expected:
        return "invalid_demand"
    if Decimal(str(original["amount"])) != Decimal(str(row["ref_amount"])):
        return "demand_mismatch"
    return "ok"


def compare(
    row: Row, source: Row | None, *, model: tuple[float, float, float] | None,
) -> Row:
    """Compare one original reference demand with its per-unit solver values."""
    quantity, _ = _number(row.get("ref_amount"))
    scope = _demand_status(row, source, quantity) if model is not None else "unmatched_process"
    values = {name: row.get(name) for name in ("process_name", "process_type", "ref_flow_id")}
    values.update(process_id=row["process_id"].strip().lower(), ref_amount_tidas=None,
                  olca_ref_unit=row.get("ref_unit"), olca_ref_amount=quantity,
                  db_ef31_gwp=None, db_co2_air=None)
    if model is not None and scope == "ok" and quantity is not None:
        reference, gwp, co2 = model
        if not reference or not all(math.isfinite(x) for x in model):
            scope = "invalid_model"
        else:
            values["ref_amount_tidas"] = reference
            for name, score in (("db_ef31_gwp", gwp), ("db_co2_air", co2)):
                product = score * quantity
                if math.isfinite(product) and (product != 0 or score == 0):
                    values[name] = product
    for name, (column, value_key, ratio_key, score_key) in METRICS.items():
        raw = row.get(column)
        if column not in row and name == "co2":
            raw = row.get("LCI:carbon dioxide")
        denominator, status = _number(raw)
        score = values[score_key]
        ratio = None
        if scope != "ok":
            status = scope
        elif score is None:
            status = "invalid_model"
        elif denominator is not None:
            if denominator == 0:
                status = "zero"
            elif abs(denominator) <= MIN_ABS:
                status = "below_threshold"
            else:
                ratio = score / denominator
                if not math.isfinite(ratio) or (not ratio and score):
                    ratio, status = None, "invalid_ratio"
        elif (status == "missing" and name == "co2" and column in row
              and str(row.get("total_lci_nonzero", "")).isdigit()):
            status = "sparse_unlisted"
        values[value_key] = denominator
        values[ratio_key] = ratio
        values[name + "_status"] = status
    return values


def record_completeness(gate: Row, rows: list[Row]) -> None:
    """Keep explicit zero checks and Worker qualification independent of missing IPCC rows."""
    missing = sum(r["ipcc_status"] not in {"ok", "zero", "below_threshold"} for r in rows)
    gate["incomplete_ipcc_records"] = missing
    if (not rows or missing) and gate["status"] == "PASS":
        gate["status"] = "INCOMPLETE"


def counts(rows: list[Row]) -> dict[str, dict[str, int]]:
    return {name: dict(Counter(row[name + "_status"] for row in rows)) for name in METRICS}


def write_detail(path: Path, rows: list[Row]) -> Row:
    with path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return {"parity_csv": str(path), "parity_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "benchmark_rows": len(rows), "comparison_counts": counts(rows)}


def read_detail(summary: Row) -> list[list[str]]:
    digest = summary.get("parity_sha256")
    if not digest:
        raise ValueError("rerun C1 for bound benchmark evidence")
    data = Path(summary["parity_csv"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("benchmark detail digest mismatch")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))
    rows = list(reader)
    if (tuple(reader.fieldnames or []) != COLUMNS or len(rows) != summary["benchmark_rows"]
            or counts(rows) != summary["comparison_counts"]
            or len({row["process_id"] for row in rows}) != len(rows)):
        raise ValueError("benchmark detail and summary disagree")
    for name, key in (("ipcc", "live_db_ef31_vs_olca_ipcc_ar6_100"),
                      ("traci", "live_db_ef31_vs_olca_traci_gwp"), ("co2", "live_db_co2_air_vs_olca_co2")):
        ratio_key = METRICS[name][2]
        if any((r[name + "_status"] == "ok") != bool(r[ratio_key]) for r in rows):
            raise ValueError("benchmark ratio eligibility mismatch")
        if summary[key]["n"] != sum(bool(r[ratio_key]) for r in rows):
            raise ValueError("benchmark denominator mismatch")
    return [list(COLUMNS)] + [[r[c] for c in COLUMNS] for r in rows]
