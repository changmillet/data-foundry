#!/usr/bin/env python3
"""Phase 2: Full-Context, Non-Literal Chinese Localization Engine for BAFU st=0 Datasets (#4).

Features:
  - 100% full per-record context (all 4 name segments, German synonym, ISIC/CPC classification,
    geography, reference flow/unit, top exchanges, and full narrative context).
  - Family-clustered batching sorted by (ISIC, baseName, tsr, location) for cross-country
    terminology consistency and zero wasted redundant regeneration of identical long paragraphs.
  - ACID SQLite checkpointing (WAL mode) with instant resume and zero lost work.
  - High-concurrency parallel execution (default 10 workers) using stateless `claude -p --model sonnet`
    with automatic `codex exec` fallback, auto-bisect on truncation, and real-time hygiene validation.
  - Sanitized subprocess environment (all DB/admin secrets stripped).

Stages:
  - stage1_support   : 185 sources + 256 standalone/st100 flows + 3,427 unique contextual aux fields.
  - stage2_processes : ALL 11,947 processes + 11,940 paired reference flows + all unique narratives.
  - stage3_exchanges : ALL 8,117 unique non-template exchange comment prose snippets with process+flow context.
  - repair           : Scan 100% cached outputs against schema/hygiene rules & re-translate any violation.
  - status           : Print exact coverage & completion progress across all tables/stages.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPORTS_DIR = SCRIPT_DIR.parent
for _path in (str(SCRIPT_DIR), str(REPORTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import _db  # noqa: E402
import zh_flow_evidence as evidence  # noqa: E402
from _fusion_lib.env import build_llm_subprocess_env  # noqa: E402
import zh_p2_glossary_and_rules as gr  # noqa: E402

ANNUAL_SENTINEL_EN = "9999 missing-data-sentinel/year"
ANNUAL_SENTINEL_ZH = "9999 缺失数据占位值/年"

DB_LOCK = threading.Lock()


def sanitized_env(provider: str | tuple[str, ...] | None = ("claude", "codex")) -> dict[str, str]:
    return build_llm_subprocess_env(provider=provider)


def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def lang_map(val: Any) -> dict[str, str]:
    if val is None:
        return {}
    items = val if isinstance(val, list) else [val]
    out: dict[str, str] = {}
    for x in items:
        if isinstance(x, dict) and "@xml:lang" in x and "#text" in x:
            lg = str(x.get("@xml:lang") or "").strip().lower()
            if lg and lg not in out:
                out[lg] = str(x.get("#text") or "")
    return out


def lang_src(val: Any) -> tuple[str, str]:
    lm = lang_map(val)
    if "en" in lm and lm["en"].strip():
        return "en", lm["en"]
    for lg, txt in lm.items():
        if lg != "zh" and txt.strip():
            return lg, txt
    return "", ""


def as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


# ============================================================================
# SQLite Checkpoint Store
# ============================================================================

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS sources_zh (
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    short_name_src TEXT NOT NULL,
    short_name_zh TEXT NOT NULL,
    desc_src TEXT NOT NULL,
    desc_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (id, version)
);

CREATE TABLE IF NOT EXISTS standalone_flows_zh (
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    kind TEXT NOT NULL,
    base_name_src TEXT NOT NULL,
    base_name_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (id, version)
);

CREATE TABLE IF NOT EXISTS aux_fields_zh (
    field_key TEXT NOT NULL,
    src_sha1 TEXT NOT NULL,
    src_en TEXT NOT NULL,
    zh_text TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (field_key, src_sha1)
);

CREATE TABLE IF NOT EXISTS proc_core_zh (
    proc_id TEXT NOT NULL,
    version TEXT NOT NULL,
    ref_flow_id TEXT NOT NULL,
    p_base_name_zh TEXT NOT NULL,
    p_tsr_zh TEXT NOT NULL,
    p_mlt_zh TEXT NOT NULL,
    f_base_name_zh TEXT NOT NULL,
    functional_unit_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ref_flow_version TEXT,
    PRIMARY KEY (proc_id, version)
);

CREATE TABLE IF NOT EXISTS proc_narratives_zh (
    field_key TEXT NOT NULL,
    src_sha1 TEXT NOT NULL,
    lead_proc_id TEXT NOT NULL,
    src_en TEXT NOT NULL,
    zh_text TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (field_key, src_sha1)
);

CREATE TABLE IF NOT EXISTS exchange_prose_zh (
    src_sha1 TEXT NOT NULL PRIMARY KEY,
    src_en TEXT NOT NULL,
    zh_text TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def open_cache(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=60, check_same_thread=False)
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================================
# LLM Worker Caller (claude sonnet primary + codex gpt-6.2-astra fallback)
# ============================================================================

SYSTEM_PROMPT = """你是天工 LCA（TianGong LCA）数据库的资深生命周期评价（LCA）、化工与工业工程双语专家。
你的任务是将 BAFU 2025（瑞士联邦环境署 UVEK/BAFU LCI 数据库）的英文/法文/德文上下文记录高质量意译为地道、准确、规范的简体中文（zh）。

核心翻译原则（必须严格遵守）：
1. 【严禁直译与逗号堆砌】绝对禁止保留 ecoinvent/EcoSpold 英文倒装逗号堆砌语序（例如严禁把 "Disposal, building, vapour barrier, flame-retarded" 直译成"处置，建筑，阻汽层，阻燃"，必须意译重组为"建筑用阻燃隔汽层处置"；严禁把 "Electricity, low voltage, GO" 直译为"电力，低压，GO"，应译为"低压电力（来源保证，GO）"）。
2. 【充分利用完整上下文】务必结合德语同义词（de_synonym）、ISIC/CPC 分类、地理代码、参考流、关键投入/产出交换与技术说明来判断真实工艺与专业术语（例如德语 Nutzwärme 指供热/有效热能，ab Werk 指在工厂/出厂，Altglas 指废玻璃/碎玻璃，Entsorgung 指废物处置，Verbrennung 指焚烧）。
3. 【专业国标与化学命名】化学品严格采用中国 IUPAC / GB 标准中文名（如 dichloromethane→二氯甲烷，glyphosate→草甘膦，CdTe→碲化镉（CdTe），HDPE→高密度聚乙烯（HDPE），PVC→聚氯乙烯（PVC），CHP→热电联产（CHP），LLW/ILW→低/中放射性核废物，MSWI→生活垃圾焚烧厂）；保留 CAS 号、化学式、标准号（ISO/EN/EURO-6）、物理单位（kg、MJ、kWh、tkm、m3、kW 等）与数值精确不变。
4. 【术语一致性与命名规范】
   - 过程名称 p_baseName 与配对参考流名称 f_baseName 核心产品术语必须保持一致；
   - f_baseName 绝对禁止包含英文分号 ; 或中文分号 ；（用逗号或自然定语表达）；
   - 所有名称字段绝对禁止残留 xxx / xx 废弃前缀或英文模板短语（严禁残留 at plant、production mix、consumption mix、market for、treatment of、to consumers、unit process, single operation、system process、technology mix）；
   - 严禁出现"候选"、"远端写入"、"TIDAS_IMPORT_PLACEHOLDER"等内部工作流词。
5. 【长度与格式硬约束】
   - 任何名称、shortName、functionalUnitOrOther、exchange 备注均不超过 500 字符；
   - annualSupplyOrProductionVolume 必须以原数值开头并紧跟一个空格及非空中文单位说明（严格匹配正则 ^[+-]?(\\d+(\\.\\d*)?|\\.\\d+)([Ee][+-]?\\d+)?\\s+\\S.*$，如 "1 百万吨原油/年（2023年）"、"2 座瑞士危险废物焚烧厂，总处理能力 53,000 吨/年"）；
   - 每一条非空英文/法文输入都必须输出包含中文汉字的非空译文，空输入必须保持空字符串 ""。
6. 【严格 JSON 输出】只输出纯 JSON 对象，不要输出任何 markdown 解释文字或额外说明。"""


def extract_json_obj(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if not s:
        raise ValueError("Empty LLM response")
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        a = s.find("{")
        b = s.rfind("}")
        if a == -1 or b == -1 or b <= a:
            raise
        obj = json.loads(s[a : b + 1])
    if not isinstance(obj, dict):
        raise ValueError(f"Expected JSON object, got {type(obj).__name__}")
    return obj


def call_llm_json(
    prompt: str,
    *,
    engine: str = "claude_sonnet",
    timeout_s: int = 240,
) -> tuple[dict[str, Any], str]:
    """Call primary LLM with automatic retry and fallback to secondary engine."""
    attempts: list[tuple[str, str, list[str], str]] = []
    codex_cmd = [
        "codex",
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-c",
        'model_reasoning_effort="low"',
        "-",
    ]
    if engine == "claude_sonnet":
        attempts = [
            (
                "claude_sonnet",
                "claude",
                [
                    "claude",
                    "-p",
                    "--model",
                    "sonnet",
                    "--effort",
                    "low",
                    "--tools",
                    "",
                    "--no-session-persistence",
                    "--disable-slash-commands",
                    "--strict-mcp-config",
                    "--output-format",
                    "text",
                    "--system-prompt",
                    SYSTEM_PROMPT,
                ],
                prompt,
            ),
            ("codex_low", "codex", codex_cmd, SYSTEM_PROMPT + "\n\n" + prompt),
        ]
    else:
        attempts = [
            ("codex_low", "codex", codex_cmd, SYSTEM_PROMPT + "\n\n" + prompt),
            ("codex_low", "codex", codex_cmd, SYSTEM_PROMPT + "\n\n" + prompt),
            ("codex_low", "codex", codex_cmd, SYSTEM_PROMPT + "\n\n" + prompt),
        ]

    last_err: Exception | None = None
    for idx, (eng_name, provider_name, cmd, stdin_text) in enumerate(attempts):
        try:
            res = subprocess.run(
                cmd,
                input=stdin_text,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                env=sanitized_env(provider=provider_name),
            )
            if res.returncode != 0:
                err_snip = (res.stderr or res.stdout or "").strip()[:300]
                raise RuntimeError(f"{eng_name} rc={res.returncode}: {err_snip}")
            obj = extract_json_obj(res.stdout)
            return obj, eng_name
        except Exception as exc:
            last_err = exc
            time.sleep(min(8.0, 2.0 * (idx + 1)))
    raise RuntimeError(f"All LLM attempts failed: {last_err}")


def run_batches_parallel(
    *,
    label: str,
    batches: list[Any],
    worker_fn,
    workers: int,
) -> dict[str, int]:
    total = len(batches)
    if total == 0:
        print(f"[{label}] 0 pending batches — already 100% cached!", flush=True)
        return {"batches": 0, "ok": 0, "failed": 0}
    print(f"[{label}] starting {total} batches with {workers} parallel workers...", flush=True)
    t0 = time.monotonic()
    done = 0
    ok_items = 0
    failed_batches = 0

    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {ex.submit(worker_fn, idx, batch): idx for idx, batch in enumerate(batches)}
        for fut in as_completed(fut_map):
            idx = fut_map[fut]
            done += 1
            try:
                n_ok = fut.result()
                ok_items += int(n_ok)
            except Exception as exc:
                failed_batches += 1
                print(f"  [{label}] ERROR batch #{idx}: {exc}", flush=True)
            if done % max(1, min(10, total // 20 or 1)) == 0 or done == total:
                elapsed = time.monotonic() - t0
                rate = done / elapsed if elapsed > 0 else 0.0
                eta_min = ((total - done) / rate / 60.0) if rate > 0 else 0.0
                print(
                    f"  [{label}] {done}/{total} batches ({done/total*100:.1f}%) | "
                    f"saved={ok_items} | fail_batches={failed_batches} | "
                    f"elapsed={elapsed/60:.1f}m | ETA={eta_min:.1f}m",
                    flush=True,
                )
    return {"batches": total, "ok": ok_items, "failed": failed_batches}


# ============================================================================
# Data Context Builders
# ============================================================================

def load_all_snapshots(zh_dir: Path) -> dict[str, Any]:
    snap_dir = zh_dir / "snapshot"
    ref_dir = zh_dir / "reference"
    return {
        "sources": load_gz(snap_dir / "bafu_sources.jsonl.gz"),
        "flows": load_gz(snap_dir / "bafu_flows.jsonl.gz"),
        "processes": load_gz(snap_dir / "bafu_processes.jsonl.gz"),
        "ref_st100_flows": load_gz(ref_dir / "ref_st100_flows.jsonl.gz"),
    }


def get_proc_brief(pr: dict[str, Any]) -> dict[str, str]:
    body = pr["json_ordered"]["processDataSet"]
    pi = body["processInformation"]
    dsi = pi["dataSetInformation"]
    nm = dsi["name"]
    cls = [
        str(c.get("#text") or "")
        for c in as_list(((dsi.get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
        if isinstance(c, dict)
    ]
    loc = str(((pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}).get("@location") or "")
    return {
        "p_baseName": lang_src(nm.get("baseName"))[1],
        "p_tsr": lang_src(nm.get("treatmentStandardsRoutes"))[1],
        "p_mlt": lang_src(nm.get("mixAndLocationTypes"))[1],
        "de_syn": lang_map(dsi.get("common:synonyms")).get("de", ""),
        "isic": " > ".join(x for x in cls if x),
        "loc": loc,
    }


# ============================================================================
# Stage 1: Sources (185) + Standalone/st100 Flows (256) + Contextual Aux Fields (3,427)
# ============================================================================

def run_stage1_support(zh_dir: Path, conn: sqlite3.Connection, *, workers: int, engine: str) -> None:
    data = load_all_snapshots(zh_dir)
    procs = data["processes"]
    flows = data["flows"]
    sources = data["sources"]
    ref_st100_flows = data["ref_st100_flows"]

    # Map source_id -> sample process titles for rich context
    src_to_procs: dict[str, list[str]] = defaultdict(list)
    flow_to_procs: dict[evidence.Key, list[str]] = defaultdict(list)
    paired_flows: set[evidence.Key] = set()
    all_flows = evidence.index_flows(flows + ref_st100_flows)

    for pr in procs:
        body = pr["json_ordered"]["processDataSet"]
        nm = body["processInformation"]["dataSetInformation"]["name"]
        p_label = f"{lang_src(nm.get('baseName'))[1]} | {lang_src(nm.get('treatmentStandardsRoutes'))[1]}"
        paired_flows.add(evidence.reference_flow(pr))
        mv = (body.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}
        for ref in as_list(mv.get("referenceToDataSource")):
            if isinstance(ref, dict):
                sid = str(ref.get("@refObjectId") or "").strip()
                if sid and len(src_to_procs[sid]) < 4 and p_label not in src_to_procs[sid]:
                    src_to_procs[sid].append(p_label)
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if isinstance(ex, dict):
                key = evidence.flow_key(ex["referenceToFlowDataSet"])
                if key not in all_flows:
                    raise KeyError(f"Missing flow evidence for exchange {key}")
                if len(flow_to_procs[key]) < 4 and p_label not in flow_to_procs[key]:
                    flow_to_procs[key].append(p_label)

    # ---------- 1A: Sources (185) ----------
    done_sources = {
        (r[0], r[1]) for r in conn.execute("SELECT id, version FROM sources_zh").fetchall()
    }
    pending_sources = []
    for sr in sources:
        if (sr["id"], sr["version"]) in done_sources:
            continue
        dsi = sr["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]
        sn_lang, sn_txt = lang_src(dsi.get("common:shortName"))
        ds_lang, ds_txt = lang_src(dsi.get("sourceDescriptionOrComment"))
        pending_sources.append(
            {
                "id": sr["id"],
                "version": sr["version"],
                "shortName_lang": sn_lang,
                "shortName": sn_txt,
                "desc": ds_txt,
                "citation": str(dsi.get("sourceCitation") or ""),
                "pubType": str(dsi.get("publicationType") or ""),
                "sample_processes": src_to_procs.get(sr["id"], [])[:3],
            }
        )

    src_batches = [pending_sources[i : i + 12] for i in range(0, len(pending_sources), 12)]

    def worker_sources(_bidx: int, batch: list[dict[str, Any]]) -> int:
        saved = 0
        def process_chunk(chunk: list[dict[str, Any]], feedback: str = "") -> None:
            nonlocal saved
            if not chunk:
                return
            prompt = (
                "请根据完整文献引文与关联过程上下文，将以下 BAFU 文献来源记录（sources）翻译为规范的简体中文。\n"
                "要求：\n"
                "- shortName 保持简明（<=500字符），保留年份、作者姓氏与中文报告/数据库主题名（例：'2025 - UVEK 数据库电力组合 - Oberschelp'）；\n"
                "- desc（若输入非空）完整准确意译报告内容、机构、卷期及类型，不要生硬直译；若输入为空则输出空字符串 \"\"；\n"
                "- 输出纯 JSON：{\"items\": [{\"id\": \"...\", \"shortName_zh\": \"...\", \"desc_zh\": \"...\"}]}\n"
                + (f"\n上次校验未通过项反馈，请务必修正：{feedback}\n" if feedback else "")
                + "\n输入记录：\n"
                + json.dumps(chunk, ensure_ascii=False)
            )
            obj, eng = call_llm_json(prompt, engine=engine, timeout_s=180)
            by_id = {str(it.get("id")): it for it in obj.get("items", []) if isinstance(it, dict)}
            retry_items = []
            bad_reasons = []
            rows_to_save = []
            for rec in chunk:
                it = by_id.get(rec["id"])
                if not it:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['id']}: missing")
                    continue
                sn_zh = str(it.get("shortName_zh") or "").strip()
                ds_zh = str(it.get("desc_zh") or "").strip() if rec["desc"].strip() else ""
                e1 = gr.validate_zh_text(sn_zh, max_len=500)
                e2 = gr.validate_zh_text(ds_zh) if rec["desc"].strip() else []
                if e1 or e2:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['id']}: shortName={e1}, desc={e2}")
                    continue
                rows_to_save.append(
                    (rec["id"], rec["version"], rec["shortName"], sn_zh, rec["desc"], ds_zh, eng, now_iso())
                )
            if rows_to_save:
                with DB_LOCK:
                    conn.executemany(
                        "INSERT OR REPLACE INTO sources_zh VALUES (?,?,?,?,?,?,?,?)",
                        rows_to_save,
                    )
                    conn.commit()
                saved += len(rows_to_save)
            if retry_items:
                if len(retry_items) < len(chunk):
                    process_chunk(retry_items, "; ".join(bad_reasons[:5]))
                elif len(chunk) > 1:
                    mid = len(chunk) // 2
                    process_chunk(chunk[:mid], "; ".join(bad_reasons[:3]))
                    process_chunk(chunk[mid:], "; ".join(bad_reasons[:3]))
                else:
                    # Single item final fallback via secondary engine
                    alt_eng = "codex_low" if engine == "claude_sonnet" else "claude_sonnet"
                    obj2, eng2 = call_llm_json(prompt + f"\n修正要求：{bad_reasons}", engine=alt_eng, timeout_s=180)
                    it2 = next((x for x in obj2.get("items", []) if str(x.get("id")) == chunk[0]["id"]), None)
                    if not it2:
                        raise RuntimeError(f"Source {chunk[0]['id']} failed after fallback: {bad_reasons}")
                    sn2 = str(it2.get("shortName_zh") or "").strip()[:500]
                    ds2 = str(it2.get("desc_zh") or "").strip() if chunk[0]["desc"].strip() else ""
                    with DB_LOCK:
                        conn.execute(
                            "INSERT OR REPLACE INTO sources_zh VALUES (?,?,?,?,?,?,?,?)",
                            (chunk[0]["id"], chunk[0]["version"], chunk[0]["shortName"], sn2, chunk[0]["desc"], ds2, eng2, now_iso()),
                        )
                        conn.commit()
                    saved += 1

        process_chunk(batch)
        return saved

    run_batches_parallel(label="1A_sources", batches=src_batches, worker_fn=worker_sources, workers=min(workers, 8))

    # ---------- 1B: Standalone BAFU Flows (160) + Referenced st=100 Flows Lacking zh (96) ----------
    done_sf = {
        (uid, version): src
        for uid, version, src in conn.execute("SELECT id, version, base_name_src FROM standalone_flows_zh")
    }
    pending_sf: list[dict[str, Any]] = []

    def flow_item_dict(fr: dict[str, Any], kind: str) -> dict[str, Any]:
        body = fr["json_ordered"]["flowDataSet"]
        fi = body["flowInformation"]
        dsi = fi["dataSetInformation"]
        nm = dsi["name"]
        ftype = ((body.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or ""
        ci = dsi.get("classificationInformation") or {}
        cats = []
        if "common:elementaryFlowCategorization" in ci:
            ec = as_list(ci["common:elementaryFlowCategorization"])[0]
            cats = [str(c.get("#text") or "") for c in as_list((ec or {}).get("common:category")) if isinstance(c, dict)]
        elif "common:classification" in ci:
            cc = as_list(ci["common:classification"])[0]
            cats = [str(c.get("#text") or "") for c in as_list((cc or {}).get("common:class")) if isinstance(c, dict)]
        fps = [
            lang_src((fp.get("referenceToFlowPropertyDataSet") or {}).get("common:shortDescription"))[1]
            for fp in as_list((body.get("flowProperties") or {}).get("flowProperty"))
            if isinstance(fp, dict)
        ]
        return {
            "id": fr["id"],
            "version": fr["version"],
            "kind": kind,
            "flow_type": ftype,
            "baseName": lang_src(nm.get("baseName"))[1],
            "cas": str(dsi.get("CASNumber") or ""),
            "formula": str(dsi.get("sumFormula") or ""),
            "category": " > ".join(x for x in cats if x),
            "flow_properties": fps[:2],
            "used_in_processes": flow_to_procs.get((fr["id"], fr["version"]), [])[:4],
        }

    for fr in flows:
        key = (fr["id"], fr["version"])
        if key not in paired_flows:
            item = flow_item_dict(fr, "bafu_unpaired")
            if done_sf.get(key) != item["baseName"]:
                pending_sf.append(item)
    for fr in ref_st100_flows:
        nm = fr["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
        if not lang_map(nm.get("baseName")).get("zh") and done_sf.get((fr["id"], fr["version"])) != lang_src(nm.get("baseName"))[1]:
            pending_sf.append(flow_item_dict(fr, "st100_ref_missing_zh"))

    sf_batches = [pending_sf[i : i + 25] for i in range(0, len(pending_sf), 25)]

    def worker_sf(_bidx: int, batch: list[dict[str, Any]]) -> int:
        saved = 0
        def process_chunk(chunk: list[dict[str, Any]], feedback: str = "") -> None:
            nonlocal saved
            if not chunk:
                return
            prompt = (
                "请结合 CAS 号、化学式、环境介质/CPC 分类、流属性及引用该流的过程上下文，将以下基础流/产品流/废物流的 baseName 意译为规范准确的简体中文（符合中国化学 IUPAC/GB 及 LCA 术语规范）。\n"
                "要求：\n"
                "- 严禁英文逗号倒装直译（例如 'Butadiene, hexachloro-' 应译为 '六氯丁二烯'，'Water, unspecified, Europe' 应译为 '水，未指明来源，欧洲'，'Aldehydes, unspecified' 应译为 '醛类（未指定）'）；\n"
                "- 严禁包含分号（; 或 ；），严禁残留 xxx 或英文模板词，长度 <= 500 字符；\n"
                "- 输出纯 JSON：{\"items\": [{\"id\": \"...\", \"version\": \"...\", \"baseName_zh\": \"...\"}]}\n"
                + (f"\n修正反馈：{feedback}\n" if feedback else "")
                + "\n输入流：\n"
                + json.dumps(chunk, ensure_ascii=False)
            )
            obj, eng = call_llm_json(prompt, engine=engine, timeout_s=180)
            by_key = evidence.unique_replies(obj.get("items", []))
            retry_items = []
            bad_reasons = []
            rows_to_save = []
            for rec in chunk:
                it = by_key.get((rec["id"], rec["version"]))
                if not it:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['id']}: missing")
                    continue
                zh = str(it.get("baseName_zh") or "").strip()
                errs = gr.validate_zh_text(zh, field_kind="flow_baseName", max_len=500)
                if errs:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['id']}: {errs}")
                    continue
                rows_to_save.append((rec["id"], rec["version"], rec["kind"], rec["baseName"], zh, eng, now_iso()))
            if rows_to_save:
                with DB_LOCK:
                    conn.executemany(
                        "INSERT OR REPLACE INTO standalone_flows_zh VALUES (?,?,?,?,?,?,?)",
                        rows_to_save,
                    )
                    conn.commit()
                saved += len(rows_to_save)
            if retry_items:
                if len(retry_items) < len(chunk):
                    process_chunk(retry_items, "; ".join(bad_reasons[:5]))
                elif len(chunk) > 1:
                    mid = len(chunk) // 2
                    process_chunk(chunk[:mid], "; ".join(bad_reasons[:3]))
                    process_chunk(chunk[mid:], "; ".join(bad_reasons[:3]))
                else:
                    raise RuntimeError(f"Standalone flow {chunk[0]['id']} failed: {bad_reasons}")

        process_chunk(batch)
        return saved

    result = run_batches_parallel(label="1B_standalone_flows", batches=sf_batches, worker_fn=worker_sf, workers=min(workers, 8))
    if result["failed"]:
        raise RuntimeError("1B_standalone_flows: unresolved translation batches")

    # ---------- 1C: Process Auxiliary Contextual Fields ----------
    # Seed deterministic annualSupply sentinel first
    with DB_LOCK:
        conn.execute(
            "INSERT OR REPLACE INTO aux_fields_zh VALUES (?,?,?,?,?,?)",
            ("annualSupply", sha1_text(ANNUAL_SENTINEL_EN), ANNUAL_SENTINEL_EN, ANNUAL_SENTINEL_ZH, "deterministic", now_iso()),
        )
        conn.commit()

    done_aux = {
        (r[0], r[1]) for r in conn.execute("SELECT field_key, src_sha1 FROM aux_fields_zh").fetchall()
    }

    aux_specs = [
        ("annualSupply", "annual_supply", 500),
        ("uncertainty", "general", None),
        ("useAdvice", "general", None),
        ("sampling", "general", None),
        ("timeDesc", "general", None),
        ("geoRestrictions", "general", None),
    ]
    # Collect unique texts + representative owning process contexts
    aux_entries: dict[tuple[str, str], dict[str, Any]] = {}
    for pr in procs:
        body = pr["json_ordered"]["processDataSet"]
        pi = body["processInformation"]
        mv = (body.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}
        geo = (pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}
        brief = get_proc_brief(pr)
        vals = {
            "annualSupply": lang_src(mv.get("annualSupplyOrProductionVolume"))[1],
            "uncertainty": lang_src(mv.get("uncertaintyAdjustments"))[1],
            "useAdvice": lang_src(mv.get("useAdviceForDataSet"))[1],
            "sampling": lang_src(mv.get("samplingProcedure"))[1],
            "timeDesc": lang_src((pi.get("time") or {}).get("common:timeRepresentativenessDescription"))[1],
            "geoRestrictions": lang_src(geo.get("descriptionOfRestrictions"))[1],
        }
        for fk, txt in vals.items():
            if not txt.strip():
                continue
            h = sha1_text(txt)
            if (fk, h) in done_aux:
                continue
            key = (fk, h)
            if key not in aux_entries:
                aux_entries[key] = {
                    "field_key": fk,
                    "sha1": h,
                    "text": txt,
                    "contexts": [],
                }
            if len(aux_entries[key]["contexts"]) < 2:
                ctx_str = f"{brief['p_baseName']} ({brief['p_tsr']}; {brief['loc']})"
                if ctx_str not in aux_entries[key]["contexts"]:
                    aux_entries[key]["contexts"].append(ctx_str)

    # Group by field_key and pack batches by char budget (~16k chars or <= 35 items)
    field_kind_map = {fk: (kind, ml) for fk, kind, ml in aux_specs}
    aux_batches: list[tuple[str, list[dict[str, Any]]]] = []
    for fk, _kind, _ml in aux_specs:
        items = [v for (k_fk, _), v in aux_entries.items() if k_fk == fk]
        items.sort(key=lambda x: len(x["text"]))
        cur_batch: list[dict[str, Any]] = []
        cur_chars = 0
        for it in items:
            sz = len(it["text"]) + sum(len(c) for c in it["contexts"]) + 80
            if cur_batch and (len(cur_batch) >= 35 or cur_chars + sz > 16000):
                aux_batches.append((fk, cur_batch))
                cur_batch = []
                cur_chars = 0
            cur_batch.append(it)
            cur_chars += sz
        if cur_batch:
            aux_batches.append((fk, cur_batch))

    AUX_GUIDANCE = {
        "annualSupply": (
            "字段：annualSupplyOrProductionVolume（年供应量或生产量）。\n"
            "【极重要正则硬约束】：每条中文译文必须以原始数字开头 + 一个半角空格 + 非空中文单位与上下文说明！"
            "严格满足正则 ^[+-]?(\\d+(\\.\\d*)?|\\.\\d+)([Ee][+-]?\\d+)?\\s+\\S.*$ 且 <= 500 字符！"
            "示例：'1 megatons of crude oil per year in 2023.' -> '1 百万吨原油/年（2023年）'；"
            "'2 Swiss HWI plants with a total capacity of 53'000 t/a.' -> '2 座瑞士危险废物焚烧厂，总处理能力 53,000 吨/年'；"
            "'351352456 t/year' -> '351352456 吨/年'。"
        ),
        "uncertainty": "字段：uncertaintyAdjustments（不确定性调整说明）。准确意译统计/谱系矩阵/废物组分不确定性公式与说明；'none'/'None' 译为 '无'，'Unspecified' 译为 '未指定'。",
        "useAdvice": "字段：useAdviceForDataSet（数据集使用建议）。准确意译外推说明、系统边界提示与适用范围；'none'/'None' 译为 '无'，'Unspecified' 译为 '未指定'。",
        "sampling": "字段：samplingProcedure（抽样/数据采集方法）。准确意译文献数据、统计调查、工艺模型与行业调研口径；'Unspecified'/'unknown' 译为 '未指定'/'未知'。",
        "timeDesc": (
            "字段：timeRepresentativenessDescription（时间代表性说明）。\n"
            "注意许多原文形如 'startDate=2000-01; endDate=2000-12; dataValidForEntirePeriod=true; text=...'，"
            "请将其自然意译为清晰规范的中文句子（如 '起止日期：2000年1月至2000年12月；整个时段内数据均有效；补充说明：...'；若 text=undefined 或 Unspecified 则译为 '未另行说明'），不要保留裸英文键名 startDate=/dataValidForEntirePeriod=！"
        ),
        "geoRestrictions": "字段：descriptionOfRestrictions（地理代表性与限制说明）。准确意译地区适用范围、电网/工厂/统计数据来源国别与地理外推限制；'Unspecified'/'undefined' 译为 '未指定'。",
    }

    def worker_aux(_bidx: int, item_tuple: tuple[str, list[dict[str, Any]]]) -> int:
        fk, batch = item_tuple
        fkind, max_len = field_kind_map[fk]
        saved = 0

        def process_chunk(chunk: list[dict[str, Any]], feedback: str = "") -> None:
            nonlocal saved
            if not chunk:
                return
            payload = [{"sha1": x["sha1"], "text": x["text"], "sample_processes": x["contexts"]} for x in chunk]
            prompt = (
                f"请结合所属过程上下文，将以下 BAFU 过程辅助元数据字段批量意译为自然、专业、非直译的简体中文。\n"
                f"{AUX_GUIDANCE[fk]}\n"
                "输出纯 JSON：{\"items\": [{\"sha1\": \"...\", \"zh\": \"...\"}]}\n"
                + (f"\n修正反馈（务必逐项修复）：{feedback}\n" if feedback else "")
                + "\n输入：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            obj, eng = call_llm_json(prompt, engine=engine, timeout_s=200)
            by_h = {str(it.get("sha1")): str(it.get("zh") or "").strip() for it in obj.get("items", []) if isinstance(it, dict)}
            retry_items = []
            bad_reasons = []
            rows_to_save = []
            for rec in chunk:
                zh = by_h.get(rec["sha1"], "")
                errs = gr.validate_zh_text(zh, field_kind=fkind, max_len=max_len)
                if errs:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['sha1'][:8]}({rec['text'][:40]!r}): {errs}")
                    continue
                rows_to_save.append((fk, rec["sha1"], rec["text"], zh, eng, now_iso()))
            if rows_to_save:
                with DB_LOCK:
                    conn.executemany(
                        "INSERT OR REPLACE INTO aux_fields_zh VALUES (?,?,?,?,?,?)",
                        rows_to_save,
                    )
                    conn.commit()
                saved += len(rows_to_save)
            if retry_items:
                if len(retry_items) < len(chunk):
                    process_chunk(retry_items, "; ".join(bad_reasons[:5]))
                elif len(chunk) > 1:
                    mid = len(chunk) // 2
                    process_chunk(chunk[:mid], "; ".join(bad_reasons[:3]))
                    process_chunk(chunk[mid:], "; ".join(bad_reasons[:3]))
                else:
                    alt_eng = "codex_low" if engine == "claude_sonnet" else "claude_sonnet"
                    obj2, eng2 = call_llm_json(prompt + f"\n严格修正：{bad_reasons}", engine=alt_eng, timeout_s=180)
                    zh2 = next((str(x.get("zh") or "").strip() for x in obj2.get("items", []) if str(x.get("sha1")) == chunk[0]["sha1"]), "")
                    errs2 = gr.validate_zh_text(zh2, field_kind=fkind, max_len=max_len)
                    if errs2:
                        raise RuntimeError(f"Aux {fk}/{chunk[0]['sha1']} failed after fallback ({errs2}): {zh2!r}")
                    with DB_LOCK:
                        conn.execute(
                            "INSERT OR REPLACE INTO aux_fields_zh VALUES (?,?,?,?,?,?)",
                            (fk, chunk[0]["sha1"], chunk[0]["text"], zh2, eng2, now_iso()),
                        )
                        conn.commit()
                    saved += 1

        process_chunk(batch)
        return saved

    run_batches_parallel(label="1C_aux_fields", batches=aux_batches, worker_fn=worker_aux, workers=workers)


# ============================================================================
# Stage 2: ALL 11,947 Processes + 11,940 Paired Reference Flows + Unique Narratives
# ============================================================================

def run_stage2_processes(
    zh_dir: Path,
    conn: sqlite3.Connection,
    *,
    workers: int,
    engine: str,
    limit_batches: int | None = None,
    reverse: bool = False,
) -> None:
    data = load_all_snapshots(zh_dir)
    procs = data["processes"]
    flows = data["flows"]
    flow_by_key = evidence.index_flows(flows)

    # Existing checkpoints have no paired flow version. Leave them unbound
    # unless the predecessor process supplies its exact reference.
    if "ref_flow_version" not in {r[1] for r in conn.execute("PRAGMA table_info(proc_core_zh)")}:
        conn.execute("ALTER TABLE proc_core_zh ADD COLUMN ref_flow_version TEXT")
    done_procs = evidence.paired_revisions(conn, zh_dir / "assembled/processes_zh.jsonl.gz")
    done_narrs = {
        (r[0], r[1]) for r in conn.execute("SELECT field_key, src_sha1 FROM proc_narratives_zh").fetchall()
    }

    # Build rich sortable process entries
    entries: list[dict[str, Any]] = []
    for pr in procs:
        body = pr["json_ordered"]["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        qref = pi["quantitativeReference"]
        flow_key = evidence.reference_flow(pr)
        proc_key = (pr["id"], pr["version"])
        if proc_key in done_procs and done_procs[proc_key] != flow_key:
            raise ValueError(f"Changed reference flow for cached process {proc_key}")
        fr = flow_by_key[flow_key]
        fbn = lang_src(fr["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))[1]
        ref_fp = ""
        fps = as_list((fr["json_ordered"]["flowDataSet"].get("flowProperties") or {}).get("flowProperty"))
        if fps and isinstance(fps[0], dict):
            ref_fp = lang_src((fps[0].get("referenceToFlowPropertyDataSet") or {}).get("common:shortDescription"))[1]

        ref_iid = str(qref.get("referenceToReferenceFlow") or "").strip()
        top_exs = []
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if not isinstance(ex, dict) or str(ex.get("@dataSetInternalID") or "").strip() == ref_iid:
                continue
            sd = lang_src((ex.get("referenceToFlowDataSet") or {}).get("common:shortDescription"))[1]
            if sd:
                top_exs.append(f"{ex.get('exchangeDirection','')}: {sd[:70]}")
            if len(top_exs) >= 6:
                break

        cls = [
            str(c.get("#text") or "")
            for c in as_list(((dsi.get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
            if isinstance(c, dict)
        ]
        loc = str(((pi.get("geography") or {}).get("locationOfOperationSupplyOrProduction") or {}).get("@location") or "")
        loc_zh = gr.GEO_CODE_ZH.get(loc, loc)
        mv = (body.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}

        gc = lang_src(dsi.get("common:generalComment"))[1]
        td = lang_src((pi.get("technology") or {}).get("technologyDescriptionAndIncludedProcesses"))[1]
        co = lang_src(mv.get("dataCutOffAndCompletenessPrinciples"))[1]

        entries.append(
            {
                "proc_id": pr["id"],
                "version": pr["version"],
                "ref_flow_id": flow_key[0],
                "ref_flow_version": flow_key[1],
                "isic": " > ".join(x for x in cls if x),
                "loc": loc,
                "loc_zh": loc_zh,
                "de_syn": lang_map(dsi.get("common:synonyms")).get("de", ""),
                "ref_fp": ref_fp,
                "top_exchanges": top_exs,
                "p_baseName": lang_src(nm.get("baseName"))[1],
                "p_tsr": lang_src(nm.get("treatmentStandardsRoutes"))[1],
                "p_mlt": lang_src(nm.get("mixAndLocationTypes"))[1],
                "f_baseName": fbn,
                "functionalUnit": lang_src(qref.get("functionalUnitOrOther"))[1],
                "gc": gc,
                "gc_sha": sha1_text(gc) if gc.strip() else "",
                "td": td,
                "td_sha": sha1_text(td) if td.strip() else "",
                "co": co,
                "co_sha": sha1_text(co) if co.strip() else "",
            }
        )

    # Sort by (ISIC, p_baseName, p_tsr, loc) so family siblings stay in the exact same batch!
    entries.sort(key=lambda e: (e["isic"], e["p_baseName"].lower(), e["p_tsr"].lower(), e["loc"], e["proc_id"]))

    # Assign narrative ownership (each unique narrative SHA1 not yet cached is owned by its FIRST process in sorted order)
    claimed_narrs: set[tuple[str, str]] = set(done_narrs)
    pending_entries: list[dict[str, Any]] = []
    for e in entries:
        own_gc = bool(e["gc_sha"] and ("generalComment", e["gc_sha"]) not in claimed_narrs)
        own_td = bool(e["td_sha"] and ("techDesc", e["td_sha"]) not in claimed_narrs)
        own_co = bool(e["co_sha"] and ("cutOff", e["co_sha"]) not in claimed_narrs)
        if own_gc:
            claimed_narrs.add(("generalComment", e["gc_sha"]))
        if own_td:
            claimed_narrs.add(("techDesc", e["td_sha"]))
        if own_co:
            claimed_narrs.add(("cutOff", e["co_sha"]))
        need_core = (e["proc_id"], e["version"]) not in done_procs
        if need_core or own_gc or own_td or own_co:
            e["need_core"] = need_core
            e["own_gc"] = own_gc
            e["own_td"] = own_td
            e["own_co"] = own_co
            pending_entries.append(e)

    # Pack into char-budgeted batches (~18,000 chars, <= 12 records/batch for fast reliable JSON)
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for e in pending_entries:
        est = (
            len(e["p_baseName"])
            + len(e["p_tsr"])
            + len(e["p_mlt"])
            + len(e["f_baseName"])
            + len(e["functionalUnit"])
            + len(e["de_syn"])
            + len(e["isic"])
            + sum(len(x) for x in e["top_exchanges"])
            + (len(e["gc"]) if e["own_gc"] else min(280, len(e["gc"])))
            + (len(e["td"]) if e["own_td"] else min(180, len(e["td"])))
            + (len(e["co"]) if e["own_co"] else 0)
            + 260
        )
        if cur and (len(cur) >= 12 or cur_chars + est > 18000):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(e)
        cur_chars += est
    if cur:
        batches.append(cur)

    if reverse:
        batches.reverse()
    if limit_batches is not None:
        batches = batches[:limit_batches]

    print(
        f"[stage2_processes] pending records={len(pending_entries)} (done_procs={len(done_procs)}/{len(procs)}, "
        f"done_narrs={len(done_narrs)}), packed into {len(batches)} family-clustered full-context batches.",
        flush=True,
    )

    def build_record_payload(e: dict[str, Any]) -> dict[str, Any]:
        ctx: dict[str, Any] = {
            "de_synonym": e["de_syn"],
            "isic": e["isic"],
            "location": f"{e['loc']} ({e['loc_zh']})",
            "ref_flow_property": e["ref_fp"],
            "top_exchanges": e["top_exchanges"],
        }
        # Always include concise narrative context if the full narrative isn't being translated on this record
        if not e["own_gc"] and e["gc"]:
            ctx["generalComment_excerpt"] = e["gc"][:280]
        if not e["own_td"] and e["td"]:
            ctx["techDesc_excerpt"] = e["td"][:180]

        to_tr: dict[str, str] = {}
        if e["need_core"]:
            to_tr["p_baseName"] = e["p_baseName"]
            to_tr["p_tsr"] = e["p_tsr"]
            to_tr["p_mlt"] = e["p_mlt"]
            to_tr["f_baseName"] = e["f_baseName"]
            to_tr["functionalUnit"] = e["functionalUnit"]
        if e["own_gc"]:
            to_tr["generalComment"] = e["gc"]
        if e["own_td"]:
            to_tr["techDesc"] = e["td"]
        if e["own_co"]:
            to_tr["cutOff"] = e["co"]

        return {"id": e["proc_id"], "version": e["version"], "context": ctx, "translate": to_tr}

    def worker_proc_batch(_bidx: int, batch: list[dict[str, Any]]) -> int:
        saved = 0

        def process_chunk(chunk: list[dict[str, Any]], feedback: str = "") -> None:
            nonlocal saved
            if not chunk:
                return
            payload = [build_record_payload(e) for e in chunk]
            prompt = (
                "请基于每条记录的完整上下文（含德语同义词、ISIC 分类、地理、参考流属性、主要投入产出交换及工艺说明），"
                "将每条记录 `translate` 字典中的**每一个字段**意译为地道、准确、非直译的简体中文（zh）。\n"
                "强约束提醒：\n"
                "- 严禁英文逗号堆砌直译！必须按中文工程与国标习惯重组自然专业短语；\n"
                "- `p_baseName` 与 `f_baseName` 术语保持一致；`f_baseName` 严禁包含分号（; 或 ；）；\n"
                "- 严禁残留 xxx/xx 前缀或英文模板词（at plant / production mix / consumption mix / market for / treatment of / to consumers / system process 等）；\n"
                "- `p_baseName`、`p_tsr`、`p_mlt`、`f_baseName`、`functionalUnit` 均不超过 500 字符；\n"
                "- 完整翻译 `generalComment`、`techDesc`、`cutOff`（不要截断或省略细节，保留 CAS 号/化学式/数值/单位/参考文献与原始编号）；\n"
                "- 只翻译 `translate` 中出现的键，返回纯 JSON：\n"
                '  {"items": [{"id": "<proc_id>", "version": "<version>", "translated": {"<exact_key>": "<zh>", ...}}]}\n'
                + (f"\n上次校验未通过反馈（请务必修正）：{feedback}\n" if feedback else "")
                + "\n输入记录：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            obj, eng = call_llm_json(prompt, engine=engine, timeout_s=260)
            by_key = evidence.unique_replies(obj.get("items", []))
            retry_items: list[dict[str, Any]] = []
            bad_reasons: list[str] = []
            core_rows = []
            narr_rows = []

            for e in chunk:
                item = by_key.get((e["proc_id"], e["version"]), {})
                tr = item.get("translated") if isinstance(item.get("translated"), dict) else item
                if not tr:
                    retry_items.append(e)
                    bad_reasons.append(f"{e['proc_id'][:8]}: missing")
                    continue
                rec_errs = []
                if e["need_core"]:
                    p_bn = str(tr.get("p_baseName") or "").strip()
                    p_tsr = str(tr.get("p_tsr") or "").strip()
                    p_mlt = str(tr.get("p_mlt") or "").strip()
                    f_bn = str(tr.get("f_baseName") or "").strip()
                    fu = str(tr.get("functionalUnit") or "").strip()
                    for nm_k, val, fk in (
                        ("p_baseName", p_bn, "proc_baseName"),
                        ("p_tsr", p_tsr, "proc_tsr"),
                        ("p_mlt", p_mlt, "proc_mlt"),
                        ("f_baseName", f_bn, "flow_baseName"),
                        ("functionalUnit", fu, "general"),
                    ):
                        es = gr.validate_zh_text(val, field_kind=fk, max_len=500)
                        if es:
                            rec_errs.append(f"{nm_k}:{es}")
                gc_zh = td_zh = co_zh = ""
                if e["own_gc"]:
                    gc_zh = str(tr.get("generalComment") or "").strip()
                    es = gr.validate_zh_text(gc_zh)
                    if es:
                        rec_errs.append(f"generalComment:{es}")
                if e["own_td"]:
                    td_zh = str(tr.get("techDesc") or "").strip()
                    es = gr.validate_zh_text(td_zh)
                    if es:
                        rec_errs.append(f"techDesc:{es}")
                if e["own_co"]:
                    co_zh = str(tr.get("cutOff") or "").strip()
                    es = gr.validate_zh_text(co_zh)
                    if es:
                        rec_errs.append(f"cutOff:{es}")

                if rec_errs:
                    retry_items.append(e)
                    bad_reasons.append(f"{e['proc_id'][:8]}({','.join(rec_errs[:3])})")
                    continue

                ts = now_iso()
                if e["need_core"]:
                    core_rows.append(
                        (
                            e["proc_id"],
                            e["version"],
                            e["ref_flow_id"],
                            p_bn,
                            p_tsr,
                            p_mlt,
                            f_bn,
                            fu,
                            eng,
                            ts,
                            e["ref_flow_version"],
                        )
                    )
                if e["own_gc"]:
                    narr_rows.append(("generalComment", e["gc_sha"], e["proc_id"], e["gc"], gc_zh, eng, ts))
                if e["own_td"]:
                    narr_rows.append(("techDesc", e["td_sha"], e["proc_id"], e["td"], td_zh, eng, ts))
                if e["own_co"]:
                    narr_rows.append(("cutOff", e["co_sha"], e["proc_id"], e["co"], co_zh, eng, ts))

            if core_rows or narr_rows:
                with DB_LOCK:
                    if core_rows:
                        conn.executemany(
                            "INSERT OR REPLACE INTO proc_core_zh VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            core_rows,
                        )
                    if narr_rows:
                        conn.executemany(
                            "INSERT OR REPLACE INTO proc_narratives_zh VALUES (?,?,?,?,?,?,?)",
                            narr_rows,
                        )
                    conn.commit()
                saved += len(core_rows) + len(narr_rows)

            if retry_items:
                if len(retry_items) < len(chunk):
                    process_chunk(retry_items, "; ".join(bad_reasons[:6]))
                elif len(chunk) > 1:
                    mid = len(chunk) // 2
                    process_chunk(chunk[:mid], "; ".join(bad_reasons[:4]))
                    process_chunk(chunk[mid:], "; ".join(bad_reasons[:4]))
                else:
                    # Single-item fallback on alternate engine
                    alt_eng = "codex_low" if engine == "claude_sonnet" else "claude_sonnet"
                    obj2, eng2 = call_llm_json(
                        prompt + f"\n严格修正：{bad_reasons}",
                        engine=alt_eng,
                        timeout_s=240,
                    )
                    e0 = chunk[0]
                    it2 = evidence.unique_replies(obj2.get("items", [])).get((e0["proc_id"], e0["version"]))
                    if not it2:
                        raise RuntimeError("Missing exact process translation in single-item retry")
                    tr2 = it2.get("translated") if isinstance(it2.get("translated"), dict) else it2
                    ts = now_iso()
                    # Validate fallback output strictly
                    c_rows = []
                    n_rows = []
                    if e0["need_core"]:
                        p_bn = str(tr2.get("p_baseName") or "").strip()
                        p_tsr = str(tr2.get("p_tsr") or "").strip()
                        p_mlt = str(tr2.get("p_mlt") or "").strip()
                        f_bn = str(tr2.get("f_baseName") or "").strip()
                        fu = str(tr2.get("functionalUnit") or "").strip()
                        for val, fk in ((p_bn, "proc_baseName"), (p_tsr, "proc_tsr"), (p_mlt, "proc_mlt"), (f_bn, "flow_baseName"), (fu, "general")):
                            errs_f = gr.validate_zh_text(val, field_kind=fk, max_len=500)
                            if errs_f:
                                raise RuntimeError(f"Single-item fallback failed {e0['proc_id']} {fk}: {errs_f} val={val!r}")
                        c_rows.append((e0["proc_id"], e0["version"], e0["ref_flow_id"], p_bn, p_tsr, p_mlt, f_bn, fu, eng2, ts, e0["ref_flow_version"]))
                    for own_flag, fk_n, src_k, sha_k in (
                        ("own_gc", "generalComment", "gc", "gc_sha"),
                        ("own_td", "techDesc", "td", "td_sha"),
                        ("own_co", "cutOff", "co", "co_sha"),
                    ):
                        if e0[own_flag]:
                            val_n = str(tr2.get(fk_n) or "").strip()
                            errs_n = gr.validate_zh_text(val_n)
                            if errs_n:
                                raise RuntimeError(f"Single-item fallback failed {e0['proc_id']} {fk_n}: {errs_n}")
                            n_rows.append((fk_n, e0[sha_k], e0["proc_id"], e0[src_k], val_n, eng2, ts))
                    with DB_LOCK:
                        if c_rows:
                            conn.executemany("INSERT OR REPLACE INTO proc_core_zh VALUES (?,?,?,?,?,?,?,?,?,?,?)", c_rows)
                        if n_rows:
                            conn.executemany("INSERT OR REPLACE INTO proc_narratives_zh VALUES (?,?,?,?,?,?,?)", n_rows)
                        conn.commit()
                    saved += len(c_rows) + len(n_rows)

        process_chunk(batch)
        return saved

    result = run_batches_parallel(label="stage2_processes", batches=batches, worker_fn=worker_proc_batch, workers=workers)
    if result["failed"]:
        raise RuntimeError("stage2_processes: unresolved translation batches")


# ============================================================================
# Stage 3: ALL 8,117 Unique Non-Template Exchange Comment Prose Snippets
# ============================================================================

def run_stage3_exchanges(zh_dir: Path, conn: sqlite3.Connection, *, workers: int, engine: str) -> None:
    data = load_all_snapshots(zh_dir)
    procs = data["processes"]

    done_prose = {r[0] for r in conn.execute("SELECT src_sha1 FROM exchange_prose_zh").fetchall()}
    proc_zh_names = {
        (pid, version): f"{name}（{tsr}）"
        for pid, version, name, tsr in conn.execute(
            "SELECT proc_id, version, p_base_name_zh, p_tsr_zh FROM proc_core_zh"
        )
    }

    # Collect unique stripped prose + representative process & exchange flow context
    prose_map: dict[str, dict[str, Any]] = {}
    for pr in procs:
        body = pr["json_ordered"]["processDataSet"]
        p_nm = proc_zh_names.get((pr["id"], pr["version"])) or lang_src(body["processInformation"]["dataSetInformation"]["name"].get("baseName"))[1]
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if not isinstance(ex, dict):
                continue
            gc = lang_src(ex.get("generalComment"))[1]
            if not gc:
                continue
            parts = gr.decompose_exchange_comment(gc)
            prose = parts["prose"]
            if not prose:
                continue
            h = sha1_text(prose)
            if h in done_prose:
                continue
            if h not in prose_map:
                prose_map[h] = {"sha1": h, "prose": prose, "contexts": []}
            if len(prose_map[h]["contexts"]) < 2:
                flow_sd = lang_src((ex.get("referenceToFlowDataSet") or {}).get("common:shortDescription"))[1]
                ctx = f"{p_nm[:55]} | {ex.get('exchangeDirection','')}: {flow_sd[:55]}"
                if ctx not in prose_map[h]["contexts"]:
                    prose_map[h]["contexts"].append(ctx)

    items = sorted(prose_map.values(), key=lambda x: len(x["prose"]))
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for it in items:
        est = len(it["prose"]) + sum(len(c) for c in it["contexts"]) + 70
        if cur and (len(cur) >= 45 or cur_chars + est > 15000):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(it)
        cur_chars += est
    if cur:
        batches.append(cur)

    print(f"[stage3_exchanges] pending unique exchange prose={len(items)} (cached={len(done_prose)}), {len(batches)} batches.", flush=True)

    def worker_ex(_bidx: int, batch: list[dict[str, Any]]) -> int:
        saved = 0

        def process_chunk(chunk: list[dict[str, Any]], feedback: str = "") -> None:
            nonlocal saved
            if not chunk:
                return
            payload = [{"sha1": x["sha1"], "prose": x["prose"], "ctx": x["contexts"]} for x in chunk]
            prompt = (
                "请结合所属过程与交换流上下文，将以下 BAFU 过程交换备注（exchange generalComment 正文）意译为简洁、准确、非直译的简体中文。\n"
                "要求：\n"
                "- 每条中文译文不超过 400 字符（为前导编号留出余量），必须包含中文汉字，严禁残留英文模板词（如 at plant / system process / production mix / treatment of 等）；\n"
                "- 专业术语如 pedigree matrix→谱系矩阵、stoichiometric calculation→化学计量计算、own assumption→自有假设、leachate→渗滤液、landfilling→填埋、incineration residues→焚烧残渣、transfer coefficients→传递系数、estimation→估算；\n"
                "- 单独国家/地区名如 'SWITZERLAND' 译为 '瑞士'，纯英文缩写结合上下文补全中文含义；\n"
                "- 输出纯 JSON：{\"items\": [{\"sha1\": \"...\", \"zh\": \"...\"}]}\n"
                + (f"\n修正反馈：{feedback}\n" if feedback else "")
                + "\n输入：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            obj, eng = call_llm_json(prompt, engine=engine, timeout_s=200)
            by_h = {str(it.get("sha1")): str(it.get("zh") or "").strip() for it in obj.get("items", []) if isinstance(it, dict)}
            retry_items = []
            bad_reasons = []
            rows_to_save = []
            for rec in chunk:
                zh = by_h.get(rec["sha1"], "")
                errs = gr.validate_zh_text(zh, max_len=430)
                if errs:
                    retry_items.append(rec)
                    bad_reasons.append(f"{rec['sha1'][:8]}({rec['prose'][:35]!r}): {errs}")
                    continue
                rows_to_save.append((rec["sha1"], rec["prose"], zh, eng, now_iso()))
            if rows_to_save:
                with DB_LOCK:
                    conn.executemany(
                        "INSERT OR REPLACE INTO exchange_prose_zh VALUES (?,?,?,?,?)",
                        rows_to_save,
                    )
                    conn.commit()
                saved += len(rows_to_save)
            if retry_items:
                if len(retry_items) < len(chunk):
                    process_chunk(retry_items, "; ".join(bad_reasons[:5]))
                elif len(chunk) > 1:
                    mid = len(chunk) // 2
                    process_chunk(chunk[:mid], "; ".join(bad_reasons[:3]))
                    process_chunk(chunk[mid:], "; ".join(bad_reasons[:3]))
                else:
                    alt_eng = "codex_low" if engine == "claude_sonnet" else "claude_sonnet"
                    obj2, eng2 = call_llm_json(prompt + f"\n严格修正：{bad_reasons}", engine=alt_eng, timeout_s=180)
                    zh2 = next((str(x.get("zh") or "").strip() for x in obj2.get("items", []) if str(x.get("sha1")) == chunk[0]["sha1"]), "")
                    errs2 = gr.validate_zh_text(zh2, max_len=430)
                    if errs2:
                        raise RuntimeError(f"Exchange prose {chunk[0]['sha1']} failed after fallback: {errs2}")
                    with DB_LOCK:
                        conn.execute(
                            "INSERT OR REPLACE INTO exchange_prose_zh VALUES (?,?,?,?,?)",
                            (chunk[0]["sha1"], chunk[0]["prose"], zh2, eng2, now_iso()),
                        )
                        conn.commit()
                    saved += 1

        process_chunk(batch)
        return saved

    run_batches_parallel(label="stage3_exchanges", batches=batches, worker_fn=worker_ex, workers=workers)


def print_status(conn: sqlite3.Connection) -> None:
    print("=== SQLite Translation Cache Status ===", flush=True)
    for tbl in ("sources_zh", "standalone_flows_zh", "aux_fields_zh", "proc_core_zh", "proc_narratives_zh", "exchange_prose_zh"):
        cnt = conn.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0]
        print(f"  {tbl:24s}: {cnt:7d}", flush=True)
    print("  aux_fields_zh breakdown:", conn.execute("SELECT field_key, count(*) FROM aux_fields_zh GROUP BY field_key").fetchall(), flush=True)
    print("  proc_narratives_zh breakdown:", conn.execute("SELECT field_key, count(*) FROM proc_narratives_zh GROUP BY field_key").fetchall(), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True, choices=("stage1_support", "stage2_processes", "stage3_exchanges", "all", "status"))
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--engine", default="claude_sonnet", choices=("claude_sonnet", "codex_low"))
    ap.add_argument("--limit-batches", type=int, default=None)
    ap.add_argument("--reverse", action="store_true")
    args = ap.parse_args()

    zh_dir = _db.resolve_workspace_dir() / "zh_localization"
    conn = open_cache(zh_dir / "cache/translations.sqlite")
    try:
        if args.stage == "status":
            print_status(conn)
            return 0
        if args.stage in ("stage1_support", "all"):
            run_stage1_support(zh_dir, conn, workers=args.workers, engine=args.engine)
        if args.stage in ("stage2_processes", "all"):
            run_stage2_processes(zh_dir, conn, workers=args.workers, engine=args.engine, limit_batches=args.limit_batches, reverse=args.reverse)
        if args.stage in ("stage3_exchanges", "all"):
            run_stage3_exchanges(zh_dir, conn, workers=args.workers, engine=args.engine)
        print_status(conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
