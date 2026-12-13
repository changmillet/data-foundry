"""Independent sparse reference for frozen, single-library fusion reports.

Scope: one reference exchange per process, implicit split-by-volume providers,
explicit cutoff of unmatched technosphere residuals, directional elementary flows.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
import math
import struct
from typing import Any

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu


Axis = tuple[str, str, str]
Factors = dict[Axis, dict[str, float]]


@dataclass
class ReferenceResult:
    supply: sparse.csc_matrix
    reference_amounts: np.ndarray
    scores: dict[str, np.ndarray]
    cutoffs: int


@dataclass(frozen=True)
class Provider:
    index: int
    location: str
    volume: float
    coefficient: float


def _finite(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        raise ValueError("missing or invalid numerical input")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("non-finite numerical input")
    return value


def _axis(fid: str, version: str, direction: str) -> Axis:
    key = (fid.strip().lower(), version.strip(), direction.strip().upper())
    if not key[0] or not key[1] or key[2] not in {"INPUT", "OUTPUT"}:
        raise ValueError(f"incomplete flow axis {key}")
    return key


def static_factors(cache: Mapping, defaults: Mapping, methods: Sequence[str]) -> Factors:
    """Overlay prepared defaults only on the designated version and direction."""
    selected = set(methods)
    seen = set()
    families = defaultdict(lambda: defaultdict(list))
    for row in cache.values():
        key = _axis(row["@refObjectId"], row["@version"], row["exchangeDirection"])
        for term in row["factor"]:
            mid = term["key"].lower()
            if mid in selected:
                families[mid][key].append(_finite(term["value"]))
    factors: Factors = {}
    for method in defaults["methods"]:
        mid = method["method_id"].lower()
        if mid not in selected:
            continue
        if mid in seen:
            raise ValueError(f"duplicate prepared method {mid}")
        seen.add(mid)
        if mid not in families:
            raise ValueError(f"missing static factor records for {mid}")
        groups = families.pop(mid)
        if len(groups) != method["default_count"] or sum(map(len, groups.values())) != method["factor_count"]:
            raise ValueError(f"factor counts differ from the prepared method {mid}")
        for term in method["alternatives"]:
            key = _axis(term["flow_id"], term["flow_version"], term["direction"])
            values = groups.pop(key, [])
            bits = bytes.fromhex(term["value_bits"])
            if len(values) != term["alternative_count"] or not any(struct.pack(">d", v) == bits for v in values):
                raise ValueError(f"unbound nonregional default for {key}, {mid}")
            factors.setdefault(key, {})[mid] = struct.unpack(">d", bits)[0]
        for key, values in groups.items():
            if len(values) != 1:
                raise ValueError(f"ambiguous factors without a prepared default for {key}, {mid}")
            factors.setdefault(key, {})[mid] = values[0]
    if selected != seen:
        raise ValueError(f"missing prepared methods {sorted(selected - seen)}")
    return factors



def provider_weights(volumes: list[float]) -> list[float]:
    """Accumulate in provider order, including on Python versions with compensated sum."""
    total = 0.0
    for value in volumes:
        total += value
    if not math.isfinite(total):
        # Each volume is positive and finite. Preserve ratios when their sum overflows.
        peak = max(volumes)
        volumes = [value / peak for value in volumes]
        total = 0.0
        for value in volumes:
            total += value
    return [value / total for value in volumes]


def exchange_location(raw: Any) -> str | None:
    """Take the first nonempty text before evaluating its geographic meaning."""
    if isinstance(raw, list):
        for item in raw:
            value = exchange_location(item)
            if value:
                return value
        return None
    if isinstance(raw, Mapping):
        raw = raw.get("@location", raw.get("#text"))
    return (raw.strip() or None) if isinstance(raw, str) else None


def supply_region(exchange: str | None, consumer: str | None, vmr: Any) -> str | None:
    """Facility labels are valid location text but cannot select suppliers."""
    for location in (exchange, consumer):
        region = vmr.parse_location_descriptor(location)
        if region.country_code or region.region_group or region.is_global:
            return region.canonical
    return None


def effective_amount(exchange: Mapping) -> float:
    for field in ("resultingAmount", "meanAmount", "meanValue"):
        if field in exchange:
            return _finite(exchange[field])
    raise ValueError("missing exchange quantity")


def _exchange_axis(exchange: Mapping) -> Axis:
    ref = exchange["referenceToFlowDataSet"]
    return _axis(ref["@refObjectId"], ref["@version"], exchange["exchangeDirection"])


def _allocation(exchange: Mapping, ref_id: str, ids: set[str]) -> float:
    if "allocations" not in exchange:
        return 1.0
    raw = exchange["allocations"]["allocation"]
    if raw == {}:
        return 1.0
    parts = raw if isinstance(raw, list) else [raw]
    fractions = {}
    for item in parts:
        target = str(item.get("@internalReferenceToCoProduct", "")).strip()
        amount = item["@allocatedFraction"]
        if not target and len(parts) == 1 and "@internalReferenceToCoProduct" not in item:
            if amount == "100%" or _finite(amount) == 100:
                return 1.0
            raise ValueError("unsupported legacy allocation without a target")
        fraction = _finite(amount) / 100.0
        if target not in ids or target in fractions or not 0 <= fraction <= 1:
            raise ValueError("invalid or duplicate allocation target or share")
        fractions[target] = fraction
    if abs(sum(fractions.values()) - 1.0) > 0.000010000001:
        raise ValueError("allocation shares must total 100 percent")
    return fractions.get(ref_id, 0.0)


def _shares(exchanges: dict[str, Mapping], ref_id: str) -> dict[str, float]:
    """Handle legacy shares on outputs separately from per-exchange allocations."""
    targeted = False
    legacy = {}
    for iid, exchange in exchanges.items():
        if "allocations" not in exchange:
            continue
        raw = exchange["allocations"]["allocation"]
        if raw == {}:
            continue
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            if "@internalReferenceToCoProduct" in item:
                targeted = True
                continue
            if len(items) != 1:
                raise ValueError("ambiguous targetless allocation")
            share = _finite(str(item["@allocatedFraction"]).strip().removesuffix("%")) / 100
            if not 0 <= share <= 1:
                raise ValueError("legacy allocation out of range")
            legacy[iid] = share
    if legacy and targeted:
        raise ValueError("mixed targeted and legacy allocations")
    if any(exchanges[i]["exchangeDirection"] == "Output" for i in legacy):
        if (any(exchanges[i]["exchangeDirection"] != "Output" for i in legacy)
                or abs(sum(legacy.values()) - 1) > 0.000010000001):
            raise ValueError("invalid legacy output shares")
        return {iid: legacy.get(ref_id, 1.0) for iid in exchanges}
    ids = set(exchanges)
    return {iid: _allocation(e, ref_id, ids) for iid, e in exchanges.items()}


def _matrix(entries: Mapping[tuple[int, int], float], shape: tuple[int, int]) -> sparse.csc_matrix:
    cells = [(r, c, _finite(value)) for (r, c), value in entries.items() if value != 0.0]
    if not cells:
        return sparse.csc_matrix(shape, dtype=float)
    rows, columns, values = zip(*cells)
    return sparse.csc_matrix((values, (rows, columns)), shape=shape)


def solve_transposed(matrix: sparse.csc_matrix, direct: np.ndarray) -> np.ndarray:
    """Solve Mᵀh = direct, refining each RHS against the original binary64 coefficients."""
    if not np.isfinite(direct).all() or not np.isfinite(matrix.data).all():
        raise ValueError("non-finite solver input")
    lu = splu(matrix)
    result = lu.solve(direct, trans="T")
    if not np.isfinite(result).all():
        raise ValueError("non-finite score")
    # A tiny LU residual can still imply a large forward error. Compute residuals
    # in decimal arithmetic and reuse one factorization for all corrections.
    coo = matrix.tocoo()
    with localcontext() as ctx:
        ctx.prec = 64
        dec = Decimal.from_float
        entries = [(int(i), int(j), dec(float(v))) for i, j, v in zip(coo.row, coo.col, coo.data)]
        for column in range(direct.shape[1]):
            rhs = [dec(float(v)) for v in direct[:, column]]
            values = [dec(float(v)) for v in result[:, column]]
            for _ in range(5):
                residual = rhs.copy()
                for row, col, coefficient in entries:
                    residual[col] -= coefficient * values[row]
                correction = lu.solve(np.asarray(residual, dtype=float), trans="T")
                if not np.isfinite(correction).all():
                    raise ValueError("non-finite residual correction")
                updated = [v + dec(float(dx)) for v, dx in zip(values, correction)]
                if all(float(a) == float(b) for a, b in zip(updated, values)):
                    break
                values = updated
            result[:, column] = values
    if not np.isfinite(result).all():
        raise ValueError("non-finite refined score")
    return result


def solve(records: Sequence, flow_types: Mapping, factors: Factors, methods: Sequence[str], vmr: Any) -> ReferenceResult:
    """Build a supply matrix from original documents and solve for one unit of each reference."""
    n = len(records)
    if not n or len(set(methods)) != len(methods) or not methods:
        raise ValueError("expected processes and unique methods")
    if len({(r.process_id, r.version) for r in records}) != n:
        raise ValueError("duplicate process version")
    if vmr.provider_geography_tier_rank("RER", "CH") != 2:
        raise ValueError("Console geography contract is stale: RER and CH must share the Europe tier")
    providers = defaultdict(list)
    pivots = []
    for index, record in enumerate(records):
        ds = record.doc["processDataSet"]
        info = ds["processInformation"]
        ref_id = str(info["quantitativeReference"]["referenceToReferenceFlow"]).strip()
        items = ds["exchanges"]["exchange"]
        exchanges = items if isinstance(items, list) else [items]
        by_id = {str(e["@dataSetInternalID"]).strip(): e for e in exchanges}
        if len(by_id) != len(exchanges) or not all(by_id) or ref_id not in by_id:
            raise ValueError(f"ambiguous exchange identity in {record.process_id}")
        ref = by_id[ref_id]
        fid, ver, direction = _exchange_axis(ref)
        quantity = effective_amount(ref)
        if flow_types.get((fid, ver), flow_types.get(fid)) not in ("Product flow", "Waste flow"):
            raise ValueError(f"unresolved or elementary reference in {record.process_id}")
        if not quantity:
            raise ValueError(f"zero quantitative reference in {record.process_id}")
        scale = _finite(1.0 / abs(quantity))
        location = str(((info.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {})
                       .get("@location") or "").strip()
        volume = vmr.parse_annual_supply_or_production_volume(record.doc)
        weight = _finite(volume) if volume and volume > 0 else 1.0
        coefficient = (-quantity if direction == "INPUT" else quantity) * scale
        providers[fid, ver].append(Provider(index, location, weight, coefficient))
        pivots.append((ref_id, by_id, scale, location, quantity))

    supply = defaultdict(float)
    inventory = defaultdict(float)
    cutoffs = 0
    for column, (ref_id, by_id, scale, location, _) in enumerate(pivots):
        net = defaultdict(list)
        shares = _shares(by_id, ref_id)
        for iid, ex in by_id.items():
            if iid == ref_id:
                continue
            axis = fid, ver, direction = _exchange_axis(ex)
            amount = _finite(effective_amount(ex) * scale * shares[iid])
            if not amount:
                continue
            kind = flow_types.get((fid, ver), flow_types.get(fid))
            if kind == "Elementary flow":
                inventory[axis, column] += amount
            elif kind in ("Product flow", "Waste flow"):
                net[axis, kind, exchange_location(ex.get("location"))].append(amount)
            else:
                raise ValueError(f"unresolved flow type for {fid}@{ver}")
        for ((fid, ver, direction), kind, anchor), quantities in net.items():
            amount = 0.0
            for value in quantities:
                amount = _finite(amount + value)
            if not amount or (min(quantities) < 0 < max(quantities)
                              and abs(amount) <= 1e-12 * max(map(abs, quantities))):
                continue
            residual = -amount if direction == "INPUT" else amount
            credit = amount < 0 and (kind, direction) in {("Product flow", "INPUT"), ("Waste flow", "OUTPUT")}
            # A normal supply balances opposite signs. Avoided burden credits
            # instead use a provider of the same sign, producing negative demand.
            positive = (residual > 0) if credit else (residual < 0)
            candidates = [p for p in providers[fid, ver] if (p.coefficient > 0) == positive]
            if not candidates:
                cutoffs += 1
                continue
            region = supply_region(anchor, location, vmr)
            ranked = [(vmr.provider_geography_tier_rank(region, p.location), p) for p in candidates]
            tier = min(rank for rank, _ in ranked)
            selected = [p for rank, p in ranked if rank == tier]
            weights = provider_weights([p.volume for p in selected])
            for p, weight in zip(selected, weights, strict=True):
                supply[p.index, column] += (-residual / p.coefficient) * weight

    a = _matrix(supply, (n, n))
    axes = {key: i for i, key in enumerate(sorted({key for key, _ in inventory}))}
    b = _matrix({(axes[key], j): v for (key, j), v in inventory.items()}, (len(axes), n))
    positions = {mid: i for i, mid in enumerate(methods)}
    c = _matrix({(positions[mid], i): v for key, i in axes.items()
                 for mid, v in factors.get(key, {}).items() if mid in positions}, (len(methods), len(axes)))
    scores = solve_transposed(sparse.eye(n, format="csc") - a, (c @ b).T.toarray())
    return ReferenceResult(a, np.array([p[-1] for p in pivots]),
                           {mid: scores[:, i] for mid, i in positions.items()}, cutoffs)
