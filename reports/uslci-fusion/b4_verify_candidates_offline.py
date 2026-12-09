#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B4d: Fail-Closed Offline Pre-Write Verification Gate for Materialized Candidates.

Runs BEFORE any CLI remote write:
  1. Dual-schema JSON validation (tidas-toolkit + tidas-spec) across 100% of candidate datasets
     (contacts, sources, flows, processes) + blocking flow/process content-hygiene checks.
  2. Strict reference closure check across all (id, version) references against candidate set
     union live DB public st=100 + retained USLCI support rows.
  3. Protected st=100 asset non-mutation/non-deletion guard.
  4. Hawkins-Simon + Tarjan SCC + Sparse LU matrix readiness gate (`validate_matrix_readiness.py`).
  5. C-12 mechanical release QA redlines (dual-direction elementary flows, negative technosphere
     inventory & sign audit, and Rust worker C-01/C-02 compatibility).
"""

from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import re
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
_REPORTS_DIR = str(Path(__file__).resolve().parent.parent)
if _REPORTS_DIR not in sys.path:
    sys.path.insert(0, _REPORTS_DIR)
import _common  # noqa: E402
from _fusion_lib import verify as fusion_verify  # noqa: E402


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
PROTECTED_ST100 = {
    ("contacts", "0dacb2f1-0b45-5a36-9e68-041480876c0d", "00.00.001"),
    ("flowproperties", "fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27", "00.00.001"),
    ("unitgroups", "da299c4d-1741-4da8-9fbd-5ccfb5e1d688", "00.00.001"),
}


def collect_global_refs(node: Any, out: list[tuple[str, str, str, str]]) -> None:
    if isinstance(node, list):
        for item in node:
            collect_global_refs(item, out)
        return
    if not isinstance(node, dict):
        return
    rt = node.get("@type")
    rid = node.get("@refObjectId")
    if isinstance(rt, str) and isinstance(rid, str):
        ver = str(node.get("@version") or "")
        sd = node.get("common:shortDescription")
        sd_txt = ""
        if isinstance(sd, dict):
            sd_txt = str(sd.get("#text") or "")
        elif isinstance(sd, list) and sd and isinstance(sd[0], dict):
            sd_txt = str(sd[0].get("#text") or "")
        out.append((rt, rid.lower(), ver, sd_txt))
    for v in node.values():
        if isinstance(v, (dict, list)):
            collect_global_refs(v, out)


def run_offline_qa_redlines(
    process_docs: list[dict[str, Any]],
    *,
    flow_types_by_id: dict[str, str],
    characterized_flow_ids: set[str] | None = None,
    allow_avoided_burden: bool = True,
) -> dict[str, Any]:
    """Run C-12 pre-write mechanical QA redlines (dual-direction EF + negative technosphere + worker C-01/C-02 compat)."""
    worker_compat = fusion_verify.evaluate_worker_aligned_technosphere_compatibility(
        process_docs,
        flow_types_by_id=flow_types_by_id,
        characterized_flow_ids=characterized_flow_ids,
        allow_avoided_burden=allow_avoided_burden,
    )
    return {
        "status": worker_compat["status"],
        "worker_aligned_compatibility": worker_compat,
    }


def _load_characterized_flow_ids(snap_dir: Path) -> set[str] | None:
    lcia_path = snap_dir / "public_lciamethods_st100.jsonl.gz"
    if not lcia_path.is_file():
        return None
    char_ids: set[str] = set()
    with gzip.open(lcia_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            lds = (row.get("json_ordered") or row.get("json") or {}).get("LCIAMethodDataSet") or {}
            facs = (lds.get("characterisationFactors") or {}).get("factor")
            if isinstance(facs, dict):
                facs = [facs]
            if not isinstance(facs, list):
                continue
            for f in facs:
                if not isinstance(f, dict):
                    continue
                fid = str(((f.get("referenceToFlowDataSet") or {}).get("@refObjectId") or "")).strip().lower()
                if fid:
                    char_ids.add(fid)
    return char_ids


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cand-subdir", default="b3_candidates")
    ap.add_argument(
        "--disallow-avoided-burden",
        action="store_true",
        help="Fail closed if any net-negative avoided-burden technosphere exchange is present.",
    )
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    cand_dir = ws / args.cand_subdir
    snap_dir = ws / "snapshot_stage_a_03"
    console_root = _common.resolve_console_root()
    contracts_dir = str(console_root / "workflows/database-change/contracts")
    if contracts_dir not in sys.path:
        sys.path.insert(0, contracts_dir)

    import validate_tidas_documents as vtd  # type: ignore[import-not-found]
    import validate_matrix_readiness as vmr  # type: ignore[import-not-found]

    # 1. Initialize official dual-schema TidasDocumentValidator (tidas-toolkit + tidas-spec)
    ws_root = _common.resolve_workspace_root()
    toolkit_schemas = ws_root / "tidas-toolkit/assets/tidas/schemas"
    spec_schemas = ws_root / "tidas-spec/assets/tidas/schemas"
    doc_validator = vtd.TidasDocumentValidator(
        schema_dirs={"tidas-tools": toolkit_schemas, "tidas-spec": spec_schemas},
        profile="both",
    )

    # 2. Load known live DB target pairs (public st=100 + retained USLCI FPs/UGs/contacts)
    known_pairs: dict[str, set[tuple[str, str]]] = {
        "contacts": {
            ("0dacb2f1-0b45-5a36-9e68-041480876c0d", "00.00.001"),
            ("d7fa0337-f279-430d-becf-7f3111a85010", "34.00.002"),
        },
        "sources": {
            ("a97a0155-0234-4b87-b4ce-a45da52f2a40", "03.00.003"),
            ("d92a1a12-2545-49e2-a585-55c259997756", "20.20.002"),
        },
        "flows": set(),
        "flowproperties": set(),
        "unitgroups": set(),
    }
    sup = json.loads((ws / "b4_resolution/support_convergence_decisions.json").read_text(encoding="utf-8"))
    for m in sup["flowproperties"].values():
        if "target_id" in m:
            known_pairs["flowproperties"].add((m["target_id"].lower(), m["version"]))
    for m in sup["unitgroups"].values():
        if "target_id" in m:
            known_pairs["unitgroups"].add((m["target_id"].lower(), m["version"]))
    flow_types_by_id: dict[str, str] = {}
    with gzip.open(snap_dir / "public_st100_flows_meta.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                r = json.loads(line)
                fid_l = str(r["id"]).lower()
                known_pairs["flows"].add((fid_l, str(r["version"])))
                if r.get("flow_type"):
                    flow_types_by_id[fid_l] = str(r["flow_type"])
    for fn, tbl in [
        ("ref_closure_contacts.jsonl.gz", "contacts"),
        ("ref_closure_sources.jsonl.gz", "sources"),
        ("ref_closure_flows.jsonl.gz", "flows"),
        ("ref_closure_flowproperties.jsonl.gz", "flowproperties"),
        ("ref_closure_unitgroups.jsonl.gz", "unitgroups"),
    ]:
        with gzip.open(snap_dir / fn, "rt", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    r = json.loads(line)
                    rid_l = str(r["id"]).lower()
                    known_pairs[tbl].add((rid_l, str(r["version"])))
                    if tbl == "flows" and r.get("flow_type"):
                        flow_types_by_id.setdefault(rid_l, str(r["flow_type"]))

    # Load candidates
    delta_entries = json.loads((cand_dir / "b3_delta_entries.json").read_text(encoding="utf-8"))
    del_cands = json.loads((cand_dir / "b3_delete_candidates.json").read_text(encoding="utf-8"))

    # Protected asset guard
    protected_violations = []
    for tbl, entries in delta_entries.items():
        for e in entries:
            key = (tbl, e["id"].lower(), e["version"])
            if key in PROTECTED_ST100:
                protected_violations.append(("mutate", key))
            known_pairs.setdefault(tbl, set()).add((e["id"].lower(), e["version"]))
    for tbl, entries in del_cands.items():
        for e in entries:
            key = (tbl, e["id"].lower(), e["version"])
            if key in PROTECTED_ST100:
                protected_violations.append(("delete", key))

    ref_type_map = {
        "contact data set": "contacts",
        "source data set": "sources",
        "flow data set": "flows",
        "flow property data set": "flowproperties",
        "unit group data set": "unitgroups",
    }

    schema_errors: list[dict[str, Any]] = []
    hygiene_errors: list[dict[str, Any]] = []
    unresolved_refs: list[dict[str, Any]] = []
    raw_uuid_sd_count = 0
    sentinel_ts_count = 0
    conversion_gap_count = 0
    matrix_records: list[Any] = []
    process_docs: list[dict[str, Any]] = []
    validated_counts = Counter()

    for tbl in ("contacts", "sources", "flows", "processes"):
        for e in delta_entries[tbl]:
            did = e["id"].lower()
            ver = e["version"]
            doc = json.loads((cand_dir / e["file"]).read_text(encoding="utf-8"))
            validated_counts[tbl] += 1

            # Dual schema + duplicate-lang + self-loop + flow hygiene validation
            raw_res = doc_validator.validate_document(
                table=tbl,
                dataset_id=did,
                version=ver,
                doc=doc,
                check_process_self_loop=True,
                strict_flow_bilingual=False,
            )
            violations = raw_res[0] if isinstance(raw_res, tuple) else raw_res
            for v in violations:
                rec = {
                    "profile": v.profile,
                    "table": v.table,
                    "id": v.dataset_id,
                    "version": v.version,
                    "path": v.path,
                    "message": str(v.message)[:240],
                }
                if v.profile == "flow-methodology":
                    hygiene_errors.append(rec)
                else:
                    schema_errors.append(rec)

            # Fast sentinel / tag scan
            raw_txt = json.dumps(doc, ensure_ascii=False)
            if "1900-01-01" in raw_txt:
                sentinel_ts_count += 1
            if "tidasimport:conversionGap" in raw_txt:
                conversion_gap_count += 1

            # Reference closure & shortDescription scan
            refs: list[tuple[str, str, str, str]] = []
            collect_global_refs(doc, refs)
            for rt, rid, rver, sd_txt in refs:
                target_tbl = ref_type_map.get(rt)
                if target_tbl and (rid, rver) not in known_pairs.get(target_tbl, set()):
                    if len(unresolved_refs) < 200:
                        unresolved_refs.append(
                            {"from_table": tbl, "from_id": did, "ref_type": rt, "ref_id": rid, "ref_version": rver}
                        )
                if sd_txt and UUID_RE.match(sd_txt.strip()):
                    raw_uuid_sd_count += 1

            if tbl == "flows":
                ft = str(
                    (((doc.get("flowDataSet") or {}).get("modellingAndValidation") or {}).get("LCIMethod") or {}).get(
                        "typeOfDataSet"
                    )
                    or ""
                )
                if ft:
                    flow_types_by_id[did] = ft
            if tbl == "processes":
                process_docs.append({"id": did, "version": ver, "doc": doc})
                matrix_records.append(
                    vmr.ProcessRecord(
                        process_id=did,
                        version=ver,
                        user_id=_common.USLCI_EXPECTED_OWNER_USER_ID,
                        doc=doc,
                    )
                )

    # 3. Hawkins-Simon + Tarjan SCC + Sparse LU matrix readiness evaluation (full solve + zero raw self-loops)
    matrix_report = vmr.evaluate_process_matrix(
        matrix_records,
        fail_on_raw_self_loop=True,
        check_solve=True,
        full_solve=True,
    )

    # 4. C-12 mechanical release QA redlines (dual-direction EF + negative technosphere + worker C-01/C-02 compat)
    characterized_flow_ids = _load_characterized_flow_ids(snap_dir)
    release_qa_redlines = run_offline_qa_redlines(
        process_docs,
        flow_types_by_id=flow_types_by_id,
        characterized_flow_ids=characterized_flow_ids,
        allow_avoided_burden=not args.disallow_avoided_burden,
    )

    summary = {
        "validated_counts": dict(validated_counts),
        "protected_asset_violations": protected_violations,
        "dual_schema_error_count": len(schema_errors),
        "flow_hygiene_blocking_count": len(hygiene_errors),
        "unresolved_ref_count": len(unresolved_refs),
        "raw_uuid_short_description_count": raw_uuid_sd_count,
        "sentinel_timestamp_count": sentinel_ts_count,
        "conversion_gap_count": conversion_gap_count,
        "matrix_readiness": {
            "status": matrix_report.get("status"),
            "metrics": matrix_report.get("metrics"),
            "blocker_count": len(matrix_report.get("blockers") or []),
            "blockers": matrix_report.get("blockers"),
            "advisory_count": len(matrix_report.get("advisories") or []),
            "solve": matrix_report.get("solve"),
        },
        "release_qa_redlines": release_qa_redlines,
        "sample_schema_errors": schema_errors[:15],
        "sample_hygiene_errors": hygiene_errors[:15],
        "sample_unresolved_refs": unresolved_refs[:15],
    }
    _common.write_json_atomic(cand_dir / "b4_offline_verification_report.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    ok = (
        len(protected_violations) == 0
        and len(schema_errors) == 0
        and len(hygiene_errors) == 0
        and len(unresolved_refs) == 0
        and sentinel_ts_count == 0
        and conversion_gap_count == 0
        and summary["matrix_readiness"]["status"] == "passed"
        and release_qa_redlines["status"] == "PASS"
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
