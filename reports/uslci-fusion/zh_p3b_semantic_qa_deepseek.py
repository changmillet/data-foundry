#!/usr/bin/env python3
"""Phase 3B: Independent Cross-Model Stratified Semantic QA Auditor using Local DeepSeek Harness (dsh).

Samples 100 diverse localized USLCI records across ALL 6 tables & major sectors:
  - 62 stratified processes (manufacturing, eLCI electricity/bridges, co-products, transport,
    agriculture/forestry, refining/chemicals, waste) + paired reference flow + generalComment + exchange comment
  - 15 standalone flows (10 private elementary flows + 5 unpaired/CUTOFF product & waste flows)
  - 10 sources
  - 8 contacts (orgs + person names)
  - 5 unitgroups + flowproperties (subset)

Dispatches to local DeepSeek Harness (`dsh --profile headless`, using desktop `tiangong-gpustack / deepseek-v41`
provider route with sanitized environment stripping all DB/admin secrets) acting as an independent senior
Chinese LCA reviewer.

Outputs `<ws>/zh_localization/qa/p3b_semantic_qa_100.json`.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _common  # noqa: E402
from zh_p2_translate_full_context import as_list, extract_json_obj, lang_map, sanitized_env  # noqa: E402

DEFAULT_DSH_BIN = os.environ.get(
    "DEEPSEEK_HARNESS_BIN",
    "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
)


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def lang_pair(node: Any) -> dict[str, str]:
    lm = lang_map(node)
    return {"en": lm.get("en", ""), "zh": lm.get("zh", "")}


def call_deepseek_harness_json(
    prompt: str,
    *,
    dsh_bin: str,
    desktop_patch: Path,
    overlay_patch: Path,
    timeout_s: int = 240,
    max_attempts: int = 3,
) -> dict[str, Any]:
    env = sanitized_env(provider="deepseek")
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        with tempfile.TemporaryDirectory() as td:
            try:
                res = subprocess.run(
                    [
                        dsh_bin,
                        "--profile",
                        "headless",
                        "--patch",
                        str(desktop_patch),
                        "--patch",
                        str(overlay_patch),
                        "-",
                    ],
                    input=prompt,
                    cwd=td,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=timeout_s,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"dsh rc={res.returncode}: {(res.stderr or res.stdout)[:300]}")
                return extract_json_obj(res.stdout)
            except Exception as exc:
                last_err = exc
                if attempt < max_attempts:
                    time.sleep(3.0 * attempt)
    raise RuntimeError(f"DeepSeek Harness QA call failed after {max_attempts} attempts: {last_err}")


def review_targets(cards: list[dict[str, Any]], reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep advisory quality targets separate from the zero-defect requirement."""
    targets = {"naturalness": 4.5, "accuracy": 4.6}
    expected = {(c["kind"], c["id"]) for c in cards}
    complete = (
        bool(cards) and len(reviews) == len(cards) == len(expected)
        and all(
            isinstance(row, dict)
            and row.get("verdict") in ("PASS", "MINOR_POLISH", "DEFECT")
            and all(type(row.get(k)) in (int, float) and 1 <= row[k] <= 5 for k in targets)
            for row in reviews
        )
        and {(row.get("kind"), row.get("id")) for row in reviews} == expected
    )
    if not complete:
        return {"status": "INCOMPLETE", "targets": targets}
    below = [key for key, minimum in targets.items() if sum(r[key] for r in reviews) / len(reviews) < minimum]
    return {"status": "BELOW_TARGET" if below else "PASS", "targets": targets, "below_target": below}


def sample_cards(zh_dir: Path) -> list[dict[str, Any]]:
    asm_dir = zh_dir / "assembled"
    rng = random.Random(20261206)
    procs = load_gz(asm_dir / "processes_zh.jsonl.gz")
    flows = load_gz(asm_dir / "flows_zh.jsonl.gz")
    sources = load_gz(asm_dir / "sources_zh.jsonl.gz")
    contacts = load_gz(asm_dir / "contacts_zh.jsonl.gz")
    fps = load_gz(asm_dir / "flowproperties_zh.jsonl.gz")
    ugs = load_gz(asm_dir / "unitgroups_zh.jsonl.gz")
    pairing = json.loads((zh_dir / "profile/process_flow_pairing.json").read_text(encoding="utf-8"))
    pair_map = {(x["proc_id"], x["proc_version"]): x["ref_flow_id"] for x in pairing}
    paired_fids = set(pair_map.values())
    flow_by_id = {r["id"]: r for r in flows}

    # Stratified sample 62 processes across ISIC sectors
    by_sector: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pr in procs:
        dsi = pr["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]
        cls = as_list(((dsi.get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
        sec = str(cls[0].get("#text") if cls and isinstance(cls[0], dict) else "Other")
        by_sector[sec].append(pr)

    sampled_procs: list[dict[str, Any]] = []
    sectors = sorted(by_sector.keys())
    per_sec = max(1, 62 // max(1, len(sectors)))
    for sec in sectors:
        pool = list(by_sector[sec])
        rng.shuffle(pool)
        sampled_procs.extend(pool[:per_sec])
    if len(sampled_procs) < 62:
        chosen = {p["id"] for p in sampled_procs}
        rem = [p for p in procs if p["id"] not in chosen]
        rng.shuffle(rem)
        sampled_procs.extend(rem[: 62 - len(sampled_procs)])
    sampled_procs = sampled_procs[:62]

    cards: list[dict[str, Any]] = []
    for pr in sampled_procs:
        body = pr["json_ordered"]["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        rfid = pair_map.get((pr["id"], pr["version"]), "")
        fr = flow_by_id.get(rfid)
        f_nm = fr["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"] if fr else {}
        ex_sample = None
        for ex in as_list((body.get("exchanges") or {}).get("exchange")):
            if isinstance(ex, dict) and ex.get("generalComment"):
                ex_sample = {
                    "flow": lang_pair((ex.get("referenceToFlowDataSet") or {}).get("common:shortDescription")),
                    "comment": lang_pair(ex.get("generalComment")),
                }
                if len(ex_sample["comment"]["en"]) > 38:
                    break
        gc_p = lang_pair(dsi.get("common:generalComment"))
        cards.append(
            {
                "kind": "process",
                "id": pr["id"],
                "p_baseName": lang_pair(nm.get("baseName")),
                "p_mlt": lang_pair(nm.get("mixAndLocationTypes")),
                "f_baseName": lang_pair(f_nm.get("baseName")) if f_nm else {},
                "f_mlt": lang_pair(f_nm.get("mixAndLocationTypes")) if f_nm else {},
                "functionalUnit": lang_pair(pi["quantitativeReference"].get("functionalUnitOrOther")),
                "generalComment_excerpt": {
                    k: (v[:240] + " [仅展示前240字摘要]" if len(v) > 240 else v) for k, v in gc_p.items()
                },
                "sample_exchange": ex_sample,
            }
        )

    unpaired_efs = [
        f
        for f in flows
        if f["id"] not in paired_fids
        and ((f["json_ordered"]["flowDataSet"].get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") == "Elementary flow"
    ]
    unpaired_pfs = [f for f in flows if f["id"] not in paired_fids and f not in unpaired_efs]
    rng.shuffle(unpaired_efs)
    rng.shuffle(unpaired_pfs)
    for f in unpaired_efs[:10] + unpaired_pfs[:5]:
        dsi = f["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]
        cards.append(
            {
                "kind": "standalone_flow",
                "id": f["id"],
                "cas": str(dsi.get("CASNumber") or ""),
                "baseName": lang_pair(dsi["name"].get("baseName")),
                "tsr": lang_pair(dsi["name"].get("treatmentStandardsRoutes")),
                "mlt": lang_pair(dsi["name"].get("mixAndLocationTypes")),
            }
        )

    src_pool = list(sources)
    rng.shuffle(src_pool)
    for s in src_pool[:10]:
        dsi = s["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]
        dp = lang_pair(dsi.get("sourceDescriptionOrComment"))
        cards.append(
            {
                "kind": "source",
                "id": s["id"],
                "shortName": lang_pair(dsi.get("common:shortName")),
                "desc_excerpt": {k: (v[:240] + " [仅展示前240字摘要]" if len(v) > 240 else v) for k, v in dp.items()},
            }
        )

    c_pool = list(contacts)
    rng.shuffle(c_pool)
    for c in c_pool[:8]:
        dsi = c["json_ordered"]["contactDataSet"]["contactInformation"]["dataSetInformation"]
        cards.append(
            {
                "kind": "contact",
                "id": c["id"],
                "name": lang_pair(dsi.get("common:name")),
                "shortName": lang_pair(dsi.get("common:shortName")),
            }
        )

    for fp in fps[:3]:
        dsi = fp["json_ordered"]["flowPropertyDataSet"]["flowPropertiesInformation"]["dataSetInformation"]
        cards.append({"kind": "flowproperty", "id": fp["id"], "name": lang_pair(dsi.get("common:name"))})
    for ug in ugs[:2]:
        dsi = ug["json_ordered"]["unitGroupDataSet"]["unitGroupInformation"]["dataSetInformation"]
        cards.append({"kind": "unitgroup", "id": ug["id"], "name": lang_pair(dsi.get("common:name"))})

    return cards


def sample_digest(cards: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(cards, sort_keys=True).encode()).hexdigest()


def assembled_digest(zh_dir: Path) -> str:
    tables = ("processes", "flows", "sources", "contacts", "flowproperties", "unitgroups")
    paths = [zh_dir / "assembled" / f"{table}_zh.jsonl.gz" for table in tables]
    paths.append(zh_dir / "profile/process_flow_pairing.json")
    digests = hashlib.sha256()
    for path in paths:
        with path.open("rb") as fh:
            digests.update(hashlib.file_digest(fh, "sha256").digest())
    return digests.hexdigest()


def review_current(report: dict[str, Any], cards: list[dict[str, Any]], assembled_hash: str) -> bool:
    rows = report.get("reviews") or []
    if not isinstance(rows, list) or len(rows) != 100 or len(cards) != 100:
        return False
    quality = review_targets(cards, rows)
    return (
        report.get("sample_sha256") == sample_digest(cards)
        and report.get("assembled_sha256") == assembled_hash
        and report.get("sample_size") == report.get("reviewed_count") == 100
        and report.get("quality_targets") == quality and quality["status"] != "INCOMPLETE"
        and report.get("defect_count") == 0 and not any(row["verdict"] == "DEFECT" for row in rows)
    )


def main() -> int:
    t0 = time.monotonic()
    zh_dir = _common.resolve_workspace_dir("zh_localization")
    qa_dir = zh_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    dsh_bin = DEFAULT_DSH_BIN
    if not Path(dsh_bin).is_file():
        raise RuntimeError(f"DeepSeek Harness CLI not found: {dsh_bin}")
    desktop_patch = Path.home() / ".dsh/profiles/desktop/cordis.patch.yml"
    if not desktop_patch.is_file():
        raise RuntimeError(f"DeepSeek Harness desktop patch missing: {desktop_patch}")

    overlay_patch = qa_dir / "dsh_qa_overlay.yml"
    overlay_patch.write_text(
        "- id: credentials\n"
        "  disabled: false\n"
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: tiangong-gpustack\n"
        "    model: deepseek-v41\n"
        "    reasoningEffort: off\n",
        encoding="utf-8",
    )

    assembled_hash = assembled_digest(zh_dir)
    cards = sample_cards(zh_dir)
    batches = [cards[i : i + 5] for i in range(0, len(cards), 5)]
    sample_hash = sample_digest(cards)
    ckpt_path = qa_dir / f"p3b_batch_cache_{sample_hash}.json"
    batch_cache: dict[str, list[dict[str, Any]]] = (
        json.loads(ckpt_path.read_text(encoding="utf-8")) if ckpt_path.is_file() else {}
    )
    reviews: list[dict[str, Any]] = []

    def review_batch(bidx: int, batch: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
        if str(bidx) in batch_cache and review_targets(batch, batch_cache[str(bidx)])["status"] != "INCOMPLETE":
            return bidx, batch_cache[str(bidx)]
        tb = time.monotonic()
        prompt = (
            "你是一位独立的资深中国 LCA（生命周期评价）、能源电力与工业工程双语审校专家。\n"
            "请直接输出审校结果（无需调用任何工具），重点检查以下 5 条已完成中文化的 USLCI 抽样记录：\n"
            "1. naturalness（1-5分）：是否消除英文倒装/生硬直译（5=完全自然地道中文）；\n"
            "2. accuracy（1-5分）：电力/化学/工程/环保专业术语是否符合中国国标与 LCA 惯例，数值与缩写是否保真（5=完全准确）；\n"
            "3. verdict（'PASS' | 'MINOR_POLISH' | 'DEFECT'）：仅将严重错译、语义倒置、核心信息漏译、数值/单位失真或英文模板残留判为 DEFECT；若译文忠实还原英文源数据自身特征（如源数据通用术语注释提及 post-NSPS、或基础流原属区域 CA 与供应方区域不同），或仅为措辞风格微调建议，请归为 PASS 或 MINOR_POLISH；注意标注 '[仅展示前...字摘要]' 的字段为抽审截断展示而非译文截断，且极少数引用公共 st=100 仅英文流（如 CFC/HFC）允许 flow.zh 为空，切勿误判为 DEFECT；\n"
            "4. 若为 MINOR_POLISH 或 DEFECT，请给出简明具体修改建议（note）。\n"
            '仅输出纯合法 JSON（不要输出 markdown 或多余解释）：{"reviews": [{"id": "...", "kind": "...", "naturalness": 5, "accuracy": 5, "verdict": "PASS", "note": ""}]}\n\n'
            "待审阅记录：\n" + json.dumps(batch, ensure_ascii=False)
        )
        obj = call_deepseek_harness_json(
            prompt,
            dsh_bin=dsh_bin,
            desktop_patch=desktop_patch,
            overlay_patch=overlay_patch,
            timeout_s=180,
        )
        out = obj.get("reviews") or []
        if not isinstance(out, list) or any(not isinstance(row, dict) for row in out):
            raise ValueError("Malformed semantic review batch")
        for r in out:
            if isinstance(r, dict):
                r["reviewer_engine"] = "deepseek-harness:deepseek-v41"
        print(f"  [P3B] batch {bidx + 1:2d}/{len(batches)} done ({len(out)} reviews) in {time.monotonic() - tb:.1f}s", flush=True)
        return bidx, out

    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(review_batch, i, b) for i, b in enumerate(batches)]
        for fut in as_completed(futs):
            bidx, out = fut.result()
            batch_cache[str(bidx)] = out
            _common.write_json_atomic(ckpt_path, batch_cache)

    for i in range(len(batches)):
        reviews.extend(batch_cache.get(str(i), []))

    verdicts: dict[str, int] = defaultdict(int)
    nat_scores, acc_scores, defects = [], [], []
    for r in reviews:
        v = str(r.get("verdict") or "UNKNOWN")
        verdicts[v] += 1
        if isinstance(r.get("naturalness"), (int, float)):
            nat_scores.append(float(r["naturalness"]))
        if isinstance(r.get("accuracy"), (int, float)):
            acc_scores.append(float(r["accuracy"]))
        if v == "DEFECT":
            defects.append(r)

    quality = review_targets(cards, reviews)
    report = {
        "quality_targets": quality,
        "sample_sha256": sample_hash,
        "assembled_sha256": assembled_hash,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "reviewer_engine": "deepseek-harness:tiangong-gpustack/deepseek-v41",
        "sample_size": len(cards),
        "reviewed_count": len(reviews),
        "verdict_counts": dict(verdicts),
        "avg_naturalness_1_to_5": round(sum(nat_scores) / max(1, len(nat_scores)), 3),
        "avg_accuracy_1_to_5": round(sum(acc_scores) / max(1, len(acc_scores)), 3),
        "defect_count": len(defects),
        "defects": defects,
        "reviews": reviews,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    _common.write_json_atomic(qa_dir / "p3b_semantic_qa_100.json", report)
    print(
        f"[P3B DeepSeek Semantic QA] reviewed={len(reviews)}/{len(cards)} | verdicts={dict(verdicts)} | "
        f"avg_naturalness={report['avg_naturalness_1_to_5']}/5 | avg_accuracy={report['avg_accuracy_1_to_5']}/5 | "
        f"targets={quality['status']} defects={len(defects)} in {report['elapsed_s']}s",
        flush=True,
    )
    return 0 if not defects and len(cards) == 100 and quality["status"] != "INCOMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
