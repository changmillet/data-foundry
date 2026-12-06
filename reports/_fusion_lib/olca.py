"""Shared local openLCA IPC benchmark, allocation, and unit-scaling helpers.

Centralizes openLCA JSON-RPC calls, key LCI flow extraction, explicit allocation
resolution (defaulting to `PHYSICAL_ALLOCATION` instead of silent `NONE`), and
unified reference flow-property unit scaling so `a2`/`a7`/`c1` stay mathematically aligned.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import math
from typing import Any
import urllib.request

DEFAULT_ALLOCATION_METHOD = "PHYSICAL_ALLOCATION"

VALID_ALLOCATION_METHODS: frozenset[str] = frozenset(
    {
        "PHYSICAL_ALLOCATION",
        "ECONOMIC_ALLOCATION",
        "CAUSAL_ALLOCATION",
        "USE_DEFAULT_ALLOCATION",
        "NO_ALLOCATION",
    }
)

_ALLOCATION_ALIASES: dict[str, str] = {
    "PHYSICAL": "PHYSICAL_ALLOCATION",
    "PHYSICAL_ALLOCATION": "PHYSICAL_ALLOCATION",
    "ECONOMIC": "ECONOMIC_ALLOCATION",
    "ECONOMIC_ALLOCATION": "ECONOMIC_ALLOCATION",
    "CAUSAL": "CAUSAL_ALLOCATION",
    "CAUSAL_ALLOCATION": "CAUSAL_ALLOCATION",
    "USE_DEFAULT": "USE_DEFAULT_ALLOCATION",
    "USE_DEFAULT_ALLOCATION": "USE_DEFAULT_ALLOCATION",
    "NO_ALLOCATION": "NO_ALLOCATION",
}

# Common unit conversion factors into canonical SI reference units (kg, MJ, m3, t*km, Item(s)).
UNIT_TO_REFERENCE_FACTOR: dict[tuple[str, str], float] = {
    ("kg", "kg"): 1.0,
    ("g", "kg"): 1e-3,
    ("mg", "kg"): 1e-6,
    ("t", "kg"): 1e3,
    ("metric ton", "kg"): 1e3,
    ("lb", "kg"): 0.45359237,
    ("sh tn", "kg"): 907.18474,
    ("short ton", "kg"): 907.18474,
    ("mj", "mj"): 1.0,
    ("kj", "mj"): 1e-3,
    ("gj", "mj"): 1e3,
    ("kwh", "mj"): 3.6,
    ("mwh", "mj"): 3600.0,
    ("btu", "mj"): 0.00105505585262,
    ("m3", "m3"): 1.0,
    ("l", "m3"): 1e-3,
    ("t*km", "t*km"): 1.0,
    ("kg*km", "t*km"): 1e-3,
    ("item(s)", "item(s)"): 1.0,
}


def rpc(
    url: str,
    method: str,
    params: Any = None,
    *,
    timeout: int = 600,
    opener: Callable[..., Any] | None = None,
) -> Any:
    """Invoke a local openLCA IPC JSON-RPC 2.0 endpoint and return `result`."""
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"content-type": "application/json"},
    )
    open_fn = urllib.request.urlopen if opener is None else opener
    with open_fn(req, timeout=timeout) as resp:
        data = json.load(resp)
    if isinstance(data, dict) and "error" in data and data["error"] is not None:
        raise RuntimeError(f"openLCA IPC RPC {method} error: {data['error']}")
    return data.get("result") if isinstance(data, dict) else data


def extract_key_lci(
    flow_values: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, float], int]:
    """Summarize key elementary flow totals (emission positive, resource negative)."""
    totals: dict[str, float] = {}
    nonzero = 0
    for fv in flow_values:
        amt = float(fv.get("amount") or 0.0)
        if amt == 0.0:
            continue
        nonzero += 1
        envi = fv.get("enviFlow")
        if isinstance(envi, Mapping) and isinstance(envi.get("flow"), Mapping):
            fl = envi["flow"]
        else:
            fl = fv.get("flow") if isinstance(fv.get("flow"), Mapping) else {}
        fname = str(fl.get("name") or "").strip()
        fcat = str(fl.get("category") or "").strip().lower()
        low = fname.lower()

        is_air = "emission/air" in fcat or ("emission" in fcat and "air" in fcat)
        is_resource = "resource" in fcat

        key: str | None = None
        if low in ("carbon dioxide", "carbon dioxide, fossil") or low.startswith(
            "carbon dioxide (fossil"
        ):
            if is_air:
                key = "CO2_air_kg"
            elif is_resource:
                key = "CO2_resource_kg"
        elif (
            "carbon dioxide" in low
            and ("biogenic" in low or "non-fossil" in low or "from soil" in low)
            and is_air
        ):
            key = "CO2_biogenic_air_kg"
        elif (low == "methane" or low.startswith("methane,") or low.startswith("methane (")) and is_air:
            key = "CH4_air_kg"
        elif low in ("dinitrogen monoxide", "nitrous oxide") and is_air:
            key = "N2O_air_kg"
        elif low in ("sulfur dioxide", "sulphur dioxide") and is_air:
            key = "SO2_air_kg"
        elif low in ("nitrogen oxides", "nitrogen dioxide") and is_air:
            key = "NOx_air_kg"
        elif ("particulate matter" in low or "particulates" in low) and "2.5" in low and is_air:
            key = "PM25_air_kg"
        elif low.startswith("water") and is_resource:
            key = "Water_resource_kg"

        if key is not None:
            totals[key] = totals.get(key, 0.0) + amt
    return totals, nonzero


def resolve_allocation_method(
    requested: str | None = None,
    *,
    process_default: str | None = None,
    default: str = DEFAULT_ALLOCATION_METHOD,
) -> str:
    """Resolve an openLCA allocation method, defaulting explicitly to `PHYSICAL_ALLOCATION`.

    Never silently falls back to `NONE`:
    - `None`, blank, or `"NONE"` resolves to `default` (`PHYSICAL_ALLOCATION`).
    - `"USE_DEFAULT_ALLOCATION"` resolves to `process_default` when valid and non-`NONE`,
      otherwise falls back explicitly to `default` (`PHYSICAL_ALLOCATION`).
    - Explicit `"NO_ALLOCATION"` is preserved only when directly requested.
    - Unknown allocation method strings raise `ValueError`.
    """
    norm_default = _ALLOCATION_ALIASES.get((default or "").strip().upper())
    if norm_default not in VALID_ALLOCATION_METHODS or norm_default == "USE_DEFAULT_ALLOCATION":
        raise ValueError(f"Invalid default allocation method: {default!r}")

    req_raw = (requested or "").strip().upper()
    if not req_raw or req_raw == "NONE":
        return norm_default

    mapped = _ALLOCATION_ALIASES.get(req_raw)
    if mapped is None:
        raise ValueError(
            f"Unsupported openLCA allocation method {requested!r}; "
            f"expected one of {sorted(VALID_ALLOCATION_METHODS)}."
        )

    if mapped == "USE_DEFAULT_ALLOCATION":
        proc_raw = (process_default or "").strip().upper()
        if not proc_raw or proc_raw == "NONE":
            return norm_default
        proc_mapped = _ALLOCATION_ALIASES.get(proc_raw)
        if proc_mapped is None or proc_mapped == "USE_DEFAULT_ALLOCATION":
            raise ValueError(
                f"Unsupported process default allocation method {process_default!r}."
            )
        return proc_mapped

    return mapped


def resolve_unit_scale_factor(source_unit: str, reference_unit: str) -> float:
    """Look up a known conversion factor from `source_unit` into `reference_unit`."""
    src = (source_unit or "").strip().lower()
    ref = (reference_unit or "").strip().lower()
    if not src or not ref:
        raise ValueError("source_unit and reference_unit must be non-empty.")
    if src == ref:
        return 1.0
    factor = UNIT_TO_REFERENCE_FACTOR.get((src, ref))
    if factor is not None:
        return factor
    inverse = UNIT_TO_REFERENCE_FACTOR.get((ref, src))
    if inverse is not None:
        return 1.0 / inverse
    raise ValueError(
        f"No built-in unit conversion from {source_unit!r} to {reference_unit!r}; "
        "pass an explicit unit_conversion_factor."
    )


def normalize_reference_flow_amount(
    amount: float,
    *,
    unit_conversion_factor: float | None = None,
    flow_property_factor: float = 1.0,
    target_unit_conversion_factor: float = 1.0,
    target_flow_property_factor: float = 1.0,
    source_unit: str | None = None,
    reference_unit: str | None = None,
) -> float:
    """Normalize an exchange/reference flow amount into the canonical reference flow-property unit.

    Formula:
        canonical_ref_amount = amount * unit_conversion_factor / flow_property_factor
        normalized_amount    = canonical_ref_amount * target_flow_property_factor / target_unit_conversion_factor

    Examples:
        - `1.0 MWh` where `unit_conversion_factor = 3600.0` (MJ/MWh) -> `3600.0 MJ`
        - `1.0 sh tn` where `unit_conversion_factor = 907.18474` (kg/sh tn) -> `907.18474 kg`
        - `1.0 L` of a flow whose mass-reference density factor is `flow_property_factor = 0.001` (m3/kg)
          and `unit_conversion_factor = 0.001` (m3/L) -> `1.0 kg`

    Fails closed on non-finite amounts or non-positive conversion/flow-property factors.
    """
    amt = float(amount)
    if not math.isfinite(amt):
        raise ValueError(f"Flow amount must be finite, got {amount!r}")

    if unit_conversion_factor is None:
        if source_unit is not None and reference_unit is not None:
            u_factor = resolve_unit_scale_factor(source_unit, reference_unit)
        else:
            u_factor = 1.0
    else:
        u_factor = float(unit_conversion_factor)

    fp_factor = float(flow_property_factor)
    tgt_u_factor = float(target_unit_conversion_factor)
    tgt_fp_factor = float(target_flow_property_factor)

    for label, val in (
        ("unit_conversion_factor", u_factor),
        ("flow_property_factor", fp_factor),
        ("target_unit_conversion_factor", tgt_u_factor),
        ("target_flow_property_factor", tgt_fp_factor),
    ):
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"{label} must be finite and > 0, got {val!r}")

    canonical_ref_amount = (amt * u_factor) / fp_factor
    return (canonical_ref_amount * tgt_fp_factor) / tgt_u_factor
