#!/usr/bin/env python3
"""Phase 3B: Independent Cross-Model Stratified Semantic QA Auditor (Codex gpt-6.2-astra).

Samples 100 diverse localized records across ALL 5 BAFU tables & major ISIC/flow sectors:
  - 70 stratified processes (+ paired reference flow + generalComment + techDesc + exchange comment)
  - 15 standalone flows (10 private EFs + 5 unpaired product/waste flows)
  - 10 sources
  - 5 flowproperties + unitgroups (subset)

Sends them to an independent model family (`codex exec -m gpt-6.2-astra`) acting as a senior
Chinese LCA reviewer to score:
  1. Non-literal naturalness (1-5)
  2. Technical & chemical/engineering domain accuracy (1-5)
  3. Process <-> Reference Flow Chinese terminology alignment (PASS/FAIL)
  4. Context completeness & zero truncation/untranslated residue (PASS/FAIL)

Outputs `<ws>/zh_localization/qa/p3b_semantic_qa_100.json`.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import random
import sys
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _db  # noqa: E402
import zh_review  # noqa: E402
import zh_flow_evidence as evidence  # noqa: E402
import zh_p2_translate_full_context as tfc  # noqa: E402


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def lang_pair(node: Any) -> dict[str, str]:
    lm = tfc.lang_map(node)
    return {"en": lm.get("en") or lm.get("fr") or "", "zh": lm.get("zh", "")}


def sample_cards(asm_dir: Path) -> list[dict[str, Any]]:
    rng = random.Random(20261205)
    procs = load_gz(asm_dir / "processes_zh.jsonl.gz")
    flows = load_gz(asm_dir / "flows_zh.jsonl.gz")
    sources = load_gz(asm_dir / "sources_zh.jsonl.gz")
    fps = load_gz(asm_dir / "flowproperties_zh.jsonl.gz")
    ugs = load_gz(asm_dir / "unitgroups_zh.jsonl.gz")
    flow_by_key = evidence.index_flows(flows)

    # Stratified sample 70 processes across top-level ISIC sectors
    by_sector: dict[str, list[dict[str, Any]]] = defaultdict(list)
    paired_keys: set[evidence.Key] = set()
    for pr in procs:
        body = pr["json_ordered"]["processDataSet"]
        dsi = body["processInformation"]["dataSetInformation"]
        cls = tfc.as_list(((dsi.get("classificationInformation") or {}).get("common:classification") or {}).get("common:class"))
        sec = str(cls[0].get("#text") if cls and isinstance(cls[0], dict) else "Other")
        by_sector[sec].append(pr)
        paired_keys.add(evidence.reference_flow(pr))

    sampled_procs: list[dict[str, Any]] = []
    sectors = sorted(by_sector.keys())
    per_sec = max(1, 70 // max(1, len(sectors)))
    for sec in sectors:
        pool = list(by_sector[sec])
        rng.shuffle(pool)
        sampled_procs.extend(pool[:per_sec])
    if len(sampled_procs) < 70:
        rem = [p for p in procs if p not in sampled_procs]
        rng.shuffle(rem)
        sampled_procs.extend(rem[: 70 - len(sampled_procs)])
    sampled_procs = sampled_procs[:70]

    # Build review cards
    cards: list[dict[str, Any]] = []
    for pr in sampled_procs:
        body = pr["json_ordered"]["processDataSet"]
        pi = body["processInformation"]
        dsi = pi["dataSetInformation"]
        nm = dsi["name"]
        ref = evidence.reference_flow(pr)
        fr = flow_by_key[ref]
        f_bn = lang_pair(fr["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]["baseName"])
        exs = tfc.as_list((body.get("exchanges") or {}).get("exchange"))
        ex_sample = None
        for ex in exs:
            if isinstance(ex, dict) and ex.get("generalComment"):
                ex_sample = {
                    "flow": lang_pair((ex.get("referenceToFlowDataSet") or {}).get("common:shortDescription")),
                    "comment": lang_pair(ex.get("generalComment")),
                }
                break
        cards.append(
            {
                "kind": "process",
                "id": pr["id"], "version": pr["version"],
                "de_synonym": tfc.lang_map(dsi.get("common:synonyms")).get("de", ""),
                "p_baseName": lang_pair(nm.get("baseName")),
                "p_tsr": lang_pair(nm.get("treatmentStandardsRoutes")),
                "p_mlt": lang_pair(nm.get("mixAndLocationTypes")),
                "reference_flow": {"id": ref[0], "version": ref[1]},
                "f_baseName": f_bn,
                "functionalUnit": lang_pair(pi["quantitativeReference"].get("functionalUnitOrOther")),
                "generalComment_excerpt": {k: (v[:700] + " [仅展示前700字摘要]" if len(v) > 700 else v) for k, v in lang_pair(dsi.get("common:generalComment")).items()},
                "sample_exchange": ex_sample,
            }
        )

    unpaired_efs = [
        f for f in flows
        if (f["id"], f["version"]) not in paired_keys
        and ((f["json_ordered"]["flowDataSet"].get("modellingAndValidation") or {}).get("LCIMethod") or {}).get("typeOfDataSet") == "Elementary flow"
    ]
    unpaired_pfs = [f for f in flows if (f["id"], f["version"]) not in paired_keys and f not in unpaired_efs]
    rng.shuffle(unpaired_efs)
    rng.shuffle(unpaired_pfs)
    for f in unpaired_efs[:10] + unpaired_pfs[:5]:
        dsi = f["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]
        cards.append(
            {
                "kind": "standalone_flow",
                "id": f["id"], "version": f["version"],
                "cas": str(dsi.get("CASNumber") or ""),
                "baseName": lang_pair(dsi["name"]["baseName"]),
                "tsr": lang_pair(dsi["name"]["treatmentStandardsRoutes"]),
                "mlt": lang_pair(dsi["name"]["mixAndLocationTypes"]),
            }
        )

    src_pool = list(sources)
    rng.shuffle(src_pool)
    for s in src_pool[:10]:
        dsi = s["json_ordered"]["sourceDataSet"]["sourceInformation"]["dataSetInformation"]
        cards.append(
            {
                "kind": "source",
                "id": s["id"], "version": s["version"],
                "shortName": lang_pair(dsi.get("common:shortName")),
                "desc_excerpt": {k: (v[:600] + " [仅展示前600字摘要]" if len(v) > 600 else v) for k, v in lang_pair(dsi.get("sourceDescriptionOrComment")).items()},
            }
        )

    for fp in fps[:3]:
        dsi = fp["json_ordered"]["flowPropertyDataSet"]["flowPropertiesInformation"]["dataSetInformation"]
        cards.append({"kind": "flowproperty", "id": fp["id"], "version": fp["version"], "name": lang_pair(dsi.get("common:name"))})
    for ug in ugs[:2]:
        dsi = ug["json_ordered"]["unitGroupDataSet"]["unitGroupInformation"]["dataSetInformation"]
        cards.append({"kind": "unitgroup", "id": ug["id"], "version": ug["version"], "name": lang_pair(dsi.get("common:name"))})

    return cards


def main() -> int:
    t0 = time.monotonic()
    zh_dir = _db.resolve_workspace_dir() / "zh_localization"
    asm_dir = zh_dir / "assembled"
    qa_dir = zh_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    assembly = zh_review.assembly_digest(asm_dir)
    cards = sample_cards(asm_dir)
    if len(cards) != 100 or len({zh_review.identity(c) for c in cards}) != len(cards):
        raise ValueError("Expected 100 distinct versioned review cards")
    batches = [cards[i : i + 10] for i in range(0, len(cards), 10)]
    reviews: list[dict[str, Any]] = []

    def review_batch(bidx: int, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prompt = (
            "你是一位独立的资深中国 LCA（生命周期评价）与工业工程双语审校专家。\n"
            "请严格审阅以下已完成中文化的 BAFU 数据集抽样记录，重点检查：\n"
            "1. 是否存在生硬直译或英文逗号堆砌语序（literal_score: 1-5，5=完全自然地道中文）；\n"
            "2. 化学、能源、工程、环保专业术语是否准确符合国标/LCA惯例（accuracy_score: 1-5，5=完全准确）；\n"
            "3. 过程名称与配对参考流名称是否术语一致、无明显漏译或错译（verdict: 'PASS' | 'MINOR_POLISH' | 'DEFECT'）；注意标注 '[仅展示前...字摘要]' 的字段是抽审卡片截断展示而非真实译文截断，切勿将摘要截断判为 DEFECT；\n"
            "4. 若为 MINOR_POLISH 或 DEFECT，给出简明具体修改建议（note）。\n"
            "仅输出合法 JSON：{\"reviews\": [{\"id\": \"...\", \"kind\": \"...\", \"version\": \"...\", \"naturalness\": 5, \"accuracy\": 5, \"verdict\": \"PASS\", \"note\": \"\"}]}\n\n"
            "待审阅记录：\n" + json.dumps(batch, ensure_ascii=False)
        )
        obj, eng = tfc.call_llm_json(prompt, engine="codex_low", timeout_s=240)
        out = obj.get("reviews") or []
        zh_review.check_replies(batch, out)
        for r in out:
            r["reviewer_engine"] = eng
        return out

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(review_batch, i, b) for i, b in enumerate(batches)]
        for fut in as_completed(futs):
            reviews.extend(fut.result())

    if assembly != zh_review.assembly_digest(asm_dir):
        raise ValueError("Localized assembly changed during review")
    reviews.sort(key=zh_review.identity)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        **zh_review.summarize(cards, reviews, assembly),
        "defects": [r for r in reviews if r["verdict"] == "DEFECT"],
        "reviews": reviews,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    _db.write_json_atomic(qa_dir / "p3b_semantic_qa_100.json", report)
    print(
        f"[P3B Semantic QA] reviewed={len(reviews)}/{len(cards)} | verdicts={report['verdict_counts']} | "
        f"avg_naturalness={report['avg_naturalness_1_to_5']}/5 | avg_accuracy={report['avg_accuracy_1_to_5']}/5 | "
        f"defects={report['defect_count']} in {report['elapsed_s']}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
