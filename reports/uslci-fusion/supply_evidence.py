"""Versioned D3/D4 evidence for declared exchanges, before Worker netting."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
from pathlib import Path
from typing import Any
from uuid import UUID

Row = dict[str, Any]
SCOPE = "uslci.declared_demands.v1"
DEMANDS = {("Product flow", "Input"), ("Waste flow", "Output")}
BRIDGES = {
    "Bridge Processes/USLCI to USFS": "USFS",
    "Bridge Processes/USLCI to USEEIO": "USEEIO",
    "Bridge Processes/Forestry and Forest Products to USEEIO": "USEEIO",
}


def _many(value: Any) -> list:
    return value if isinstance(value, list) else [] if value is None else [value]


def _flow(exchange: Row) -> tuple[str, str]:
    ref = exchange.get("referenceToFlowDataSet") or {}
    return str(ref.get("@refObjectId") or "").lower(), str(ref.get("@version") or "").strip()


def _sign(exchange: Row) -> str:
    raw = next((exchange[k] for k in ("resultingAmount", "meanAmount", "meanValue") if k in exchange), None)
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return "invalid"
    if not value.is_finite():
        return "invalid"
    return "zero" if not value else "negative" if value < 0 else "positive"


def _sources(workspace: Path, originals: dict[str, Row]):
    """Recover source ordinals through the actual conversion trace, including split processes."""
    manifest = workspace / "b3_candidates/b3_materialization_manifest.json"
    specs = json.loads(manifest.read_text(encoding="utf-8")).get("coproduct_specs", []) if manifest.is_file() else []
    parents = {}
    for item in specs:
        child = item["coprod_process_id"].lower()
        if child in parents or child in originals:
            raise ValueError("ambiguous co-product origin")
        parents[child] = item["parent_process_id"].lower()

    @lru_cache(maxsize=4)
    def converted(pid: str) -> dict[str, Row]:
        # UUIDs are the only supported filenames in the B2 conversion workspace.
        if str(UUID(pid)) != pid:
            raise ValueError("invalid source process id")
        path = workspace / "b2_tidas_import_raw/tidas/processes" / f"{pid}.json"
        if not path.is_file():
            return {}
        doc = json.loads(path.read_text(encoding="utf-8"))["processDataSet"]
        identity = doc["processInformation"]["dataSetInformation"]["common:UUID"]
        if identity.lower() != pid:
            raise ValueError("B2 process identity mismatch")
        entries = _many(doc["exchanges"]["exchange"])
        result = {str(x["@dataSetInternalID"]): x for x in entries}
        if len(entries) != len(result):
            raise ValueError("duplicate exchange in B2")
        return result

    @lru_cache(maxsize=1024)
    def definition(fid: str) -> tuple[str, str] | None:
        if str(UUID(fid)) != fid:
            raise ValueError("invalid source flow id")
        path = workspace / "merged_source_09_elci/flows" / f"{fid}.json"
        if not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("@id", "").lower() != fid or not doc.get("category") or not doc.get("flowType"):
            return None
        return doc["category"], doc["flowType"]

    def describe(pid: str, iid: str, fid: str, kind: str, direction: str) -> Row:
        parent = parents.get(pid, pid)
        unknown = {"bucket": "unverified", "source_process": parent, "source_internal_id": ""}
        proc = originals.get(parent)
        if not proc or proc.get("@id", "").lower() != parent:
            return unknown
        entry = converted(parent).get(iid)
        if not entry or not iid.isascii() or not iid.isdecimal() or int(iid) < 1:
            return unknown
        trace = (entry.get("common:other") or {}).get("tidasimport:sourceTrace") or {}
        raw = ((trace.get("payload") or {}).get("sourceTrace") or {}).get("exchange")
        exchanges = proc.get("exchanges") or []
        # Conversion assigns one-based ordinal IDs. openLCA internalId is a different identifier.
        if not raw or int(iid) > len(exchanges) or exchanges[int(iid) - 1] != raw or raw.get("internalId") is None:
            return unknown
        if sum(item.get("internalId") == raw["internalId"] for item in exchanges) != 1:
            return unknown
        flow = raw.get("flow") or {}
        if (_flow(entry)[0] != fid or flow.get("@id", "").lower() != fid
                or flow.get("flowType") != kind.upper().replace(" ", "_")
                or raw.get("isInput") is not (direction == "Input")
                or entry.get("exchangeDirection") != direction):
            return unknown
        record = {"source_process": parent, "source_internal_id": str(raw["internalId"])}
        source = definition(fid)
        if not source:
            return dict(record, bucket="unverified")
        if source != (flow.get("category"), flow.get("flowType")):
            return dict(record, bucket="source_conflict")
        path = source[0].split("/")
        bridge = BRIDGES.get(proc.get("category")) if direction == "Input" else None
        if not path[0] or raw.get("isQuantitativeReference"):
            return unknown
        if bridge:
            bucket = bridge
        elif path[:2] == ["Technosphere flows", "CUTOFF Flows"]:
            bucket = "cutoff"
        elif path[0] == "Ecosystem Services" and kind == "Product flow":
            bucket = "ecosystem_product"
        else:
            bucket = "other"
        return dict(record, bucket=bucket)

    return describe


def _summary(details: list[Row]) -> Row:
    counts = Counter(x["bucket"] for x in details)
    versions = {(x["flow_id"], x["flow_version"]) for x in details}
    groups = Counter((x["flow_id"], x["flow_version"], x["flow_type"], x["bucket"]) for x in details)
    top = sorted(groups.items(), key=lambda item: (-item[1], item[0]))[:25]
    return {
        "disconnected_upstream_exchanges_by_bucket": dict(counts),
        "disconnected_unique_flows_count": len(versions),
        "demand_visibility": dict(Counter(x["visibility"] for x in details)),
        "demand_signs": dict(Counter(x["amount_sign"] for x in details)),
        "top_disconnected_flows": [
            dict(flow_id=fid, flow_version=version, flow_type=kind, bucket=bucket, consumer_exchanges=n)
            for (fid, version, kind, bucket), n in top
        ],
    }


def validate_inventory(d4: Row) -> None:
    details = d4.get("unmatched_demands")
    if d4.get("demand_scope") != SCOPE or not isinstance(details, list):
        raise ValueError("Stage C1 must be rerun for versioned USLCI demand evidence")
    held = d4.get("held_demands")
    if not isinstance(held, list) or type(d4.get("untyped_exchanges")) is not int or d4["untyped_exchanges"] < 0:
        raise ValueError("incomplete USLCI inventory scope")
    for item in details:
        if ((item["flow_type"], item["direction"]) not in DEMANDS
                or item["visibility"] not in {"public", "private"}
                or item["amount_sign"] not in {"positive", "negative", "zero", "invalid"}):
            raise ValueError("invalid declared demand")
    keys = {(r["process_id"], r["process_version"], r["exchange_id"]) for r in details + held}
    if len(keys) != len(details) + len(held) or any(d4.get(k) != v for k, v in _summary(details).items()):
        raise ValueError("USLCI demand summary and exchange evidence disagree")


def assess_exchanges(process_rows: list[Row], private_rows: list[Row], public_rows: list[Row],
                     methods: list[Row], originals: dict[str, Row], workspace: Path, *,
                     held_reference_flows: frozenset[tuple[str, str]] = frozenset()) -> tuple[Row, Row]:
    """Use held reference metadata only to flag missing scope, never as a supply edge."""
    types = {}
    for rows, state, label in ((private_rows, 0, "private"), (public_rows, 100, "public")):
        for row in rows:
            if row.get("state_code") != state:
                continue
            key = row["id"].lower(), row["version"].strip()
            if not all(key) or key in types:
                raise ValueError("missing or duplicate flow identity")
            if state == 100:
                kind = row.get("flow_type")
            else:
                model = row["json_ordered"]["flowDataSet"].get("modellingAndValidation") or {}
                kind = (model.get("LCIMethod") or {}).get("typeOfDataSet")
            types[key] = label, kind
    axes = set()
    for method in methods:
        doc = method.get("json_ordered") or method.get("json") or {}
        factors = doc.get("LCIAMethodDataSet", {}).get("characterisationFactors") or {}
        for factor in _many(factors.get("factor")):
            if isinstance(factor, dict):
                axes.add((_flow(factor), str(factor.get("exchangeDirection") or "").lower()))

    records = {}
    providers = set()
    for row in process_rows:
        if row.get("state_code") != 0:
            continue
        key = row["id"].lower(), row["version"].strip()
        if not all(key) or key in records:
            raise ValueError("missing or duplicate process identity")
        doc = row["json_ordered"]["processDataSet"]
        q = str(doc["processInformation"]["quantitativeReference"]["referenceToReferenceFlow"])
        entries = _many(doc["exchanges"]["exchange"])
        by_id = {str(x["@dataSetInternalID"]): x for x in entries}
        if len(entries) != len(by_id) or q not in by_id:
            raise ValueError("duplicate exchange or unresolved quantitative reference")
        records[key] = q, by_id
        reference = _flow(by_id[q])
        if all(reference):
            providers.add(reference)

    describe = _sources(workspace, originals)
    ef = {"public": Counter(), "private": Counter()}
    hits = Counter()
    details = []
    untyped = 0
    held = []
    for (pid, version), (pivot, entries) in sorted(records.items()):
        for iid, x in entries.items():
            ref = _flow(x)
            direction = x.get("exchangeDirection")
            visibility, kind = types.get(ref, (None, None))
            if direction not in ("Input", "Output"):
                untyped += 1
            elif kind == "Elementary flow":
                ef[visibility][ref] += 1
                if (ref, direction.lower()) in axes:
                    hits[ref] += 1
            elif kind not in ("Product flow", "Waste flow"):
                untyped += 1
            elif iid != pivot and (kind, direction) in DEMANDS and ref not in providers:
                if ref in held_reference_flows:
                    held.append(dict(process_id=pid, process_version=version, exchange_id=iid,
                                     flow_id=ref[0], flow_version=ref[1]))
                    continue
                details.append(dict(
                    process_id=pid, process_version=version, exchange_id=iid,
                    flow_id=ref[0], flow_version=ref[1], flow_type=kind, direction=direction,
                    visibility=visibility, amount_sign=_sign(x),
                    **describe(pid, iid, ref[0], kind, direction),
                ))
    public, private = ef["public"], ef["private"]
    total = public.total() + private.total()
    reuse = {
        "ef_exchanges_public_st100": public.total(), "ef_exchanges_private_st0": private.total(),
        "ef_unique_public_st100": len(public), "ef_unique_private_st0": len(private),
        "ef_exchange_public_reuse_pct": round(100 * public.total() / total, 2) if total else None,
        "ef_lcia_any_method_hit_unique": len(hits), "ef_lcia_any_method_hit_exchanges": hits.total(),
        "ef_lcia_any_method_hit_exchange_pct": round(100 * hits.total() / total, 2) if total else None,
    }
    return reuse, {"demand_scope": SCOPE, "held_demands": held, "unmatched_demands": details, "untyped_exchanges": untyped,
                   **_summary(details)}
