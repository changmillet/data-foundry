#!/usr/bin/env python3
"""Phase 3: Full-Graph Payload Assembler & 5-Layer Offline Hard-Gate Verifier for USLCI T4 (USLCI-C-004).

Assembles localized `json_ordered` payloads for ALL 6,234 active USLCI st=0 rows across 6 tables:
  - unitgroups (6)
  - flowproperties (8)
  - contacts (81)
  - sources (500)
  - flows (3,541)
  - processes (2,098)

Enforces 5 deterministic hard gates across 100% of assembled payloads (plus Node SDK cross-check):
  1. Non-zh Byte-Exact Immutability + Exchange Numerical/Topological Invariance (0 diffs).
  2. Dual TIDAS JSON Schema (`tidas-toolkit` + `tidas-spec` + unique `@xml:lang` + 0 self-loops).
  3. Exact `@tiangong-lca/tidas-sdk@0.8.0` `composeFlowName` & `analyzeProcessFlowReferences` parity
     (44,527 USLCI st=0 refs bilingual + 323,608 st=100 refs bilingual + 10,216 en-only st=100 refs preserved exact en-only).
  4. Workbench `content_hygiene.py` bilingual completeness & zero untranslated English boilerplate.
  5. Foundry `specs/prewrite-content-policy.json` (0 workflow markers, 0 author-year in names).
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import copy
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)
WORKBENCH_CHECKS = Path(
    os.environ.get("LCA_WORKBENCH_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-workbench"))
) / "bin/dataset_checks"

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (
    str(SCRIPT_DIR),
    str(CONSOLE_ROOT / "workflows/database-change/contracts"),
    str(WORKBENCH_CHECKS),
):
    if p not in sys.path:
        sys.path.insert(0, p)

import _common  # noqa: E402
import content_hygiene as ch  # noqa: E402
import validate_tidas_documents as vtd  # noqa: E402
import zh_p2_glossary_and_rules as gr  # noqa: E402
from zh_p2_translate_full_context import NARRATIVE_FIELDS, get_nested, load_active_datasets  # noqa: E402

IN_PLACE_VERSION_WARN_CODES = frozenset({"forbidden-dataset-version", "non-canonical-initial-version"})


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def save_gz(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as gz:
        for r in rows:
            gz.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)


def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def lang_map(val: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for x in as_list(val):
        if isinstance(x, dict) and "@xml:lang" in x and "#text" in x:
            lg = str(x.get("@xml:lang") or "").strip().lower()
            if lg and lg not in out:
                out[lg] = str(x.get("#text") or "")
    return out


def lang_src(val: Any) -> str:
    lm = lang_map(val)
    if "en" in lm and lm["en"].strip():
        return lm["en"]
    for lg, txt in lm.items():
        if lg != "zh" and txt.strip():
            return txt
    return ""


def upsert_zh(node: Any, zh_text: str) -> Any:
    zh_clean = zh_text.strip()
    if not zh_clean:
        return node
    kept: list[dict[str, Any]] = []
    seen_langs: set[str] = set()
    for item in as_list(node):
        if not isinstance(item, dict):
            continue
        lg = str(item.get("@xml:lang") or "").strip()
        lg_low = lg.lower()
        if lg_low == "zh" or lg_low in seen_langs:
            continue
        seen_langs.add(lg_low)
        kept.append(dict(item))
    kept.append({"@xml:lang": "zh", "#text": zh_clean})
    return kept


def strip_zh_canonical(node: Any) -> Any:
    if isinstance(node, list):
        if node and all(isinstance(x, dict) and "@xml:lang" in x and "#text" in x for x in node):
            non_zh = [strip_zh_canonical(x) for x in node if str(x.get("@xml:lang", "")).lower() != "zh"]
            return non_zh[0] if len(non_zh) == 1 else non_zh
        return [strip_zh_canonical(x) for x in node]
    if isinstance(node, dict):
        if "@xml:lang" in node and "#text" in node:
            return {"@xml:lang": node["@xml:lang"], "#text": node["#text"]}
        return {k: strip_zh_canonical(v) for k, v in node.items()}
    return node


def upsert_ref_short_desc(ref_obj: Any, zh_lookup_fn) -> None:
    for ref in as_list(ref_obj):
        if not isinstance(ref, dict):
            continue
        sd = ref.get("common:shortDescription")
        if sd is None:
            continue
        en_txt = lang_src(sd)
        rid = str(ref.get("@refObjectId") or "").strip().lower()
        ver = str(ref.get("@version") or "").strip()
        zh = zh_lookup_fn(rid, ver, en_txt)
        if not zh:
            raise KeyError(f"Missing zh shortDescription for ref {ref.get('@type')} {rid}@{ver} en={en_txt!r}")
        ref["common:shortDescription"] = upsert_zh(sd, zh[:500])


# Exact mirror of @tiangong-lca/tidas-sdk@0.8.0 composeFlowName
_XML_WS = " \t\r\n"


def sdk_normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text.strip(_XML_WS))


def sdk_compose_flow_name(flow_doc: dict[str, Any]) -> list[dict[str, str]]:
    name_obj = flow_doc["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
    fields = ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes", "flowProperties")
    parsed: list[dict[str, str]] = []
    for f in fields:
        m: dict[str, str] = {}
        for item in as_list(name_obj.get(f)):
            if isinstance(item, dict) and isinstance(item.get("@xml:lang"), str) and isinstance(item.get("#text"), str):
                lg = item["@xml:lang"]
                if lg not in m:
                    m[lg] = sdk_normalize_text(item["#text"])
        parsed.append(m)
    base, quals = parsed[0], parsed[1:]
    langs = set(base.keys())
    for q in quals:
        for lg, t in q.items():
            if t and t != "-":
                langs.add(lg)
    out: list[dict[str, str]] = []
    for lg in sorted(langs):
        b = base.get(lg, "")
        if not b or b == "-":
            raise ValueError(f"composeFlowName: missing baseName for lang={lg}")
        parts = [b]
        for idx, q in enumerate(quals):
            t = q.get(lg, "")
            if t and t != "-":
                parts.append(t)
            elif any(v and v != "-" for v in q.values()):
                raise ValueError(f"composeFlowName: missing {fields[idx+1]} translation for lang={lg}")
        composed = "; ".join(parts)
        if len(composed) > 1000:
            raise ValueError(f"composeFlowName: length {len(composed)} > 1000 for lang={lg}")
        out.append({"@xml:lang": lg, "#text": composed})
    return out


def check_prewrite_policy_doc(table: str, doc: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """Check Foundry specs/prewrite-content-policy.json rules strictly on zh strings."""
    ds_type_map = {"flows": "flow", "processes": "process", "lifecyclemodels": "lifecyclemodel"}
    ds_type = ds_type_map.get(table)
    if not ds_type:
        return []
    violations: list[str] = []

    def walk(node: Any, path_parts: list[str]) -> None:
        if isinstance(node, dict):
            if "@xml:lang" in node and "#text" in node:
                if str(node.get("@xml:lang", "")).lower() == "zh":
                    txt = str(node.get("#text") or "")
                    in_name = "dataSetInformation" in path_parts and "name" in path_parts
                    in_other = "common:other" in path_parts or "tiangongfoundry" in path_parts
                    if in_name:
                        if gr.LATIN_AUTHOR_YEAR_RE.search(txt):
                            violations.append(f"source_locator:latin-author-year@{'/'.join(path_parts)}:{txt[:80]}")
                        if re.search(r"[\u4e00-\u9fff·]{2,12}\s*(?:19|20)\d{2}", txt):
                            violations.append(f"source_locator:cjk-author-year@{'/'.join(path_parts)}:{txt[:80]}")
                        if re.search(r"(?:\b(?:Table|Tbl\.|Figure|Fig\.)\s*\d+[A-Za-z]?\b|[表图]\s*\d+)", txt, re.I):
                            violations.append(f"source_locator:table-fig@{'/'.join(path_parts)}:{txt[:80]}")
                    if not in_other:
                        for mk in ("候选", "远端写入", "TIDAS_IMPORT_PLACEHOLDER"):
                            if mk in txt:
                                violations.append(f"workflow_marker:{mk}@{'/'.join(path_parts)}")
                        if re.search(r"\b(?:dry-?run|handoff|remote\s+write|write\s+candidate)\b", txt, re.I):
                            violations.append(f"workflow_marker:en@{'/'.join(path_parts)}:{txt[:80]}")
                return
            for k, v in node.items():
                walk(v, path_parts + [k])
        elif isinstance(node, list):
            for x in node:
                walk(x, path_parts)

    walk(doc, [])
    return violations


def run_node_sdk_cross_check(zh_dir: Path, asm_dir: Path, ref_dir: Path) -> dict[str, Any]:
    """Run real @tiangong-lca/cli@0.4.0 & @tiangong-lca/tidas-sdk@0.8.0 validation across ALL 6,234 payloads."""
    bin_dir = zh_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    checker_js = bin_dir / "zh_p3_sdk_validate.mjs"
    checker_js.write_text(
        """#!/usr/bin/env node
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import { pathToFileURL } from "node:url";

const [foundryRoot, asmDir, refDir, outReport] = process.argv.slice(2);
const cliRoot = path.join(foundryRoot, "node_modules/@tiangong-lca/cli");
const { validateProcessPayload } = await import(
  pathToFileURL(path.join(cliRoot, "dist/src/lib/validation/process-payload-validation.js")).href
);
const { processFlowNameReport } = await import(
  pathToFileURL(path.join(cliRoot, "dist/src/lib/validation/process-flow-reference-names.js")).href
);
const { schemaForKind, collectDatasetContentIssues } = await import(
  pathToFileURL(path.join(cliRoot, "dist/src/lib/dataset/validate.js")).href
);
const { validateSchemaWithDeepFallback } = await import(
  pathToFileURL(path.join(cliRoot, "dist/src/lib/validation/tidas-sdk-validation.js")).href
);
const { buildDatasetValidationLayers } = await import(
  pathToFileURL(path.join(cliRoot, "dist/src/lib/dataset/validation-layers.js")).href
);

function loadGz(p) {
  const txt = zlib.gunzipSync(fs.readFileSync(p)).toString("utf8");
  return txt.split("\\n").filter((l) => l.trim()).map((l) => JSON.parse(l));
}

const report = { tables: {}, process_flow_name_failed: 0, total_sdk_failures: 0, sample_failures: [] };

// 1. Validate unitgroups, flowproperties, contacts, sources, flows
const kindMap = [
  ["unitgroups", "unitgroup"],
  ["flowproperties", "flowproperty"],
  ["contacts", "contact"],
  ["sources", "source"],
  ["flows", "flow"],
];
const allFlowEvidence = [];
for (const [tbl, kind] of kindMap) {
  const rows = loadGz(path.join(asmDir, `${tbl}_zh.jsonl.gz`));
  const { schema, entityFactory } = schemaForKind(kind);
  let fail = 0;
  for (const r of rows) {
    if (tbl === "flows") {
      allFlowEvidence.push({ uuid: r.id, version: r.version, document: r.json_ordered });
    }
    const outcome = validateSchemaWithDeepFallback(schema, r.json_ordered, entityFactory);
    const contentIssues = collectDatasetContentIssues(r.json_ordered, kind);
    const res = buildDatasetValidationLayers(r.json_ordered, outcome, [], contentIssues);
    const bad =
      res.validation_layers?.schema?.status !== "passed" ||
      res.validation_layers?.content?.status !== "passed" ||
      res.validation_layers?.multilingual?.status !== "passed";
    if (bad) {
      fail++;
      if (report.sample_failures.length < 30) {
        report.sample_failures.push({ table: tbl, id: r.id, version: r.version, layers: res.validation_layers });
      }
    }
  }
  report.tables[tbl] = { rows: rows.length, sdk_fail: fail };
  report.total_sdk_failures += fail;
}

// Add st=100 referenced flows evidence
for (const r of loadGz(path.join(refDir, "ref_st100_flows.jsonl.gz"))) {
  allFlowEvidence.push({ uuid: r.id, version: r.version, document: r.json_ordered });
}

// 2. Validate ALL 2,098 processes with process-metadata-unknown-annual.v1 + exact SDK processFlowNameReport
const procs = loadGz(path.join(asmDir, "processes_zh.jsonl.gz"));
let pFail = 0;
let pFlowNameFail = 0;
for (const r of procs) {
  const res = validateProcessPayload(r.json_ordered, undefined, undefined, {}, []);
  const unexpected = (res.issues || []).filter(
    (i) =>
      i.code !== "annual_supply_or_production_volume_missing" &&
      i.code !== "flow_reference_evidence_unavailable" &&
      i.code !== "allocation_flow_evidence_unavailable",
  );
  const bad =
    res.validation_layers?.schema?.status !== "passed" ||
    res.validation_layers?.content?.status !== "passed" ||
    res.validation_layers?.multilingual?.status !== "passed" ||
    unexpected.length > 0;
  const fnRep = processFlowNameReport(r.json_ordered, allFlowEvidence);
  if (fnRep.status !== "passed") {
    pFlowNameFail++;
    if (report.sample_failures.length < 30) {
      report.sample_failures.push({ table: "processes", gate: "flow_name", id: r.id, version: r.version, issues: fnRep.issues.slice(0, 3) });
    }
  }
  if (bad) {
    pFail++;
    if (report.sample_failures.length < 30) {
      report.sample_failures.push({ table: "processes", gate: "payload", id: r.id, version: r.version, unexpected: unexpected.slice(0, 3), layers: res.validation_layers });
    }
  }
}
report.tables.processes = { rows: procs.length, sdk_fail: pFail, flow_name_fail: pFlowNameFail };
report.process_flow_name_failed = pFlowNameFail;
report.total_sdk_failures += pFail + pFlowNameFail;
fs.writeFileSync(outReport, JSON.stringify(report, null, 2) + "\\n");
console.log("[SDK-CHECK]", JSON.stringify({ tables: report.tables, total_sdk_failures: report.total_sdk_failures }));
process.exit(report.total_sdk_failures === 0 ? 0 : 1);
""",
        encoding="utf-8",
    )
    out_path = zh_dir / "qa/p3_sdk_validation_report.json"
    proc = subprocess.run(
        ["node", str(checker_js), str(FOUNDRY_ROOT), str(asm_dir), str(ref_dir), str(out_path)],
        text=True,
        capture_output=True,
        timeout=300,
    )
    print(proc.stdout.strip(), flush=True)
    if proc.stderr.strip():
        print("[SDK-CHECK STDERR]", proc.stderr.strip()[:500], flush=True)
    if out_path.is_file():
        return json.loads(out_path.read_text(encoding="utf-8"))
    raise RuntimeError(f"SDK checker failed without report (rc={proc.returncode}): {proc.stderr[:400]}")


_WORKER_VALIDATOR: Any = None
_WORKER_POLICY: dict[str, Any] | None = None
_WORKER_EN_ONLY_KEYS: set[tuple[str, str]] = set()


def _init_verify_worker(console_root_str: str, policy_path_str: str, en_only_list: list[list[str]]) -> None:
    global _WORKER_VALIDATOR, _WORKER_POLICY, _WORKER_EN_ONLY_KEYS
    _WORKER_VALIDATOR = vtd.TidasDocumentValidator.from_environment(profile="both", repo_root=Path(console_root_str))
    _WORKER_POLICY = json.loads(Path(policy_path_str).read_text(encoding="utf-8"))
    _WORKER_EN_ONLY_KEYS = {(x[0], x[1]) for x in en_only_list}


def _verify_chunk(args: tuple[str, list[tuple[dict[str, Any], dict[str, Any]]]]) -> dict[str, Any]:
    tbl, pairs = args
    immut_fail = schema_fail = hygiene_fail = policy_fail = exempt_st100 = 0
    hygiene_codes: Counter[str] = Counter()
    failures: list[dict[str, Any]] = []
    for orig, asm in pairs:
        rid, ver, jo = asm["id"], asm["version"], asm["json_ordered"]
        if strip_zh_canonical(orig["json_ordered"]) != strip_zh_canonical(jo):
            immut_fail += 1
            failures.append({"table": tbl, "id": rid, "version": ver, "gate": "immutability"})
        blk, adv = _WORKER_VALIDATOR.validate_document(
            table=tbl, dataset_id=rid, version=ver, doc=jo, check_process_self_loop=(tbl == "processes")
        )
        doc_issues = blk + adv
        if doc_issues:
            schema_fail += 1
            failures.append({"table": tbl, "id": rid, "version": ver, "gate": "tidas_schema", "issues": [f"{v.profile}|{v.path}|{v.message[:160]}" for v in doc_issues[:5]]})
        raw_h = [iss for iss in ch.check_native_dataset_hygiene(jo, f"{tbl}/{rid}@{ver}") if iss.get("code") not in IN_PLACE_VERSION_WARN_CODES]
        orig_codes = {
            (iss.get("code"), iss.get("json_path"))
            for iss in ch.check_native_dataset_hygiene(orig["json_ordered"], f"{tbl}/{rid}@{ver}")
            if iss.get("code") in {"sentinel-timestamp", "flow-bilingual-missing", "flow-synonyms-recommended"}
        }
        h_issues = []
        for iss in raw_h:
            code = iss.get("code", "")
            if (code, iss.get("json_path")) in orig_codes or code == "flow-synonyms-recommended":
                continue
            if tbl == "processes" and code == "short-description-bilingual-incomplete":
                jp = str(iss.get("json_path") or "")
                m_ex = re.match(r"^/processDataSet/exchanges/exchange/(\d+)/referenceToFlowDataSet/common:shortDescription$", jp)
                if m_ex:
                    exs = as_list(jo["processDataSet"]["exchanges"]["exchange"])
                    ex_ref = exs[int(m_ex.group(1))].get("referenceToFlowDataSet") or {}
                    fkey = (str(ex_ref.get("@refObjectId") or "").lower(), str(ex_ref.get("@version") or ""))
                    if fkey in _WORKER_EN_ONLY_KEYS:
                        exempt_st100 += 1
                        continue
            h_issues.append(iss)
        if tbl == "flows":
            fzh = lang_map(jo["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName")).get("zh", "")
            if ";" in fzh or "；" in fzh:
                h_issues.append({"code": "flow-basename-contains-semicolon", "detail": fzh[:120]})
        if h_issues:
            hygiene_fail += 1
            for iss in h_issues:
                hygiene_codes[iss.get("code", "unknown")] += 1
            failures.append({"table": tbl, "id": rid, "version": ver, "gate": "content_hygiene", "issues": h_issues[:5]})
        p_viols = check_prewrite_policy_doc(tbl, jo, _WORKER_POLICY or {})
        if p_viols:
            policy_fail += 1
            failures.append({"table": tbl, "id": rid, "version": ver, "gate": "prewrite_policy", "issues": p_viols[:5]})
    return {
        "immut_fail": immut_fail,
        "schema_fail": schema_fail,
        "hygiene_fail": hygiene_fail,
        "policy_fail": policy_fail,
        "exempt_st100": exempt_st100,
        "hygiene_codes": dict(hygiene_codes),
        "failures": failures,
    }


def main() -> int:
    t0 = time.monotonic()
    zh_dir = _common.resolve_workspace_dir("zh_localization")
    ref_dir = zh_dir / "reference"
    out_dir = zh_dir / "assembled"
    qa_dir = zh_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    data = load_active_datasets(zh_dir)
    manifest = data["manifest"]
    en_only_st100_keys = {(x["id"], x["version"]) for x in manifest["st100_en_only_referenced_flows"]}

    # Load SQLite translation caches
    conn = sqlite3.connect(str(zh_dir / "cache/translations.sqlite"))
    try:
        contacts_cache = {
            (r[0], r[1]): (r[2], r[3], r[4])
            for r in conn.execute("SELECT id, version, name_zh, short_name_zh, desc_zh FROM contacts_zh").fetchall()
        }
        sources_cache = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT src_sha1, short_name_zh, desc_zh FROM sources_zh").fetchall()
        }
        flow_seg_cache = {
            (r[0], r[1]): r[2]
            for r in conn.execute("SELECT seg_kind, src_sha1, zh_text FROM flow_seg_zh").fetchall()
        }
        standalone_cache = {
            r[0]: r[1]
            for r in conn.execute("SELECT src_key, base_name_zh FROM standalone_flows_zh").fetchall()
        }
        proc_core_cache = {
            (r[0], r[1]): {
                "ref_flow_id": r[2],
                "p_baseName_src": r[3],
                "p_baseName": r[4],
                "f_baseName": r[5],
                "functionalUnit": r[6],
            }
            for r in conn.execute(
                "SELECT proc_id, version, ref_flow_id, p_base_name_src, p_base_name_zh, f_base_name_zh, functional_unit_zh FROM proc_core_zh"
            ).fetchall()
        }
        narr_cache = {
            (r[0], r[1]): r[2]
            for r in conn.execute("SELECT field_key, src_sha1, zh_text FROM proc_narratives_zh").fetchall()
        }
        ex_prose_cache = {
            r[0]: r[1]
            for r in conn.execute("SELECT src_sha1, zh_text FROM exchange_prose_zh").fetchall()
        }
    finally:
        conn.close()

    # Load st=100 references
    ref_st100_ugs = load_gz(ref_dir / "ref_st100_unitgroups.jsonl.gz")
    ref_st100_fps = load_gz(ref_dir / "ref_st100_flowproperties.jsonl.gz")
    ref_st100_srcs = load_gz(ref_dir / "ref_st100_sources.jsonl.gz")
    ref_st100_contacts = load_gz(ref_dir / "ref_st100_contacts.jsonl.gz")
    ref_st100_flows = load_gz(ref_dir / "ref_st100_flows.jsonl.gz")

    ug_zh_by_id: dict[str, str] = {}
    fp_zh_by_id: dict[str, str] = {}
    contact_zh_by_id: dict[str, str] = {}
    src_zh_by_id: dict[str, str] = {}

    for r in ref_st100_ugs:
        nm = lang_map(r["json_ordered"]["unitGroupDataSet"]["unitGroupInformation"]["dataSetInformation"]["common:name"])
        zh = nm.get("zh") or gr.UNITGROUP_NAME_ZH.get(nm.get("en", "").strip())
        if zh:
            ug_zh_by_id[r["id"]] = zh
    for r in ref_st100_fps:
        nm = lang_map(r["json_ordered"]["flowPropertyDataSet"]["flowPropertiesInformation"]["dataSetInformation"]["common:name"])
        zh = nm.get("zh") or gr.FLOWPROPERTY_NAME_ZH.get(nm.get("en", "").strip())
        if zh:
            fp_zh_by_id[r["id"]] = zh
    for r in ref_st100_contacts:
        dsi = r["json_ordered"]["contactDataSet"]["contactInformation"]["dataSetInformation"]
        nm = lang_map(dsi.get("common:shortName") or dsi.get("common:name"))
        zh = nm.get("zh") or gr.ADMIN_SHORT_DESC_ZH.get(nm.get("en", "").strip())
        if zh:
            contact_zh_by_id[r["id"]] = zh
    for r in ref_st100_srcs:
        nm = lang_map(r["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]["common:shortName"])
        zh = nm.get("zh") or gr.ADMIN_SHORT_DESC_ZH.get(nm.get("en", "").strip())
        if zh:
            src_zh_by_id[r["id"]] = zh

    def admin_lookup(rid: str, _ver: str, en_txt: str) -> str | None:
        return (
            gr.ADMIN_SHORT_DESC_ZH.get(en_txt.strip())
            or contact_zh_by_id.get(rid)
            or src_zh_by_id.get(rid)
        )

    # 1. Assemble unitgroups (6)
    asm_ugs = []
    for rec in data["unitgroups"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["unitGroupDataSet"]
        dsi = body["unitGroupInformation"]["dataSetInformation"]
        zh_nm = gr.UNITGROUP_NAME_ZH[lang_src(dsi["common:name"]).strip()]
        dsi["common:name"] = upsert_zh(dsi["common:name"], zh_nm)
        ug_zh_by_id[rec["id"]] = zh_nm
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"].get("common:referenceToComplianceSystem"), admin_lookup)
        asm_ugs.append({**rec, "json_ordered": jo})

    # 2. Assemble flowproperties (8)
    asm_fps = []
    for rec in data["flowproperties"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["flowPropertyDataSet"]
        fpi = body["flowPropertiesInformation"]
        dsi = fpi["dataSetInformation"]
        zh_nm = gr.FLOWPROPERTY_NAME_ZH[lang_src(dsi["common:name"]).strip()]
        dsi["common:name"] = upsert_zh(dsi["common:name"], zh_nm)
        fp_zh_by_id[rec["id"]] = zh_nm
        upsert_ref_short_desc(
            fpi["quantitativeReference"].get("referenceToReferenceUnitGroup"),
            lambda rid, _ver, en: ug_zh_by_id.get(rid) or gr.UNITGROUP_NAME_ZH.get(en.strip()),
        )
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"].get("common:referenceToComplianceSystem"), admin_lookup)
        asm_fps.append({**rec, "json_ordered": jo})

    # 3. Assemble contacts (81)
    asm_contacts = []
    for rec in data["contacts"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["contactDataSet"]
        dsi = body["contactInformation"]["dataSetInformation"]
        n_zh, s_zh, d_zh = contacts_cache[(rec["id"], rec["version"])]
        dsi["common:name"] = upsert_zh(dsi["common:name"], n_zh)
        dsi["common:shortName"] = upsert_zh(dsi["common:shortName"], s_zh)
        contact_zh_by_id[rec["id"]] = s_zh
        if dsi.get("contactDescriptionOrComment") is not None and d_zh:
            dsi["contactDescriptionOrComment"] = upsert_zh(dsi["contactDescriptionOrComment"], d_zh)
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)
        asm_contacts.append({**rec, "json_ordered": jo})

    # 4. Assemble sources (500)
    asm_srcs = []
    for rec in data["sources"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["sourceDataSet"]
        dsi = body["sourceInformation"]["dataSetInformation"]
        sn_en = lang_src(dsi.get("common:shortName"))
        ds_en = lang_src(dsi.get("sourceDescriptionOrComment"))
        sn_zh, ds_zh = sources_cache[sha1_text(sn_en + "\n---\n" + ds_en)]
        dsi["common:shortName"] = upsert_zh(dsi["common:shortName"], sn_zh)
        src_zh_by_id[rec["id"]] = sn_zh
        if dsi.get("sourceDescriptionOrComment") is not None and ds_zh:
            dsi["sourceDescriptionOrComment"] = upsert_zh(dsi["sourceDescriptionOrComment"], ds_zh)
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)
        asm_srcs.append({**rec, "json_ordered": jo})

    # Build deterministic paired ref_flow -> zh baseName and proc_bn_en -> proc_bn_zh maps
    paired_flow_zh: dict[str, str] = {}
    proc_bn_en_to_zh: dict[str, str] = {}
    for rec in sorted(data["processes"], key=lambda r: (r["id"], r["version"])):
        pc = proc_core_cache[(rec["id"], rec["version"])]
        if pc["ref_flow_id"] and pc["ref_flow_id"] not in paired_flow_zh and pc["f_baseName"]:
            paired_flow_zh[pc["ref_flow_id"]] = pc["f_baseName"]
        if pc["p_baseName_src"] and pc["p_baseName_src"] not in proc_bn_en_to_zh:
            proc_bn_en_to_zh[pc["p_baseName_src"]] = pc["p_baseName"]

    # 5. Assemble flows (3,541)
    asm_flows = []
    composed_flow_desc_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}

    # Seed st=100 exact composeFlowName outputs
    for rf in ref_st100_flows:
        composed_flow_desc_by_key[(rf["id"], rf["version"])] = sdk_compose_flow_name(rf["json_ordered"])

    for rec in data["flows"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["flowDataSet"]
        dsi = body["flowInformation"]["dataSetInformation"]
        nm = dsi["name"]
        ft = str(((body.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
        bn_en = lang_src(nm.get("baseName")).strip()
        cas = str(dsi.get("CASNumber") or "").strip()

        f_zh = paired_flow_zh.get(rec["id"]) or standalone_cache.get(sha1_text(f"{ft}|{bn_en}|{cas}"))
        if not f_zh:
            raise KeyError(f"Missing zh baseName for flow {rec['id']}@{rec['version']} en={bn_en!r}")
        nm["baseName"] = upsert_zh(nm["baseName"], f_zh)

        if nm.get("treatmentStandardsRoutes") is not None:
            tsr_en = lang_src(nm["treatmentStandardsRoutes"]).strip()
            if tsr_en:
                tsr_zh = gr.FLOW_TSR_LOCKED_ZH.get(tsr_en) or flow_seg_cache[("tsr", sha1_text(tsr_en))]
                nm["treatmentStandardsRoutes"] = upsert_zh(nm["treatmentStandardsRoutes"], tsr_zh)

        if nm.get("mixAndLocationTypes") is not None:
            mlt_en = lang_src(nm["mixAndLocationTypes"]).strip()
            if mlt_en:
                m = gr.PROVIDER_MLT_RE.match(mlt_en)
                if m:
                    pref_en, prov_bn_en, loc_code = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
                    if pref_en == "CA" and "coal" in bn_en.lower():
                        pref_zh = "美国中阿巴拉契亚煤盆地（CA）"
                    else:
                        pref_zh = gr.FLOW_MLT_LOCKED_ZH.get(pref_en) or flow_seg_cache[("mlt", sha1_text(pref_en))]
                    prov_zh = proc_bn_en_to_zh.get(prov_bn_en) or flow_seg_cache[("prov_bn", sha1_text(prov_bn_en))]
                    if f"（{loc_code}）" in prov_zh or f"({loc_code})" in prov_zh:
                        mlt_zh = f"{pref_zh}，供应方：{prov_zh}"
                    else:
                        mlt_zh = f"{pref_zh}，供应方：{prov_zh}（{loc_code}）"
                    if len(mlt_zh) > 495:
                        mlt_zh = mlt_zh[:492].rstrip("，、；： ") + "…"
                else:
                    mlt_zh = gr.FLOW_MLT_LOCKED_ZH.get(mlt_en) or flow_seg_cache[("mlt", sha1_text(mlt_en))]
                nm["mixAndLocationTypes"] = upsert_zh(nm["mixAndLocationTypes"], mlt_zh)

        for fp_item in as_list((body.get("flowProperties") or {}).get("flowProperty")):
            if isinstance(fp_item, dict):
                upsert_ref_short_desc(
                    fp_item.get("referenceToFlowPropertyDataSet"),
                    lambda rid, _ver, en: fp_zh_by_id.get(rid) or gr.FLOWPROPERTY_NAME_ZH.get(en.strip()),
                )
        upsert_ref_short_desc(body["administrativeInformation"]["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(body["administrativeInformation"]["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)
        upsert_ref_short_desc(body["modellingAndValidation"]["complianceDeclarations"]["compliance"].get("common:referenceToComplianceSystem"), admin_lookup)

        # Verify exact SDK composeFlowName immediately
        composed_flow_desc_by_key[(rec["id"], rec["version"])] = sdk_compose_flow_name(jo)
        asm_flows.append({**rec, "json_ordered": jo})

    # 6. Assemble processes (2,098)
    asm_procs = []
    ex_bilingual_count = 0
    ex_st100_en_only_count = 0
    ex_total_count = 0

    for rec in data["processes"]:
        jo = copy.deepcopy(rec["json_ordered"])
        body = jo["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        pc = proc_core_cache[(rec["id"], rec["version"])]

        nm["baseName"] = upsert_zh(nm["baseName"], pc["p_baseName"])
        nm["treatmentStandardsRoutes"] = upsert_zh(
            nm["treatmentStandardsRoutes"],
            gr.PROCESS_TSR_ZH[lang_src(nm["treatmentStandardsRoutes"]).strip()],
        )
        nm["mixAndLocationTypes"] = upsert_zh(
            nm["mixAndLocationTypes"],
            gr.translate_geo_or_ba(lang_src(nm["mixAndLocationTypes"]).strip()),
        )

        qref = pi["quantitativeReference"]
        if qref.get("functionalUnitOrOther") is not None and pc["functionalUnit"]:
            qref["functionalUnitOrOther"] = upsert_zh(qref["functionalUnitOrOther"], pc["functionalUnit"])

        # All 12 narrative/metadata fields
        for fk, path, _ml in NARRATIVE_FIELDS:
            parent = get_nested(body, path[:-1])
            leaf_k = path[-1]
            if isinstance(parent, dict) and parent.get(leaf_k) is not None:
                en_val = lang_src(parent[leaf_k]).strip()
                if en_val:
                    parent[leaf_k] = upsert_zh(parent[leaf_k], narr_cache[(fk, sha1_text(en_val))])

        # Admin, compliance, and data source GlobalReferences
        mv = body["modellingAndValidation"]
        dstr = mv["dataSourcesTreatmentAndRepresentativeness"]
        if dstr.get("referenceToDataSource") is not None:
            upsert_ref_short_desc(
                dstr["referenceToDataSource"],
                lambda rid, _ver, en: src_zh_by_id.get(rid) or gr.ADMIN_SHORT_DESC_ZH.get(en.strip()),
            )
        upsert_ref_short_desc(
            mv["complianceDeclarations"]["compliance"].get("common:referenceToComplianceSystem"),
            admin_lookup,
        )
        ai = body["administrativeInformation"]
        cg = ai["common:commissionerAndGoal"]
        if cg.get("common:intendedApplications") is not None:
            ia_en = lang_src(cg["common:intendedApplications"]).strip()
            if ia_en:
                cg["common:intendedApplications"] = upsert_zh(
                    cg["common:intendedApplications"],
                    gr.INTENDED_APPLICATIONS_ZH[ia_en],
                )
        upsert_ref_short_desc(cg.get("common:referenceToCommissioner"), admin_lookup)
        upsert_ref_short_desc(ai["dataEntryBy"].get("common:referenceToDataSetFormat"), admin_lookup)
        upsert_ref_short_desc(ai["dataEntryBy"].get("common:referenceToPersonOrEntityEnteringTheData"), admin_lookup)
        upsert_ref_short_desc(ai["publicationAndOwnership"].get("common:referenceToOwnershipOfDataSet"), admin_lookup)

        # Exchanges (exact composeFlowName shortDescription + exchange generalComment)
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if not isinstance(ex, dict):
                continue
            ex_total_count += 1
            ref = ex.get("referenceToFlowDataSet")
            if isinstance(ref, dict):
                fid = str(ref.get("@refObjectId") or "").strip().lower()
                fver = str(ref.get("@version") or "").strip()
                composed = composed_flow_desc_by_key.get((fid, fver))
                if composed is None:
                    raise KeyError(f"Missing flow evidence for exchange ref {fid}@{fver} in process {rec['id']}")
                ref["common:shortDescription"] = copy.deepcopy(composed)
                if any(x["@xml:lang"] == "zh" for x in composed):
                    ex_bilingual_count += 1
                else:
                    ex_st100_en_only_count += 1
            if ex.get("generalComment") is not None:
                egc_en = lang_src(ex["generalComment"]).strip()
                if egc_en:
                    parts = gr.decompose_exchange_comment(egc_en)
                    prose = parts["prose"]
                    p_zh = ""
                    if prose:
                        p_zh = gr.EXCHANGE_PROSE_LOCKED_ZH.get(prose) or ex_prose_cache[sha1_text(prose)]
                    recombined = gr.recombine_exchange_comment_zh(parts, p_zh, max_chars=500)
                    ex["generalComment"] = upsert_zh(ex["generalComment"], recombined)

        asm_procs.append({**rec, "json_ordered": jo})

    print(
        f"[assemble] All 6,234 payloads assembled in {time.monotonic() - t0:.1f}s "
        f"(exchanges={ex_total_count:,}: bilingual={ex_bilingual_count:,} [{ex_bilingual_count/max(1,ex_total_count)*100:.2f}%], "
        f"st100_en_only={ex_st100_en_only_count:,}). Running 100% 5-Gate verification...",
        flush=True,
    )

    # Save assembled payloads first (also needed by Node SDK cross-check)
    table_pairs = [
        ("unitgroups", data["unitgroups"], asm_ugs),
        ("flowproperties", data["flowproperties"], asm_fps),
        ("contacts", data["contacts"], asm_contacts),
        ("sources", data["sources"], asm_srcs),
        ("flows", data["flows"], asm_flows),
        ("processes", data["processes"], asm_procs),
    ]
    for tbl, _raw, asm_list in table_pairs:
        save_gz(out_dir / f"{tbl}_zh.jsonl.gz", asm_list)

    # ========================================================================
    # 5-GATE OFFLINE VERIFICATION (100% OF ALL 6,234 RECORDS, PARALLELIZED)
    # ========================================================================
    policy_path = FOUNDRY_ROOT / "specs/prewrite-content-policy.json"
    en_only_list = [[k[0], k[1]] for k in sorted(en_only_st100_keys)]

    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tables": {},
        "exchange_bilingual_stats": {
            "total": ex_total_count,
            "bilingual": ex_bilingual_count,
            "bilingual_pct": round(ex_bilingual_count / max(1, ex_total_count) * 100.0, 2),
            "st100_en_only_preserved": ex_st100_en_only_count,
            "st100_en_only_unique_flows": len(en_only_st100_keys),
        },
        "total_records": 0,
        "total_gate_failures": 0,
    }
    failure_records: list[dict[str, Any]] = []
    n_workers = min(8, os.cpu_count() or 4)

    with ProcessPoolExecutor(
        max_workers=n_workers,
        initializer=_init_verify_worker,
        initargs=(str(CONSOLE_ROOT), str(policy_path), en_only_list),
    ) as pool_ex:
        for tbl, raw_list, asm_list in table_pairs:
            t_tbl = time.monotonic()
            pairs = list(zip(raw_list, asm_list))
            chunk_sz = max(1, (len(pairs) + n_workers * 2 - 1) // (n_workers * 2))
            chunks = [(tbl, pairs[i : i + chunk_sz]) for i in range(0, len(pairs), chunk_sz)]
            immut_fail = schema_fail = hygiene_fail = policy_fail = exempt_st100_en_only_refs = 0
            hygiene_codes: Counter[str] = Counter()
            for res in pool_ex.map(_verify_chunk, chunks):
                immut_fail += res["immut_fail"]
                schema_fail += res["schema_fail"]
                hygiene_fail += res["hygiene_fail"]
                policy_fail += res["policy_fail"]
                exempt_st100_en_only_refs += res["exempt_st100"]
                hygiene_codes.update(res["hygiene_codes"])
                failure_records.extend(res["failures"])

            tbl_fail = immut_fail + schema_fail + hygiene_fail + policy_fail
            summary["total_records"] += len(asm_list)
            summary["total_gate_failures"] += tbl_fail
            summary["tables"][tbl] = {
                "rows": len(asm_list),
                "immutability_fail": immut_fail,
                "schema_fail": schema_fail,
                "hygiene_fail": hygiene_fail,
                "hygiene_codes": dict(hygiene_codes),
                "exempt_st100_en_only_refs": exempt_st100_en_only_refs,
                "policy_fail": policy_fail,
                "elapsed_s": round(time.monotonic() - t_tbl, 1),
            }
            print(
                f"[verify] {tbl:14s} ({len(asm_list):5d} rows, {time.monotonic()-t_tbl:5.1f}s) | "
                f"immut={immut_fail} schema={schema_fail} hygiene={hygiene_fail} policy={policy_fail} "
                f"(st100_en_only_exempt={exempt_st100_en_only_refs})",
                flush=True,
            )
            if hygiene_codes:
                print(f"         hygiene breakdown: {dict(hygiene_codes)}", flush=True)

    # Gate 3: Real @tiangong-lca/cli@0.4.0 & @tiangong-lca/tidas-sdk@0.8.0 cross-check!
    sdk_rep = run_node_sdk_cross_check(zh_dir, out_dir, ref_dir)
    summary["sdk_validation"] = sdk_rep
    summary["total_gate_failures"] += int(sdk_rep.get("total_sdk_failures", 0))

    _common.write_json_atomic(qa_dir / "p3_verification_report.json", summary)
    if failure_records or sdk_rep.get("total_sdk_failures", 0) > 0:
        with (qa_dir / "p3_failures.jsonl").open("w", encoding="utf-8") as fh:
            for rec in failure_records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            for rec in sdk_rep.get("sample_failures", []):
                fh.write(json.dumps({"gate": "sdk", **rec}, ensure_ascii=False) + "\n")
        print(
            f"\n[WARN] Total gate failures: {summary['total_gate_failures']} -> see {qa_dir / 'p3_failures.jsonl'}",
            flush=True,
        )
        return 1

    print(
        f"\n[P3 PASS] ALL 5 DETERMINISTIC + SDK GATES 100% GREEN across {summary['total_records']} datasets in {time.monotonic()-t0:.1f}s!",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
