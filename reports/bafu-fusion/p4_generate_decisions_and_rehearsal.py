#!/usr/bin/env python3
"""P4 Wave Decision Manifests (`decisions.csv`) & 25-Row Pilot / P4.2 Rollback Rehearsal Pack Generator.

Generates:
  1. Complete human-reviewable Wave `decisions.csv` packages (ALL `human_verdict = PENDING`,
     100% compliant with `tiangong-lca-data-console` Plan Revision v3.6):
       - pilot25_decisions.csv          (25-row representative P4.2 Rehearsal / P4.3 Pilot shard, self-closed)
       - wave0_t2_decisions.csv         (7 Oct test draft procs + 3 parent st=0 rehearsal models + DummyWasteTreatment)
       - wave1_t1_r13a_decisions.csv    (10 empty-loc fallbacks + Hot rolling QRef + 4,458 R13-A geo flows)
       - wave1_t6_units_decisions.csv   (complete T6 physical unit alignment rules & affected scope)
       - wave2_t4_ef_decisions.csv      (all 3,329 private EFs: 2,842 public remaps + 487 private comp repairs)
       - wave2_t8_schema_decisions.csv  (5 CPC 18000 Water flows + DummyWasteTreatment + sentinel timestamps)
       - wave3_t7_t9_t10_decisions.csv  (T7 FP convergence, T9 hygiene + 2 steel refs, T10 reviewed public ZH)
       - wave3_t11_orphans_decisions.csv(post-cleaning 0-inbound orphans, separate T2 approval, excludes st=100)
  2. Live read-only pre-image snapshot + deterministic rollback SQL + no-inner-COMMIT
     P4.2 Rollback Rehearsal SQL pack (`p4_rehearsal/01-rehearsal-pilot25.sql`).
  3. Full offline Fail-Closed verification against `validate_decision_manifest.py`
     (`--scope-profile bafu-owner-draft`), `validate_tidas_paths.py`, and dual TIDAS schemas.

Strictly READ-ONLY against PostgreSQL (never commits database writes).
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

import psycopg

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_ROOT = FOUNDRY_ROOT.parent
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"
P3_DIR = WS_OUT / "p3_plan"
DECISIONS_DIR = P3_DIR / "decisions"
REHEARSAL_DIR = WS_OUT / "p4_rehearsal"
CONSOLE_ROOT = Path(
    os.environ.get("LCA_DATA_CONSOLE_ROOT", str(FOUNDRY_ROOT.parents[1] / "tiangong-lca-data-console"))
)

os.environ.setdefault("TIDAS_TOOLS_SCHEMA_DIR", str(WS_ROOT / "tidas-toolkit/assets/tidas/schemas"))
os.environ.setdefault("LCA_WORKSPACE_ROOT", str(WS_ROOT))

for p in (str(SCRIPT_DIR), str(CONSOLE_ROOT / "workflows/database-change/contracts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import p3_design_and_sim_all as p3  # noqa: E402
import validate_decision_manifest as vdm  # noqa: E402
import validate_tidas_documents as vtd  # noqa: E402
import validate_tidas_paths as vtp  # noqa: E402

BAFU_UID = p3.BAFU_USER_ID
BAFU_ST100_READONLY_IDS = vdm.BAFU_ST100_READONLY_IDS

# Exact 3 BAFU st=0 Oct-2026 rehearsal lifecyclemodels referencing the Oct test draft processes
WAVE0_REHEARSAL_MODELS: list[tuple[str, str, str]] = [
    ("60668308-3248-4d44-ac8e-61513af26f99", "01.01.000", "Atlas CU rehearsal 2026-10-18 - joint use"),
    ("bb736a8a-77ba-413b-b499-d0b61f5f583d", "01.01.000", "Antimony handling"),
    ("f13c8b61-f410-4f39-bc98-e9da3a5d2128", "01.01.000", "Antimony handling - BAFU electricity comparison"),
]


def load_console_env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = CONSOLE_ROOT / ".env.main.local"
    if not env_file.is_file():
        env_file = CONSOLE_ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and (k not in env or not env[k]):
                env[k] = v
    return env


def connect_readonly(env: dict[str, str]) -> psycopg.Connection[Any]:
    url = (env.get("SUPABASE_DB_READONLY_URL") or env.get("SUPABASE_DB_URL") or "").strip()
    if not url:
        raise RuntimeError("Missing SUPABASE_DB_READONLY_URL / SUPABASE_DB_URL in console env")
    kwargs: dict[str, Any] = {
        "autocommit": True,
        "prepare_threshold": None,
        "connect_timeout": 15,
        "sslmode": "verify-full",
    }
    ca_raw = (env.get("LCA_DB_CA_FILE") or "").strip()
    if ca_raw:
        ca_path = Path(ca_raw)
        if not ca_path.is_absolute():
            ca_path = (CONSOLE_ROOT / ca_path).resolve()
        kwargs["sslrootcert"] = str(ca_path)
    conn = psycopg.connect(url, **kwargs)
    with conn.cursor() as cur:
        cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
    return conn


def sql_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def write_decisions_csv(path: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(vdm.DECISION_CSV_COLUMNS))
        w.writeheader()
        for r in rows:
            full = {c: "" for c in vdm.DECISION_CSV_COLUMNS}
            full.update({k: ("" if v is None else str(v)) for k, v in r.items()})
            # HARD INVARIANT: Never self-approve human_verdict!
            assert full["human_verdict"] == "PENDING", f"Refusing non-PENDING verdict in {path.name}: {full['decision_id']}"
            w.writerow(full)
    parsed, violations = vdm.load_decision_manifest(path)
    if violations:
        raise RuntimeError(
            f"Generated invalid manifest {path.name}: " + "; ".join(v.format() for v in violations[:10])
        )
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "file": str(path),
        "filename": path.name,
        "row_count": len(parsed),
        "verdicts": dict(Counter(r.human_verdict for r in parsed)),
        "tiers": dict(Counter(r.tier for r in parsed)),
        "actions": dict(Counter(r.action for r in parsed)),
        "sha256": sha,
    }


def make_row(
    *,
    decision_id: str,
    scope_type: str,
    tier: str,
    action: str,
    entity_key: str = "",
    exchange_iid: str = "",
    from_key: str = "",
    to_key: str = "",
    max_procs: int | str = "",
    max_edges: int | str = "",
    external_deps: int | str = 0,
    before_raw: str = "",
    after_raw: str = "",
    evidence_quote: str = "",
    auto_risk_flags: str = "NONE",
    matched_rule: str = "R13",
    next_route: str = "EXEC_NOW|ROUTE_BAFU_OWNER_DRAFT_SQL",
) -> dict[str, Any]:
    return {
        "decision_id": decision_id,
        "scope_type": scope_type,
        "tier": tier,
        "action": action,
        "entity_key": entity_key,
        "exchange_iid": exchange_iid,
        "from_key": from_key,
        "to_key": to_key,
        "max_procs": max_procs,
        "max_edges": max_edges,
        "external_deps": external_deps,
        "before_raw": before_raw[:350],
        "after_raw": after_raw[:350],
        "evidence_quote": evidence_quote[:350],
        "auto_risk_flags": auto_risk_flags or "NONE",
        "matched_rule": matched_rule,
        "next_route": next_route,
        "human_verdict": "PENDING",
        "human_note": "",
    }


def select_pilot_25_shard(st: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Select <= 25 self-closed representative entities covering ALL major cleaning themes.

    Returns (pilot_new_geo_flow_ids, pilot_update_flow_ids, pilot_update_proc_ids) such that:
      - len(new_flows) + len(update_flows) + len(update_procs) <= 25
      - EVERY new R13-A geo flow referenced by any pilot_update_proc is included in pilot_new_geo_flow_ids
        (100% referential closure even inside the isolated 25-row pilot shard!).
    """
    cleaned_procs = st["cleaned_procs"]
    bafu_flows_raw = st["bafu_flows_raw"]
    new_flow_set = {r["id"] for r in st["r13a_new_flow_records"]}
    tags = st["proc_change_tags"]

    # Map each process -> set of new R13-A geo flows it references
    proc_needed_new_flows: dict[str, set[str]] = {}
    for uid, prow in cleaned_procs.items():
        exs = p3.ensure_list(prow["json_ordered"]["processDataSet"]["exchanges"]["exchange"])
        needed = set()
        for ex in exs:
            fid = str(ex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid in new_flow_set:
                needed.add(fid)
        proc_needed_new_flows[uid] = needed

    # We always include DummyWasteTreatment (1 updated flow) -> budget for procs + new_flows = 24
    pilot_update_flows = ["ce3ed05b-5a70-582f-b09c-8c3d93457b25"]
    # Also include 1 CPC 18000 Water flow repair!
    water_cpc_flows = [
        fid
        for fid, fl in st["flow_change_tags"].items()
        if "t8_fix_cpc_natural_water_18000" in fl and fid in bafu_flows_raw
    ]
    if water_cpc_flows:
        pilot_update_flows.append(sorted(water_cpc_flows)[0])

    selected_procs: list[str] = []
    selected_new_flows: set[str] = set()
    budget = 25 - len(pilot_update_flows)  # 23

    def try_add_proc(uid: str) -> bool:
        if uid in selected_procs or uid not in cleaned_procs:
            return False
        new_union = selected_new_flows | proc_needed_new_flows[uid]
        if len(selected_procs) + 1 + len(new_union) > budget:
            return False
        selected_procs.append(uid)
        selected_new_flows.update(proc_needed_new_flows[uid])
        return True

    def pick_best(predicate, max_add: int = 1, require_new_flows: bool = False) -> None:
        cands = [
            uid
            for uid in sorted(cleaned_procs.keys())
            if uid not in selected_procs and predicate(uid)
        ]
        # Prefer candidates needing fewest additional new R13-A flows (or >=1 when require_new_flows)
        def sort_key(u: str) -> tuple[int, int, str]:
            add_nf = len(proc_needed_new_flows[u] - selected_new_flows)
            if require_new_flows and len(proc_needed_new_flows[u]) == 0:
                return (9999, add_nf, u)
            return (add_nf, -len(tags[u]), u)

        cands.sort(key=sort_key)
        added = 0
        for u in cands:
            if require_new_flows and len(proc_needed_new_flows[u]) == 0:
                continue
            if try_add_proc(u):
                added += 1
                if added >= max_add:
                    break

    # 1. Hot rolling QRef Redline-1 fix (if fits self-closed; otherwise log exact needed flows)
    pick_best(lambda u: u == "410bb294-5c41-3954-963d-51e9e00acba1", max_add=1)
    # 2. T9 broken reinforcing-steel source reference processes (2 processes)
    pick_best(lambda u: "t9_steel_source_ref" in tags[u], max_add=2)
    # 3. T6 freight 1000x over-scaled fix (at least 1 with R13-A rewire if possible)
    pick_best(lambda u: "t6_freight_tkm_fix_div1000" in tags[u], max_add=2)
    # 4. T6 electricity kWh -> MJ (x3.6) + R13-A
    pick_best(lambda u: "t6_elec_kWh_to_MJ_x3.6" in tags[u], max_add=2, require_new_flows=True)
    # 5. T6 length km -> m (x1000)
    pick_best(lambda u: "t6_length_km_to_m_x1000" in tags[u], max_add=1)
    # 6. T6 area ha -> m2 (x10000)
    pick_best(lambda u: "t6_area_ha_to_m2_x10000" in tags[u], max_add=1)
    # 7. T6+T7 time hr -> h
    pick_best(lambda u: "t6_t7_time_hr_to_public_h" in tags[u], max_add=1)
    # 8. T6/T4 radionuclide Bq -> kBq (div1000)
    pick_best(lambda u: "ef_unit_fix:R3_Bq_to_kBq_div1000" in tags[u], max_add=1)
    # 9. T9 .foundry local path locator + T8 process sentinel timestamp
    pick_best(lambda u: "t9_foundry_locator" in tags[u], max_add=1)
    pick_best(lambda u: "t8_proc_sentinel_ts" in tags[u], max_add=1)
    # 10. T10 reviewed public ZH baseName + R13-A + T4 EF remap
    pick_best(lambda u: "t10_proc_zh" in tags[u] and "r13a_rewire" in tags[u], max_add=2, require_new_flows=True)
    # Fill remaining slots up to <= 25 total entities with R13-A + T4 diverse processes
    pick_best(lambda u: "r13a_rewire" in tags[u] and "t4_ef_remap" in tags[u], max_add=10, require_new_flows=True)

    # Also ensure every time-hr flow referenced by a selected process that got T7-rewired is included if needed
    # (T7 rewires flow FP on existing flow; check if selected procs reference any T7-rewired flow)
    t7_flow_ids = {x["flow_id"] for x in st["t7_rewired_flows"]}
    for uid in list(selected_procs):
        exs = p3.ensure_list(cleaned_procs[uid]["json_ordered"]["processDataSet"]["exchanges"]["exchange"])
        for ex in exs:
            fid = str(ex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid in t7_flow_ids and fid not in pilot_update_flows and fid in bafu_flows_raw:
                if len(selected_new_flows) + len(pilot_update_flows) + len(selected_procs) < 25:
                    pilot_update_flows.append(fid)

    assert len(selected_new_flows) + len(pilot_update_flows) + len(selected_procs) <= 25
    return sorted(selected_new_flows), sorted(set(pilot_update_flows)), selected_procs


def main() -> int:
    DECISIONS_DIR.mkdir(parents=True, exist_ok=True)
    REHEARSAL_DIR.mkdir(parents=True, exist_ok=True)

    print("[P4] Building deterministic cleaned BAFU state via p3_design_and_sim_all...")
    st = p3.build_cleaned_bafu_state()
    bafu_flows_raw = st["bafu_flows_raw"]
    bafu_procs_raw = st["bafu_procs_raw"]
    cleaned_flows = st["cleaned_flows"]
    cleaned_procs = st["cleaned_procs"]
    t4_ef_map = st["t4_ef_map"]
    r13a_new_flow_records = st["r13a_new_flow_records"]
    r13a_pair_usage = st["r13a_pair_usage"]
    r13a_target_procs = st["r13a_target_procs"]
    r13a_empty_loc_fallbacks = st["r13a_empty_loc_fallbacks"]
    proc_change_tags = st["proc_change_tags"]
    flow_change_tags = st["flow_change_tags"]

    manifest_summaries: dict[str, Any] = {}

    # -------------------------------------------------------------------------
    # 1. Wave 0 (T2): 7 Oct test draft procs + 3 parent st=0 models + DummyWasteTreatment
    # -------------------------------------------------------------------------
    w0_rows: list[dict[str, Any]] = []
    for i, rec in enumerate(sorted(st["extra_oct_procs"], key=lambda x: x["id"]), start=1):
        pid = rec["id"].lower()
        pver = rec["version"].strip()
        bn = p3.get_en(
            rec["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName")
        )
        w0_rows.append(
            make_row(
                decision_id=f"W0-T2-PROC-{i:03d}",
                scope_type="ENTITY",
                tier="T1",
                action="DELETE_BAFU_DRAFT",
                entity_key=f"processes:{pid}@{pver}",
                max_procs=1,
                before_raw=f"Oct-2026 non-source test draft process: {bn}",
                after_raw="DELETED (owner st=0 draft only; 0 active reviews)",
                evidence_quote="Absent from BAFU-2026-v1 XML zip (11,947 real processes); created Oct-2026 in rehearsal.",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    for i, (mid, mver, mname) in enumerate(WAVE0_REHEARSAL_MODELS, start=1):
        w0_rows.append(
            make_row(
                decision_id=f"W0-T2-MODEL-{i:03d}",
                scope_type="ENTITY",
                tier="T1",
                action="DELETE_BAFU_DRAFT",
                entity_key=f"lifecyclemodels:{mid}@{mver}",
                max_procs=1,
                before_raw=f"Oct-2026 st=0 rehearsal lifecyclemodel: {mname}",
                after_raw="DELETED (parent of Oct-2026 test draft processes; 0 active reviews)",
                evidence_quote="Live DB st=0 BAFU rehearsal lifecyclemodel referencing Oct-2026 non-source processes.",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    dummy_id = "ce3ed05b-5a70-582f-b09c-8c3d93457b25"
    dummy_ver = bafu_flows_raw[dummy_id]["version"].strip()
    w0_rows.append(
        make_row(
            decision_id="W0-T2-FLOW-001",
            scope_type="ENTITY",
            tier="T1",
            action="ENTITY_SURGERY",
            entity_key=f"flows:{dummy_id}@{dummy_ver}",
            max_procs=1,
            before_raw="DummyWasteTreatment [rule_verification=None; invalid name.flowProperties + 1900 sentinel ts]",
            after_raw="DummyWasteTreatment [removed name.flowProperties + fixed ts=2026-07-25T00:00:00.000Z; dual-schema PASS]",
            evidence_quote="Only BAFU flow with rule_verification=None; repaired cleanly without losing references.",
            auto_risk_flags="NON_DBCF_OWNER",
            matched_rule="R13",
        )
    )
    manifest_summaries["wave0_t2"] = write_decisions_csv(DECISIONS_DIR / "wave0_t2_decisions.csv", w0_rows)

    # -------------------------------------------------------------------------
    # 2. Wave 1A (T1 / T3 / R13-A): 10 empty-loc fallbacks + Hot rolling QRef + 4,458 geo flows
    # -------------------------------------------------------------------------
    w1_r13a_rows: list[dict[str, Any]] = []
    # Top priority for human review: 10 empty-loc electricity, production mix fallbacks!
    for i, fb in enumerate(r13a_empty_loc_fallbacks, start=1):
        pid = fb["process_uuid"]
        pver = bafu_procs_raw[pid]["version"].strip()
        cfid = fb["collapsed_flow_id"]
        cver = bafu_flows_raw[cfid]["version"].strip()
        loc = fb["fallback_loc"]
        new_fid = st["r13a_geo_flow_id"][(cfid, loc)]
        new_ver = cleaned_flows[new_fid]["version"]
        w1_r13a_rows.append(
            make_row(
                decision_id=f"W1-R13A-FALLBACK-{i:03d}",
                scope_type="ENTITY",
                tier="T1",
                action="REPOINT_EXCHANGE",
                entity_key=f"processes:{pid}@{pver}",
                exchange_iid=fb["exchange_iid"],
                from_key=f"{cfid}@{cver}",
                to_key=f"{new_fid}@{new_ver}",
                max_procs=1,
                max_edges=1,
                before_raw=f"electricity, production mix [empty source exchange@location -> collapsed {cfid}]",
                after_raw=f"electricity, production mix [fallback to process geography={loc} -> {new_fid}]",
                evidence_quote="Source XML exchange@location is blank; fell back to parent process geography.",
                auto_risk_flags="NON_DBCF_OWNER|EMPTY_SOURCE_LOC_FALLBACK",
                matched_rule="R13",
            )
        )
    # Hot rolling QRef Redline 1
    hr_id = "410bb294-5c41-3954-963d-51e9e00acba1"
    hr_ver = bafu_procs_raw[hr_id]["version"].strip()
    w1_r13a_rows.append(
        make_row(
            decision_id="W1-T1-QREF-001",
            scope_type="ENTITY",
            tier="T1",
            action="ENTITY_SURGERY",
            entity_key=f"processes:{hr_id}@{hr_ver}",
            exchange_iid="53",
            max_procs=1,
            before_raw="Hot rolling, steel [QRef=iid 22 Elementary flow Aluminium 1.3E-7 kg -> Redline 1 violation]",
            after_raw="Hot rolling, steel [QRef=iid 53 Product flow 1 kg Hot rolling, steel]",
            evidence_quote="BAFU 2026 v1 XML outputGroup=0 is iid=53 (1 kg Hot rolling, steel).",
            auto_risk_flags="NON_DBCF_OWNER",
            matched_rule="R13",
        )
    )
    # All 4,458 restored R13-A geo flows (100% reused 2025 v2 UUIDs, 0 live DB collisions)
    for i, rec in enumerate(
        sorted(r13a_new_flow_records, key=lambda r: (-r13a_pair_usage[(r["parent_collapsed_id"], r["orig_loc"])], r["id"])),
        start=1,
    ):
        cfid = rec["parent_collapsed_id"]
        loc = rec["orig_loc"]
        cver = bafu_flows_raw[cfid]["version"].strip()
        en = p3.get_en(rec["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        edges = r13a_pair_usage[(cfid, loc)]
        procs = len(r13a_target_procs[(cfid, loc)])
        w1_r13a_rows.append(
            make_row(
                decision_id=f"W1-R13A-GEO-{i:04d}",
                scope_type="ENTITY",
                tier="T1",
                action="CREATE_GEO_FLOW",
                entity_key=f"flows:{rec['id']}@{rec['version']}",
                from_key=f"{cfid}@{cver}",
                to_key=f"{rec['id']}@{rec['version']}",
                max_procs=max(procs, 1),
                max_edges=edges,
                before_raw=f"Collapsed product flow {cfid} ({en}) merging multiple geographies",
                after_raw=f"Restored geo flow {rec['id']} ({en} [{loc}]; reused 2025 v2 UUID, 0 DB collisions)",
                evidence_quote=f"BAFU 2026 v1 XML exchange@location={loc} across {edges} exchanges / {procs} processes.",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    manifest_summaries["wave1_t1_r13a"] = write_decisions_csv(
        DECISIONS_DIR / "wave1_t1_r13a_decisions.csv", w1_r13a_rows
    )

    # -------------------------------------------------------------------------
    # 3. Wave 1B (T6 Units): Exact affected processes per deterministic physical conversion rule
    # -------------------------------------------------------------------------
    t6_rule_meta: list[tuple[str, str, str, str]] = [
        ("t6_freight_tkm_fix_div1000", "R3", "Freight tkm -> t*km (revert Sep-14 x1000 bug: divide by 1000)", "9 QRefs + 6,157 consumer exchanges over-scaled x1000"),
        ("t6_elec_kWh_to_MJ_x3.6", "R3", "Electricity kWh -> MJ (multiply by 3.6)", "Source XML kWh left unscaled at 1.0 under MJ FlowProperty"),
        ("t6_length_km_to_m_x1000", "R3", "Length km -> m (multiply by 1000)", "Source XML km left unscaled at 1.0 under m FlowProperty"),
        ("t6_area_ha_to_m2_x10000", "R3", "Area ha -> m2 (multiply by 10000)", "Source XML ha left unscaled at 1.0 under m2 FlowProperty"),
        ("t6_t7_time_hr_to_public_h", "R3", "Time hr -> public h (8f403f24; x8760 from a -> 1.0 h)", "87 a->hr QRef verification med=0.9860 (96.55% within ±10%)"),
        ("ef_unit_fix:R3_Bq_to_kBq_div1000", "R3", "Radionuclide Bq -> kBq (divide by 1000)", "3,171 source Bq exchanges left unscaled under kBq FP"),
        ("ef_unit_fix:R3_water_kg_to_m3_div1000", "R3", "Water mass kg -> volume m3 (divide by 1000)", "Exact R3 liquid water density 1000 kg = 1 m3"),
        ("ef_unit_fix:R3_water_m3_to_kg_x1000", "R3", "Water volume m3 -> mass kg (multiply by 1000)", "Exact R3 liquid water density 1 m3 = 1000 kg"),
    ]
    # Include all R3 LHV rules too
    for k in sorted(st["t6_rule_procs"].keys()):
        if k.startswith("ef_unit_fix:R3_LHV_"):
            t6_rule_meta.append((k, "R3", f"Fossil resource {k.split(':', 1)[1]} -> MJ", "Exact R3 BAFU/EF 3.1 lower heating value conversion"))

    w1_t6_rows: list[dict[str, Any]] = []
    t6_idx = 0
    for rule_key, r_atom, desc, ev in t6_rule_meta:
        procs = sorted(st["t6_rule_procs"].get(rule_key, set()))
        for uid in procs:
            t6_idx += 1
            pver = bafu_procs_raw[uid]["version"].strip()
            pnm = p3.get_en(
                bafu_procs_raw[uid]["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName")
            )
            w1_t6_rows.append(
                make_row(
                    decision_id=f"W1-T6-{t6_idx:05d}",
                    scope_type="ENTITY",
                    tier="T1",
                    action="EDIT_AMOUNT",
                    entity_key=f"processes:{uid}@{pver}",
                    max_procs=1,
                    before_raw=f"{pnm} [unaligned physical unit under {rule_key}]",
                    after_raw=f"{pnm} [{desc}]",
                    evidence_quote=ev,
                    auto_risk_flags="NON_DBCF_OWNER|UNIT_DIFF",
                    matched_rule=f"{r_atom}+R13",
                )
            )
    manifest_summaries["wave1_t6_units"] = write_decisions_csv(
        DECISIONS_DIR / "wave1_t6_units_decisions.csv", w1_t6_rows
    )

    # -------------------------------------------------------------------------
    # 4. Wave 2A (T4 Elementary Flows): ALL 3,329 private EFs (R3 & Tier-2 & Unmatched sorted to TOP!)
    # -------------------------------------------------------------------------
    def t4_sort_key(info: dict[str, Any]) -> tuple[int, int, str]:
        if not info["matched"]:
            pri = 1  # High-ref unmatched private compartment repairs near top
        elif info["scale_rule"] != "exact_fp_1to1":
            pri = 0  # R3 unit conversions AT VERY TOP for human audit!
        elif info["match_tier"].startswith("T4_tier2_"):
            pri = 2  # Tier-2 synonym / canonical alias next
        else:
            pri = 3  # Tier-1 exact CAS/name+compartment
        return (pri, -int(info["bafu_refs"]), info["bafu_flow_id"])

    w2_t4_rows: list[dict[str, Any]] = []
    for i, info in enumerate(sorted(t4_ef_map.values(), key=t4_sort_key), start=1):
        bfid = info["bafu_flow_id"]
        bver = bafu_flows_raw[bfid]["version"].strip()
        n_procs = len(st["t4_ef_procs"].get(bfid, set()))
        n_edges = int(info["bafu_refs"])
        if info["matched"]:
            flags = ["NON_DBCF_OWNER"]
            if info["scale_rule"] != "exact_fp_1to1":
                flags.append("UNIT_DIFF")
            if info["match_tier"].startswith("T4_tier2_"):
                flags.append("SYNONYM_OR_ALIAS_MATCH")
            rule = "R3+R13" if info["scale_rule"] != "exact_fp_1to1" else "R1+R13"
            w2_t4_rows.append(
                make_row(
                    decision_id=f"W2-T4-EF-{i:04d}",
                    scope_type="FLOW_RULE",
                    tier="T1",
                    action="BULK_REPOINT_TO_ELEM",
                    from_key=f"{bfid}@{bver}",
                    to_key=f"{info['target_public_id']}@{info['target_public_ver']}",
                    max_procs=max(n_procs, 1),
                    max_edges=max(n_edges, 1),
                    before_raw=(
                        f"BAFU private EF: {info['bafu_name']} [CAS={info['bafu_cas'] or '-'}, "
                        f"src={info['src_dir']}|{info['src_comp']}, unit={info['src_unit']}]"
                    ),
                    after_raw=(
                        f"Public st=100 EF: {info['target_public_name']} [comp={info['target_public_comp']}, "
                        f"unit={info['target_public_unit']}, scale={info['amount_scale_from_src']} ({info['scale_rule']}), "
                        f"ef31_char={info['is_ef31_char']}, nonreg_default={info['is_nonreg_default']}]"
                    ),
                    evidence_quote=(
                        f"tier={info['match_tier']}; comp_fallback={info['comp_fallback_level']}; "
                        f"true compartment recovered via 1:1 ordinal zip with BAFU-2026-v1 XML."
                    ),
                    auto_risk_flags="|".join(flags),
                    matched_rule=rule,
                )
            )
        else:
            w2_t4_rows.append(
                make_row(
                    decision_id=f"W2-T4-PRIV-{i:04d}",
                    scope_type="ENTITY",
                    tier="T1",
                    action="ENTITY_SURGERY",
                    entity_key=f"flows:{bfid}@{bver}",
                    max_procs=1,
                    max_edges=n_edges,
                    before_raw=(
                        f"Unmatched BAFU private EF: {info['bafu_name']} [CAS={info['bafu_cas'] or '-'}, "
                        f"corrupted DB comp; true XML={info['src_dir']}|{info['src_comp']}]"
                    ),
                    after_raw=(
                        f"Retain private st=0 EF with repaired ILCD compartment={info['target_public_comp'] or 'keep'} "
                        f"(queue public catalog addition separately)"
                    ),
                    evidence_quote="No same-medium exact public st=100 EF match; repaired compartment preserves scientific fidelity.",
                    auto_risk_flags="NON_DBCF_OWNER|UNMATCHED_PRIVATE_EF",
                    matched_rule="R13",
                    next_route="EXEC_NOW|ROUTE_BAFU_OWNER_DRAFT_SQL|ROUTE_DATA_WORKSPACE_DEMAND",
                )
            )
    manifest_summaries["wave2_t4_ef"] = write_decisions_csv(
        DECISIONS_DIR / "wave2_t4_ef_decisions.csv", w2_t4_rows
    )

    # -------------------------------------------------------------------------
    # 5. Wave 2B (T8 Dual-Schema): 5 Water CPC + DummyWasteTreatment + sentinel timestamps
    # -------------------------------------------------------------------------
    w2_t8_rows: list[dict[str, Any]] = []
    t8_idx = 0
    # Non-sentinel flow fixes FIRST
    for fid in sorted(cleaned_flows.keys()):
        if fid not in bafu_flows_raw:
            continue
        fl = flow_change_tags.get(fid, [])
        if "t8_fix_cpc_natural_water_18000" in fl or "t2_t8_remove_redundant_name_flowProperties" in fl:
            t8_idx += 1
            fver = bafu_flows_raw[fid]["version"].strip()
            fnm = p3.get_en(cleaned_flows[fid]["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
            w2_t8_rows.append(
                make_row(
                    decision_id=f"W2-T8-FLOW-{t8_idx:05d}",
                    scope_type="ENTITY",
                    tier="T1",
                    action="ENTITY_SURGERY",
                    entity_key=f"flows:{fid}@{fver}",
                    max_procs=1,
                    before_raw=f"{fnm} [non-sentinel schema violation]",
                    after_raw=f"{fnm} [{'; '.join(fl)} -> dual-schema PASS]",
                    evidence_quote="Verified 0 blocking & 0 advisory violations against tidas-toolkit + tidas-spec.",
                    auto_risk_flags="NON_DBCF_OWNER",
                    matched_rule="R13",
                )
            )
    # 207 process sentinel timestamps
    for uid in sorted(cleaned_procs.keys()):
        if "t8_proc_sentinel_ts" in proc_change_tags[uid]:
            t8_idx += 1
            pver = bafu_procs_raw[uid]["version"].strip()
            pnm = p3.get_en(bafu_procs_raw[uid]["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName"))
            w2_t8_rows.append(
                make_row(
                    decision_id=f"W2-T8-PROC-{t8_idx:05d}",
                    scope_type="ENTITY",
                    tier="T0",
                    action="ENTITY_SURGERY",
                    entity_key=f"processes:{uid}@{pver}",
                    max_procs=1,
                    before_raw=f"{pnm} [common:timeStamp=1900-01-01T00:00:00.000Z]",
                    after_raw=f"{pnm} [common:timeStamp=2026-07-25T00:00:00.000Z]",
                    evidence_quote="Sentinel 1900 timestamp fails TIDAS schema dateTime constraint.",
                    auto_risk_flags="NON_DBCF_OWNER",
                    matched_rule="R13",
                )
            )
    # Retained existing flows with sentinel timestamp only
    for fid in sorted(cleaned_flows.keys()):
        if fid not in bafu_flows_raw:
            continue
        fl = flow_change_tags.get(fid, [])
        if "t8_fix_sentinel_timestamp" in fl and "t8_fix_cpc_natural_water_18000" not in fl and "t2_t8_remove_redundant_name_flowProperties" not in fl:
            t8_idx += 1
            fver = bafu_flows_raw[fid]["version"].strip()
            fnm = p3.get_en(cleaned_flows[fid]["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
            w2_t8_rows.append(
                make_row(
                    decision_id=f"W2-T8-FLOW-{t8_idx:05d}",
                    scope_type="ENTITY",
                    tier="T0",
                    action="ENTITY_SURGERY",
                    entity_key=f"flows:{fid}@{fver}",
                    max_procs=1,
                    before_raw=f"{fnm} [common:timeStamp=1900-01-01T00:00:00.000Z]",
                    after_raw=f"{fnm} [common:timeStamp=2026-07-25T00:00:00.000Z]",
                    evidence_quote="Sentinel 1900 timestamp fails TIDAS schema dateTime constraint.",
                    auto_risk_flags="NON_DBCF_OWNER",
                    matched_rule="R13",
                )
            )
    manifest_summaries["wave2_t8_schema"] = write_decisions_csv(
        DECISIONS_DIR / "wave2_t8_schema_decisions.csv", w2_t8_rows
    )

    # -------------------------------------------------------------------------
    # 6. Wave 3A (T7 + T9 + T10): FP convergence, hygiene, reviewed public ZH
    # -------------------------------------------------------------------------
    w3_rows: list[dict[str, Any]] = []
    w3_idx = 0
    for rec in st["t7_rewired_flows"]:
        w3_idx += 1
        fid = rec["flow_id"]
        fver = rec["version"]
        fnm = p3.get_en(cleaned_flows[fid]["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        w3_rows.append(
            make_row(
                decision_id=f"W3-T7-FLOW-{w3_idx:05d}",
                scope_type="ENTITY",
                tier="T1",
                action="ENTITY_SURGERY",
                entity_key=f"flows:{fid}@{fver}",
                max_procs=1,
                before_raw=f"{fnm} [private BAFU FP (da11d28f/c0348b87/e28b6b3e)]",
                after_raw=f"{fnm} [converged to public st=100 FP ({rec['changes']})]",
                evidence_quote="Eliminates duplicate private FP/UG while retaining only genuine BAFU-only Person*distance & Length*time.",
                auto_risk_flags="NON_DBCF_OWNER|FLOW_PROPERTY_DIFF",
                matched_rule="R13",
            )
        )
    for uid in sorted(cleaned_procs.keys()):
        tset = proc_change_tags[uid]
        w3_tags = sorted(t for t in tset if t in ("t9_steel_source_ref", "t9_foundry_locator", "t9_terminal_uuid", "t10_proc_zh"))
        if not w3_tags:
            continue
        w3_idx += 1
        pver = bafu_procs_raw[uid]["version"].strip()
        pnm = p3.get_en(bafu_procs_raw[uid]["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName"))
        tier = "T0" if set(w3_tags).issubset({"t9_terminal_uuid", "t9_foundry_locator"}) else "T1"
        w3_rows.append(
            make_row(
                decision_id=f"W3-T9T10-PROC-{w3_idx:05d}",
                scope_type="ENTITY",
                tier=tier,
                action="ENTITY_SURGERY",
                entity_key=f"processes:{uid}@{pver}",
                max_procs=1,
                before_raw=f"{pnm} [pre-Wave3 hygiene/bilingual state]",
                after_raw=f"{pnm} [applied: {', '.join(w3_tags)}]",
                evidence_quote="T9 deterministic hygiene (portable archive locator / steel ref 64d973ef / strip UUID tail) & T10 reviewed public st=100 ZH only.",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    manifest_summaries["wave3_t7_t9_t10"] = write_decisions_csv(
        DECISIONS_DIR / "wave3_t7_t9_t10_decisions.csv", w3_rows
    )

    # -------------------------------------------------------------------------
    # 7. Wave 3B (T11 Post-Cleaning Zero-Inbound Orphans — Separate T2 Approval!)
    # -------------------------------------------------------------------------
    referenced_bafu_flows: set[str] = set()
    referenced_bafu_sources: set[str] = set()
    referenced_bafu_fps: set[str] = set()
    for uid, prow in cleaned_procs.items():
        pds = prow["json_ordered"]["processDataSet"]
        for ex in p3.ensure_list(pds["exchanges"]["exchange"]):
            fid = str(ex["referenceToFlowDataSet"]["@refObjectId"]).lower()
            if fid in cleaned_flows:
                referenced_bafu_flows.add(fid)
        dstr = (pds.get("modellingAndValidation") or {}).get("dataSourcesTreatmentAndRepresentativeness") or {}
        for sref in p3.ensure_list(dstr.get("referenceToDataSource")):
            if isinstance(sref, dict) and sref.get("@refObjectId"):
                referenced_bafu_sources.add(str(sref["@refObjectId"]).lower())
    for fid, frow in cleaned_flows.items():
        referenced_bafu_fps.add(p3.get_flow_ref_fp_id(frow["json_ordered"]))

    orphan_flows = sorted(set(bafu_flows_raw.keys()) - referenced_bafu_flows)
    orphan_sources = sorted(
        sid
        for sid, srow in st["bafu_sources"].items()
        if srow.get("state_code") == 0 and sid not in referenced_bafu_sources and sid not in BAFU_ST100_READONLY_IDS
    )
    orphan_fps = sorted(
        (r["id"].lower(), r["version"].strip())
        for r in st["bafu_fps"]
        if r.get("state_code", 0) == 0
        and (
            r["id"].lower() not in referenced_bafu_fps
            or (
                r["version"].strip() == "00.00.001"
                and r["id"].lower()
                in {
                    p3.PRIV_FP_TIME_A,
                    p3.PRIV_FP_AMT_TKM,
                    p3.PRIV_FP_AMT_KM,
                    "ccaf6424-b648-51b7-9cba-3c349302c6a3",
                    "fd9d0d42-3655-5f1d-aa2f-e9ae1134fc82",
                    "29fe5495-0024-590a-9ab2-c46b72519e31",
                    "bd69e542-6a50-524c-8d04-195b1ec23150",
                }
            )
        )
    )
    retained_ug_ids = {"7a8c3137-d442-5022-9c11-4023a5c219fc", "8a1e27de-c1e7-5049-94bd-6c7ba80f52d1"}
    orphan_ugs = sorted(
        (r["id"].lower(), r["version"].strip())
        for r in st["bafu_ugs"]
        if r.get("state_code", 0) == 0
        and not (r["id"].lower() in retained_ug_ids and r["version"].strip() == "01.00.000")
    )

    w3_orph_rows: list[dict[str, Any]] = []
    oidx = 0
    for fid in orphan_flows:
        oidx += 1
        fver = bafu_flows_raw[fid]["version"].strip()
        reason = "retired collapsed product flow (replaced by R13-A geo flows)" if fid in st["retired_collapsed_flows"] else "retired private EF (remapped to public st=100 EF)"
        fnm = p3.get_en(bafu_flows_raw[fid]["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        w3_orph_rows.append(
            make_row(
                decision_id=f"W3-T11-FLOW-{oidx:05d}",
                scope_type="ENTITY",
                tier="T2",
                action="DELETE_BAFU_ORPHAN",
                entity_key=f"flows:{fid}@{fver}",
                max_procs=1,
                before_raw=f"BAFU st=0 flow {fnm} ({reason})",
                after_raw="DELETED post-Waves 1-2 after live 0-inbound verification",
                evidence_quote="Sim-All confirmed 0 inbound references across all 11,947 processes; re-verified live before DELETE.",
                auto_risk_flags="NON_DBCF_OWNER|REQUIRES_ZERO_INBOUND_CHECK",
                matched_rule="R13",
            )
        )
    for sid in orphan_sources:
        oidx += 1
        sver = st["bafu_sources"][sid]["version"].strip()
        w3_orph_rows.append(
            make_row(
                decision_id=f"W3-T11-SRC-{oidx:05d}",
                scope_type="ENTITY",
                tier="T2",
                action="DELETE_BAFU_ORPHAN",
                entity_key=f"sources:{sid}@{sver}",
                max_procs=1,
                before_raw=f"BAFU st=0 unreferenced source {sid}@{sver}",
                after_raw="DELETED (st=100 read-only sources 82bc2e49 & 16938856 strictly excluded)",
                evidence_quote="Zero inbound references across all BAFU st=0 datasets; state_code=0 only.",
                auto_risk_flags="NON_DBCF_OWNER|REQUIRES_ZERO_INBOUND_CHECK",
                matched_rule="R13",
            )
        )
    for fpid, fpver in orphan_fps:
        oidx += 1
        w3_orph_rows.append(
            make_row(
                decision_id=f"W3-T11-FP-{oidx:05d}",
                scope_type="ENTITY",
                tier="T2",
                action="DELETE_BAFU_ORPHAN",
                entity_key=f"flowproperties:{fpid}@{fpver}",
                max_procs=1,
                before_raw=f"BAFU st=0 superseded/duplicate flowproperty {fpid}@{fpver}",
                after_raw="DELETED after T7 convergence to public st=100 FPs",
                evidence_quote="Zero inbound flow references post-T7; genuine BAFU-only Person*distance & Length*time retained.",
                auto_risk_flags="NON_DBCF_OWNER|REQUIRES_ZERO_INBOUND_CHECK",
                matched_rule="R13",
            )
        )
    for ugid, ugver in orphan_ugs:
        oidx += 1
        w3_orph_rows.append(
            make_row(
                decision_id=f"W3-T11-UG-{oidx:05d}",
                scope_type="ENTITY",
                tier="T2",
                action="DELETE_BAFU_ORPHAN",
                entity_key=f"unitgroups:{ugid}@{ugver}",
                max_procs=1,
                before_raw=f"BAFU st=0 superseded/duplicate unitgroup {ugid}@{ugver}",
                after_raw="DELETED after T7 convergence (retained 7a8c3137 & 8a1e27de only)",
                evidence_quote="Zero inbound flowproperty references post-T7.",
                auto_risk_flags="NON_DBCF_OWNER|REQUIRES_ZERO_INBOUND_CHECK",
                matched_rule="R13",
            )
        )
    manifest_summaries["wave3_t11_orphans"] = write_decisions_csv(
        DECISIONS_DIR / "wave3_t11_orphans_decisions.csv", w3_orph_rows
    )

    # -------------------------------------------------------------------------
    # 8. Select Self-Closed 25-Row Pilot / P4.2 Rehearsal Shard & Build Manifest + SQL Pack
    # -------------------------------------------------------------------------
    pilot_new_flows, pilot_upd_flows, pilot_upd_procs = select_pilot_25_shard(st)
    total_pilot = len(pilot_new_flows) + len(pilot_upd_flows) + len(pilot_upd_procs)
    print(
        f"[P4] Selected 25-row Pilot Shard (total={total_pilot}): "
        f"new_geo_flows={len(pilot_new_flows)}, upd_flows={len(pilot_upd_flows)}, upd_procs={len(pilot_upd_procs)}"
    )

    pilot_rows: list[dict[str, Any]] = []
    pilot_item_ids: dict[tuple[str, str], str] = {}
    p_idx = 0
    for fid in pilot_new_flows:
        p_idx += 1
        did = f"PILOT25-NF-{p_idx:02d}"
        rec = cleaned_flows[fid]
        pilot_item_ids[("new_flow", fid)] = did
        en = p3.get_en(rec["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        pilot_rows.append(
            make_row(
                decision_id=did,
                scope_type="ENTITY",
                tier="T1",
                action="CREATE_GEO_FLOW",
                entity_key=f"flows:{fid}@{rec['version']}",
                from_key=f"{rec['parent_collapsed_id']}@{bafu_flows_raw[rec['parent_collapsed_id']]['version'].strip()}",
                to_key=f"{fid}@{rec['version']}",
                max_procs=1,
                before_raw=f"Collapsed product flow {rec['parent_collapsed_id']} ({en})",
                after_raw=f"Restored R13-A geo flow {fid} ({en} [{rec['orig_loc']}])",
                evidence_quote="Reuses exact BAFU 2025 v2 UUID (0 live DB collisions); referenced by pilot processes.",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    for fid in pilot_upd_flows:
        p_idx += 1
        did = f"PILOT25-UF-{p_idx:02d}"
        rec = cleaned_flows[fid]
        pilot_item_ids[("upd_flow", fid)] = did
        en = p3.get_en(rec["json_ordered"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"].get("baseName"))
        pilot_rows.append(
            make_row(
                decision_id=did,
                scope_type="ENTITY",
                tier="T1",
                action="ENTITY_SURGERY",
                entity_key=f"flows:{fid}@{rec['version']}",
                max_procs=1,
                before_raw=f"BAFU st=0 flow {en} [pre-cleaning schema/FP defects]",
                after_raw=f"BAFU st=0 flow {en} [{'; '.join(flow_change_tags.get(fid, []))}]",
                evidence_quote="Dual-schema verified (0 blocking, 0 advisory).",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R13",
            )
        )
    for uid in pilot_upd_procs:
        p_idx += 1
        did = f"PILOT25-UP-{p_idx:02d}"
        rec = cleaned_procs[uid]
        pilot_item_ids[("upd_proc", uid)] = did
        en = p3.get_en(rec["json_ordered"]["processDataSet"]["processInformation"]["dataSetInformation"]["name"].get("baseName"))
        pilot_rows.append(
            make_row(
                decision_id=did,
                scope_type="ENTITY",
                tier="T1",
                action="ENTITY_SURGERY",
                entity_key=f"processes:{uid}@{rec['version']}",
                max_procs=1,
                before_raw=f"BAFU st=0 process {en} [pre-cleaning defects]",
                after_raw=f"BAFU st=0 process {en} [tags: {', '.join(sorted(proc_change_tags[uid]))}]",
                evidence_quote="Verified via Sim-All (Matrix passed, Dual Schema 100%, Closure 0).",
                auto_risk_flags="NON_DBCF_OWNER",
                matched_rule="R3+R13",
            )
        )

    pilot_csv_path = DECISIONS_DIR / "pilot25_decisions.csv"
    manifest_summaries["pilot25"] = write_decisions_csv(pilot_csv_path, pilot_rows)

    # -------------------------------------------------------------------------
    # 9. Live Read-Only Pre-Image Snapshot for Pilot 25 Rows + Rollback & Rehearsal SQL
    # -------------------------------------------------------------------------
    print("[P4] Fetching fresh live read-only pre-image rows & md5 locks for 25 pilot targets...")
    env = load_console_env()
    preimage_records: list[dict[str, Any]] = []
    live_flow_meta: dict[tuple[str, str], dict[str, Any]] = {}
    live_proc_meta: dict[tuple[str, str], dict[str, Any]] = {}

    with connect_readonly(env) as conn:
        with conn.cursor() as cur:
            # 1) Verify 0 pre-existing collisions for the new R13-A geo flows across ALL state_codes
            if pilot_new_flows:
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code "
                    "FROM public.flows WHERE id = ANY(%s::uuid[])",
                    (pilot_new_flows,),
                )
                collisions = cur.fetchall()
                if collisions:
                    raise RuntimeError(f"Unexpected live UUID collision on R13-A pilot flows: {collisions}")

            # 2) Fetch live pre-image for updated flows
            if pilot_upd_flows:
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code, "
                    "rule_verification, modified_at::text, md5(json_ordered::text), json_ordered::text "
                    "FROM public.flows WHERE id = ANY(%s::uuid[])",
                    (pilot_upd_flows,),
                )
                for rid, ver, uid, st_code, rv, mod_at, md5_hex, jtxt in cur.fetchall():
                    key = (rid.lower(), ver)
                    assert uid.lower() == BAFU_UID and st_code == 0, f"Scope mismatch on flow {key}: {uid}, {st_code}"
                    live_flow_meta[key] = {
                        "table": "flows",
                        "id": rid.lower(),
                        "version": ver,
                        "user_id": uid.lower(),
                        "state_code": st_code,
                        "rule_verification": rv,
                        "modified_at": mod_at,
                        "md5": md5_hex,
                        "json_ordered_text": jtxt,
                    }
                    preimage_records.append(live_flow_meta[key])

            # 3) Fetch live pre-image for updated processes
            if pilot_upd_procs:
                cur.execute(
                    "SELECT id::text, btrim(version::text), user_id::text, state_code, "
                    "rule_verification, modified_at::text, md5(json_ordered::text), json_ordered::text "
                    "FROM public.processes WHERE id = ANY(%s::uuid[])",
                    (pilot_upd_procs,),
                )
                for rid, ver, uid, st_code, rv, mod_at, md5_hex, jtxt in cur.fetchall():
                    key = (rid.lower(), ver)
                    assert uid.lower() == BAFU_UID and st_code == 0, f"Scope mismatch on proc {key}: {uid}, {st_code}"
                    live_proc_meta[key] = {
                        "table": "processes",
                        "id": rid.lower(),
                        "version": ver,
                        "user_id": uid.lower(),
                        "state_code": st_code,
                        "rule_verification": rv,
                        "modified_at": mod_at,
                        "md5": md5_hex,
                        "json_ordered_text": jtxt,
                    }
                    preimage_records.append(live_proc_meta[key])

            # 4) Verify 0 active reviews or flow_identity_scopes fences on BAFU
            cur.execute(
                "SELECT count(*) FROM util.dataset_flow_identity_scopes "
                "WHERE status IN ('sealed', 'running', 'primary_complete', 'derivatives_pending')"
            )
            active_scopes = int(cur.fetchone()[0])
            if active_scopes > 0:
                raise RuntimeError(f"Active flow_identity_scopes fence detected: {active_scopes}")

    # Verify every target row was fetched
    for fid in pilot_upd_flows:
        assert (fid, cleaned_flows[fid]["version"]) in live_flow_meta, f"Missing live flow {fid}"
    for uid in pilot_upd_procs:
        assert (uid, cleaned_procs[uid]["version"]) in live_proc_meta, f"Missing live proc {uid}"

    # Persist pre-image backup (compressed JSONL)
    preimage_path = REHEARSAL_DIR / "preimage_pilot25.jsonl.gz"
    with gzip.open(preimage_path, "wt", encoding="utf-8") as fh:
        for rec in preimage_records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # Offline dual-schema check on all 25 post-cleaned pilot JSON documents
    validator = vtd.TidasDocumentValidator.from_environment(profile="both", repo_root=CONSOLE_ROOT)
    for fid in pilot_new_flows + pilot_upd_flows:
        blk, adv = validator.validate_document(
            table="flows", dataset_id=fid, version=cleaned_flows[fid]["version"], doc=cleaned_flows[fid]["json_ordered"]
        )
        assert not blk and not adv, f"Pilot flow {fid} failed dual schema: {blk + adv}"
    for uid in pilot_upd_procs:
        blk, adv = validator.validate_document(
            table="processes",
            dataset_id=uid,
            version=cleaned_procs[uid]["version"],
            doc=cleaned_procs[uid]["json_ordered"],
            check_process_self_loop=True,
        )
        assert not blk and not adv, f"Pilot proc {uid} failed dual schema: {blk + adv}"

    # Build deterministic rollback SQL (`rollback_pilot25.sql`)
    rb_lines: list[str] = [
        "-- Deterministic Rollback SQL for P4.2/P4.3 Pilot 25-Row Shard",
        f"-- Generated UTC: {datetime.now(timezone.utc).isoformat()}",
        f"-- Scope: user_id = '{BAFU_UID}' AND state_code = 0 ONLY",
        "DO $$",
        "DECLARE",
        "  v_confirm_execute boolean := false; -- Flip to true ONLY when intentionally rolling back pilot25",
        "BEGIN",
        "  IF NOT v_confirm_execute THEN RAISE EXCEPTION 'Rollback aborted: v_confirm_execute is false'; END IF;",
        "END $$;",
        "SET LOCAL lock_timeout = '5s';",
        "SET LOCAL statement_timeout = '60s';",
    ]
    if pilot_upd_procs:
        rb_lines.append("CREATE TEMP TABLE _rb_procs (id text, version text, orig_rv boolean, orig_json jsonb) ON COMMIT DROP;")
        vals = []
        for uid in pilot_upd_procs:
            m = live_proc_meta[(uid, cleaned_procs[uid]["version"])]
            rv_sql = "NULL" if m["rule_verification"] is None else ("true" if m["rule_verification"] else "false")
            vals.append(f"  ({sql_quote(uid)}, {sql_quote(m['version'])}, {rv_sql}, {sql_quote(m['json_ordered_text'])}::jsonb)")
        rb_lines.append("INSERT INTO _rb_procs (id, version, orig_rv, orig_json) VALUES\n" + ",\n".join(vals) + ";")
        rb_lines.append(
            f"UPDATE public.processes AS p SET json_ordered = r.orig_json::json, rule_verification = r.orig_rv "
            f"FROM _rb_procs AS r WHERE p.id = r.id::uuid AND btrim(p.version::text) = r.version "
            f"AND p.user_id = '{BAFU_UID}'::uuid AND p.state_code = 0;"
        )
    if pilot_upd_flows:
        rb_lines.append("CREATE TEMP TABLE _rb_flows (id text, version text, orig_rv boolean, orig_json jsonb) ON COMMIT DROP;")
        vals = []
        for fid in pilot_upd_flows:
            m = live_flow_meta[(fid, cleaned_flows[fid]["version"])]
            rv_sql = "NULL" if m["rule_verification"] is None else ("true" if m["rule_verification"] else "false")
            vals.append(f"  ({sql_quote(fid)}, {sql_quote(m['version'])}, {rv_sql}, {sql_quote(m['json_ordered_text'])}::jsonb)")
        rb_lines.append("INSERT INTO _rb_flows (id, version, orig_rv, orig_json) VALUES\n" + ",\n".join(vals) + ";")
        rb_lines.append(
            f"UPDATE public.flows AS f SET json_ordered = r.orig_json::json, rule_verification = r.orig_rv "
            f"FROM _rb_flows AS r WHERE f.id = r.id::uuid AND btrim(f.version::text) = r.version "
            f"AND f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0;"
        )
    if pilot_new_flows:
        rb_lines.append("CREATE TEMP TABLE _rb_del_new_flows (id text, version text) ON COMMIT DROP;")
        vals = [f"  ({sql_quote(fid)}, {sql_quote(cleaned_flows[fid]['version'])})" for fid in pilot_new_flows]
        rb_lines.append("INSERT INTO _rb_del_new_flows (id, version) VALUES\n" + ",\n".join(vals) + ";")
        rb_lines.append(
            f"DELETE FROM public.flows AS f USING _rb_del_new_flows AS r "
            f"WHERE f.id = r.id::uuid AND btrim(f.version::text) = r.version "
            f"AND f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0;"
        )
    rollback_sql_path = REHEARSAL_DIR / "rollback_pilot25.sql"
    rollback_sql_path.write_text("\n".join(rb_lines) + "\n", encoding="utf-8")

    # Build P4.2 Live Rollback Rehearsal SQL (`01-rehearsal-pilot25.sql`, NO inner COMMIT!)
    sql_lines: list[str] = [
        "-- P4.2 Live Rollback Rehearsal SQL Pack (Representative 25-Row Self-Closed Pilot Shard)",
        f"-- Generated UTC: {datetime.now(timezone.utc).isoformat()}",
        f"-- Authorized Scope: Plan Revision v3.6 BAFU owner-draft (user_id='{BAFU_UID}', state_code=0)",
        f"-- Entities: {len(pilot_new_flows)} new R13-A geo flows + {len(pilot_upd_flows)} updated flows + {len(pilot_upd_procs)} updated processes = {total_pilot} (<= 25)",
        "-- NOTE: Contains NO inner BEGIN/COMMIT; intended for `run_sql_pack.py execute --scope-profile bafu-owner-draft --rehearsal-rollback`.",
        "DO $$",
        "DECLARE",
        "  v_confirm_execute boolean := true;",
        "  v_active_scopes integer := 0;",
        "BEGIN",
        "  IF NOT v_confirm_execute THEN",
        "    RAISE EXCEPTION 'Execution aborted: v_confirm_execute is false';",
        "  END IF;",
        "  SELECT count(*) INTO v_active_scopes",
        "    FROM util.dataset_flow_identity_scopes",
        "    WHERE status IN ('sealed', 'running', 'primary_complete', 'derivatives_pending');",
        "  IF v_active_scopes > 0 THEN",
        "    RAISE EXCEPTION 'Aborted: % active dataset_flow_identity_scopes fence(s)', v_active_scopes;",
        "  END IF;",
        "END $$;",
        "",
        "SET LOCAL lock_timeout = '5s';",
        "SET LOCAL statement_timeout = '60s';",
        "",
    ]

    # 1) New R13-A geo flows temp table + INSERT INTO public.flows
    if pilot_new_flows:
        sql_lines.append(
            "CREATE TEMP TABLE _bafu_new_flows (id text, version text, item_id text, action text, new_json jsonb) ON COMMIT DROP;"
        )
        vals = []
        for fid in pilot_new_flows:
            rec = cleaned_flows[fid]
            did = pilot_item_ids[("new_flow", fid)]
            jstr = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
            vals.append(
                f"  ({sql_quote(fid)}, {sql_quote(rec['version'])}, {sql_quote(did)}, 'CREATE_GEO_FLOW', {sql_quote(jstr)}::jsonb)"
            )
        sql_lines.append("INSERT INTO _bafu_new_flows (id, version, item_id, action, new_json) VALUES\n" + ",\n".join(vals) + ";")
        sql_lines.append(
            "INSERT INTO public.flows (id, version, user_id, state_code, json_ordered, rule_verification)\n"
            f"SELECT id::uuid, version, '{BAFU_UID}'::uuid, 0, new_json::json, true\n"
            "FROM _bafu_new_flows;"
        )
        sql_lines.append(
            "INSERT INTO private.command_audit_log (command, actor_user_id, target_table, target_id, target_version, payload)\n"
            f"SELECT 'bafu_fusion_sql_create_geo_flow', '{BAFU_UID}'::uuid, 'flows', id::uuid, version,\n"
            "       jsonb_build_object('decision_id', item_id, 'shard', 'pilot25_rehearsal', 'action', action)\n"
            "FROM _bafu_new_flows;"
        )
        sql_lines.append("")

    # 2) Updated flows temp table + FOR UPDATE + md5 lock + UPDATE public.flows
    if pilot_upd_flows:
        sql_lines.append(
            "CREATE TEMP TABLE _bafu_upd_flows (id text, version text, item_id text, expected_md5 text, orig_modified_at timestamptz, new_json jsonb) ON COMMIT DROP;"
        )
        vals = []
        for fid in pilot_upd_flows:
            rec = cleaned_flows[fid]
            m = live_flow_meta[(fid, rec["version"])]
            did = pilot_item_ids[("upd_flow", fid)]
            jstr = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
            vals.append(
                f"  ({sql_quote(fid)}, {sql_quote(rec['version'])}, {sql_quote(did)}, {sql_quote(m['md5'])}, {sql_quote(m['modified_at'])}::timestamptz, {sql_quote(jstr)}::jsonb)"
            )
        sql_lines.append(
            "INSERT INTO _bafu_upd_flows (id, version, item_id, expected_md5, orig_modified_at, new_json) VALUES\n"
            + ",\n".join(vals)
            + ";"
        )
        sql_lines.append(
            "SELECT f.id, btrim(f.version::text) AS version\n"
            "FROM public.flows AS f\n"
            "JOIN _bafu_upd_flows AS t ON f.id = t.id::uuid AND btrim(f.version::text) = t.version\n"
            f"WHERE f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5\n"
            "FOR UPDATE;"
        )
        sql_lines.append(
            "UPDATE public.flows AS f\n"
            "SET json_ordered = t.new_json::json, rule_verification = true\n"
            "FROM _bafu_upd_flows AS t\n"
            "WHERE f.id = t.id::uuid AND btrim(f.version::text) = t.version\n"
            f"  AND f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0 AND md5(f.json_ordered::text) = t.expected_md5;"
        )
        sql_lines.append(
            "INSERT INTO private.command_audit_log (command, actor_user_id, target_table, target_id, target_version, payload)\n"
            f"SELECT 'bafu_fusion_sql_save_draft', '{BAFU_UID}'::uuid, 'flows', id::uuid, version,\n"
            "       jsonb_build_object('decision_id', item_id, 'shard', 'pilot25_rehearsal', 'pre_md5', expected_md5)\n"
            "FROM _bafu_upd_flows;"
        )
        sql_lines.append("")

    # 3) Updated processes temp table + FOR UPDATE + md5 lock + UPDATE public.processes
    if pilot_upd_procs:
        sql_lines.append(
            "CREATE TEMP TABLE _bafu_upd_procs (id text, version text, item_id text, expected_md5 text, orig_modified_at timestamptz, new_json jsonb) ON COMMIT DROP;"
        )
        vals = []
        for uid in pilot_upd_procs:
            rec = cleaned_procs[uid]
            m = live_proc_meta[(uid, rec["version"])]
            did = pilot_item_ids[("upd_proc", uid)]
            jstr = json.dumps(rec["json_ordered"], ensure_ascii=False, separators=(",", ":"))
            vals.append(
                f"  ({sql_quote(uid)}, {sql_quote(rec['version'])}, {sql_quote(did)}, {sql_quote(m['md5'])}, {sql_quote(m['modified_at'])}::timestamptz, {sql_quote(jstr)}::jsonb)"
            )
        sql_lines.append(
            "INSERT INTO _bafu_upd_procs (id, version, item_id, expected_md5, orig_modified_at, new_json) VALUES\n"
            + ",\n".join(vals)
            + ";"
        )
        sql_lines.append(
            "SELECT p.id, btrim(p.version::text) AS version\n"
            "FROM public.processes AS p\n"
            "JOIN _bafu_upd_procs AS t ON p.id = t.id::uuid AND btrim(p.version::text) = t.version\n"
            f"WHERE p.user_id = '{BAFU_UID}'::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5\n"
            "FOR UPDATE;"
        )
        sql_lines.append(
            "UPDATE public.processes AS p\n"
            "SET json_ordered = t.new_json::json, rule_verification = true\n"
            "FROM _bafu_upd_procs AS t\n"
            "WHERE p.id = t.id::uuid AND btrim(p.version::text) = t.version\n"
            f"  AND p.user_id = '{BAFU_UID}'::uuid AND p.state_code = 0 AND md5(p.json_ordered::text) = t.expected_md5;"
        )
        sql_lines.append(
            "INSERT INTO private.command_audit_log (command, actor_user_id, target_table, target_id, target_version, payload)\n"
            f"SELECT 'bafu_fusion_sql_save_draft', '{BAFU_UID}'::uuid, 'processes', id::uuid, version,\n"
            "       jsonb_build_object('decision_id', item_id, 'shard', 'pilot25_rehearsal', 'pre_md5', expected_md5)\n"
            "FROM _bafu_upd_procs;"
        )
        sql_lines.append("")

    # 4) In-transaction live trigger/sync/scope/queue assertions!
    sql_lines.extend(
        [
            "DO $$",
            "DECLARE",
            "  v_nf_ok integer := 0;",
            "  v_uf_ok integer := 0;",
            "  v_up_ok integer := 0;",
            "  v_audit_ok integer := 0;",
            "  v_pgmq_enqueued integer := 0;",
            "BEGIN",
            f"  SELECT count(*) INTO v_nf_ok FROM public.flows f JOIN _bafu_new_flows t ON f.id = t.id::uuid AND btrim(f.version::text) = t.version WHERE f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0 AND f.json = f.json_ordered::jsonb AND f.rule_verification = true;"
            if pilot_new_flows
            else "  v_nf_ok := 0;",
            f"  IF v_nf_ok <> {len(pilot_new_flows)} THEN RAISE EXCEPTION 'New geo flow trigger sync check failed: got % expected {len(pilot_new_flows)}', v_nf_ok; END IF;",
            f"  SELECT count(*) INTO v_uf_ok FROM public.flows f JOIN _bafu_upd_flows t ON f.id = t.id::uuid AND btrim(f.version::text) = t.version WHERE f.user_id = '{BAFU_UID}'::uuid AND f.state_code = 0 AND f.json = f.json_ordered::jsonb AND f.modified_at > t.orig_modified_at AND f.rule_verification = true;"
            if pilot_upd_flows
            else "  v_uf_ok := 0;",
            f"  IF v_uf_ok <> {len(pilot_upd_flows)} THEN RAISE EXCEPTION 'Updated flow trigger sync check failed: got % expected {len(pilot_upd_flows)}', v_uf_ok; END IF;",
            f"  SELECT count(*) INTO v_up_ok FROM public.processes p JOIN _bafu_upd_procs t ON p.id = t.id::uuid AND btrim(p.version::text) = t.version WHERE p.user_id = '{BAFU_UID}'::uuid AND p.state_code = 0 AND p.json = p.json_ordered::jsonb AND p.modified_at > t.orig_modified_at AND p.rule_verification = true;"
            if pilot_upd_procs
            else "  v_up_ok := 0;",
            f"  IF v_up_ok <> {len(pilot_upd_procs)} THEN RAISE EXCEPTION 'Updated proc trigger sync check failed: got % expected {len(pilot_upd_procs)}', v_up_ok; END IF;",
            "  SELECT count(*) INTO v_audit_ok FROM private.command_audit_log WHERE command LIKE 'bafu_fusion_sql_%' AND payload->>'shard' = 'pilot25_rehearsal';",
            f"  IF v_audit_ok <> {total_pilot} THEN RAISE EXCEPTION 'Audit log count mismatch: got % expected {total_pilot}', v_audit_ok; END IF;",
            "  SELECT count(*) INTO v_pgmq_enqueued FROM pgmq.q_dataset_extraction_jobs WHERE read_ct = 0 AND message->>'id' IN ("
            + " UNION ".join(
                [
                    *(["SELECT id FROM _bafu_new_flows"] if pilot_new_flows else []),
                    *(["SELECT id FROM _bafu_upd_flows"] if pilot_upd_flows else []),
                    *(["SELECT id FROM _bafu_upd_procs"] if pilot_upd_procs else []),
                ]
            )
            + ");",
            "  RAISE NOTICE 'REHEARSAL_ASSERT_OK: new_flows=% upd_flows=% upd_procs=% audit_rows=% pgmq_extraction_jobs_enqueued=%', v_nf_ok, v_uf_ok, v_up_ok, v_audit_ok, v_pgmq_enqueued;",
            "END $$;",
            "",
            "SELECT 'pilot25_rehearsal_summary' AS check_name,",
            f"  (SELECT count(*) FROM public.flows f JOIN _bafu_new_flows t ON f.id = t.id::uuid AND btrim(f.version::text) = t.version WHERE f.json = f.json_ordered::jsonb) AS new_flows_synced,"
            if pilot_new_flows
            else "  0 AS new_flows_synced,",
            f"  (SELECT count(*) FROM public.flows f JOIN _bafu_upd_flows t ON f.id = t.id::uuid AND btrim(f.version::text) = t.version WHERE f.json = f.json_ordered::jsonb AND f.modified_at > t.orig_modified_at) AS upd_flows_synced,"
            if pilot_upd_flows
            else "  0 AS upd_flows_synced,",
            f"  (SELECT count(*) FROM public.processes p JOIN _bafu_upd_procs t ON p.id = t.id::uuid AND btrim(p.version::text) = t.version WHERE p.json = p.json_ordered::jsonb AND p.modified_at > t.orig_modified_at) AS upd_procs_synced,"
            if pilot_upd_procs
            else "  0 AS upd_procs_synced,",
            "  (SELECT count(*) FROM private.command_audit_log WHERE command LIKE 'bafu_fusion_sql_%' AND payload->>'shard' = 'pilot25_rehearsal') AS audit_rows_written;",
        ]
    )

    rehearsal_sql_path = REHEARSAL_DIR / "01-rehearsal-pilot25.sql"
    rehearsal_sql_path.write_text("\n".join(sql_lines) + "\n", encoding="utf-8")

    # -------------------------------------------------------------------------
    # 10. Offline Fail-Closed Verification of Rehearsal SQL Pack
    # -------------------------------------------------------------------------
    print("[P4] Validating rehearsal SQL pack against validate_tidas_paths & validate_decision_manifest (v3.6)...")
    path_viols = vtp.validate_files([rehearsal_sql_path], repo_root=CONSOLE_ROOT, env=env)
    if path_viols:
        raise RuntimeError("validate_tidas_paths rejected rehearsal SQL: " + "; ".join(v.format() for v in path_viols[:10]))

    scope_viols = vdm.validate_bafu_sql_scope_guards([rehearsal_sql_path])
    if scope_viols:
        raise RuntimeError("validate_bafu_sql_scope_guards rejected rehearsal SQL: " + "; ".join(v.format() for v in scope_viols[:10]))

    # Reconcile SQL pack against a temporary rehearsal-only approved copy of pilot25_decisions.csv
    # (NEVER mutates the real PENDING pilot25_decisions.csv!)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_csv = Path(tmpdir) / "rehearsal_only_approved_pilot25.csv"
        with pilot_csv_path.open("r", encoding="utf-8", newline="") as fin, tmp_csv.open(
            "w", encoding="utf-8", newline=""
        ) as fout:
            reader = csv.DictReader(fin)
            writer = csv.DictWriter(fout, fieldnames=reader.fieldnames or list(vdm.DECISION_CSV_COLUMNS))
            writer.writeheader()
            for r in reader:
                r["human_verdict"] = "APPROVE"
                writer.writerow(r)
        dm_summary, dm_viols = vdm.validate_sql_pack_against_manifest(
            [rehearsal_sql_path],
            tmp_csv,
            repo_root=CONSOLE_ROOT,
            scope_profile="bafu-owner-draft",
        )
        if dm_viols:
            raise RuntimeError(
                "validate_sql_pack_against_manifest rejected rehearsal SQL: "
                + "; ".join(v.format() for v in dm_viols[:10])
            )

    out_summary = {
        "schema_version": "bafu.p4_decisions_and_pilot_summary.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "manifests": manifest_summaries,
        "pilot25": {
            "total_entities": total_pilot,
            "new_geo_flows": pilot_new_flows,
            "upd_flows": pilot_upd_flows,
            "upd_procs": pilot_upd_procs,
            "covered_themes": sorted({t for u in pilot_upd_procs for t in proc_change_tags[u]} | {t for f in pilot_upd_flows for t in flow_change_tags.get(f, [])}),
            "preimage_file": str(preimage_path),
            "rollback_sql": str(rollback_sql_path),
            "rehearsal_sql": str(rehearsal_sql_path),
            "offline_gates": {
                "validate_tidas_paths": "PASSED (0 violations)",
                "validate_bafu_sql_scope_guards": "PASSED (0 violations)",
                "validate_decision_manifest_rehearsal_copy": dm_summary,
                "dual_schema_pilot25": f"PASSED ({total_pilot}/{total_pilot})",
            },
        },
    }
    summary_path = REHEARSAL_DIR / "p4_manifest_and_pilot_summary.json"
    summary_path.write_text(json.dumps(out_summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n[P4] ALL 8 decisions.csv packages generated (100% PENDING) & validated:")
    for k, info in manifest_summaries.items():
        print(f"  - {info['filename']:34s} | rows={info['row_count']:6,d} | verdicts={info['verdicts']} | sha256={info['sha256'][:12]}")
    print(f"[P4] Pilot 25 themes covered: {out_summary['pilot25']['covered_themes']}")
    print(f"[P4] Offline gates PASSED -> {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
