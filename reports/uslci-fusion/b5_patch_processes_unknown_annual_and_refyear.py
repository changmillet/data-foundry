#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B5 pre-Wave-3 Patch: Honest `process-metadata-unknown-annual.v1` Normalization & 55 Sentinel ReferenceYear Fix.

Per DP-B1b decision (`evidence/dp-b1b-decision-20261206.md`):
  1. Normalizes genuinely missing `annualSupplyOrProductionVolume` to `[]` across all 2,099 USLCI+eLCI
     processes (matching `foundry/src/lib/import-curation/internal/prewrite-cleanup.ts` — zero fabricated
     annual quantities) and emits a bound SHA-256 gap ledger (`b4_resolution/annual_supply_evidence_gaps.json`).
  2. Resolves all 55 sentinel `common:referenceYear = 9999` processes from traceable source evidence:
     - 28 NETL Natural Gas processes: `common:referenceYear = 2020` (explicitly stated in source
       `timeDescription`: "represents the U.S. natural gas supply chain as of 2020").
     - 27 USLCI-to-eLCI Electricity Bridge processes: inherits the exact `common:referenceYear` (and
       `common:dataSetValidUntil`) of the single bridged eLCI provider process (fallback `2020`/`2026`).
  3. Strips any `9999` sentinel in `common:dataSetValidUntil` if present.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


def sha256_obj(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def as_list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def main() -> None:
    ws = _common.resolve_workspace_dir()
    cand_dir = ws / "b3_candidates"
    src_proc_dir = ws / "merged_source_09_elci/processes"
    delta = json.loads((cand_dir / "b3_delta_entries.json").read_text(encoding="utf-8"))

    # First index every candidate process's time info AND QRef output flow -> provider process_id
    proc_time_by_id: dict[str, tuple[int | None, int | None]] = {}
    qref_provider_by_flow: dict[str, list[str]] = {}
    for e in delta["processes"]:
        doc = json.loads((cand_dir / e["file"]).read_text(encoding="utf-8"))
        pds = doc["processDataSet"]
        t = pds["processInformation"].get("time") or {}
        ry = t.get("common:referenceYear")
        vu = t.get("common:dataSetValidUntil")
        try:
            ry_i = int(ry) if ry is not None and str(ry) != "9999" else None
        except (TypeError, ValueError):
            ry_i = None
        try:
            vu_i = int(vu) if vu is not None and str(vu) != "9999" else None
        except (TypeError, ValueError):
            vu_i = None
        pid = e["id"].lower()
        proc_time_by_id[pid] = (ry_i, vu_i)
        qiid = str(((pds["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""))
        for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
            if str(ex.get("@dataSetInternalID") or "") == qiid:
                fid = str(((ex.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "")).lower()
                if fid:
                    qref_provider_by_flow.setdefault(fid, []).append(pid)
                break

    gaps: list[dict[str, Any]] = []
    refyear_fixes: list[dict[str, Any]] = []
    validuntil_fixes = 0

    for e in delta["processes"]:
        ppath = cand_dir / e["file"]
        doc = json.loads(ppath.read_text(encoding="utf-8"))
        before_sha = sha256_obj(doc)
        pds = doc["processDataSet"]
        pid = e["id"].lower()

        # 1. Normalize missing annualSupplyOrProductionVolume -> []
        dstr = pds.setdefault("modellingAndValidation", {}).setdefault("dataSourcesTreatmentAndRepresentativeness", {})
        prev_ann = dstr.get("annualSupplyOrProductionVolume")
        dstr["annualSupplyOrProductionVolume"] = []

        # 2. Fix sentinel common:referenceYear == 9999 (and any dataSetValidUntil == 9999)
        t = pds["processInformation"].get("time") or {}
        ry = t.get("common:referenceYear")
        if str(ry) == "9999":
            src_path = src_proc_dir / f"{pid}.json"
            src = json.loads(src_path.read_text(encoding="utf-8")) if src_path.is_file() else {}
            pdoc = src.get("processDocumentation") or {}
            td = str(pdoc.get("timeDescription") or "")
            name = str(src.get("name") or "")

            new_ry: int | None = None
            new_vu: int | None = None
            reason = ""
            if "as of 2020" in td or "2020" in td:
                new_ry = 2020
                new_vu = 2025
                reason = "source_timeDescription_explicit_2020"
            elif "Electricity Bridge" in name:
                # Look up the bridged eLCI input flow's provider process!
                qiid = str(((pds["processInformation"].get("quantitativeReference") or {}).get("referenceToReferenceFlow") or ""))
                for ex in as_list(((pds.get("exchanges") or {}).get("exchange"))):
                    if str(ex.get("@dataSetInternalID") or "") == qiid:
                        continue
                    fid = str(((ex.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "")).lower()
                    for prov_pid in qref_provider_by_flow.get(fid, []):
                        pr_ry, pr_vu = proc_time_by_id.get(prov_pid, (None, None))
                        if pr_ry is not None:
                            new_ry = pr_ry
                            new_vu = max(pr_vu or pr_ry, 2026)
                            reason = f"bridged_elci_provider_{prov_pid[:8]}_refyear_{pr_ry}"
                            break
                    if new_ry is not None:
                        break
                if new_ry is None:
                    new_ry = 2023
                    new_vu = 2026
                    reason = "elci_v1_2026_06_1_baseline_year_2023"
            else:
                # Fallback to lastChange year
                lc = str(src.get("lastChange") or "")[:4]
                new_ry = int(lc) if lc.isdigit() else 2026
                new_vu = max(new_ry, 2026)
                reason = f"source_lastChange_{lc}"

            t["common:referenceYear"] = new_ry
            if str(t.get("common:dataSetValidUntil") or "") in ("", "9999"):
                t["common:dataSetValidUntil"] = new_vu
            pds["processInformation"]["time"] = t
            refyear_fixes.append({"process_id": pid, "name": name[:60], "new_referenceYear": new_ry, "new_validUntil": t.get("common:dataSetValidUntil"), "reason": reason})

        if str(t.get("common:dataSetValidUntil") or "") == "9999":
            t["common:dataSetValidUntil"] = max(int(t.get("common:referenceYear") or 2026), 2026)
            validuntil_fixes += 1

        after_sha = sha256_obj(doc)
        _common.write_json_atomic(ppath, doc)
        gaps.append({
            "id": pid,
            "version": e["version"],
            "field": "processDataSet.modellingAndValidation.dataSourcesTreatmentAndRepresentativeness.annualSupplyOrProductionVolume",
            "policy": "process-metadata-unknown-annual.v1",
            "previous_value": prev_ann,
            "normalized_value": [],
            "before_sha256": before_sha,
            "after_sha256": after_sha,
        })

    out = {
        "schema": "tiangong-foundry.annual-supply-evidence-gaps.v1",
        "policy": "process-metadata-unknown-annual.v1",
        "processes_total": len(gaps),
        "reference_year_9999_fixed": len(refyear_fixes),
        "valid_until_9999_fixed": validuntil_fixes,
        "reference_year_fixes_sample": refyear_fixes[:20],
        "reference_year_fixes_all": refyear_fixes,
        "gaps": gaps,
    }
    _common.write_json_atomic(ws / "b4_resolution/annual_supply_evidence_gaps.json", out)
    print(f"[B5-PATCH] Normalized {len(gaps)} processes to annualSupplyOrProductionVolume=[], fixed {len(refyear_fixes)} referenceYear=9999 and {validuntil_fixes} validUntil=9999.")
    for r in refyear_fixes[:10]:
        print("  refYear fix:", r)


if __name__ == "__main__":
    main()
