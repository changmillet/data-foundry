#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B5 pre-Wave-3 Patch: Converge 18 Public st=100 Flow UUID Collisions to Direct Public Reuse.

During Stage B5 Wave 2 (`flows` create), CLI 0.4.0 reference admission (`checkDatasetReferences`)
correctly flagged 18 net-new USLCI/eLCI flows (17 ILCD land-transformation elementary flows + 1
CUTOFF `Light fuel oil` product flow) with `version_outdated` because those exact UUIDs already
exist in `public st=100` at versions `03.00.004` (17 land-transformation flows, Area/m2) and
`22.00.000` (`Light fuel oil`, Mass/kg) with identical reference flow properties and 0 USLCI QRef
providers.

Rather than shadowing `public st=100` UUIDs with synthetic draft versions, this script:
  1. Removes the 18 colliding net-new draft flow candidates from `b3_candidates/flows/` and
     `b3_candidates/b3_delta_entries.json` (3,559 -> 3,541 `st=0` USLCI flows).
  2. Updates every referencing exchange in `b3_candidates/processes/*.json` to point directly to
     the authoritative `public st=100` `(id, version)` with exact `@tiangong-lca/tidas-sdk`
     `common:shortDescription` and `@uri`.
  3. Updates `b3_candidates/b3_materialization_manifest.json` and records a durable audit artifact
     under `b4_resolution/colliding_18_patch_receipt.json`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPORTS_DIR = _SCRIPT_DIR.parent
for _p in (str(_SCRIPT_DIR), str(_REPORTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import _common  # noqa: E402
from _fusion_lib import ef_guards  # noqa: E402


def as_list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _get_en_text(node: Any) -> str:
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        return str(node.get("#text") or "").strip()
    if isinstance(node, list):
        for item in node:
            if isinstance(item, dict) and str(item.get("@xml:lang") or "").lower() == "en":
                return str(item.get("#text") or "").strip()
    return ""


def rewrite_colliding_exchange_inplace(ex: dict[str, Any], info: dict[str, Any]) -> bool:
    """Apply public st=100 collision reuse and C-10 `Transformation, to` Output direction flip."""
    ref = ex.get("referenceToFlowDataSet")
    if not isinstance(ref, dict):
        return False
    fid = str(ref.get("@refObjectId") or "").lower()
    ver = str(info["version"])
    ref["@version"] = ver
    ref["@uri"] = f"../flows/{fid}_{ver}.xml"
    ref["common:shortDescription"] = info["shortDescription"]
    # C-10: Flip EF 3.1 `land use / land transformation` `to ...` flows from Input -> Output.
    sd_en = _get_en_text(info.get("shortDescription"))
    if info.get("ftype") == "Elementary flow" and ef_guards.is_land_transformation_to("", sd_en, "land transformation"):
        if str(ex.get("exchangeDirection") or "") == "Input":
            ex["exchangeDirection"] = "Output"
    return True


def main() -> None:
    ws = _common.resolve_workspace_dir()
    cand_dir = ws / "b3_candidates"
    reuse_map: dict[str, dict[str, Any]] = json.loads(
        (ws / "b4_resolution/colliding_18_reuse_map.json").read_text(encoding="utf-8")
    )
    reuse_ids = {k.lower() for k in reuse_map}
    assert len(reuse_ids) == 18, f"Expected 18 colliding flows, got {len(reuse_ids)}"

    # 1. Remove the 18 colliding draft flow files and delta entries
    delta_path = cand_dir / "b3_delta_entries.json"
    delta = json.loads(delta_path.read_text(encoding="utf-8"))
    old_flows = delta["flows"]
    kept_flows = []
    removed_flows = []
    for entry in old_flows:
        fid = entry["id"].lower()
        if fid in reuse_ids:
            removed_flows.append(entry)
            fpath = cand_dir / entry["file"]
            if fpath.exists():
                fpath.unlink()
        else:
            kept_flows.append(entry)
    delta["flows"] = kept_flows
    _common.write_json_atomic(delta_path, delta)

    # 2. Update referencing candidate process JSONs
    procs_updated = 0
    exchanges_updated = 0
    for entry in delta["processes"]:
        ppath = cand_dir / entry["file"]
        doc = json.loads(ppath.read_text(encoding="utf-8"))
        pds = doc["processDataSet"]
        exs = as_list(((pds.get("exchanges") or {}).get("exchange")))
        changed = False
        for ex in exs:
            ref = ex.get("referenceToFlowDataSet")
            if not isinstance(ref, dict):
                continue
            fid = str(ref.get("@refObjectId") or "").lower()
            if fid in reuse_map:
                if rewrite_colliding_exchange_inplace(ex, reuse_map[fid]):
                    changed = True
                    exchanges_updated += 1
        if changed:
            _common.write_json_atomic(ppath, doc)
            procs_updated += 1

    # 3. Update materialization manifest
    man_path = cand_dir / "b3_materialization_manifest.json"
    if man_path.is_file():
        man = json.loads(man_path.read_text(encoding="utf-8"))
        if isinstance(man.get("counts"), dict):
            if isinstance(man["counts"].get("flows"), dict):
                man["counts"]["flows"]["total"] = len(kept_flows)
                man["counts"]["flows"]["create"] = sum(1 for e in kept_flows if e.get("action") == "create")
                man["counts"]["flows"]["save"] = sum(1 for e in kept_flows if e.get("action") == "save")
            else:
                man["counts"]["flows"] = len(kept_flows)
        man["reused_18_public_st100_collisions"] = {
            "removed_draft_flows": len(reuse_ids),
            "processes_updated": procs_updated,
            "exchanges_updated": exchanges_updated,
            "flow_ids": sorted(reuse_ids),
        }
        _common.write_json_atomic(man_path, man)

    receipt = {
        "removed_draft_flows": len(removed_flows),
        "remaining_st0_flows": len(kept_flows),
        "processes_updated": procs_updated,
        "exchanges_updated": exchanges_updated,
        "reused_flows": {
            fid: {"version": info["version"], "ftype": info["ftype"], "ref_fp_id": info["ref_fp_id"]}
            for fid, info in sorted(reuse_map.items())
        },
    }
    _common.write_json_atomic(ws / "b4_resolution/colliding_18_patch_receipt.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
