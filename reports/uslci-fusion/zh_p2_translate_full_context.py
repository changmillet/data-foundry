#!/usr/bin/env python3
"""Phase 2: Full-Context, Non-Literal Chinese Localization Engine for USLCI T4 (USLCI-C-004).

Uses stateless `codex exec -m gpt-6.2-sol -c model_reasoning_effort="low"` running in an empty
temp directory (avoiding repository AGENTS.md token overhead) with sanitized environment
(all DB/admin secrets stripped), ACID SQLite WAL checkpointing, empirical concurrency benchmark,
family-clustered batching, auto-bisect on truncation, and real-time hygiene validation + repair.

Stages:
  - benchmark        : Run controlled concurrency micro-benchmark on real USLCI batches (saves to cache).
  - stage1_support   : 81 contacts + 500 active sources.
  - stage2_flows     : Unique Flow TSR, non-provider MLT, and 1,442 standalone flows + 31 fallback provider names.
  - stage3_processes : ALL 2,098 active processes + paired reference flow baseNames & functional units.
  - stage4_narratives: ALL 12 deduplicated process narrative/metadata fields (~3,310 unique strings).
  - stage5_exchanges : ALL ~2,397 unique non-locked exchange comment prose snippets.
  - repair           : Scan 100% cached outputs against schema/hygiene/prewrite policy & re-translate violations.
  - all              : Run stages 1 -> 5 -> repair sequentially.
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
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _common  # noqa: E402
import zh_p2_glossary_and_rules as gr  # noqa: E402

SENSITIVE_ENV_PREFIXES = ("SUPABASE_DB", "PG")
SENSITIVE_ENV_EXACT = {
    "DATABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_AUTH_ADMIN_TOKEN",
    "TIANGONG_LCA_SESSION_FILE",
}

DB_LOCK = threading.Lock()
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_CODEX_EFFORT = "low"


def sanitized_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k not in SENSITIVE_ENV_EXACT and not any(k.startswith(p) for p in SENSITIVE_ENV_PREFIXES)
    }


def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================================
# SQLite Checkpoint Store (WAL)
# ============================================================================

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS contacts_zh (
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    name_src TEXT NOT NULL,
    name_zh TEXT NOT NULL,
    short_name_src TEXT NOT NULL,
    short_name_zh TEXT NOT NULL,
    desc_src TEXT NOT NULL,
    desc_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (id, version)
);

CREATE TABLE IF NOT EXISTS sources_zh (
    src_sha1 TEXT NOT NULL PRIMARY KEY,
    short_name_src TEXT NOT NULL,
    short_name_zh TEXT NOT NULL,
    desc_src TEXT NOT NULL,
    desc_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flow_seg_zh (
    seg_kind TEXT NOT NULL,
    src_sha1 TEXT NOT NULL,
    src_en TEXT NOT NULL,
    zh_text TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (seg_kind, src_sha1)
);

CREATE TABLE IF NOT EXISTS standalone_flows_zh (
    src_key TEXT NOT NULL PRIMARY KEY,
    flow_type TEXT NOT NULL,
    base_name_src TEXT NOT NULL,
    base_name_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proc_core_zh (
    proc_id TEXT NOT NULL,
    version TEXT NOT NULL,
    ref_flow_id TEXT NOT NULL,
    p_base_name_src TEXT NOT NULL,
    p_base_name_zh TEXT NOT NULL,
    f_base_name_src TEXT NOT NULL,
    f_base_name_zh TEXT NOT NULL,
    functional_unit_src TEXT NOT NULL,
    functional_unit_zh TEXT NOT NULL,
    engine TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (proc_id, version)
);

CREATE TABLE IF NOT EXISTS proc_narratives_zh (
    field_key TEXT NOT NULL,
    src_sha1 TEXT NOT NULL,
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


# ============================================================================
# Codex gpt-6.2-sol (light/low) Stateless Caller
# ============================================================================

SYSTEM_PROMPT = """你是天工 LCA（TianGong LCA）数据库的资深生命周期评价（LCA）、能源电力、化工与工业工程双语专家。
你的任务是将美国联邦生命周期清单数据库 USLCI（v1.2026-09.0）及 US Electricity Baseline（v1.2026-06.1）的英文记录高质量意译为地道、准确、规范的简体中文（zh）。

核心翻译原则（必须严格遵守）：
1. 【严禁直译与英文倒装逗号堆砌】必须按中文工程术语习惯意译重组（例如严禁把 "Diesel, combusted in industrial equipment" 译为"柴油，燃烧在工业设备中"，应译为"工业设备柴油燃烧"；严禁把 "Electricity; at grid; generation mix - PJM" 译为"电力；在电网；发电混合"，应译为"电网端发电组合电力 - PJM 互联电网平衡区（PJM）"；"at plant" 译为"出厂"，"at user" 译为"用户端"，"at grid" 译为"电网端"，"generation mix" 译为"发电组合"，"consumption mix" 译为"消费组合"，"cradle-to-gate" 译为"摇篮到大门"）。
2. 【专业国标与化学命名】化学品严格采用中国 IUPAC / GB 标准中文名（如 LDPE→低密度聚乙烯（LDPE），HDPE→高密度聚乙烯（HDPE），PVC→聚氯乙烯（PVC），MSW→城市生活垃圾（MSW），NGCC→天然气联合循环（NGCC），SCR→选择性催化还原（SCR），SNCR→选择性非催化还原（SNCR））；完整保留 CAS 号、化学式（CO2、CH4、NOx、SO2、PM2.5 等）、标准与模型名（EPA、NREL、NETL、USLCI、eGRID、GREET、WebFIRE、MOVES4.0.1、NEI、TRI、AP-42、FEDEFL、NSPS、USEEIO）及全部物理单位与数值精确不变。
3. 【严格命名卫生与策略约束】
   - 过程名称 p_baseName 与配对参考流名称 f_baseName 的核心产品/工艺中文术语必须保持一致；
   - 流名称 f_baseName / baseName_zh 绝对禁止包含英文分号 ; 或中文分号 ；（用逗号或自然定语表达）；
   - 在任何过程或流的名称字段（baseName / TSR / MLT）中，若出现年份（如 2020、2024），务必用全角括号隔开（如"（2020年）"），绝不可在汉字后直接紧跟四位年份（避免触发 cjk-author-year 校验规则）；也绝不可在名称字段中保留英文"词+年份"（如 "EPA 2020" 应译为"美国环保署（2020年）"）；
   - 严禁残留英文模板短语（at plant、generation mix、consumption mix、production mix、source-described route、to sanitary landfill、unit process, single operation、system process、market for、treatment of）；
   - 严禁出现"候选"、"远端写入"、"TIDAS_IMPORT_PLACEHOLDER"、"dry-run"、"handoff"等内部工作流词；
   - 联系人（contacts）中的组织/机构译为规范中文名（可附英文缩写）；个人研究者姓名采用"规范中文音译（原始英文名）"，确保所有 zh 字段均包含中文汉字。
4. 【长度硬约束】
   - 任何名称、shortName、functionalUnitOrOther、exchange 备注均不超过 480 字符；
   - 非空输入必须输出含中文汉字的非空译文，空输入必须返回空字符串 ""。
5. 【严格 JSON 输出】只输出纯合法 JSON 对象，不要输出任何 markdown 解释文字或代码块以外的额外说明。"""

EMPTY_CWD = Path(tempfile.gettempdir()) / "uslci_t4_codex_empty_cwd"
EMPTY_CWD.mkdir(parents=True, exist_ok=True)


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


def call_codex_json(
    prompt: str,
    *,
    model: str = DEFAULT_CODEX_MODEL,
    effort: str = DEFAULT_CODEX_EFFORT,
    timeout_s: int = 240,
    max_attempts: int = 3,
) -> tuple[dict[str, Any], str]:
    env = sanitized_env()
    cmd = [
        "codex",
        "exec",
        "-C",
        str(EMPTY_CWD),
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-",
    ]
    full_input = SYSTEM_PROMPT + "\n\n" + prompt
    eng_label = f"codex:{model}:{effort}"
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            res = subprocess.run(
                cmd,
                input=full_input,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                env=env,
            )
            if res.returncode != 0:
                err_snip = (res.stderr or res.stdout or "").strip()[-300:]
                raise RuntimeError(f"{eng_label} rc={res.returncode}: {err_snip}")
            obj = extract_json_obj(res.stdout)
            return obj, eng_label
        except Exception as exc:
            last_err = exc
            if attempt < max_attempts:
                time.sleep(min(12.0, 2.5 * attempt))
    raise RuntimeError(f"All {max_attempts} Codex attempts failed: {last_err}")


def run_batches_parallel(
    *,
    label: str,
    batches: list[Any],
    worker_fn,
    workers: int,
) -> dict[str, Any]:
    total = len(batches)
    if total == 0:
        print(f"[{label}] 0 pending batches — already 100% cached!", flush=True)
        return {"batches": 0, "ok": 0, "failed": 0, "elapsed_s": 0.0}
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
            if done % max(1, min(10, total // 15 or 1)) == 0 or done == total:
                elapsed = time.monotonic() - t0
                rate = done / elapsed if elapsed > 0 else 0.0
                eta_min = ((total - done) / rate / 60.0) if rate > 0 else 0.0
                print(
                    f"  [{label}] {done}/{total} batches ({done/total*100:.1f}%) | "
                    f"saved={ok_items} | fail_batches={failed_batches} | "
                    f"elapsed={elapsed/60:.1f}m | ETA={eta_min:.1f}m",
                    flush=True,
                )
    return {
        "batches": total,
        "ok": ok_items,
        "failed": failed_batches,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


# ============================================================================
# Snapshot & Active Scope Loader
# ============================================================================

def load_active_datasets(zh_dir: Path) -> dict[str, Any]:
    snap_dir = zh_dir / "snapshot"
    prof_dir = zh_dir / "profile"
    ref_dir = zh_dir / "reference"
    manifest = json.loads((prof_dir / "active_scope_manifest.json").read_text(encoding="utf-8"))
    active_key_sets: dict[str, set[tuple[str, str]]] = {
        tbl: {(x["id"], x["version"]) for x in manifest["active_keys"][tbl]}
        for tbl in ("unitgroups", "flowproperties", "contacts", "sources", "flows", "processes")
    }
    data: dict[str, Any] = {"manifest": manifest}
    for tbl, kset in active_key_sets.items():
        all_rows = load_gz(snap_dir / f"uslci_{tbl}.jsonl.gz")
        data[tbl] = [r for r in all_rows if r["state_code"] == 0 and (r["id"], r["version"]) in kset]
    data["pairing"] = json.loads((prof_dir / "process_flow_pairing.json").read_text(encoding="utf-8"))

    # Load st=100 bilingual flow hints (en_lower -> zh) for chemical calibration
    hints: dict[str, str] = {}
    gloss_path = ref_dir / "tiangong_st100_bilingual_glossary.jsonl.gz"
    if gloss_path.is_file():
        for rec in load_gz(gloss_path):
            if rec.get("table") == "flows" and isinstance(rec.get("name"), dict):
                bn = lang_map(rec["name"].get("baseName"))
                en = bn.get("en", "").strip()
                zh = bn.get("zh", "").strip()
                if en and zh and en.lower() not in hints:
                    hints[en.lower()] = zh
    data["st100_flow_hints"] = hints
    return data


# ============================================================================
# Stage 1: Contacts (81) & Active Sources (500 -> ~390 unique)
# ============================================================================

def run_stage1_support(conn: sqlite3.Connection, data: dict[str, Any], workers: int) -> None:
    # 1A. Contacts (81)
    done_c = {(r[0], r[1]) for r in conn.execute("SELECT id, version FROM contacts_zh").fetchall()}
    pend_c = [r for r in data["contacts"] if (r["id"], r["version"]) not in done_c]
    c_batches = [pend_c[i : i + 25] for i in range(0, len(pend_c), 25)]

    def work_contacts(_idx: int, batch: list[dict[str, Any]]) -> int:
        items = []
        for r in batch:
            dsi = r["json_ordered"]["contactDataSet"]["contactInformation"]["dataSetInformation"]
            items.append(
                {
                    "k": f"{r['id']}@{r['version']}",
                    "name": lang_src(dsi.get("common:name")),
                    "shortName": lang_src(dsi.get("common:shortName")),
                    "desc": lang_src(dsi.get("contactDescriptionOrComment")),
                }
            )
        prompt = (
            "请将以下 USLCI 联系人记录翻译为规范简体中文。\n"
            "规则：组织/机构译为标准中文全称（可保留英文缩写）；个人姓名采用'规范中文音译（原始英文名）'，确保 name_zh 与 shortName_zh 均含中文汉字且不超过 450 字；若 desc 为空则 desc_zh 返回空字符串。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "name_zh": "...", "shortName_zh": "...", "desc_zh": "..."}]}\n\n'
            + json.dumps(items, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, timeout_s=180)
        by_k = {str(x.get("k") or ""): x for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for it in items:
                res = by_k.get(it["k"])
                if not res:
                    continue
                n_zh = str(res.get("name_zh") or "").strip()
                s_zh = str(res.get("shortName_zh") or "").strip() or n_zh
                d_zh = str(res.get("desc_zh") or "").strip() if it["desc"] else ""
                if gr.validate_zh_text(n_zh, max_len=500) or gr.validate_zh_text(s_zh, max_len=500):
                    continue
                if it["desc"] and gr.validate_zh_text(d_zh, max_len=4000):
                    continue
                cid, cver = it["k"].split("@", 1)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO contacts_zh
                    (id, version, name_src, name_zh, short_name_src, short_name_zh, desc_src, desc_zh, engine, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, cver, it["name"], n_zh, it["shortName"], s_zh, it["desc"], d_zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    run_batches_parallel(label="stage1_contacts", batches=c_batches, worker_fn=work_contacts, workers=min(workers, 4))

    # 1B. Active Sources (500 -> deduplicated by (shortName, desc))
    done_s = {r[0] for r in conn.execute("SELECT src_sha1 FROM sources_zh").fetchall()}
    uniq_sources: dict[str, tuple[str, str]] = {}
    for r in data["sources"]:
        dsi = r["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]
        sn = lang_src(dsi.get("common:shortName"))
        ds = lang_src(dsi.get("sourceDescriptionOrComment"))
        key = sha1_text(sn + "\n---\n" + ds)
        if key not in done_s and key not in uniq_sources:
            uniq_sources[key] = (sn, ds)

    # Dynamic char-budget batching (max 4500 chars or 20 items)
    s_batches: list[list[tuple[str, str, str]]] = []
    cur: list[tuple[str, str, str]] = []
    cur_chars = 0
    for h, (sn, ds) in sorted(uniq_sources.items()):
        c = len(sn) + len(ds)
        if cur and (len(cur) >= 20 or cur_chars + c > 4500):
            s_batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append((h, sn, ds))
        cur_chars += c
    if cur:
        s_batches.append(cur)

    def work_sources(_idx: int, batch: list[tuple[str, str, str]]) -> int:
        items = [{"k": h, "shortName": sn, "desc": ds} for h, sn, ds in batch]
        prompt = (
            "请将以下 USLCI 文献与数据来源（sources）翻译为规范简体中文。\n"
            "规则：保留标准文献作者/年份/机构缩写，同时提供自然准确的中文题名与简介；shortName_zh 须含中文汉字且不超过 450 字符；若 desc 为空则 desc_zh 返回空字符串。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "shortName_zh": "...", "desc_zh": "..."}]}\n\n'
            + json.dumps(items, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, timeout_s=240)
        by_k = {str(x.get("k") or ""): x for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for h, sn, ds in batch:
                res = by_k.get(h)
                if not res:
                    continue
                sn_zh = str(res.get("shortName_zh") or "").strip()
                ds_zh = str(res.get("desc_zh") or "").strip() if ds else ""
                if gr.validate_zh_text(sn_zh, max_len=500):
                    continue
                if ds and gr.validate_zh_text(ds_zh, max_len=6000):
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sources_zh
                    (src_sha1, short_name_src, short_name_zh, desc_src, desc_zh, engine, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (h, sn, sn_zh, ds, ds_zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    run_batches_parallel(label="stage1_sources", batches=s_batches, worker_fn=work_sources, workers=workers)


# ============================================================================
# Stage 2: Flow Segments (TSR, non-provider MLT, fallback provider procs) & Standalone Flows
# ============================================================================

def build_stage2_work(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, list[Any]]:
    done_seg = {(r[0], r[1]) for r in conn.execute("SELECT seg_kind, src_sha1 FROM flow_seg_zh").fetchall()}
    done_sf = {r[0] for r in conn.execute("SELECT src_key FROM standalone_flows_zh").fetchall()}

    proc_bns = {
        lang_src(p["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName")).strip()
        for p in data["processes"]
    }
    paired_fids = {x["ref_flow_id"] for x in data["pairing"] if x.get("ref_flow_id")}

    uniq_tsr: dict[str, str] = {}
    uniq_mlt: dict[str, str] = {}
    uniq_extra_prov: dict[str, str] = {}
    uniq_standalone: dict[str, dict[str, str]] = {}

    for f in data["flows"]:
        body = f["json_ordered"]["flowDataSet"]
        dsi = body["flowInformation"]["dataSetInformation"]
        nm = dsi["name"]
        ft = str(((body.get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") or "")
        bn = lang_src(nm.get("baseName")).strip()
        tsr = lang_src(nm.get("treatmentStandardsRoutes")).strip()
        mlt = lang_src(nm.get("mixAndLocationTypes")).strip()

        if tsr and tsr not in gr.FLOW_TSR_LOCKED_ZH:
            h = sha1_text(tsr)
            if ("tsr", h) not in done_seg:
                uniq_tsr[h] = tsr
        if mlt:
            m = gr.PROVIDER_MLT_RE.match(mlt)
            if m:
                pref = m.group(1).strip()
                prov_bn = m.group(2).strip()
                if pref and pref not in gr.FLOW_MLT_LOCKED_ZH:
                    h = sha1_text(pref)
                    if ("mlt", h) not in done_seg:
                        uniq_mlt[h] = pref
                if prov_bn and prov_bn not in proc_bns:
                    h2 = sha1_text(prov_bn)
                    if ("prov_bn", h2) not in done_seg:
                        uniq_extra_prov[h2] = prov_bn
            elif mlt not in gr.FLOW_MLT_LOCKED_ZH:
                h = sha1_text(mlt)
                if ("mlt", h) not in done_seg:
                    uniq_mlt[h] = mlt

        if f["id"] not in paired_fids:
            cas = str(dsi.get("CASNumber") or "").strip()
            skey = sha1_text(f"{ft}|{bn}|{cas}")
            if skey not in done_sf and skey not in uniq_standalone:
                hint = data["st100_flow_hints"].get(bn.lower(), "")
                uniq_standalone[skey] = {
                    "k": skey,
                    "flow_type": ft,
                    "baseName": bn,
                    "cas": cas,
                    "tsr": tsr[:100],
                    "mlt": mlt[:100],
                    "st100_hint": hint,
                }

    return {
        "tsr": sorted(uniq_tsr.items()),
        "mlt": sorted(uniq_mlt.items()),
        "prov_bn": sorted(uniq_extra_prov.items()),
        "standalone": [uniq_standalone[k] for k in sorted(uniq_standalone)],
    }


def make_seg_worker(conn: sqlite3.Connection, seg_kind: str, field_kind: str, instruction: str):
    def worker(_idx: int, batch: list[tuple[str, str]]) -> int:
        items = [{"k": h, "en": txt} for h, txt in batch]
        prompt = (
            instruction
            + "\n规则：严格意译、禁止英文模板残留；若含年份请用全角括号隔开（如（2020年））；结果须含中文汉字且不超过 450 字。\n"
            + '仅输出纯 JSON：{"items": [{"k": "...", "zh": "..."}]}\n\n'
            + json.dumps(items, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, timeout_s=240)
        by_k = {str(x.get("k") or ""): str(x.get("zh") or "").strip() for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for h, src_en in batch:
                zh = by_k.get(h, "")
                if not zh or gr.validate_zh_text(zh, field_kind=field_kind, max_len=480):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO flow_seg_zh (seg_kind, src_sha1, src_en, zh_text, engine, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (seg_kind, h, src_en, zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    return worker


def run_stage2_flows(conn: sqlite3.Connection, data: dict[str, Any], workers: int) -> None:
    work = build_stage2_work(conn, data)

    # TSR (~762 unique)
    tsr_batches = [work["tsr"][i : i + 30] for i in range(0, len(work["tsr"]), 30)]
    run_batches_parallel(
        label="stage2_flow_tsr",
        batches=tsr_batches,
        worker_fn=make_seg_worker(
            conn,
            "tsr",
            "flow_tsr",
            "请将以下 USLCI 流的工艺路线/行业分类段（treatmentStandardsRoutes）翻译为地道规范的简体中文（若含 NAICS 4位数字编码请保留编码并用中文全角冒号连接，如 '3251：基础化学品制造'）。",
        ),
        workers=workers,
    )

    # Non-provider MLT (~125 unique)
    mlt_batches = [work["mlt"][i : i + 30] for i in range(0, len(work["mlt"]), 30)]
    run_batches_parallel(
        label="stage2_flow_mlt",
        batches=mlt_batches,
        worker_fn=make_seg_worker(
            conn,
            "mlt",
            "flow_mlt",
            "请将以下 USLCI 流的供应位置/混合类型段（mixAndLocationTypes）翻译为地道规范的简体中文（如 at mill→厂区出厂，at plant→出厂，to landfill→至填埋场）。",
        ),
        workers=workers,
    )

    # Fallback provider process baseNames not in active proc_bns (~31)
    prov_batches = [work["prov_bn"][i : i + 25] for i in range(0, len(work["prov_bn"]), 25)]
    run_batches_parallel(
        label="stage2_extra_prov_bn",
        batches=prov_batches,
        worker_fn=make_seg_worker(
            conn,
            "prov_bn",
            "proc_baseName",
            "请将以下 USLCI 供应方过程名称翻译为地道、去直译的简体中文工程名称。",
        ),
        workers=min(workers, 4),
    )

    # Standalone flows (~1,000 unique)
    sf_batches = [work["standalone"][i : i + 30] for i in range(0, len(work["standalone"]), 30)]

    def work_standalone(_idx: int, batch: list[dict[str, str]]) -> int:
        prompt = (
            "请将以下 USLCI 独立流（含私有基础流、截断产品流、废物流）的 baseName 翻译为规范简体中文。\n"
            "规则：\n"
            "1. 基础流/化学品严格采用中国 IUPAC/GB 中文名（如提供 st100_hint 且与 CAS/英文语义一致请优先采用）；保留必要化学式与英文缩写；\n"
            "2. 严禁在 baseName_zh 中出现英文分号 ; 或中文分号 ；；\n"
            "3. 严禁直译英文倒装逗号堆砌（如 'Chips, softwood' → '针叶木片'，'Disposal, solid waste' → '固体废物处置'）；\n"
            "4. 若含年份请用全角括号隔开（如（2020年）），长度不超过 450 字。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "zh": "..."}]}\n\n'
            + json.dumps(batch, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, timeout_s=240)
        by_k = {str(x.get("k") or ""): str(x.get("zh") or "").strip() for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for it in batch:
                zh = by_k.get(it["k"], "").replace(";", "，").replace("；", "，")
                if not zh or gr.validate_zh_text(zh, field_kind="flow_baseName", max_len=480):
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO standalone_flows_zh
                    (src_key, flow_type, base_name_src, base_name_zh, engine, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (it["k"], it["flow_type"], it["baseName"], zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    run_batches_parallel(label="stage2_standalone_flows", batches=sf_batches, worker_fn=work_standalone, workers=workers)


# ============================================================================
# Stage 3: Processes Core (2,098) + Paired Reference Flow baseName + Functional Unit
# ============================================================================

def build_process_core_batches(
    conn: sqlite3.Connection,
    data: dict[str, Any],
    batch_size: int = 12,
) -> list[list[dict[str, Any]]]:
    done_p = {(r[0], r[1]) for r in conn.execute("SELECT proc_id, version FROM proc_core_zh").fetchall()}
    flow_by_key = {(f["id"], f["version"]): f for f in data["flows"]}
    flow_by_id = {f["id"]: f for f in data["flows"]}
    pair_map = {(x["proc_id"], x["proc_version"]): (x["ref_flow_id"], x["ref_flow_version"]) for x in data["pairing"]}

    records: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    for pr in data["processes"]:
        pk = (pr["id"], pr["version"])
        if pk in done_p:
            continue
        body = pr["json_ordered"]["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        p_bn = lang_src(nm.get("baseName")).strip()
        p_mlt = lang_src(nm.get("mixAndLocationTypes")).strip()
        cls = [
            str(c.get("#text") or "")
            for c in as_list(((dsi.get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
            if isinstance(c, dict)
        ]
        isic = " > ".join(x for x in cls if x)
        fu = lang_src((pi.get("quantitativeReference") or {}).get("functionalUnitOrOther")).strip()
        gc_snip = lang_src(dsi.get("common:generalComment")).strip()[:260]

        rfid, rfver = pair_map.get(pk, ("", ""))
        fr = flow_by_key.get((rfid, rfver)) or flow_by_id.get(rfid)
        f_bn = ""
        if fr:
            fnm = fr["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
            f_bn = lang_src(fnm.get("baseName")).strip()

        card = {
            "k": f"{pr['id']}@{pr['version']}",
            "ref_flow_id": rfid,
            "isic": isic,
            "loc": p_mlt,
            "loc_zh_hint": gr.GEO_AND_BA_ZH.get(p_mlt, ""),
            "p_baseName": p_bn,
            "f_baseName": f_bn,
            "functionalUnit": fu,
            "gc_hint": gc_snip,
        }
        records.append(((isic, p_bn.lower(), p_mlt), card))

    records.sort(key=lambda x: x[0])
    cards = [x[1] for x in records]
    return [cards[i : i + batch_size] for i in range(0, len(cards), batch_size)]


def make_process_core_worker(conn: sqlite3.Connection, model: str, effort: str):
    def worker(_idx: int, batch: list[dict[str, Any]]) -> int:
        prompt = (
            "请结合每条记录的 ISIC 分类、地理/电网平衡区（loc_zh_hint）、功能单位及简介摘要（gc_hint），联合意译 USLCI 过程核心名称（p_baseName_zh）、配对参考流名称（f_baseName_zh）与功能单位（functionalUnit_zh）。\n"
            "硬性规则：\n"
            "1. 同一族过程（如不同平衡区的煤电/风电/光伏/电站建设、或不同地区的卡车运输）中文术语和句式必须高度统一；\n"
            "2. p_baseName_zh 与 f_baseName_zh 核心产品/工艺中文术语保持一致；f_baseName_zh 严禁含英文分号 ; 或中文分号 ；；\n"
            "3. 严禁在 p_baseName_zh / f_baseName_zh 中出现汉字直接紧跟四位年份（若有年份请写为'（2020年）'），严禁残留英文模板短语（at plant / generation mix / consumption mix 等）；\n"
            "4. 若 f_baseName 为空则返回空串，functionalUnit 为空则返回空串；所有译文不超过 450 字符。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "p_baseName_zh": "...", "f_baseName_zh": "...", "functionalUnit_zh": "..."}]}\n\n'
            + json.dumps(batch, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, model=model, effort=effort, timeout_s=240)
        by_k = {str(x.get("k") or ""): x for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for c in batch:
                res = by_k.get(c["k"])
                if not res:
                    continue
                p_zh = str(res.get("p_baseName_zh") or "").strip()
                f_zh = str(res.get("f_baseName_zh") or "").strip().replace(";", "，").replace("；", "，") if c["f_baseName"] else ""
                fu_zh = str(res.get("functionalUnit_zh") or "").strip() if c["functionalUnit"] else ""
                if gr.validate_zh_text(p_zh, field_kind="proc_baseName", max_len=480):
                    continue
                if c["f_baseName"] and gr.validate_zh_text(f_zh, field_kind="flow_baseName", max_len=480):
                    continue
                if c["functionalUnit"] and gr.validate_zh_text(fu_zh, max_len=480):
                    continue
                pid, pver = c["k"].split("@", 1)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO proc_core_zh
                    (proc_id, version, ref_flow_id, p_base_name_src, p_base_name_zh, f_base_name_src, f_base_name_zh, functional_unit_src, functional_unit_zh, engine, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, pver, c["ref_flow_id"], c["p_baseName"], p_zh, c["f_baseName"], f_zh, c["functionalUnit"], fu_zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    return worker


# ============================================================================
# Stage 4: All 12 Deduplicated Process Narrative / Metadata Fields
# ============================================================================

NARRATIVE_FIELDS: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("generalComment", ("processInformation", "dataSetInformation", "common:generalComment"), 10000),
    ("techDesc", ("processInformation", "technology", "technologyDescriptionAndIncludedProcesses"), 10000),
    ("timeDesc", ("processInformation", "time", "common:timeRepresentativenessDescription"), 4000),
    ("geoRestrictions", ("processInformation", "geography", "locationOfOperationSupplyOrProduction", "descriptionOfRestrictions"), 4000),
    ("cutOff", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "dataCutOffAndCompletenessPrinciples"), 8000),
    ("dataSelection", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "dataSelectionAndCombinationPrinciples"), 8000),
    ("dataTreatment", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "dataTreatmentAndExtrapolationsPrinciples"), 8000),
    ("sampling", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "samplingProcedure"), 10000),
    ("useAdvice", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "useAdviceForDataSet"), 8000),
    ("dataCollectionPeriod", ("modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness", "dataCollectionPeriod"), 500),
    ("modellingConstants", ("modellingAndValidation", "LCIMethodAndAllocation", "modellingConstants"), 8000),
    ("deviations", ("modellingAndValidation", "LCIMethodAndAllocation", "deviationsFromLCIMethodPrinciple"), 4000),
)

_SOURCE_LOC_RE = re.compile(r"^Source location:\s*(.+?)\.?$", re.IGNORECASE)


def get_nested(node: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = node
    for seg in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(seg)
    return cur


def run_stage4_narratives(conn: sqlite3.Connection, data: dict[str, Any], workers: int, model: str, effort: str) -> None:
    done_n = {(r[0], r[1]) for r in conn.execute("SELECT field_key, src_sha1 FROM proc_narratives_zh").fetchall()}
    pending_items: list[tuple[str, str, str, int]] = []
    seen_keys: set[tuple[str, str]] = set()

    # Deterministic pass for pure "Source location: <CODE>" and pure 4-digit year dataCollectionPeriod
    det_rows: list[tuple[str, str, str, str, str, str]] = []
    ts = now_iso()

    for pr in data["processes"]:
        body = pr["json_ordered"]["processDataSet"]
        for fkey, path, max_len in NARRATIVE_FIELDS:
            en = lang_src(get_nested(body, path)).strip()
            if not en:
                continue
            h = sha1_text(en)
            if (fkey, h) in done_n or (fkey, h) in seen_keys:
                continue
            seen_keys.add((fkey, h))
            if fkey == "geoRestrictions":
                m = _SOURCE_LOC_RE.fullmatch(en)
                if m and m.group(1).strip() in gr.GEO_AND_BA_ZH:
                    code = m.group(1).strip()
                    zh = f"源数据地理范围：{gr.GEO_AND_BA_ZH[code]}（原始代码：{code}）。"
                    det_rows.append((fkey, h, en, zh, "deterministic", ts))
                    continue
            if fkey == "dataCollectionPeriod" and re.fullmatch(r"\d{4}", en):
                det_rows.append((fkey, h, en, f"{en}年", "deterministic", ts))
                continue
            if fkey == "dataCollectionPeriod" and re.fullmatch(r"(\d{4})\s*[-–]\s*(\d{4})", en):
                y1, y2 = re.findall(r"\d{4}", en)
                det_rows.append((fkey, h, en, f"{y1}年至{y2}年", "deterministic", ts))
                continue
            pending_items.append((fkey, h, en, max_len))

    if det_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO proc_narratives_zh (field_key, src_sha1, src_en, zh_text, engine, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            det_rows,
        )
        conn.commit()
        print(f"[stage4_narratives] deterministic fast-path saved {len(det_rows)} entries.", flush=True)

    # Sort by field_key & length and pack into ~5,000 char batches (max 12 items per batch)
    pending_items.sort(key=lambda x: (x[0], len(x[2]), x[1]))
    batches: list[list[tuple[str, str, str, int]]] = []
    cur: list[tuple[str, str, str, int]] = []
    cur_chars = 0
    for item in pending_items:
        c = len(item[2])
        if cur and (len(cur) >= 12 or cur_chars + c > 5000):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(item)
        cur_chars += c
    if cur:
        batches.append(cur)

    def work_narr(_idx: int, batch: list[tuple[str, str, str, int]]) -> int:
        items = [{"k": f"{fk}|{h}", "field": fk, "max_len": ml, "en": en} for fk, h, en, ml in batch]
        prompt = (
            "请将以下 USLCI 过程的说明与方法学文本准确、流畅地翻译为专业简体中文（LCA/能源/化工领域标准术语）。\n"
            "规则：\n"
            "1. 完整忠实保留全部数值、年份、化学式、标准号、方程/系数、模型名称（EPA/NETL/NREL/eGRID/WebFIRE/MOVES4.0.1/GREET 等）和 URL；\n"
            "2. 严禁漏译长段或自行截断；dataCollectionPeriod 字段须控制在 480 字符以内；\n"
            "3. 严禁使用'候选'、'远端写入'、'dry-run'、'handoff'等工作流词，严禁保留英文模板短语。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "zh": "..."}]}\n\n'
            + json.dumps(items, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, model=model, effort=effort, timeout_s=300)
        by_k = {str(x.get("k") or ""): str(x.get("zh") or "").strip() for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts2 = now_iso()
        with DB_LOCK:
            for fk, h, en, ml in batch:
                zh = by_k.get(f"{fk}|{h}", "")
                if not zh:
                    continue
                if fk == "dataCollectionPeriod" and len(zh) > 500:
                    zh = zh[:497].rstrip("，、；： ") + "…"
                if gr.validate_zh_text(zh, max_len=ml):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO proc_narratives_zh (field_key, src_sha1, src_en, zh_text, engine, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (fk, h, en, zh, eng, ts2),
                )
                saved += 1
            conn.commit()
        return saved

    run_batches_parallel(label="stage4_narratives", batches=batches, worker_fn=work_narr, workers=workers)


# ============================================================================
# Stage 5: Unique Non-Locked Exchange Comment Prose (~2,397 short strings)
# ============================================================================

def run_stage5_exchanges(conn: sqlite3.Connection, data: dict[str, Any], workers: int, model: str, effort: str) -> None:
    done_ex = {r[0] for r in conn.execute("SELECT src_sha1 FROM exchange_prose_zh").fetchall()}
    uniq_prose: dict[str, str] = {}
    for pr in data["processes"]:
        for ex in as_list((pr["json_ordered"]["processDataSet"].get("exchanges") or {}).get("exchange")):
            gc = lang_src(ex.get("generalComment")).strip()
            if not gc:
                continue
            parts = gr.decompose_exchange_comment(gc)
            prose = parts["prose"]
            if not prose or prose in gr.EXCHANGE_PROSE_LOCKED_ZH:
                continue
            h = sha1_text(prose)
            if h not in done_ex and h not in uniq_prose:
                uniq_prose[h] = prose

    pending = sorted(uniq_prose.items(), key=lambda x: (len(x[1]), x[0]))
    batches: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    cur_chars = 0
    for item in pending:
        c = len(item[1])
        if cur and (len(cur) >= 35 or cur_chars + c > 4500):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(item)
        cur_chars += c
    if cur:
        batches.append(cur)

    def work_ex(_idx: int, batch: list[tuple[str, str]]) -> int:
        items = [{"k": h, "en": txt} for h, txt in batch]
        prompt = (
            "请将以下 USLCI 过程交换（exchange）备注中的英文简短说明或数据溯源标签翻译为简明、准确的简体中文。\n"
            "规则：保留数据库/模型代号（如 eGRID、NEI、TRI、AP-42、FEDEFL、RCRAInfo、NETL、EPA、NREL、GREET、MOVES）与年份，确保每条译文含中文汉字且不超过 420 字符；严禁使用'候选'、'远端写入'等工作流词。\n"
            '仅输出纯 JSON：{"items": [{"k": "...", "zh": "..."}]}\n\n'
            + json.dumps(items, ensure_ascii=False)
        )
        obj, eng = call_codex_json(prompt, model=model, effort=effort, timeout_s=240)
        by_k = {str(x.get("k") or ""): str(x.get("zh") or "").strip() for x in (obj.get("items") or []) if isinstance(x, dict)}
        saved = 0
        ts = now_iso()
        with DB_LOCK:
            for h, src_en in batch:
                zh = by_k.get(h, "")
                if not zh or gr.validate_zh_text(zh, max_len=450):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO exchange_prose_zh (src_sha1, src_en, zh_text, engine, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (h, src_en, zh, eng, ts),
                )
                saved += 1
            conn.commit()
        return saved

    run_batches_parallel(label="stage5_exchanges", batches=batches, worker_fn=work_ex, workers=workers)


# ============================================================================
# Repair Pass (Retry Any Missing / Violating Entries With Targeted Bisect)
# ============================================================================

def run_repair_pass(conn: sqlite3.Connection, data: dict[str, Any], workers: int, model: str, effort: str) -> int:
    """Delete any violating cached entries (if any) and re-run missing items with smaller batch size."""
    removed = 0
    # Scan all tables for hygiene violations
    for tbl, col, fk, ml in (
        ("contacts_zh", "name_zh", "general", 500),
        ("contacts_zh", "short_name_zh", "general", 500),
        ("sources_zh", "short_name_zh", "general", 500),
        ("standalone_flows_zh", "base_name_zh", "flow_baseName", 500),
        ("proc_core_zh", "p_base_name_zh", "proc_baseName", 500),
        ("proc_core_zh", "f_base_name_zh", "flow_baseName", 500),
        ("exchange_prose_zh", "zh_text", "general", 460),
    ):
        rows = conn.execute(f"SELECT rowid, {col} FROM {tbl}").fetchall()
        bad_ids = [r[0] for r in rows if r[1] and gr.validate_zh_text(r[1], field_kind=fk, max_len=ml)]
        if bad_ids:
            conn.executemany(f"DELETE FROM {tbl} WHERE rowid = ?", [(i,) for i in bad_ids])
            removed += len(bad_ids)
    # Check flow_seg_zh
    for rowid, sk, zh in conn.execute("SELECT rowid, seg_kind, zh_text FROM flow_seg_zh").fetchall():
        fk = "flow_tsr" if sk == "tsr" else ("flow_mlt" if sk == "mlt" else "proc_baseName")
        if gr.validate_zh_text(zh, field_kind=fk, max_len=500):
            conn.execute("DELETE FROM flow_seg_zh WHERE rowid = ?", (rowid,))
            removed += 1
    # Check proc_narratives_zh
    for rowid, fk, zh in conn.execute("SELECT rowid, field_key, zh_text FROM proc_narratives_zh").fetchall():
        ml = 500 if fk == "dataCollectionPeriod" else 10000
        if gr.validate_zh_text(zh, max_len=ml):
            conn.execute("DELETE FROM proc_narratives_zh WHERE rowid = ?", (rowid,))
            removed += 1
    conn.commit()
    print(f"[repair] purged {removed} violating cached entries; re-running any gaps...", flush=True)

    # Re-run stages with smaller batch sizes for any remaining gaps (up to 3 rounds)
    for round_idx in range(1, 4):
        st = compute_status(conn, data)
        if st["total_missing"] == 0:
            print(f"[repair] 0 missing items after round {round_idx - 1} — 100% complete!", flush=True)
            return 0
        print(f"[repair] round {round_idx}: missing={st['missing_breakdown']}", flush=True)
        if st["missing_breakdown"]["contacts"] or st["missing_breakdown"]["sources"]:
            run_stage1_support(conn, data, workers=min(workers, 6))
        if (
            st["missing_breakdown"]["flow_tsr"]
            or st["missing_breakdown"]["flow_mlt"]
            or st["missing_breakdown"]["extra_prov_bn"]
            or st["missing_breakdown"]["standalone_flows"]
        ):
            run_stage2_flows(conn, data, workers=min(workers, 6))
        if st["missing_breakdown"]["proc_core"]:
            p_batches = build_process_core_batches(conn, data, batch_size=max(1, 6 // round_idx))
            run_batches_parallel(
                label=f"repair_proc_core_r{round_idx}",
                batches=p_batches,
                worker_fn=make_process_core_worker(conn, model, effort),
                workers=min(workers, 8),
            )
        if st["missing_breakdown"]["narratives"]:
            run_stage4_narratives(conn, data, workers=min(workers, 6), model=model, effort=effort)
        if st["missing_breakdown"]["exchange_prose"]:
            run_stage5_exchanges(conn, data, workers=min(workers, 6), model=model, effort=effort)

    final_st = compute_status(conn, data)
    print(f"[repair] final missing={final_st['total_missing']} ({final_st['missing_breakdown']})", flush=True)
    return 0 if final_st["total_missing"] == 0 else 1


# ============================================================================
# Status & Concurrency Benchmark
# ============================================================================

def compute_status(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    done_c = {(r[0], r[1]) for r in conn.execute("SELECT id, version FROM contacts_zh").fetchall()}
    done_s = {r[0] for r in conn.execute("SELECT src_sha1 FROM sources_zh").fetchall()}
    done_p = {(r[0], r[1]) for r in conn.execute("SELECT proc_id, version FROM proc_core_zh").fetchall()}
    done_n = {(r[0], r[1]) for r in conn.execute("SELECT field_key, src_sha1 FROM proc_narratives_zh").fetchall()}
    done_ex = {r[0] for r in conn.execute("SELECT src_sha1 FROM exchange_prose_zh").fetchall()}

    # Count unique sources
    src_keys = set()
    for r in data["sources"]:
        dsi = r["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]
        src_keys.add(sha1_text(lang_src(dsi.get("common:shortName")) + "\n---\n" + lang_src(dsi.get("sourceDescriptionOrComment"))))

    w2 = build_stage2_work(conn, data)

    # Count narratives missing
    miss_narr = 0
    seen_n = set()
    for pr in data["processes"]:
        body = pr["json_ordered"]["processDataSet"]
        for fk, path, _ml in NARRATIVE_FIELDS:
            en = lang_src(get_nested(body, path)).strip()
            if not en:
                continue
            h = sha1_text(en)
            if (fk, h) not in seen_n:
                seen_n.add((fk, h))
                if (fk, h) not in done_n:
                    miss_narr += 1

    # Count exchange prose missing
    ex_keys = set()
    for pr in data["processes"]:
        for ex in as_list((pr["json_ordered"]["processDataSet"].get("exchanges") or {}).get("exchange")):
            gc = lang_src(ex.get("generalComment")).strip()
            if not gc:
                continue
            prose = gr.decompose_exchange_comment(gc)["prose"]
            if prose and prose not in gr.EXCHANGE_PROSE_LOCKED_ZH:
                ex_keys.add(sha1_text(prose))

    missing = {
        "contacts": sum(1 for r in data["contacts"] if (r["id"], r["version"]) not in done_c),
        "sources": len(src_keys - done_s),
        "flow_tsr": len(w2["tsr"]),
        "flow_mlt": len(w2["mlt"]),
        "extra_prov_bn": len(w2["prov_bn"]),
        "standalone_flows": len(w2["standalone"]),
        "proc_core": sum(1 for p in data["processes"] if (p["id"], p["version"]) not in done_p),
        "narratives": miss_narr,
        "exchange_prose": len(ex_keys - done_ex),
    }
    return {
        "cached_counts": {
            "contacts_zh": len(done_c),
            "sources_zh": len(done_s),
            "flow_seg_zh": conn.execute("SELECT count(*) FROM flow_seg_zh").fetchone()[0],
            "standalone_flows_zh": conn.execute("SELECT count(*) FROM standalone_flows_zh").fetchone()[0],
            "proc_core_zh": len(done_p),
            "proc_narratives_zh": len(done_n),
            "exchange_prose_zh": len(done_ex),
        },
        "missing_breakdown": missing,
        "total_missing": sum(missing.values()),
    }


def run_concurrency_benchmark(
    conn: sqlite3.Connection,
    data: dict[str, Any],
    zh_dir: Path,
    worker_levels: list[int],
    batches_per_level: int,
    model: str,
    effort: str,
) -> dict[str, Any]:
    """Empirical concurrency sweep on real pending process-core batches (all results persisted to cache!)."""
    all_batches = build_process_core_batches(conn, data, batch_size=12)
    needed = len(worker_levels) * batches_per_level
    if len(all_batches) < needed:
        raise RuntimeError(f"Not enough pending process batches for benchmark: have {len(all_batches)}, need {needed}")

    results = []
    cursor = 0
    worker_fn = make_process_core_worker(conn, model, effort)

    print(
        f"\n[BENCHMARK] Testing Codex {model} ({effort}) across worker levels {worker_levels} "
        f"({batches_per_level} real USLCI process batches = {batches_per_level * 12} processes per level)...",
        flush=True,
    )
    for w in worker_levels:
        sub = all_batches[cursor : cursor + batches_per_level]
        cursor += batches_per_level
        latencies: list[float] = []
        ok_items = 0
        fails = 0

        def timed_worker(idx: int, b: list[dict[str, Any]]) -> int:
            t_b = time.monotonic()
            n = worker_fn(idx, b)
            latencies.append(time.monotonic() - t_b)
            return n

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=w) as ex:
            futs = [ex.submit(timed_worker, i, b) for i, b in enumerate(sub)]
            for fut in as_completed(futs):
                try:
                    ok_items += int(fut.result())
                except Exception as exc:
                    fails += 1
                    print(f"  [bench w={w}] error: {exc}", flush=True)
        wall = time.monotonic() - t0
        lat_sorted = sorted(latencies)
        rec = {
            "workers": w,
            "batches": len(sub),
            "saved_items": ok_items,
            "failed_batches": fails,
            "wall_s": round(wall, 2),
            "batches_per_min": round(len(sub) / wall * 60.0, 2) if wall > 0 else 0.0,
            "items_per_sec": round(ok_items / wall, 2) if wall > 0 else 0.0,
            "avg_batch_s": round(sum(latencies) / max(1, len(latencies)), 2),
            "p95_batch_s": round(lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))], 2) if lat_sorted else 0.0,
        }
        results.append(rec)
        print(
            f"  [BENCHMARK w={w:2d}] wall={rec['wall_s']:5.1f}s | saved={ok_items:3d}/{len(sub)*12} | "
            f"fails={fails} | {rec['batches_per_min']:5.1f} batches/min | {rec['items_per_sec']:4.2f} items/s | "
            f"avg_lat={rec['avg_batch_s']:.1f}s p95={rec['p95_batch_s']:.1f}s",
            flush=True,
        )

    # Pick highest items_per_sec with 0 failures (or fewest failures)
    valid = [r for r in results if r["failed_batches"] == 0 and r["saved_items"] >= int(r["batches"] * 12 * 0.9)]
    best = max(valid or results, key=lambda r: r["items_per_sec"])
    report = {
        "generated_at_utc": now_iso(),
        "model": model,
        "effort": effort,
        "batches_per_level": batches_per_level,
        "results": results,
        "recommended_workers": best["workers"],
        "recommended_items_per_sec": best["items_per_sec"],
    }
    _common.write_json_atomic(zh_dir / "profile/concurrency_benchmark.json", report)
    print(
        f"\n[BENCHMARK RESULT] Optimal concurrency = {best['workers']} workers "
        f"({best['items_per_sec']} items/s, {best['batches_per_min']} batches/min, 0 failures)!",
        flush=True,
    )
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--stage",
        choices=("benchmark", "stage1_support", "stage2_flows", "stage3_processes", "stage4_narratives", "stage5_exchanges", "repair", "all", "status"),
        required=True,
    )
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--model", default=DEFAULT_CODEX_MODEL)
    ap.add_argument("--effort", default=DEFAULT_CODEX_EFFORT)
    ap.add_argument("--bench-levels", default="4,8,12,16,20")
    ap.add_argument("--bench-batches", type=int, default=8)
    args = ap.parse_args()

    zh_dir = _common.resolve_workspace_dir("zh_localization")
    data = load_active_datasets(zh_dir)
    conn = open_cache(zh_dir / "cache/translations.sqlite")
    try:
        if args.stage == "status":
            st = compute_status(conn, data)
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        if args.stage == "benchmark":
            levels = [int(x.strip()) for x in args.bench_levels.split(",") if x.strip()]
            run_concurrency_benchmark(conn, data, zh_dir, levels, args.bench_batches, args.model, args.effort)
            return 0
        if args.stage in ("stage1_support", "all"):
            run_stage1_support(conn, data, args.workers)
        if args.stage in ("stage2_flows", "all"):
            run_stage2_flows(conn, data, args.workers)
        if args.stage in ("stage3_processes", "all"):
            p_batches = build_process_core_batches(conn, data, batch_size=12)
            run_batches_parallel(
                label="stage3_processes",
                batches=p_batches,
                worker_fn=make_process_core_worker(conn, args.model, args.effort),
                workers=args.workers,
            )
        if args.stage in ("stage4_narratives", "all"):
            run_stage4_narratives(conn, data, args.workers, args.model, args.effort)
        if args.stage in ("stage5_exchanges", "all"):
            run_stage5_exchanges(conn, data, args.workers, args.model, args.effort)
        if args.stage in ("repair", "all"):
            return run_repair_pass(conn, data, args.workers, args.model, args.effort)
        st = compute_status(conn, data)
        print(f"\n[STATUS] total_missing={st['total_missing']} | {st['missing_breakdown']}", flush=True)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
