#!/usr/bin/env python3
"""Stage A3/A4/A5/A6/A8: Comprehensive Offline Pipeline Audit on USLCI v1.2026-03.0.

Strictly offline/read-only over:
  - Stage A1 live DB snapshots (snapshot_stage_a_03/)
  - Frozen USLCI v1.2026-03.0 source package (+ embedded electricity baseline meta)
  - Historical import decisions (decisions-v6 + library-resolution-v20)
  - Live dual-schema validator (tiangong-lca-data-console) & content_hygiene (workbench)

Produces structured JSON + CSV defect ledgers under .foundry/workspaces/uslci-fusion-20261205/stage_a_audit/.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import glob
import gzip
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

FOUNDRY_ROOT = Path(__file__).resolve().parents[2]
CONSOLE_ROOT = _common.resolve_console_root()
WORKBENCH_ROOT = Path(os.environ.get("LCA_WORKBENCH_ROOT", str(CONSOLE_ROOT.parent / "tiangong-lca-workbench")))
for p in (
    str(Path(__file__).resolve().parent),
    str(CONSOLE_ROOT / "workflows/database-change/contracts"),
    str(WORKBENCH_ROOT / "bin"),
):
    if p not in sys.path:
        sys.path.insert(0, p)

import _common  # noqa: E402
import validate_tidas_documents as vtd  # type: ignore[import-not-found]  # noqa: E402
from dataset_checks import content_hygiene  # type: ignore[import-not-found]  # noqa: E402

SRC_ROOT = FOUNDRY_ROOT / "inputs/National_Renewable_Energy_Laboratory-USLCI_Database_Public"
HIST_RUN = FOUNDRY_ROOT / ".foundry/workspaces/uslci-full-import-20260612T093202Z"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def ensure_list(v: Any) -> list[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def get_lang_text(val: Any, lang: str = "en") -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    items = ensure_list(val)
    for it in items:
        if isinstance(it, dict) and str(it.get("@xml:lang", "")).lower() == lang:
            return str(it.get("#text") or "")
    for it in items:
        if isinstance(it, dict) and it.get("#text"):
            return str(it["#text"])
        if isinstance(it, str):
            return it
    return ""


def get_all_langs(val: Any) -> list[str]:
    if not val:
        return []
    out = []
    for it in ensure_list(val):
        if isinstance(it, dict) and "@xml:lang" in it:
            out.append(str(it["@xml:lang"]))
    return out


def norm_str(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (s or "").lower())).strip()


def norm_cas(s: Any) -> str:
    if not s:
        return ""
    t = re.sub(r"[^0-9-]", "", str(s).strip())
    if not t:
        return ""
    parts = t.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0])}-{int(parts[1]):02d}-{int(parts[2])}"
    return t


def parse_medium_from_olca_cat(cat: str) -> str:
    c = (cat or "").lower()
    if "resource" in c or "land" in c:
        return "resource"
    if "emission/air" in c or "/air" in c or c.startswith("air"):
        return "air"
    if "emission/water" in c or "/water" in c or c.startswith("water"):
        return "water"
    if "emission/soil" in c or "/soil" in c or "emission/ground" in c or c.startswith("soil"):
        return "soil"
    return "other"


def parse_medium_from_tidas_cls(cls_obj: Any) -> tuple[str, str]:
    """Return (coarse_medium, full_path_str) from TIDAS classificationInformation."""
    if not isinstance(cls_obj, dict):
        return ("unknown", "")
    cat_list = ensure_list(cls_obj.get("common:elementaryFlowCategorization"))
    cats: list[tuple[int, str]] = []
    for cg in cat_list:
        if not isinstance(cg, dict):
            continue
        for c in ensure_list(cg.get("common:category")):
            if isinstance(c, dict):
                lvl = int(c.get("@level", 99)) if str(c.get("@level", "")).isdigit() else 99
                cats.append((lvl, str(c.get("#text") or "")))
    if not cats:
        for cg in ensure_list(cls_obj.get("common:classification")):
            if not isinstance(cg, dict):
                continue
            for c in ensure_list(cg.get("common:class")):
                if isinstance(c, dict):
                    lvl = int(c.get("@level", 99)) if str(c.get("@level", "")).isdigit() else 99
                    cats.append((lvl, str(c.get("#text") or "")))
    cats.sort(key=lambda x: x[0])
    path = " / ".join(x[1] for x in cats if x[1])
    low = path.lower()
    # Check resource/land BEFORE soil/ground so 'Resources / Resources from ground' stays 'resource'
    if "resource" in low or "land" in low:
        return ("resource", path)
    if "air" in low:
        return ("air", path)
    if "water" in low:
        return ("water", path)
    if "soil" in low or "ground" in low:
        return ("soil", path)
    return ("other", path)


def load_source_package(universe_ids: set[str]) -> dict[str, Any]:
    """Load USLCI v1.2026-03.0 main + embedded library meta JSON-LD entities."""
    ugs: dict[str, dict[str, Any]] = {}
    unit_cf: dict[tuple[str, str], float] = {}  # (ug_id, unit_id_or_name) -> conversionFactor
    ug_ref_unit: dict[str, str] = {}
    for p in glob.glob(str(SRC_ROOT / "**/unit_groups/*.json"), recursive=True):
        d = json.load(open(p, encoding="utf-8"))
        ug_id = d["@id"]
        ugs[ug_id] = d
        for u in d.get("units", []):
            cf = float(u.get("conversionFactor", 1.0))
            if u.get("@id"):
                unit_cf[(ug_id, u["@id"])] = cf
            if u.get("name"):
                unit_cf[(ug_id, u["name"])] = cf
            if u.get("isRefUnit"):
                ug_ref_unit[ug_id] = u.get("name", "")

    fps: dict[str, dict[str, Any]] = {}
    for p in glob.glob(str(SRC_ROOT / "**/flow_properties/*.json"), recursive=True):
        d = json.load(open(p, encoding="utf-8"))
        fps[d["@id"]] = d

    flows: dict[str, dict[str, Any]] = {}
    for p in glob.glob(str(SRC_ROOT / "**/flows/*.json"), recursive=True):
        d = json.load(open(p, encoding="utf-8"))
        flows[d["@id"]] = d

    procs: dict[str, dict[str, Any]] = {}
    proc_is_lib: dict[str, bool] = {}
    for p in glob.glob(str(SRC_ROOT / "**/processes/*.json"), recursive=True):
        pid = Path(p).stem
        if pid not in universe_ids:
            continue
        procs[pid] = json.load(open(p, encoding="utf-8"))
        proc_is_lib[pid] = "/libraries/" in p

    return {
        "unit_groups": ugs,
        "unit_cf": unit_cf,
        "ug_ref_unit": ug_ref_unit,
        "flow_properties": fps,
        "flows": flows,
        "processes": procs,
        "proc_is_lib": proc_is_lib,
    }


def src_exchange_to_flow_ref_unit(
    ex: dict[str, Any],
    src: dict[str, Any],
) -> tuple[float, str, str, str]:
    """Compute source exchange amount normalized to source flow's reference flow property & reference unit.

    Returns (normalized_amount, ref_fp_name, ref_unit_name, ex_unit_name).
    """
    amt = float(ex.get("amount") or 0.0)
    fid = (ex.get("flow") or {}).get("@id", "")
    fl = src["flows"].get(fid, {})
    ex_fp_id = (ex.get("flowProperty") or {}).get("@id", "")
    ex_unit = ex.get("unit") or {}
    ex_unit_id = ex_unit.get("@id", "")
    ex_unit_name = ex_unit.get("name", "")

    # Reference flow property of the flow
    ref_fp_id = ""
    ref_fp_factor = 1.0
    ex_fp_factor = 1.0
    for fpf in fl.get("flowProperties", []):
        fp_id = (fpf.get("flowProperty") or {}).get("@id", "")
        fac = float(fpf.get("conversionFactor", 1.0))
        if fpf.get("isRefFlowProperty"):
            ref_fp_id = fp_id
            ref_fp_factor = fac
        if fp_id == ex_fp_id:
            ex_fp_factor = fac
    if not ref_fp_id:
        ref_fp_id = ex_fp_id

    # Convert exchange unit to exchange FP's reference unit
    ex_fp = src["flow_properties"].get(ex_fp_id or ref_fp_id, {})
    ex_ug_id = (ex_fp.get("unitGroup") or {}).get("@id", "")
    u_cf = src["unit_cf"].get((ex_ug_id, ex_unit_id), src["unit_cf"].get((ex_ug_id, ex_unit_name), 1.0))
    amt_in_ex_fp_ref = amt * u_cf

    # Convert from exchange FP to flow's reference FP: amount_ref = amount_ex / ex_fp_factor * ref_fp_factor
    if ex_fp_id and ref_fp_id and ex_fp_id != ref_fp_id and ex_fp_factor != 0:
        amt_norm = amt_in_ex_fp_ref * (ref_fp_factor / ex_fp_factor)
    else:
        amt_norm = amt_in_ex_fp_ref

    ref_fp = src["flow_properties"].get(ref_fp_id, {})
    ref_ug_id = (ref_fp.get("unitGroup") or {}).get("@id", "")
    ref_fp_name = ref_fp.get("name", "")
    ref_unit_name = src["ug_ref_unit"].get(ref_ug_id, "")
    return (amt_norm, ref_fp_name, ref_unit_name, ex_unit_name)


def load_jsonl_gz(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


def extract_tidas_flow_ref_fp_unit(
    flow_doc: dict[str, Any],
    fp_by_id: dict[str, dict[str, Any]],
    ug_by_id: dict[str, dict[str, Any]],
) -> tuple[str, str, str]:
    """Return (fp_id, fp_name, ref_unit_name) for a TIDAS flowDataSet."""
    fds = flow_doc.get("flowDataSet") or {}
    qref = (fds.get("flowInformation") or {}).get("quantitativeReference") or {}
    ref_idx = str(qref.get("referenceToReferenceFlowProperty") or "0")
    fps = ensure_list((fds.get("flowProperties") or {}).get("flowProperty"))
    chosen = None
    for fp in fps:
        if isinstance(fp, dict) and str(fp.get("@dataSetInternalID", "")) == ref_idx:
            chosen = fp
            break
    if chosen is None and fps:
        chosen = fps[0]
    if not isinstance(chosen, dict):
        return ("", "", "")
    ref = chosen.get("referenceToFlowPropertyDataSet") or {}
    fp_id = str(ref.get("@refObjectId") or "")
    fp_name = get_lang_text(ref.get("common:shortDescription"))
    fp_rec = fp_by_id.get(fp_id)
    unit_name = ""
    if fp_rec:
        fpds = (fp_rec.get("json_ordered") or {}).get("flowPropertyDataSet") or {}
        if not fp_name:
            fp_name = get_lang_text(
                ((fpds.get("flowPropertiesInformation") or {}).get("dataSetInformation") or {}).get("common:name")
            )
        ug_ref = (
            ((fpds.get("flowPropertiesInformation") or {}).get("quantitativeReference") or {}).get(
                "referenceToReferenceUnitGroup"
            )
            or {}
        )
        ug_id = str(ug_ref.get("@refObjectId") or "")
        ug_rec = ug_by_id.get(ug_id)
        if ug_rec:
            ugds = (ug_rec.get("json_ordered") or {}).get("unitGroupDataSet") or {}
            ref_uidx = str(
                ((ugds.get("unitGroupInformation") or {}).get("quantitativeReference") or {}).get(
                    "referenceToReferenceUnit"
                )
                or "0"
            )
            for u in ensure_list((ugds.get("units") or {}).get("unit")):
                if isinstance(u, dict) and str(u.get("@dataSetInternalID", "")) == ref_uidx:
                    unit_name = str(u.get("name") or "")
                    break
    return (fp_id, fp_name, unit_name)


def load_historical_decisions() -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load decisions-v6 identity decisions and library-resolution-v20 exchange rewrites."""
    ai_or_rule_by_src_flow: dict[str, dict[str, Any]] = {}
    dec_path = HIST_RUN / "decisions-v6/identity-decisions.jsonl"
    if dec_path.is_file():
        with dec_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = json.loads(line)
                fid = d.get("dataset_id") or d.get("source_flow_id") or ""
                if fid:
                    ai_or_rule_by_src_flow[fid] = d

    rewrites: dict[tuple[str, str], dict[str, Any]] = {}
    rw_path = HIST_RUN / "library-resolution-v20/exchange-reference-rewrites.jsonl"
    if rw_path.is_file():
        with rw_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = json.loads(line)
                pid = d.get("process_id") or d.get("scope_process_id") or ""
                sfid = d.get("source_flow_id") or d.get("from_flow_id") or ""
                if pid and sfid:
                    rewrites[(pid, sfid)] = d
    return ai_or_rule_by_src_flow, rewrites


def normalize_unit_symbol(u: str) -> str:
    s = (u or "").strip().lower()
    mapping = {
        "item(s)": "items",
        "item": "items",
        "p": "items",
        "unit": "items",
        "pcs": "items",
        "m2*a": "m2*a",
        "m2*yr": "m2*a",
        "m2a": "m2*a",
        "m2*year": "m2*a",
        "m2*y": "m2*a",
        "m2": "m2",
        "m3": "m3",
        "mj": "mj",
        "kwh": "kwh",
        "kg": "kg",
        "g": "g",
        "t": "t",
        "kbq": "kbq",
        "bq": "bq",
        "t*km": "t*km",
        "kg*km": "kg*km",
        "p*km": "p*km",
        "person*km": "p*km",
        "km": "km",
        "m": "m",
        "h": "h",
        "hr": "h",
        "a": "a",
        "yr": "a",
        "usd": "usd",
    }
    return mapping.get(s, s)


def main() -> None:
    ws = _common.resolve_workspace_dir()
    snap_dir = ws / "snapshot_stage_a_03"
    out_dir = ws / "stage_a_audit"
    out_dir.mkdir(parents=True, exist_ok=True)

    universe_ids = {
        l.strip()
        for l in (HIST_RUN / "universe-v1/universe-process-ids.txt").read_text(encoding="utf-8").splitlines()
        if l.strip()
    }
    print(f"[A3] Loading source package ({len(universe_ids)} universe processes)...", flush=True)
    src = load_source_package(universe_ids)
    print(
        f"[A3] Source loaded: procs={len(src['processes'])} flows={len(src['flows'])} fps={len(src['flow_properties'])} ugs={len(src['unit_groups'])}",
        flush=True,
    )

    print("[A3] Loading Stage A1 DB snapshots...", flush=True)
    db_procs = load_jsonl_gz(snap_dir / "uslci_processes.jsonl.gz")
    db_flows = load_jsonl_gz(snap_dir / "uslci_flows.jsonl.gz")
    db_sources = load_jsonl_gz(snap_dir / "uslci_sources.jsonl.gz")
    db_contacts = load_jsonl_gz(snap_dir / "uslci_contacts.jsonl.gz")
    db_fps = load_jsonl_gz(snap_dir / "uslci_flowproperties.jsonl.gz")
    db_ugs = load_jsonl_gz(snap_dir / "uslci_unitgroups.jsonl.gz")

    ref_flows = load_jsonl_gz(snap_dir / "ref_closure_flows.jsonl.gz")
    ref_sources = load_jsonl_gz(snap_dir / "ref_closure_sources.jsonl.gz")
    ref_contacts = load_jsonl_gz(snap_dir / "ref_closure_contacts.jsonl.gz")
    ref_fps = load_jsonl_gz(snap_dir / "ref_closure_flowproperties.jsonl.gz")
    ref_ugs = load_jsonl_gz(snap_dir / "ref_closure_unitgroups.jsonl.gz")

    # Index all visible entities (owner + ref closure) by (id, version) and by id
    all_by_tbl_key: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
    all_by_tbl_id: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for tbl, recs in (
        ("processes", db_procs),
        ("flows", db_flows + ref_flows),
        ("sources", db_sources + ref_sources),
        ("contacts", db_contacts + ref_contacts),
        ("flowproperties", db_fps + ref_fps),
        ("unitgroups", db_ugs + ref_ugs),
    ):
        for r in recs:
            all_by_tbl_key[tbl][(r["id"], r["version"])] = r
            # Prefer st=100 or latest version when indexing by id alone
            prev = all_by_tbl_id[tbl].get(r["id"])
            if prev is None or (r["state_code"] == 100 and prev["state_code"] != 100) or r["version"] > prev["version"]:
                all_by_tbl_id[tbl][r["id"]] = r

    # Pre-compute reference FP & unit for every flow in owner + ref_closure
    flow_ref_fp_unit: dict[tuple[str, str], tuple[str, str, str]] = {}
    for (fid, fver), frec in all_by_tbl_key["flows"].items():
        flow_ref_fp_unit[(fid, fver)] = extract_tidas_flow_ref_fp_unit(
            frec["json_ordered"], all_by_tbl_id["flowproperties"], all_by_tbl_id["unitgroups"]
        )

    # =========================================================================
    # 1. DUAL-SCHEMA + CONTENT HYGIENE + CLOSURE + METADATA (D2 / D7 / D9)
    # =========================================================================
    print("[A5] Running dual-schema validator (tidas-toolkit + tidas-spec) & content_hygiene...", flush=True)
    validator = vtd.TidasDocumentValidator.from_environment(profile="both", repo_root=CONSOLE_ROOT)
    schema_stats: dict[str, Counter[str]] = defaultdict(Counter)
    schema_failures: list[dict[str, Any]] = []
    hygiene_stats: dict[str, Counter[str]] = defaultdict(Counter)
    hygiene_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)

    d7_stats: Counter[str] = Counter()
    d9_stats: Counter[str] = Counter()
    dangling_refs: list[dict[str, Any]] = []
    uuid_shortdesc_hits: list[dict[str, Any]] = []
    inbound_refs: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)

    tbl_to_vtd_type = {
        "processes": "processes",
        "flows": "flows",
        "sources": "sources",
        "contacts": "contacts",
        "flowproperties": "flowproperties",
        "unitgroups": "unitgroups",
    }
    ref_type_map = {
        "process data set": "processes",
        "flow data set": "flows",
        "source data set": "sources",
        "contact data set": "contacts",
        "flow property data set": "flowproperties",
        "unit group data set": "unitgroups",
    }

    def scan_doc_refs_and_hygiene(tbl: str, rec: dict[str, Any]) -> None:
        doc = rec["json_ordered"]
        rid, ver, sc = rec["id"], rec["version"], rec["state_code"]
        if sc != 0:
            return
        # Dual schema
        blocking, advisory = validator.validate_document(
            table=tbl_to_vtd_type[tbl],
            dataset_id=rid,
            version=ver,
            doc=doc,
            check_json_sync=False,
        )
        if not blocking:
            schema_stats[tbl]["pass"] += 1
        else:
            schema_stats[tbl]["fail"] += 1
            for err in blocking[:5]:
                code = getattr(err, "code", None) or getattr(err, "profile", "err")
                epath = getattr(err, "path", "") or getattr(err, "json_path", "")
                schema_stats[tbl][f"err:{code}:{str(epath)[:60]}"] += 1
            e0 = blocking[0]
            schema_failures.append(
                {
                    "table": tbl,
                    "id": rid,
                    "version": ver,
                    "error_count": len(blocking),
                    "first_error": f"{getattr(e0, 'code', '')}|{getattr(e0, 'path', '')}|{getattr(e0, 'message', str(e0))[:140]}",
                }
            )
        if advisory:
            schema_stats[tbl]["with_advisory"] += 1
        # Content hygiene
        try:
            hyg = content_hygiene.check_native_dataset_hygiene(doc, f"{tbl}/{rid}@{ver}")
        except Exception as exc:
            hyg = [{"code": f"hygiene_exception:{type(exc).__name__}", "message": str(exc)[:120]}]
        if not hyg:
            hygiene_stats[tbl]["clean"] += 1
        else:
            hygiene_stats[tbl]["with_issues"] += 1
            for hi in hyg:
                code = str(hi.get("code", "unknown"))
                hygiene_stats[tbl][f"code:{code}"] += 1
                if len(hygiene_samples[code]) < 10:
                    hygiene_samples[code].append({"table": tbl, "id": rid, "version": ver, "detail": hi})

        # Walk JSON for refs, @xml:lang dups, .foundry paths, sentinel timestamps, UUID shortDescription
        raw_txt = json.dumps(doc, ensure_ascii=False)
        if ".foundry" in raw_txt:
            d9_stats[f"{tbl}_has_dot_foundry_path"] += 1
        if "1900-01-01" in raw_txt:
            d7_stats[f"{tbl}_sentinel_1900"] += 1
        if "9999" in raw_txt and '"referenceYear": 9999' in raw_txt:
            d7_stats[f"{tbl}_sentinel_refyear_9999"] += 1
        if "importTraceSummary" in raw_txt:
            d9_stats[f"{tbl}_has_importTraceSummary"] += 1
        if "sourceTrace" in raw_txt:
            d9_stats[f"{tbl}_has_sourceTrace"] += 1
        if "missing-data-sentinel" in raw_txt:
            d7_stats[f"{tbl}_missing_data_sentinel"] += 1

        stack: list[tuple[str, Any]] = [("", doc)]
        while stack:
            path, cur = stack.pop()
            if isinstance(cur, dict):
                ref_id = cur.get("@refObjectId")
                if isinstance(ref_id, str) and ref_id.strip():
                    rtype = str(cur.get("@type") or "").strip().lower()
                    rver = str(cur.get("@version") or "").strip()
                    tt = ref_type_map.get(rtype)
                    if tt:
                        inbound_refs[tt][(ref_id.strip(), rver)] += 1
                        if (ref_id.strip(), rver) not in all_by_tbl_key[tt]:
                            dangling_refs.append(
                                {
                                    "source_table": tbl,
                                    "source_id": rid,
                                    "path": path,
                                    "target_table": tt,
                                    "target_id": ref_id.strip(),
                                    "target_version": rver,
                                    "id_exists_other_ver": ref_id.strip() in all_by_tbl_id[tt],
                                }
                            )
                    sd = get_lang_text(cur.get("common:shortDescription"))
                    if sd and UUID_RE.match(sd.strip()):
                        d9_stats[f"{tbl}_uuid_shortDescription"] += 1
                        if len(uuid_shortdesc_hits) < 30:
                            uuid_shortdesc_hits.append(
                                {"table": tbl, "id": rid, "path": path, "ref_id": ref_id, "shortDescription": sd}
                            )
                for k, v in cur.items():
                    if isinstance(v, (dict, list)):
                        stack.append((f"{path}.{k}" if path else k, v))
            elif isinstance(cur, list):
                # Check duplicate @xml:lang in StringMultiLang arrays
                if cur and all(isinstance(x, dict) and "@xml:lang" in x for x in cur):
                    langs = [str(x["@xml:lang"]).lower() for x in cur]
                    if len(langs) != len(set(langs)):
                        d7_stats[f"{tbl}_duplicate_xml_lang"] += 1
                for i, item in enumerate(cur):
                    if isinstance(item, (dict, list)):
                        stack.append((f"{path}[{i}]", item))

    for tbl, recs in (
        ("processes", db_procs),
        ("flows", db_flows),
        ("sources", db_sources),
        ("contacts", db_contacts),
        ("flowproperties", db_fps),
        ("unitgroups", db_ugs),
    ):
        for r in recs:
            scan_doc_refs_and_hygiene(tbl, r)
            if r["state_code"] != 0:
                continue
            if r["json_eq_ordered"] is False:
                d7_stats[f"{tbl}_json_ne_json_ordered"] += 1
            if r["rule_verification"] is not True:
                d7_stats[f"{tbl}_rv_not_true"] += 1

    # Check orphans (st=0 USLCI entities with 0 inbound references from USLCI st=0)
    orphan_counts: dict[str, int] = {}
    orphan_examples: dict[str, list[str]] = defaultdict(list)
    for tbl, recs in (
        ("flows", db_flows),
        ("sources", db_sources),
        ("flowproperties", db_fps),
        ("unitgroups", db_ugs),
    ):
        cnt = 0
        for r in recs:
            if r["state_code"] != 0:
                continue
            if inbound_refs[tbl].get((r["id"], r["version"]), 0) == 0:
                cnt += 1
                if len(orphan_examples[tbl]) < 15:
                    orphan_examples[tbl].append(f"{r['id']}@{r['version']}")
        orphan_counts[tbl] = cnt

    # Metadata & language stats on processes and flows
    for r in db_procs:
        if r["state_code"] != 0:
            continue
        pds = r["json_ordered"].get("processDataSet") or {}
        dsi = (pds.get("processInformation") or {}).get("dataSetInformation") or {}
        nm = dsi.get("name") or {}
        if "zh" in [l.lower() for l in get_all_langs(nm.get("baseName"))]:
            d7_stats["proc_has_zh_baseName"] += 1
        if "en" in [l.lower() for l in get_all_langs(nm.get("baseName"))]:
            d7_stats["proc_has_en_baseName"] += 1
        if nm.get("treatmentStandardsRoutes"):
            d7_stats["proc_has_tsr"] += 1
        if nm.get("mixAndLocationTypes"):
            d7_stats["proc_has_mlt"] += 1
        if ";" in get_lang_text(nm.get("baseName")):
            d7_stats["proc_baseName_contains_semicolon"] += 1
        loc = ((pds.get("processInformation") or {}).get("geography") or {}).get(
            "locationOfOperationSupplyOrProduction"
        ) or {}
        d7_stats[f"proc_loc_present:{bool(loc.get('@location'))}"] += 1
        if dsi.get("classificationInformation"):
            d7_stats["proc_has_classification"] += 1
        pt = ((pds.get("modellingAndValidation") or {}).get("LCIMethodAndAllocation") or {}).get("typeOfDataSet") or "<NULL>"
        d7_stats[f"proc_typeOfDataSet:{pt}"] += 1

    for r in db_flows:
        if r["state_code"] != 0:
            continue
        fds = r["json_ordered"].get("flowDataSet") or {}
        dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
        nm = dsi.get("name") or {}
        if "zh" in [l.lower() for l in get_all_langs(nm.get("baseName"))]:
            d7_stats["flow_has_zh_baseName"] += 1
        if ";" in get_lang_text(nm.get("baseName")):
            d7_stats["flow_baseName_contains_semicolon"] += 1
        ft = ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "<NULL>"
        d7_stats[f"flow_typeOfDataSet:{ft}"] += 1

    # =========================================================================
    # 2. D1 SOURCE PACKAGE FIDELITY & D3 REUSE ACCURACY (EXCHANGE-BY-EXCHANGE)
    # =========================================================================
    print("[A3/A4] Running exchange-by-exchange fidelity & reuse accuracy audit...", flush=True)
    ai_decisions, v20_rewrites = load_historical_decisions()

    d1_stats: Counter[str] = Counter()
    d1_amount_mismatches: list[dict[str, Any]] = []
    d3_reuse_pairs: dict[tuple[str, str, str], dict[str, Any]] = {}  # (src_fid, db_fid, db_fver) -> info
    d3_exchange_stats: Counter[str] = Counter()
    unit_scale_bugs: list[dict[str, Any]] = []

    db_proc_by_id = {r["id"]: r for r in db_procs if r["state_code"] == 0}

    for pid, sp in src["processes"].items():
        dbrec = db_proc_by_id.get(pid)
        if not dbrec:
            d1_stats["missing_process_in_db"] += 1
            continue
        pds = dbrec["json_ordered"].get("processDataSet") or {}
        db_exs = ensure_list((pds.get("exchanges") or {}).get("exchange"))
        src_exs = sp.get("exchanges", [])
        if len(db_exs) == len(src_exs):
            d1_stats["proc_exchange_count_exact"] += 1
        else:
            d1_stats["proc_exchange_count_mismatch"] += 1

        # Process type check
        sp_type = sp.get("processType", "")
        db_type = ((pds.get("modellingAndValidation") or {}).get("LCIMethodAndAllocation") or {}).get("typeOfDataSet") or ""
        if (sp_type == "UNIT_PROCESS" and "Unit process" in db_type) or (sp_type == "LCI_RESULT" and db_type == "LCI result"):
            d1_stats["proc_type_match"] += 1
        else:
            d1_stats[f"proc_type_mismatch:{sp_type}->{db_type}"] += 1

        # Rich fields: allocationFactors, dqEntry, reviews
        if sp.get("allocationFactors"):
            d1_stats["src_procs_with_allocations"] += 1
            db_alloc_exs = [e for e in db_exs if isinstance(e, dict) and e.get("allocations")]
            if db_alloc_exs:
                d1_stats["db_procs_with_allocations_preserved"] += 1
                # Check fraction sums per exchange
                bad_sum = 0
                for ae in db_alloc_exs:
                    allocs = ensure_list((ae.get("allocations") or {}).get("allocation"))
                    s = sum(float(a.get("@allocatedFraction", 0.0)) for a in allocs if isinstance(a, dict))
                    if abs(s - 100.0) > 0.5:
                        bad_sum += 1
                if bad_sum:
                    d1_stats["db_procs_with_allocation_sum_ne_100"] += 1
            else:
                d1_stats["db_procs_with_allocations_LOST"] += 1

        if sp.get("dqEntry"):
            d1_stats["src_procs_with_dqEntry"] += 1
            revs = ensure_list(((pds.get("modellingAndValidation") or {}).get("validation") or {}).get("review"))
            has_dqi = any(isinstance(rv, dict) and rv.get("common:dataQualityIndicators") for rv in revs)
            d1_stats["db_procs_with_dqi_preserved" if has_dqi else "db_procs_with_dqi_LOST"] += 1

        doc_reviews = (sp.get("processDocumentation") or {}).get("reviews") or []
        if doc_reviews:
            d1_stats["src_procs_with_reviews"] += 1
            revs = ensure_list(((pds.get("modellingAndValidation") or {}).get("validation") or {}).get("review"))
            d1_stats["db_procs_with_reviews_preserved" if revs else "db_procs_with_reviews_LOST"] += 1

        # QRef check
        qref_id = str(((pds.get("processInformation") or {}).get("quantitativeReference") or {}).get("referenceToReferenceFlow") or "")
        src_qrefs = [e for e in src_exs if e.get("isQuantitativeReference")]
        db_qrefs = [e for e in db_exs if isinstance(e, dict) and str(e.get("@dataSetInternalID", "")) == qref_id]
        if len(src_qrefs) == 1 and len(db_qrefs) == 1:
            d1_stats["proc_qref_present"] += 1
        else:
            d1_stats["proc_qref_missing_or_multi"] += 1

        # openLCA converter emits TIDAS exchanges in exact src["exchanges"] array order
        # (renumbering @dataSetInternalID = "1".."N"); use positional match when lengths match,
        # falling back to @dataSetInternalID if lengths ever differ.
        db_by_iid = {str(e.get("@dataSetInternalID", "")): e for e in db_exs if isinstance(e, dict)}
        same_len = len(db_exs) == len(src_exs)
        for idx, se in enumerate(src_exs):
            iid = str(se.get("internalId", ""))
            de = db_exs[idx] if same_len else db_by_iid.get(iid)
            if de is None:
                d1_stats["exchange_unmatched"] += 1
                continue

            if se.get("amountFormula"):
                d1_stats["src_exchanges_with_amountFormula"] += 1
            if se.get("uncertainty"):
                d1_stats["src_exchanges_with_uncertainty"] += 1
                if de.get("uncertaintyDistributionType") or de.get("relativeStandardDeviation95In") is not None or de.get("minimumAmount") is not None:
                    d1_stats["db_exchanges_uncertainty_preserved"] += 1
                else:
                    d1_stats["db_exchanges_uncertainty_LOST"] += 1

            # Comment truncation check
            scmt = str(se.get("description") or "")
            dcmt = get_lang_text(de.get("generalComment"))
            if len(scmt) > 500:
                d1_stats["src_exchange_comment_gt_500"] += 1
                if len(dcmt) <= 500:
                    d1_stats["db_exchange_comment_truncated_to_500"] += 1

            # Direction check
            s_dir = "Input" if se.get("isInput") else "Output"
            d_dir = str(de.get("exchangeDirection") or "")
            if s_dir == d_dir:
                d1_stats["exchange_direction_exact"] += 1
            else:
                d1_stats["exchange_direction_mismatch"] += 1

            # Amount & unit check
            s_amt_norm, s_fp_name, s_ref_unit, s_ex_unit = src_exchange_to_flow_ref_unit(se, src)
            try:
                d_amt = float(de.get("meanAmount"))
            except (TypeError, ValueError):
                d_amt = math.nan

            ref = de.get("referenceToFlowDataSet") or {}
            db_fid = str(ref.get("@refObjectId") or "")
            db_fver = str(ref.get("@version") or "")
            sfid = (se.get("flow") or {}).get("@id", "")
            sfl = src["flows"].get(sfid, {})
            sf_type = sfl.get("flowType", "")

            dbfrec = all_by_tbl_key["flows"].get((db_fid, db_fver))
            db_fp_id, db_fp_name, db_ref_unit = flow_ref_fp_unit.get((db_fid, db_fver), ("", "", ""))
            is_public_reuse = bool(dbfrec and dbfrec["state_code"] == 100)

            rel_diff = (
                0.0
                if (s_amt_norm == 0.0 and d_amt == 0.0)
                else abs(d_amt - s_amt_norm) / max(abs(s_amt_norm), abs(d_amt), 1e-30)
            )
            amt_ok = not math.isnan(d_amt) and rel_diff <= 1e-4
            if amt_ok:
                d1_stats["exchange_amount_exact"] += 1
            else:
                d1_stats["exchange_amount_mismatch"] += 1
                ratio = (d_amt / s_amt_norm) if (s_amt_norm not in (0.0, math.nan) and not math.isnan(d_amt)) else None
                d1_amount_mismatches.append(
                    {
                        "process_id": pid,
                        "process_name": sp.get("name", "")[:80],
                        "internal_id": iid,
                        "src_flow_id": sfid,
                        "src_flow_name": sfl.get("name", "")[:80],
                        "src_flow_type": sf_type,
                        "db_flow_id": db_fid,
                        "db_flow_ver": db_fver,
                        "is_public_reuse": is_public_reuse,
                        "src_ex_unit": s_ex_unit,
                        "src_ref_unit": s_ref_unit,
                        "db_ref_unit": db_ref_unit,
                        "src_amt_norm": s_amt_norm,
                        "db_amt": d_amt,
                        "ratio_db_over_src": round(ratio, 6) if ratio is not None else None,
                    }
                )

            # Check unit/FP alignment between source flow ref unit and DB target flow ref unit!
            su_norm = normalize_unit_symbol(s_ref_unit)
            du_norm = normalize_unit_symbol(db_ref_unit)
            unit_match = su_norm == du_norm
            if is_public_reuse:
                d3_exchange_stats[f"reuse_{sf_type}_total"] += 1
                if not unit_match:
                    d3_exchange_stats[f"reuse_{sf_type}_ref_unit_diff"] += 1
                    if amt_ok:
                        # Source amount wasn't rescaled even though canonical flow has a DIFFERENT ref unit!!
                        d3_exchange_stats[f"reuse_{sf_type}_UNIT_MISMATCH_UNSCALED_BUG"] += 1
                        unit_scale_bugs.append(
                            {
                                "process_id": pid,
                                "src_flow_id": sfid,
                                "src_flow_name": sfl.get("name", ""),
                                "src_fp": s_fp_name,
                                "src_ref_unit": s_ref_unit,
                                "db_flow_id": db_fid,
                                "db_flow_ver": db_fver,
                                "db_fp": db_fp_name,
                                "db_ref_unit": db_ref_unit,
                                "src_amt_norm": s_amt_norm,
                                "db_amt": d_amt,
                            }
                        )
                key = (sfid, db_fid, db_fver)
                if key not in d3_reuse_pairs:
                    d3_reuse_pairs[key] = {
                        "src_flow_id": sfid,
                        "src_name": sfl.get("name", ""),
                        "src_cas": sfl.get("cas", ""),
                        "src_cat": sfl.get("category", ""),
                        "src_flow_type": sf_type,
                        "src_fp": s_fp_name,
                        "src_ref_unit": s_ref_unit,
                        "db_flow_id": db_fid,
                        "db_flow_ver": db_fver,
                        "db_fp": db_fp_name,
                        "db_ref_unit": db_ref_unit,
                        "exchanges": 0,
                        "unscaled_unit_mismatch_exchanges": 0,
                    }
                d3_reuse_pairs[key]["exchanges"] += 1
                if not unit_match and amt_ok:
                    d3_reuse_pairs[key]["unscaled_unit_mismatch_exchanges"] += 1
            else:
                d3_exchange_stats[f"private_{sf_type}_total"] += 1
                if not unit_match:
                    d3_exchange_stats[f"private_{sf_type}_ref_unit_diff"] += 1

    # =========================================================================
    # 3. D3 REUSE SEMANTIC AUDIT (2,767+ REUSED FLOWS, 184 AI, OVER-MINT, DUPS)
    # =========================================================================
    print("[A4] Auditing all reused public flow pairs + private EF rematch + cross-account duplicates...", flush=True)
    reuse_audit_rows: list[dict[str, Any]] = []
    reuse_flags: Counter[str] = Counter()

    for key, info in d3_reuse_pairs.items():
        sfid, db_fid, db_fver = key
        dbfrec = all_by_tbl_key["flows"].get((db_fid, db_fver))
        fds = (dbfrec["json_ordered"] or {}).get("flowDataSet") or {} if dbfrec else {}
        dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
        db_name = get_lang_text((dsi.get("name") or {}).get("baseName"))
        db_cas = str(dsi.get("CASNumber") or "")
        db_med, db_cls_path = parse_medium_from_tidas_cls(dsi.get("classificationInformation"))
        src_med = parse_medium_from_olca_cat(info["src_cat"])

        dec = ai_decisions.get(sfid) or {}
        basis = str(dec.get("basis") or dec.get("decision_basis") or "")
        is_ai = "ai" in basis.lower() or "synonym" in basis.lower() or "physical" in basis.lower() or dec.get("source") == "ai"

        flags: list[str] = []
        if info["src_flow_type"] == "ELEMENTARY_FLOW":
            if src_med != "other" and db_med not in ("unknown", "other") and src_med != db_med:
                flags.append(f"CROSS_MEDIUM:{src_med}->{db_med}")
            sc, dc = norm_cas(info["src_cas"]), norm_cas(db_cas)
            if sc and dc and sc != dc:
                flags.append(f"CAS_MISMATCH:{sc}!={dc}")
            if normalize_unit_symbol(info["src_ref_unit"]) != normalize_unit_symbol(info["db_ref_unit"]):
                flags.append(f"REF_UNIT_DIFF:{info['src_ref_unit']}->{info['db_ref_unit']}")
            if info["unscaled_unit_mismatch_exchanges"] > 0:
                flags.append("UNSCALED_UNIT_BUG")
            stoks = set(norm_str(info["src_name"]).split())
            dtoks = set(norm_str(db_name).split())
            if stoks and dtoks and not (stoks & dtoks) and not (sc and sc == dc):
                flags.append("ZERO_NAME_TOKEN_OVERLAP_NO_CAS")

        for flg in flags:
            reuse_flags[flg.split(":")[0]] += 1
            reuse_flags[f"exchanges:{flg.split(':')[0]}"] += info["exchanges"]
        if flags or is_ai:
            reuse_audit_rows.append(
                {
                    **info,
                    "db_name": db_name,
                    "db_cas": db_cas,
                    "src_medium": src_med,
                    "db_medium": db_med,
                    "db_cls_path": db_cls_path,
                    "same_uuid": sfid == db_fid,
                    "is_ai_decision": is_ai,
                    "flags": "|".join(flags),
                }
            )

    # Load public_st100_flows_meta & other_owner_st0_flows_meta
    pub_flows_meta = load_jsonl_gz(snap_dir / "public_st100_flows_meta.jsonl.gz")
    other_flows_meta = load_jsonl_gz(snap_dir / "other_owner_st0_flows_meta.jsonl.gz")

    pub_ef_by_cas_med: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_ef_by_name_med: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pub_prod_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pf in pub_flows_meta:
        ft = pf.get("flow_type") or ""
        bn = norm_str(get_lang_text(pf.get("base_name")))
        cas = norm_cas(pf.get("cas"))
        med, _ = parse_medium_from_tidas_cls(pf.get("classification"))
        if ft == "Elementary flow":
            if cas:
                pub_ef_by_cas_med[(cas, med)].append(pf)
            if bn:
                pub_ef_by_name_med[(bn, med)].append(pf)
        elif ft == "Product flow" and bn:
            pub_prod_by_name[bn].append(pf)

    # Rematch USLCI private st=0 flows against current public st=100 pool + intra-USLCI duplicates
    priv_ef_rematch: list[dict[str, Any]] = []
    priv_ef_stats: Counter[str] = Counter()
    uslci_priv_by_key: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    uslci_priv_by_cas: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    for fr in db_flows:
        if fr["state_code"] != 0:
            continue
        fds = fr["json_ordered"].get("flowDataSet") or {}
        dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
        ft = ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or ""
        bn_raw = get_lang_text((dsi.get("name") or {}).get("baseName"))
        bn = norm_str(bn_raw)
        cas = norm_cas(dsi.get("CASNumber"))
        med, cls_path = parse_medium_from_tidas_cls(dsi.get("classificationInformation"))
        uslci_priv_by_key[(ft, bn, med)].append(fr["id"])
        if cas:
            uslci_priv_by_cas[(ft, cas, med)].append(fr["id"])
        if ft == "Elementary flow":
            priv_ef_stats["total_private_ef"] += 1
            cand_cas = pub_ef_by_cas_med.get((cas, med), []) if cas else []
            cand_name = pub_ef_by_name_med.get((bn, med), []) if bn else []
            if cand_cas or cand_name:
                priv_ef_stats["rematchable_in_current_public_st100"] += 1
                best = (cand_cas or cand_name)[0]
                priv_ef_rematch.append(
                    {
                        "uslci_flow_id": fr["id"],
                        "uslci_name": bn_raw,
                        "cas": cas,
                        "medium": med,
                        "cls_path": cls_path,
                        "match_by": "cas+medium" if cand_cas else "name+medium",
                        "public_cand_id": best["id"],
                        "public_cand_ver": best["version"],
                        "public_cand_name": get_lang_text(best.get("base_name")),
                    }
                )
        elif ft == "Product flow":
            if bn in pub_prod_by_name:
                priv_ef_stats["private_product_exact_name_in_public_st100"] += 1

    intra_uslci_dup_name = {k: v for k, v in uslci_priv_by_key.items() if len(v) > 1 and k[1]}
    intra_uslci_dup_cas = {k: v for k, v in uslci_priv_by_cas.items() if len(v) > 1}

    # A8: Cross-account private flow duplicates (USLCI st=0 vs other owners st=0)
    other_by_name: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    other_by_cas: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for of in other_flows_meta:
        ft = of.get("flow_type") or ""
        bn = norm_str(get_lang_text(of.get("base_name")))
        cas = norm_cas(of.get("cas"))
        med, _ = parse_medium_from_tidas_cls(of.get("classification"))
        if bn:
            other_by_name[(ft, bn, med)].append(of)
        if cas:
            other_by_cas[(ft, cas, med)].append(of)

    cross_acct_stats: Counter[str] = Counter()
    cross_acct_by_owner: Counter[tuple[str, str]] = Counter()
    cross_acct_rows: list[dict[str, Any]] = []
    for fr in db_flows:
        if fr["state_code"] != 0:
            continue
        fds = fr["json_ordered"].get("flowDataSet") or {}
        dsi = (fds.get("flowInformation") or {}).get("dataSetInformation") or {}
        ft = ((fds.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or ""
        bn_raw = get_lang_text((dsi.get("name") or {}).get("baseName"))
        bn = norm_str(bn_raw)
        cas = norm_cas(dsi.get("CASNumber"))
        med, _ = parse_medium_from_tidas_cls(dsi.get("classificationInformation"))
        hits_cas = other_by_cas.get((ft, cas, med), []) if cas else []
        hits_name = other_by_name.get((ft, bn, med), []) if bn else []
        merged = {(h["user_id"], h["id"]): h for h in hits_cas + hits_name}
        if merged:
            cross_acct_stats[f"uslci_flows_with_cross_acct_match:{ft}"] += 1
            for (ouid, oid), h in merged.items():
                cross_acct_by_owner[(ouid, ft)] += 1
            sample_h = next(iter(merged.values()))
            cross_acct_rows.append(
                {
                    "uslci_flow_id": fr["id"],
                    "flow_type": ft,
                    "uslci_name": bn_raw,
                    "cas": cas,
                    "medium": med,
                    "matched_other_flows": len(merged),
                    "matched_other_owners": len({u for u, _ in merged}),
                    "example_owner": sample_h["user_id"],
                    "example_other_id": sample_h["id"],
                    "example_other_name": get_lang_text(sample_h.get("base_name")),
                }
            )

    # =========================================================================
    # WRITE OUTPUTS
    # =========================================================================
    def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        cols = list(rows[0].keys())
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)

    write_csv(out_dir / "d1_amount_mismatches.csv", d1_amount_mismatches)
    write_csv(out_dir / "d2_schema_failures.csv", schema_failures)
    write_csv(out_dir / "d2_dangling_refs.csv", dangling_refs)
    write_csv(out_dir / "d3_reuse_audit_flagged_and_ai.csv", reuse_audit_rows)
    write_csv(out_dir / "d3_unit_scale_bugs.csv", unit_scale_bugs)
    write_csv(out_dir / "d3_private_ef_rematch_candidates.csv", priv_ef_rematch)
    write_csv(out_dir / "a8_cross_account_duplicates.csv", cross_acct_rows)

    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "d1_fidelity": dict(d1_stats),
        "d1_amount_mismatch_count": len(d1_amount_mismatches),
        "d2_dual_schema": {k: dict(v) for k, v in schema_stats.items()},
        "d2_dangling_refs_count": len(dangling_refs),
        "d2_orphan_counts_within_uslci": orphan_counts,
        "d2_orphan_examples": dict(orphan_examples),
        "d3_exchange_stats": dict(d3_exchange_stats),
        "d3_distinct_reuse_pairs": len(d3_reuse_pairs),
        "d3_reuse_flags": dict(reuse_flags),
        "d3_unit_scale_bug_exchanges": len(unit_scale_bugs),
        "d3_private_ef_stats": dict(priv_ef_stats),
        "d3_intra_uslci_dup_name_groups": len(intra_uslci_dup_name),
        "d3_intra_uslci_dup_cas_groups": len(intra_uslci_dup_cas),
        "d7_hygiene": {k: dict(v) for k, v in hygiene_stats.items()},
        "d7_hygiene_samples": {k: v[:3] for k, v in hygiene_samples.items()},
        "d7_metadata_and_lang": dict(d7_stats),
        "d9_regressions": dict(d9_stats),
        "d9_uuid_shortdesc_samples": uuid_shortdesc_hits[:10],
        "a8_cross_account_stats": dict(cross_acct_stats),
        "a8_cross_account_by_owner": {f"{u}|{ft}": c for (u, ft), c in cross_acct_by_owner.most_common(20)},
    }
    _common.write_json_atomic(out_dir / "stage_a_audit_summary.json", summary)
    print("[A3-A8] DONE ->", out_dir / "stage_a_audit_summary.json", flush=True)
    print(json.dumps({
        "d1_fidelity": summary["d1_fidelity"],
        "d2_schema_fail_totals": {k: v.get("fail", 0) for k, v in summary["d2_dual_schema"].items()},
        "d2_dangling_refs": summary["d2_dangling_refs_count"],
        "d2_orphans": summary["d2_orphan_counts_within_uslci"],
        "d3_reuse_flags": summary["d3_reuse_flags"],
        "d3_unit_scale_bugs": summary["d3_unit_scale_bug_exchanges"],
        "d3_private_ef_stats": summary["d3_private_ef_stats"],
        "d7_hygiene_issues": {k: v.get("with_issues", 0) for k, v in summary["d7_hygiene"].items()},
        "d9_regressions": summary["d9_regressions"],
        "a8_cross_account": summary["a8_cross_account_stats"],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
