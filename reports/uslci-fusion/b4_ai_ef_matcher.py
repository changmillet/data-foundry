#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage B4b: Multi-Engine AI Matching + Adversarial Verification for Ambiguous Elementary Flows.

Engine 1 (Codex) proposes reuse_existing_reference vs mint_private strictly from the pre-filtered
same-medium, same-dimension, origin-compatible public st=100 candidate pool.
Engine 2 (Claude) adversarially audits EVERY proposed reuse to reject false-positive chemical,
isomer, compound-vs-element, class-vs-member, or compartment mismatches.
Only dual-engine consensus approvals enter ef_decisions_ai_verified.jsonl; all other flows
cleanly mint/retain USLCI st=0 private elementary flows.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPORTS_DIR = _SCRIPT_DIR.parent
for _path in (str(_SCRIPT_DIR), str(_REPORTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import _common  # noqa: E402
from b4_elementary_flow_resolver import identity_conflict  # noqa: E402
from _fusion_lib.env import build_llm_subprocess_env  # noqa: E402

PROPOSE_RULES = """You are an expert LCA elementary flow curator matching USLCI/FEDEFL elementary flows to public ILCD/EF 3.1 canonical flows.
For each item in the JSON array below, decide whether ONE candidate from `top_candidates` is an EXACT physical/chemical equivalent, OR output `null` to mint a private USLCI flow.

STRICT RULES (FAIL CLOSED — when in doubt, return null):
1. NEVER map a broad class to a specific member (e.g., "Hydrocarbons" != "hydrocarbons, c4"; "Aldehydes, C6" != "Aldehydes, unspecified" unless truly exact generic match).
2. NEVER map an element to a compound/oxide/salt, or an ion to a specific salt (e.g., "Yttrium" != "yttrium oxide", "Chromate" != "strontium chromate", "Carbon black" != "Carbon tetrachloride").
3. NEVER map a distinct isomer or substituted derivative to a different compound (e.g., "Perylene" != "benzo[g,h,i]perylene", "Dibenzo[a,h]pyrene" != "pyrene", "Zeta-Cypermethrin" vs "cypermethrin": stereoisomer-enriched mixture vs racemic -> reject unless CAS/substance is genuinely identical).
4. TRUE MATCHES include: US/UK spelling variants ("Sulfur"=="Sulphur", "Aluminum"=="Aluminium"), word-order inversions ("Aromatic hydrocarbons"=="Hydrocarbons, aromatic"), exact chemical synonyms/IUPAC names ("Total suspended solids"=="Suspended solids, unspecified", "BOD5"=="Biological Oxygen Demand (BOD)", "Dinitrogen monoxide"=="Nitrous oxide"), or exact same CAS+substance.
5. NEVER cross fossil vs biogenic vs land-use-change, and NEVER cross air/water/soil/resource media.
6. Keep indoor air distinct from unspecified and outdoor air in both directions. Source names alone do not establish an indoor compartment.
7. Only pick an ID that appears VERBATIM in that item's `top_candidates`!

Return ONLY a valid JSON array (no markdown fences) of objects:
[{"source_flow_id": "...", "canonical_id": "<uuid or null>", "confidence": "high|medium|low", "reason": "concise rationale"}]
"""

ADVERSARIAL_RULES = """You are a STRICT adversarial LCA QA auditor. Your job is to REJECT any false-positive elementary flow mapping proposed by another model.
Approve (`"approve": true`) ONLY if the source USLCI/FEDEFL elementary flow and proposed public ILCD/EF 3.1 flow represent the EXACT SAME physical/chemical substance and environmental compartment (US/UK spelling, word-order inversion, or true exact IUPAC/common synonym).
REJECT (`"approve": false`) any:
- class vs specific member or specific member vs unspecified class (unless exact generic synonym like "Total suspended solids" == "Suspended solids, unspecified"),
- element vs oxide/compound/ion-salt (e.g. "Beryllium compounds" vs "beryllium (ii)" if stoichiometric metal-basis equivalence is unproven; "Cadmium compounds" vs "cadmium"; "Cyanide compounds" vs "cyanide"),
- different PAH / isomer / derivative / distinct CAS number representing a different molecule,
- fossil vs biogenic vs land-use-change mismatch,
- indoor air vs unspecified or outdoor air in either direction,
- any ambiguity.

Return ONLY a valid JSON array (no markdown fences) of objects:
[{"source_flow_id": "...", "approve": true|false, "reason": "concise audit rationale"}]
"""


def extract_json_array(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    # Strip markdown fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise ValueError(f"No JSON array found in model output: {text[:300]}")
    data = json.loads(m.group(0))
    if not isinstance(data, list):
        raise ValueError("Parsed output is not a JSON array")
    return data


def call_codex(
    prompt: str,
    out_file: Path,
    *,
    timeout_s: int = 240,
    max_attempts: int = 3,
    retry_delay_s: float = 2.5,
) -> str:
    cmd = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-o",
        str(out_file),
        "-",
    ]
    env = build_llm_subprocess_env(provider="codex")
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            res = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                env=env,
            )
            if res.returncode != 0:
                raise RuntimeError(f"codex exec failed ({res.returncode}): {res.stderr[:400]}")
            return out_file.read_text(encoding="utf-8")
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            last_err = exc
            if attempt < max_attempts:
                time.sleep(min(12.0, retry_delay_s * attempt))
    raise RuntimeError(f"codex exec failed after {max_attempts} attempts: {last_err}") from last_err


def call_claude(
    prompt: str,
    *,
    timeout_s: int = 240,
    max_attempts: int = 3,
    retry_delay_s: float = 2.5,
) -> str:
    cmd = ["claude", "-p", "--output-format", "text"]
    env = build_llm_subprocess_env(provider="claude")
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            res = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                env=env,
            )
            if res.returncode != 0:
                raise RuntimeError(f"claude -p failed ({res.returncode}): {res.stderr[:400]}")
            return res.stdout
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            last_err = exc
            if attempt < max_attempts:
                time.sleep(min(12.0, retry_delay_s * attempt))
    raise RuntimeError(f"claude -p failed after {max_attempts} attempts: {last_err}") from last_err


def review_key(item: dict[str, Any], *, proposal: dict[str, Any] | None = None) -> str:
    """An approval only applies to this source, candidate set, versions, rules and proposal."""
    payload = [PROPOSE_RULES, ADVERSARIAL_RULES, item, proposal]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-size", type=int, default=30)
    ap.add_argument("--max-items", type=int, default=0, help="0 = all items with candidates")
    args = ap.parse_args()

    ws = _common.resolve_workspace_dir()
    res_dir = ws / "b4_resolution"
    queue_path = res_dir / "ef_ai_review_queue.jsonl"
    # B3 verifies the complete on-disk question. Limit eligibility to its original
    # first six candidates, even when the current guard removes a stale entry.
    eligible = {}
    todo_all = []
    with queue_path.open(encoding="utf-8") as queue:
        for line in queue:
            if not line.strip():
                continue
            item = json.loads(line)
            candidates = [
                cand for cand in (item.get("top_candidates") or [])[:6]
                if cand.get("cls_str") and not identity_conflict(
                    str(item.get("source_name") or ""), str(item.get("source_category") or ""),
                    str(item.get("source_cas") or ""), cand,
                )
            ]
            if candidates:
                eligible[item["source_flow_id"]] = candidates
                todo_all.append(item)
    if args.max_items > 0:
        todo_all = todo_all[: args.max_items]

    work_dir = res_dir / "ai_batches"
    work_dir.mkdir(parents=True, exist_ok=True)
    propose_cache = work_dir / "engine1_codex_proposals.jsonl"
    audit_cache = work_dir / "engine2_claude_audits.jsonl"

    item_by_id = {x["source_flow_id"]: x for x in todo_all}
    # Load existing resumable proposals
    proposals_by_id: dict[str, dict[str, Any]] = {}
    if propose_cache.is_file():
        for l in propose_cache.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                sid = r["source_flow_id"]
                item = item_by_id.get(sid)
                if not item or r.get("review_key") != review_key(item):
                    continue
                # The key covers the question. Validate the cached answer against the same shortlist.
                if r.get("canonical_id") and not any(
                    c["id"] == r["canonical_id"] and c["version"] == r.get("canonical_version")
                    and c["base_name"] == r.get("canonical_name")
                    for c in eligible[sid]
                ):
                    continue
                proposals_by_id[sid] = r

    # Engine 1: Codex batches
    pending = [x for x in todo_all if x["source_flow_id"] not in proposals_by_id]
    print(f"[B4-AI] Engine 1 (codex): total={len(todo_all)} cached={len(proposals_by_id)} pending={len(pending)}", flush=True)
    for b_idx in range(0, len(pending), args.batch_size):
        batch = pending[b_idx : b_idx + args.batch_size]
        compact = [
            {
                "source_flow_id": x["source_flow_id"],
                "source_name": x["source_name"],
                "source_category": x["source_category"],
                "source_cas": x["source_cas"],
                "source_dim": x["source_dim"],
                "top_candidates": [
                    {
                        "id": c["id"],
                        "base_name": c["base_name"],
                        "cas": c["cas"],
                        "sub": c["sub"],
                        "classification": c["cls_str"],
                        "lcia_hits": c["lcia_hits"],
                    }
                    for c in eligible[x["source_flow_id"]]
                ],
            }
            for x in batch
        ]
        prompt = PROPOSE_RULES + "\n\nITEMS:\n" + json.dumps(compact, ensure_ascii=False)
        out_txt = call_codex(prompt, work_dir / f"codex_batch_{b_idx}.txt")
        rows = extract_json_array(out_txt)
        cand_map = {x["source_flow_id"]: {c["id"]: c for c in eligible[x["source_flow_id"]]} for x in batch}
        with propose_cache.open("a", encoding="utf-8") as fh:
            for r in rows:
                sid = str(r.get("source_flow_id") or "").lower()
                cid = str(r.get("canonical_id") or "").lower() if r.get("canonical_id") else None
                if sid not in cand_map:
                    continue
                if cid and cid not in cand_map[sid]:
                    cid = None
                rec = {
                    "source_flow_id": sid,
                    "canonical_id": cid,
                    "review_key": review_key(item_by_id[sid]),
                    "canonical_version": cand_map[sid][cid]["version"] if cid else None,
                    "canonical_name": cand_map[sid][cid]["base_name"] if cid else None,
                    "confidence": r.get("confidence", "low"),
                    "reason": r.get("reason", ""),
                }
                proposals_by_id[sid] = rec
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"  [codex] batch {b_idx}..{b_idx+len(batch)} done ({len(proposals_by_id)}/{len(todo_all)})", flush=True)

    # Engine 2: Claude adversarial audit of every proposed canonical_id != null
    audits_by_id: dict[str, dict[str, Any]] = {}
    if audit_cache.is_file():
        for l in audit_cache.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                sid = r["source_flow_id"]
                if sid in proposals_by_id and r.get("review_key") == review_key(
                    item_by_id[sid], proposal=proposals_by_id[sid]
                ):
                    audits_by_id[sid] = r

    to_audit = [
        p
        for sid, p in proposals_by_id.items()
        if p.get("canonical_id") and sid in item_by_id and sid not in audits_by_id
    ]
    print(f"[B4-AI] Engine 2 (claude adversarial): proposed_reuses={sum(1 for p in proposals_by_id.values() if p.get('canonical_id'))} cached_audits={len(audits_by_id)} pending={len(to_audit)}", flush=True)

    for b_idx in range(0, len(to_audit), args.batch_size):
        batch = to_audit[b_idx : b_idx + args.batch_size]
        compact = []
        for p in batch:
            src = item_by_id[p["source_flow_id"]]
            cand = next((c for c in eligible[p["source_flow_id"]] if c["id"] == p["canonical_id"]), {})
            compact.append({
                "source_flow_id": p["source_flow_id"],
                "source_name": src["source_name"],
                "source_category": src["source_category"],
                "source_cas": src["source_cas"],
                "source_dim": src["source_dim"],
                "proposed_canonical_id": p["canonical_id"],
                "proposed_canonical_name": cand.get("base_name", p.get("canonical_name")),
                "proposed_canonical_cas": cand.get("cas", ""),
                "proposed_canonical_sub": cand.get("sub", ""),
                "classification": cand["cls_str"],
                "engine1_reason": p.get("reason", ""),
            })
        prompt = ADVERSARIAL_RULES + "\n\nPROPOSALS TO AUDIT:\n" + json.dumps(compact, ensure_ascii=False)
        out_txt = call_claude(prompt)
        rows = extract_json_array(out_txt)
        with audit_cache.open("a", encoding="utf-8") as fh:
            for r in rows:
                sid = str(r.get("source_flow_id") or "").lower()
                if sid not in {p["source_flow_id"] for p in batch}:
                    continue
                rec = {
                    "source_flow_id": sid,
                    "approve": r.get("approve") is True,
                    "review_key": review_key(item_by_id[sid], proposal=proposals_by_id[sid]),
                    "reason": r.get("reason", ""),
                }
                audits_by_id[sid] = rec
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"  [claude] audit batch {b_idx}..{b_idx+len(batch)} done", flush=True)

    # Emit consensus verified decisions
    approved_rows = []
    rejected_rows = []
    for sid, p in sorted(proposals_by_id.items()):
        if not p.get("canonical_id"):
            continue
        aud = audits_by_id.get(sid)
        src = item_by_id.get(sid, {})
        if aud and aud.get("approve") is True:
            approved_rows.append({
                "source_flow_id": sid,
                "source_name": src.get("source_name", ""),
                "source_category": src.get("source_category", ""),
                "source_cas": src.get("source_cas", ""),
                "source_dim": src.get("source_dim", ""),
                "usage_exchanges": src.get("usage_exchanges", 0),
                "decision": "reuse_existing_reference",
                "tier": "tier4_dual_engine_ai_consensus",
                "review_key": review_key(src),
                "canonical_id": p["canonical_id"],
                "canonical_version": p["canonical_version"],
                "canonical_name": p["canonical_name"],
                "canonical_dim": src.get("source_dim", ""),
                "unit_multiplier": 1.0,
                "engine1_reason": p.get("reason", ""),
                "engine2_audit_reason": aud.get("reason", ""),
            })
        else:
            rejected_rows.append({
                "source_flow_id": sid,
                "source_name": src.get("source_name", ""),
                "proposed_canonical_name": p.get("canonical_name", ""),
                "engine1_reason": p.get("reason", ""),
                "engine2_audit_reason": aud.get("reason", "") if aud else "not_audited",
            })

    with (res_dir / "ef_decisions_ai_verified.jsonl").open("w", encoding="utf-8") as fh:
        for r in approved_rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    _common.write_json_atomic(
        res_dir / "ef_ai_matching_summary.json",
        {
            "total_reviewed": len(proposals_by_id),
            "engine1_proposed_reuses": sum(1 for p in proposals_by_id.values() if p.get("canonical_id")),
            "engine2_approved_consensus": len(approved_rows),
            "engine2_rejected_to_private": len(rejected_rows),
            "approved_exchange_coverage": sum(r["usage_exchanges"] for r in approved_rows),
            "sample_approved": approved_rows[:10],
            "sample_rejected": rejected_rows[:10],
        },
    )
    print(f"[B4-AI] DONE: approved={len(approved_rows)}, rejected={len(rejected_rows)}", flush=True)


if __name__ == "__main__":
    main()
