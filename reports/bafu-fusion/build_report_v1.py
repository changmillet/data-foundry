#!/usr/bin/env python3
"""Build BAFU Fusion Quality Assessment Report v1 (Markdown + Excel + issue-ledger.csv).

Strictly offline/read-only over frozen P1 + P2 analysis outputs under:
  foundry/.foundry/workspaces/bafu-fusion-20261204/

Generates:
  1. BAFU-融合质量评估报告-v1.md
  2. BAFU-融合质量评估报告-v1.xlsx
  3. issue-ledger.csv
  4. report_v1_manifest.json (SHA-256 + headline grades for GitHub Issue #338 sync)
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

SCRIPT_DIR = Path(__file__).resolve().parent
FOUNDRY_ROOT = SCRIPT_DIR.parents[1]
WS_OUT = FOUNDRY_ROOT / ".foundry/workspaces/bafu-fusion-20261204"


def load_json(name: str) -> dict[str, Any]:
    p = WS_OUT / name
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def pct(num: int | float, den: int | float) -> str:
    if not den:
        return "0.00%"
    return f"{100.0 * float(num) / float(den):.2f}%"


def fmt_int(v: Any) -> str:
    if v is None:
        return "N/A"
    try:
        return f"{int(v):,}"
    except (TypeError, ValueError):
        return str(v)


def fmt_num(v: Any, digits: int = 4) -> str:
    if v is None:
        return "N/A"
    try:
        f = float(v)
        if abs(f) >= 1000 or (0 < abs(f) < 1e-3):
            return f"{f:.3e}"
        return f"{f:.{digits}f}"
    except (TypeError, ValueError):
        return str(v)


def compute_grades(
    d1: dict[str, Any],
    d2: dict[str, Any],
    d3: dict[str, Any],
    d4: dict[str, Any],
    d5: dict[str, Any],
    d6: dict[str, Any],
    d6_cf: dict[str, Any],
    d7: dict[str, Any],
    d8: dict[str, Any],
    d9: dict[str, Any],
) -> list[dict[str, str]]:
    """Compute transparent A-D grades from measured evidence."""
    grades: list[dict[str, str]] = []

    # D1 Fidelity
    d1s = d1.get("stats") or {}
    exact_cnt = int(d1s.get("exchange_count_exact_match", 0))
    exact_amt = int(d1s.get("dir_and_amount_multiset_exact", 0))
    ua = d6_cf.get("post_0725_unit_scale_audit") or {}
    nov23_mm = int(ua.get("nov23_supplier_qrefs_at_1000_unit_mismatch", 0))
    if exact_cnt >= 11940 and exact_amt >= 11850 and nov23_mm == 0:
        g1 = "A-"
    elif exact_cnt >= 11940 and nov23_mm > 0:
        g1 = "C+"
    elif exact_cnt >= 11500:
        g1 = "B"
    else:
        g1 = "C"
    grades.append(
        {
            "dim": "D1 源包保真度与单位量纲一致",
            "grade": g1,
            "headline": (
                f"11,947 源过程 100% 在库且交换条数 100% 精确匹配；数值精确一致 {fmt_int(exact_amt)}，另 {fmt_int(d1s.get('dir_and_amount_multiset_diff', 0))} 条因后期单位换算变化；"
                f"重大发现：09-14 ×1000 与 11-23 迁移至 t*km 叠加导致 {nov23_mm} 条骨干货运 QRef（及 6,157 消费交换）存在 1000× 单位定义冲突，且 kWh→MJ 仅部分缩放（243/1,943）。"
            ),
        }
    )

    # D2 Closure & Schema
    ds_proc = (d2.get("dual_schema_by_table") or {}).get("processes_bafu_11947") or {}
    ds_flow = (d2.get("dual_schema_by_table") or {}).get("flows") or {}
    proc_fail = int(ds_proc.get("dual_schema_fail", 0))
    flow_fail = int(ds_flow.get("dual_schema_fail", 0))
    d2_ref = d2.get("referential_closure") or {}
    unres_bafu = sum(
        int(v.get("unresolved", 0))
        for k, v in d2_ref.items()
        if isinstance(v, dict) and not k.startswith("processes_extra_oct_7")
    )
    unres_extra = sum(
        int(v.get("unresolved", 0))
        for k, v in d2_ref.items()
        if isinstance(v, dict) and k.startswith("processes_extra_oct_7")
    )
    if unres_bafu == 0 and proc_fail == 0 and flow_fail == 0:
        g2 = "A"
    elif unres_bafu == 0 and (proc_fail + flow_fail) <= 50:
        g2 = "A-"
    elif unres_bafu == 0 and flow_fail <= 500:
        g2 = "B"
    elif unres_bafu == 0:
        g2 = "C+"
    else:
        g2 = "C"
    grades.append(
        {
            "dim": "D2 引用闭环与双 Schema / CLI 校验",
            "grade": g2,
            "headline": (
                f"11,947 源过程正式引用 100% 闭环（0 断链，仅 7 条非源测试草稿含 {unres_extra} 断链）；"
                f"过程双 Schema 失败 {fmt_int(proc_fail)}（全为 R13 自环），流失败 {fmt_int(flow_fail)}（11,297 条 1900-01-01 哨兵时间戳 + 5 条分类 Schema）；"
                "CLI 200 抽样 193/193 源过程 Schema 全通过，180 条因缺年产量触发 authoring_evidence 告警。"
            ),
        }
    )

    # D3 Public Fusion
    hl3 = d3.get("headline_reuse_rates") or {}
    ef_ex_pct = float(hl3.get("elementary_flow_public_reuse_by_exchanges_pct", 0.0))
    ef_dist_pct = float(hl3.get("elementary_flow_public_reuse_by_distinct_flows_pct", 0.0))
    priv_ef_cnt = int(hl3.get("elementary_flow_private_total_owned", 0))
    if ef_ex_pct >= 98.0 and priv_ef_cnt <= 20:
        g3 = "A"
    elif ef_ex_pct >= 90.0:
        g3 = "B"
    elif ef_ex_pct >= 70.0:
        g3 = "C"
    else:
        g3 = "D"
    grades.append(
        {
            "dim": "D3 公共库融合与规范复用",
            "grade": g3,
            "headline": (
                f"基本流与产品流公共复用率均为 **{ef_ex_pct:.2f}%**（3,329 条 BAFU 私有基本流承接全部 296,387 条基本流交换，去重公共复用 {ef_dist_pct:.2f}%）；"
                "其中 2,308 条（73.4% 交换）可直接匹配 94,001 公共 st=100 基本流池；FP 公共复用 97.3%（11,295/11,608），仍留 10+10 条私有 FP/UG。"
            ),
        }
    )

    # D4 Matrix & R13
    vmr_c = d4.get("validate_matrix_readiness_bafu_core_11947") or {}
    r13 = d4.get("r13_geography_collapse_audit") or {}
    sim_s1 = d6_cf.get("sim_s1_post_r13a_matrix_readiness") or {}
    mat_blockers = len(vmr_c.get("blockers") or [])
    r13_wrong = int(r13.get("live_routing_wrong_geo_or_diluted", 0))
    r13_miss_loc = int(r13.get("live_ex_location_missing", 0))
    if mat_blockers > 0:
        g4 = "D"
    elif r13_wrong > 5000 or r13_miss_loc > 5000:
        g4 = "C"
    elif r13_wrong > 0:
        g4 = "B-"
    else:
        g4 = "A"
    grades.append(
        {
            "dim": "D4 技术圈矩阵可解性与 R13 地理折叠",
            "grade": g4,
            "headline": (
                f"现库核心矩阵**精确奇异不可解**（{vmr_c.get('non_positive_diagonals_count')} 个 M_ii<=0、{vmr_c.get('scc_blocking_count')} 个阻塞 SCC、32 个原始自环>=1）；"
                f"R13 波及 {fmt_int(r13.get('exchanges_referencing_collapsed_flows'))} 交换（{fmt_int(r13_miss_loc)} 缺 location、{fmt_int(r13_wrong)} 路由失真/稀释、方案 B 仍残余 {fmt_int(r13.get('hypothetical_option_b_still_ambiguous_or_wrong_geo'))} 非等效）；"
                f"反事实 Sim-S1 证明恢复 R13-A 后阻塞一键清零为 **{sim_s1.get('blocking_count')}**（status={sim_s1.get('status')}）。"
            ),
        }
    )

    # D5 LCIA Coverage
    ef_inv = d5.get("bafu_elementary_inventory_summary") or {}
    inst_pct = float(ef_inv.get("characterized_by_any_db_st100_instances_pct", 0.0))
    pair_pct = float(ef_inv.get("characterized_by_any_db_st100_method_pct", 0.0))
    if inst_pct >= 90.0:
        g5 = "A-"
    elif inst_pct >= 75.0:
        g5 = "B"
    elif inst_pct >= 50.0:
        g5 = "C"
    else:
        g5 = "D"
    grades.append(
        {
            "dim": "D5 LCIA 特征化覆盖率",
            "grade": g5,
            "headline": (
                f"DB st=100（20 方法，含 13/16 个 EF 3.1）与平台缓存（25 方法，含 16/16 个 EF 3.1）对现库 BAFU 基本流覆盖率均为 **{inst_pct:.2f}%**（去重 {pair_pct:.2f}%），"
                "根因为 3,329 条基本流全部为私有 UUID、与公共特征化表完全断联。"
            ),
        }
    )

    # D6 End-to-End LCIA Validation
    sim_s2 = d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}
    s2_cc = (sim_s2.get("ef31_summary") or {}).get("Climate change") or {}
    s2_med = (s2_cc.get("ratio_stats") or {}).get("median")
    if not d6.get("matrix_splu_solved"):
        g6 = "D"
    else:
        cc_db = (d6.get("ef31_results_using_db_st100_methods") or {}).get("Climate change") or {}
        w10 = float(cc_db.get("within_10pct_unchanged_pct", 0.0))
        g6 = "A-" if w10 >= 85.0 else ("B" if w10 >= 60.0 else ("C" if w10 >= 30.0 else "D"))
    grades.append(
        {
            "dim": "D6 端到端 LCIA 数值对齐 (vs BAFU 2025 官方基准)",
            "grade": g6,
            "headline": (
                f"现库因矩阵奇异 + CF 0% 无法端到端求解（且 CLI study 返回 FORBIDDEN）；"
                f"反事实 Sim-S2（R13-A + 2,308 高中置信 EF 映射）成功求解全部 11,947 过程（EF 3.1 GWP 比值中位数 {fmt_num(s2_med, 3)}），"
                "并直接暴露 9 条 1000× 货运 QRef（ratio=0.0003）及 CO₂/CH₄ 化石同义词、水 Mass/Volume 缺失等精确修补靶点。"
            ),
        }
    )

    # D7 Metadata, Multilingual & Content Hygiene
    d7p = d7.get("processes_bafu_11947") or {}
    hyg_p = d7.get("workbench_content_hygiene_processes") or {}
    hyg_clean = int(hyg_p.get("clean", 0))
    hyg_iss = int(hyg_p.get("with_issues", 0))
    zh_pct = 100.0 * float(d7p.get("baseName_has_zh", 0)) / 11947.0
    if hyg_iss == 0 and zh_pct >= 80.0:
        g7 = "A"
    elif hyg_iss <= 500:
        g7 = "B"
    elif hyg_clean > hyg_iss:
        g7 = "B-"
    else:
        g7 = "C"
    grades.append(
        {
            "dim": "D7 元数据、多语言与内容卫生",
            "grade": g7,
            "headline": (
                f"typeOfDataSet 与 Console 命名规范 100% 通过（11,947/11,947），保留 11,179 条德语同义词；"
                f"但中文 baseName 覆盖 **{zh_pct:.1f}%**，流/过程分别存 11,297/207 条哨兵时间戳，及 11,573 条尾部冗余 UUID、142 条 .foundry 路径、31 过程截断注释。"
            ),
        }
    )

    # D8 Platform Usability
    web_info = d8.get("web_ui_spot_checks") or {}
    web_st = web_info.get("status", "未执行（待登录）")
    g8 = "B" if "completed" in str(web_st).lower() else "B-"
    grades.append(
        {
            "dim": "D8 平台可用性与派生完整性",
            "grade": g8,
            "headline": (
                f"派生 100% 完整零排队；SQL / CLI (RLS) / Web UI 三端过程数精确一致（11,954）、流数一致（11,608），Web 渲染 0 报错；"
                f"但 Web 中文搜“电力”仅命中 {web_info.get('search_zh_dianli_hits', 'N/A')} 条非源草稿（英文“electricity” {fmt_int(web_info.get('search_en_electricity_hits'))} 条），且 CLI study 返回 FORBIDDEN。"
            ),
        }
    )

    # D9 Historical Regression & Post-07-25 Diff
    d9a = d9.get("d9a_regression_summary") or {}
    st14 = d9a.get("baseline_20260714_status_counts") or {}
    ny_refs = (d9.get("d9a_targeted_sentinels") or {}).get("nylon6_public_d2af8e23_ref_count", -1)
    fp118 = (d9.get("d9a_targeted_sentinels") or {}).get("flows_still_referencing_118f2a40_count", -1)
    g9 = "C+" if (ny_refs == 0 and fp118 == 0 and nov23_mm > 0) else ("B" if (ny_refs == 0 and fp118 == 0) else "C")
    grades.append(
        {
            "dim": "D9 历史问题回归与 07-25 后全量 Diff",
            "grade": g9,
            "headline": (
                f"07-14 23 项：已解决 {st14.get('已解决', 0)} / 仍存在 {st14.get('仍存在', 0)} / 已失效 {st14.get('已失效', 0)}（Nylon66 误映射=0、118f2a40=0）；"
                "07-25 后 5,872 过程 + 687 流 100% 溯源 Diff 揭示 09-14 与 11-23 叠加引发的 1000× 货运量纲冲突。"
            ),
        }
    )
    return grades


def build_issue_ledger(
    p1_cat: dict[str, Any],
    p1_rec: dict[str, Any],
    d1: dict[str, Any],
    d2: dict[str, Any],
    d2_cli: dict[str, Any],
    d3: dict[str, Any],
    d4: dict[str, Any],
    d5: dict[str, Any],
    d6: dict[str, Any],
    d6_cf: dict[str, Any],
    d7: dict[str, Any],
    d8: dict[str, Any],
    d9: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build structured issue-ledger.csv rows mapping directly to cleaning themes T1-T12."""
    r13 = d4.get("r13_geography_collapse_audit") or {}
    vmr_c = d4.get("validate_matrix_readiness_bafu_core_11947") or {}
    tpc = d4.get("technosphere_provider_coverage") or {}
    hl3 = d3.get("headline_reuse_rates") or {}
    ef_m = d3.get("private_ef_canonical_matching") or {}
    d2_orph = d2.get("orphan_bafu_entities") or {}
    d2_sc = d2.get("dual_schema_by_table") or {}
    d2_ex = d2.get("exchange_integrity_bafu_11947") or {}
    d1_a = d1.get("a_to_hr_396_audit") or {}
    d7p = d7.get("processes_bafu_11947") or {}
    hyg_p = d7.get("workbench_content_hygiene_processes") or {}
    d5_inv = d5.get("bafu_elementary_inventory_summary") or {}
    d5_al = d5.get("db_st100_vs_platform_cache_alignment") or {}
    cc_db = (d6.get("ef31_results_using_db_st100_methods") or {}).get("Climate change") or {}
    dev_cc = d6.get("cc_gt10pct_deviation_attribution") or {}
    sim_s2 = d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}
    sim_s2_cc = (sim_s2.get("ef31_summary") or {}).get("Climate change") or {}
    sim_s2_med = (sim_s2_cc.get("ratio_stats") or {}).get("median")
    sent9 = d9.get("d9a_targeted_sentinels") or {}

    if d6.get("matrix_splu_solved"):
        iss5_root = (
            f"DB st=100 覆盖 {d5_inv.get('characterized_by_any_db_st100_instances_pct')}% 基本流实例；"
            f"EF 3.1 气候变化未变更过程 ±10% 吻合率={cc_db.get('within_10pct_unchanged_pct')}%，"
            f">10% 偏差过程共 {dev_cc.get('total_gt10pct_processes', 0)} 条（主因分布见 D6）。"
        )
    else:
        ef31_present = len(d5_al.get("ef31_16_present_in_db_st100") or [])
        ef31_missing = len(d5_al.get("ef31_16_missing_from_db_st100") or [])
        iss5_root = (
            f"现库因矩阵精确奇异 + DB st=100/平台缓存 CF 覆盖均为 {d5_inv.get('characterized_by_any_db_st100_instances_pct')}% "
            f"（且 DB st=100 仅含 {ef31_present}/16 个 EF 3.1 方法，缺 {ef31_missing} 个：淡水富营养化/臭氧消耗/电离辐射）无法端到端求解；"
            f"反事实 Sim-S2（R13-A + {sim_s2.get('ef_remapped_high_plus_med_flows', 0)} 条简单匹配 EF）求解全部 11,947 过程得 EF 3.1 气候变化中位比值 "
            f"{fmt_num(sim_s2_med, 3)}、±10% 吻合率 {sim_s2_cc.get('within_10pct_pct')}%（缺口主因系化石 CO₂/CH₄ 同义词与水 Mass/Volume 量纲未映射）。"
        )

    flow_top = (d2.get("top_schema_violations_by_table") or {}).get("flows") or {}
    flow_sentinel_cnt = next((v for k, v in flow_top.items() if "sentinel_timestamp" in k), 0)
    flow_class_cnt = next((v for k, v in flow_top.items() if k.startswith("tidas-tools|") and "classification" in k), 0)
    flow_red_fp_cnt = next((v for k, v in flow_top.items() if "redundant_name_flow_properties" in k), 0)
    proc_self_fail = int((d2_sc.get("processes_bafu_11947") or {}).get("dual_schema_fail", 0))
    cli_top_issues = dict(d2_cli.get("top_issue_codes") or [])
    cli_vol_cnt = cli_top_issues.get("annual_supply_or_production_volume_missing", 0)
    iss8_root = (
        f"11,608 流双 Schema 失败 {int((d2_sc.get('flows') or {}).get('dual_schema_fail', 0))} 条："
        f"{flow_sentinel_cnt} 条 Console flow-methodology 1900-01-01T00:00:00.000Z 哨兵时间戳 + "
        f"{flow_class_cnt} 条 tidas-tools/tidas-spec 分类 JSON Schema 失败 + {flow_red_fp_cnt} 条 redundant_name_flow_properties；"
        f"11,947 源过程双 Schema 失败 {proc_self_fail} 条（全为 R13 导致的 process-self-loop，11,915/11,947 通过）；"
        f"CLI 200 分层抽样中 193/193 源过程 CLI Schema 与 200/200 content/multilingual 全通过，{cli_vol_cnt} 条触发 authoring_evidence (annual_supply_or_production_volume_missing)，7 条非源草稿 Schema 失败。"
    )

    rows = [
        {
            "issue_id": "BAFU-ISS-001",
            "dimension": "D4",
            "severity": "P0-Critical",
            "theme_id": "T1",
            "entity_scope": "flows + processes (767 geo-collapsed targets)",
            "count": r13.get("exchanges_referencing_collapsed_flows", 0),
            "title": "R13 跨地理产品流 UUID 折叠导致信息缺失与路由失真/稀释",
            "evidence_file": "d4_matrix_r13_report.json",
            "root_cause": (
                f"2026-v1 导入时去除 {{LOC}} 后缀将 4,509 条多地理旧流折叠为 {r13.get('collapsed_target_flows_total_in_crosswalk')} 条跨地理目标流"
                f"（其中 {r13.get('collapsed_target_flows_referenced_in_live_db')} 条在现库活跃被引用）；"
                f"现库 {r13.get('live_ex_location_missing')} 条相关交换缺失 exchange.location，"
                f"{r13.get('live_routing_wrong_geo_or_diluted')} 条在 worker 路由下地理失真或被多供应方稀释；"
                f"即便仅回填 exchange.location (方案 B)，仍有 {r13.get('hypothetical_option_b_still_ambiguous_or_wrong_geo')} 条无法达成 1:1 绝对等效。"
            ),
            "recommended_action": "决策点 1 在方案 R13-A（恢复独立地理流，绝对零信息损失）vs 方案 R13-C（回填 exchange.location + 拆分同流同地理多供应方冲突）间定案。",
        },
        {
            "issue_id": "BAFU-ISS-002",
            "dimension": "D1 / D2 / D8",
            "severity": "P0-High",
            "theme_id": "T2",
            "entity_scope": "processes (7 non-source drafts) + flows (1 rv=null)",
            "count": 8,
            "title": "BAFU 账号名下混入 7 条非源测试草稿过程（rv=false）与 1 条 rv=null 流",
            "evidence_file": "p1_post_baseline_provenance.json",
            "root_cause": "2026-10-14/18 在 BAFU 账号下创建了 7 条 version=01.01.000 演练/对比草稿（含 387 条交换，5 条无审计日志），且 DummyWasteTreatment 流 rule_verification 为 NULL。",
            "recommended_action": "确认归属后将 7 条测试草稿移出或分批删除，并补齐 DummyWasteTreatment 校验状态。",
        },
        {
            "issue_id": "BAFU-ISS-003",
            "dimension": "D4",
            "severity": "P0-Critical" if len(vmr_c.get("blockers") or []) > 0 else "P2-Medium",
            "theme_id": "T3",
            "entity_scope": "processes (technosphere matrix)",
            "count": len(vmr_c.get("blockers") or []) + int(vmr_c.get("raw_self_loops_ge_one_count", 0)),
            "title": "技术圈矩阵 Hawkins-Simon 阻塞 / 原始自环 / 0-供应方截断流",
            "evidence_file": "d4_matrix_r13_report.json",
            "root_cause": (
                f"核心 11,947 矩阵阻塞={len(vmr_c.get('blockers') or [])}、原始自环>=1={vmr_c.get('raw_self_loops_ge_one_count', 0)}、"
                f"BAFU-only 0-供应方截断技术圈交换实例={tpc.get('total_cutoff_exchange_instances_bafu_only', 0)}（去重流={tpc.get('distinct_cutoff_flows_in_bafu_only', 0)}），"
                f"负值技术圈交换={tpc.get('negative_technosphere_exchanges', 0)}。"
            ),
            "recommended_action": "优先修复任意 Hawkins-Simon 阻塞与单过程自环，对 0-供应方截断流核实是否应链接公共 st=100 或补建上游。",
        },
        {
            "issue_id": "BAFU-ISS-004",
            "dimension": "D3 / D5",
            "severity": "P1-High",
            "theme_id": "T4",
            "entity_scope": "flows (BAFU private Elementary flows)",
            "count": hl3.get("elementary_flow_private_total_owned", 0),
            "title": "BAFU 私有基本流未复用公共 st=100 规范基本流导致 LCIA 特征化盲区",
            "evidence_file": "d3_public_fusion_summary.json; d5_lcia_coverage_report.json",
            "root_cause": (
                f"现库存在 {hl3.get('elementary_flow_private_total_owned', 0)} 条 BAFU 私有基本流（涉及 {hl3.get('elementary_flow_private_exchanges', 0)} 条交换），"
                f"其中按 CAS+隔室+流属性精确/高置信可映射至公共 st=100 的分布见 D3；私有基本流几乎无法命中公共 st=100 LCIA 特征化因子。"
            ),
            "recommended_action": "仅在 CAS + 隔室 + 参考流属性/单位全等效前提下，将私有基本流重指向公共 st=100 规范基本流，并在清洗后分批清理孤儿。",
        },
        {
            "issue_id": "BAFU-ISS-005",
            "dimension": "D5 / D6",
            "severity": "P1-High",
            "theme_id": "T5",
            "entity_scope": "lciamethods + BAFU elementary exchanges",
            "count": int(d5_inv.get("total_distinct_ef_dir_pairs", 0)) - int(d5_inv.get("characterized_by_any_db_st100_method_pairs", 0)),
            "title": "LCIA 特征化未覆盖基本流与端到端 EF 3.1 基准偏差 (>10%)",
            "evidence_file": "d5_lcia_coverage_report.json; d6_lcia_validation_report.json; d6_counterfactual_and_units.json",
            "root_cause": iss5_root,
            "recommended_action": "结合 T1/T4 消除私有基本流盲区与 R13 路由漂移，核查 DB st=100 与平台缓存 LCIA 方法清单差异及方向匹配。",
        },
        {
            "issue_id": "BAFU-ISS-006",
            "dimension": "D1 / D6 / D9b",
            "severity": "P0-Critical",
            "theme_id": "T6",
            "entity_scope": "processes + flows (Sep-14 x1000/x3.6 vs Nov-23 t*km + 396 a->hr)",
            "count": 6166 + 1700 + 396,
            "title": "09-14/11-23 叠加导致的 1000× 货运量纲冲突、kWh/MJ 部分缩放与 396 条 a→hr 尺度核查",
            "evidence_file": "d6_counterfactual_and_units.json; d1_fidelity_summary.json; d9_regression_and_diff_report.json",
            "root_cause": (
                f"11-23 将 365 条货运流迁至 838aaa20 (t*km) 未回退 09-14 按 kg*km 放大的 9 条骨干货运 QRef（meanAmount=1000）与 6,157 消费交换（Sim-S2 实测直接需求比值=0.0003）；"
                f"1,943 个 kWh 电力过程中仅 243 个按 3.6 MJ 缩放，其余以 1.0 挂 MJ；396 条 a→hr 中 395 条已在库按 1/8760 换算为 a ({json.dumps(d1_a, ensure_ascii=False)})。"
            ),
            "recommended_action": "统一 365 条货运流与 6,166 交换回 t*km（÷1000 恢复与 509 条一致），全量审计 kWh→MJ 电力过程与 396 条 a→hr 并以 D6 官方基准回归验证。",
        },
        {
            "issue_id": "BAFU-ISS-007",
            "dimension": "D3",
            "severity": "P1-Medium",
            "theme_id": "T7",
            "entity_scope": "flowproperties (10) + unitgroups (10)",
            "count": 20,
            "title": "BAFU 私有 FlowProperty (10) 与 UnitGroup (10) 规范收敛评估",
            "evidence_file": "d3_public_fusion_summary.json",
            "root_cause": "除已引用的公共 st=100 FP/UG 外，BAFU 仍保留 10 条私有 FP 与 10 条私有 UG，影响跨库单位换算统一性。",
            "recommended_action": "逐条核对量纲与换算系数，等效者收敛至公共 st=100 规范 FP/UG，确属 BAFU 专有量纲者保持受控记录。",
        },
        {
            "issue_id": "BAFU-ISS-008",
            "dimension": "D2",
            "severity": "P1-High" if (int((d2_sc.get("processes_bafu_11947") or {}).get("dual_schema_fail", 0)) + int((d2_sc.get("flows") or {}).get("dual_schema_fail", 0))) > 0 else "P2-Low",
            "theme_id": "T8",
            "entity_scope": "processes + flows + sources (dual schema)",
            "count": int((d2_sc.get("processes_bafu_11947") or {}).get("dual_schema_fail", 0)) + int((d2_sc.get("flows") or {}).get("dual_schema_fail", 0)),
            "title": "双 Schema (tidas-toolkit + tidas-spec) 与 CLI 200 抽样规则告警",
            "evidence_file": "d2_closure_summary.json; d2_cli_validate_200.json",
            "root_cause": iss8_root,
            "recommended_action": "按规则码分类批量修复，确保通过 tidas-toolkit + tidas-spec + CLI 业务校验三闸门。",
        },
        {
            "issue_id": "BAFU-ISS-009",
            "dimension": "D7",
            "severity": "P2-Medium",
            "theme_id": "T9",
            "entity_scope": "processes + flows (hygiene & provenance)",
            "count": int(hyg_p.get("with_issues", 0)) + int(d1.get("local_foundry_locator_process_count", 0)),
            "title": "内容卫生、本地 .foundry 路径残留、冗余 UUID 尾标与注释截断",
            "evidence_file": "d7_metadata_summary.json; d1_fidelity_summary.json; d9_regression_and_diff_report.json",
            "root_cause": (
                f"Workbench 内容卫生告警过程数={hyg_p.get('with_issues', '未测得')}；"
                f"本地 .foundry 路径残留={d1.get('local_foundry_locator_process_count', '未测得')}；"
                f"冗余 UUID 尾标={sent9.get('proc_gc_redundant_terminal_uuid_count', '未测得')}；"
                f"确认 500 字符截断过程数={(d1.get('stats') or {}).get('confirmed_truncated_exchange_comments_procs', '未测得')}。"
            ),
            "recommended_action": "制定确定性文本清理规则，在不丢失来源溯源信息的前提下清理不可持久路径与冗余令牌。",
        },
        {
            "issue_id": "BAFU-ISS-010",
            "dimension": "D7",
            "severity": "P2-Medium",
            "theme_id": "T10",
            "entity_scope": "processes + flows (multilingual & naming)",
            "count": 11947 - int(d7p.get("baseName_has_zh", 0)),
            "title": "多语言覆盖缺口（中文翻译/德语同义词）与命名作者规范告警",
            "evidence_file": "d7_metadata_summary.json",
            "root_cause": (
                f"11,947 过程中含中文 baseName={d7p.get('baseName_has_zh', 0)}（缺失 {11947 - int(d7p.get('baseName_has_zh', 0))}）；"
                f"Console 过程命名作者校验失败={(d7.get('console_process_name_authoring') or {}).get('fail', 0)}。"
            ),
            "recommended_action": "结合 Workbench 命名规范与受控术语表分批补齐中英双语，并保持德语同义词不丢失。",
        },
        {
            "issue_id": "BAFU-ISS-011",
            "dimension": "D2 / D3",
            "severity": "P2-Medium",
            "theme_id": "T11",
            "entity_scope": "orphan flows/sources/fp/ug + duplicate exchanges/sources",
            "count": sum(int((v or {}).get("unreferenced_by_bafu_orphans", 0)) for v in d2_orph.values()) + int(d2_ex.get("duplicate_exchange_signatures_extra_rows", 0)),
            "title": "未引用孤儿实体、重复交换签名与重复来源短名",
            "evidence_file": "d2_closure_summary.json; d9_regression_and_diff_report.json",
            "root_cause": (
                f"未引用孤儿：flows={(d2_orph.get('flows') or {}).get('unreferenced_by_bafu_orphans', 0)}, "
                f"sources={(d2_orph.get('sources') or {}).get('unreferenced_by_bafu_orphans', 0)}, "
                f"fp={(d2_orph.get('flowproperties') or {}).get('unreferenced_by_bafu_orphans', 0)}, "
                f"ug={(d2_orph.get('unitgroups') or {}).get('unreferenced_by_bafu_orphans', 0)}；"
                f"重复交换签名多余行={d2_ex.get('duplicate_exchange_signatures_extra_rows', 0)}（涉及 {d2_ex.get('processes_with_duplicate_exchange_sig', 0)} 个过程）；"
                f"重复来源短名={sent9.get('dup_source_short_name_rows', '未测得')} 行（{sent9.get('dup_source_short_name_groups', '未测得')} 组）。"
            ),
            "recommended_action": "主数据清洗完成并经零入度复核后，按独立审批批次安全删除孤儿（已获用户原则允许）。",
        },
        {
            "issue_id": "BAFU-ISS-012",
            "dimension": "D8 / D9",
            "severity": "P2-Medium",
            "theme_id": "T12",
            "entity_scope": "governance / CLI study / console v3.6 / st=100 boundary",
            "count": 3,
            "title": "平台权限与治理边界（CLI study FORBIDDEN、3 条已公开 st=100 支持项保护、Console v3.6 合并）",
            "evidence_file": "p1_post_baseline_provenance.json; p1_reconciliation.json",
            "root_cause": "BAFU 账号 CLI study capabilities 返回 FORBIDDEN；2 条 source 与 1 条 contact 已为 st=100 只读边界；Console v3.6 授权域 MR 待合并并需通知 chukeaa。",
            "recommended_action": "进入清洗前完成 Console v3.6 MR 合并、通知 chukeaa、在写包中硬锁定 state_code=0 护栏，并按需为 BAFU 账号开通 study 权限。",
        },
    ]
    return rows


def build_themes_t1_t12(ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize preliminary T1-T12 cleaning themes & execution order for Decision Point 1."""
    priority_map = {
        "T1": ("P0（需决策点 1 拍板）", "极高（直接决定技术圈路由与信息等效性）", "独立方案评审 + 批量写包"),
        "T2": ("P0（立即可清理）", "低（仅 7 条非源测试草稿 + 1 条 rv=null 流）", "独立审批删除/补验"),
        "T3": ("P0（矩阵可解前提）", "高（涉及矩阵生产率与截断补链）", "Console 矩阵闸门护航修复"),
        "T4": ("P1（高收益融合）", "中（需 CAS+隔室+流属性全等效证明）", "分批重指向 st=100 + 派生重建"),
        "T5": ("P1（数值对齐闭环）", "中（依赖 T1/T4 并核查 LCIA 方法版本）", "T1/T4 后复算 EF 3.1 基准"),
        "T6": ("P0（1000×/3.6× 单位量纲纠偏）", "高（9 条骨干货运 1000× 与 kWh/MJ 3.6× 尺度失真）", "确定性单位归一 + D6 基准复验"),
        "T7": ("P2（规范收敛）", "低（20 条私有 FP/UG）", "逐条对照规范 FP/UG 收敛"),
        "T8": ("P1（双 Schema 清零）", "低（确定性结构修复）", "Console SQL 包 + 双 Schema 门禁"),
        "T9": ("P2（卫生与溯源）", "低（纯文本/注释清理）", "保留溯源语义后批处理清理"),
        "T10": ("P2（体验与检索）", "低（多语言补全）", "Workbench 词表 + 保留德语同义词"),
        "T11": ("P2（收尾清障）", "低（仅在主清洗完成后分批执行）", "零入度复核后独立批次删除"),
        "T12": ("P0（清洗前置治理）", "低（流程与权限对齐）", "合并 Console v3.6 MR + 通知 chukeaa"),
    }
    out = []
    for row in ledger:
        tid = row["theme_id"]
        prio, risk, mode = priority_map[tid]
        out.append(
            {
                "theme_id": tid,
                "priority": prio,
                "risk": risk,
                "execution_mode": mode,
                "dimension": row["dimension"],
                "count": row["count"],
                "title": row["title"],
                "action": row["recommended_action"],
            }
        )
    return out


def style_sheet(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for r in rows:
        ws.append([("" if v is None else (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)) for v in r])

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"
    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = len(str(headers[col_idx - 1]))
        for r_idx in range(2, min(len(rows) + 2, 200)):
            val = ws.cell(row=r_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, min(len(str(val)), 60))
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 62)


def build_excel(
    out_xlsx: Path,
    grades: list[dict[str, str]],
    p1_cat: dict[str, Any],
    p1_prov: dict[str, Any],
    p1_rec: dict[str, Any],
    p1_snap: dict[str, Any],
    ro_delta: dict[str, Any],
    d1: dict[str, Any],
    d2: dict[str, Any],
    d2_cli: dict[str, Any],
    d3: dict[str, Any],
    d4: dict[str, Any],
    d5: dict[str, Any],
    d6: dict[str, Any],
    d6_cf: dict[str, Any],
    d7: dict[str, Any],
    d8: dict[str, Any],
    d9: dict[str, Any],
    ledger: list[dict[str, Any]],
    themes: list[dict[str, Any]],
) -> None:
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "Executive Summary"
    style_sheet(
        ws0,
        ["维度", "评级 (A-D)", "核心结论"],
        [[g["dim"], g["grade"], g["headline"]] for g in grades],
    )

    # Sheet 2: P1 Census & Provenance
    ws_p1 = wb.create_sheet("P1 Census & Provenance")
    p1_rows: list[list[Any]] = []
    cur_v = p1_rec.get("current_db_full_view") or {}
    base_v = p1_rec.get("baseline_20260725") or {}
    cli_rls = p1_rec.get("cli_rls_reconciliation") or {}
    for k, v in [
        ("2026-07-25 基线 processes", base_v.get("processes")),
        ("2026-07-25 基线 flows", base_v.get("flows")),
        ("2026-07-25 基线 exchanges", base_v.get("exchanges")),
        ("当前全库视角 BAFU st=0 processes", cur_v.get("processes_st0_total")),
        ("当前匹配 2026-v1 源 UUID processes", cur_v.get("processes_matching_2026_source_uuids")),
        ("当前非源额外 processes (rv=false)", cur_v.get("processes_extra_non_source")),
        ("当前全库视角 BAFU st=0 exchanges", cur_v.get("exchanges_total_st0")),
        ("当前全库视角 BAFU st=0 flows", cur_v.get("flows_st0_total")),
        ("当前 BAFU sources (st=0 / st=100)", f"{cur_v.get('sources_st0')} / {cur_v.get('sources_st100_public_read_only')}"),
        ("当前 BAFU contacts (st=100)", cur_v.get("contacts_st100_public_read_only")),
        ("当前 BAFU FP / UG (st=0)", f"{cur_v.get('flowproperties_st0')} / {cur_v.get('unitgroups_st0')}"),
        ("CLI BAFU 账号可见 processes (RLS)", cli_rls.get("cli_visible_process_count")),
        ("CLI vs SQL processes 精确一致", cli_rls.get("process_count_exact_match")),
        ("30+30 快照复用校验通过", p1_snap.get("reuse_verification_passed")),
        ("只读证明 max_audit_id (前/后)", f"{(p1_snap.get('read_only_proof_before') or {}).get('max_command_audit_log_id')} -> {(p1_snap.get('read_only_proof_after') or {}).get('max_command_audit_log_id')} (增量 {(ro_delta.get('audit_id_window') or {}).get('delta_rows')} 条全为并发非 BAFU 账号活动)"),
        ("只读并发审计结论 (6表 BAFU actor/target)", f"{ro_delta.get('verdict')} (actor={ro_delta.get('bafu_actor_rows_after_before_id')}, target={ro_delta.get('total_bafu_target_rows_after_before_id')})"),
        ("Web UI 实测过程/流总数", f"{(d8.get('web_ui_spot_checks') or {}).get('processes_list_total')} / {(d8.get('web_ui_spot_checks') or {}).get('flows_list_total')}"),
    ]:
        p1_rows.append([k, v])
    style_sheet(ws_p1, ["盘点/溯源指标", "实测值"], p1_rows)

    # Sheet 3: D1 Fidelity
    ws_d1 = wb.create_sheet("D1 Fidelity")
    d1_rows = [[k, v] for k, v in (d1.get("stats") or {}).items()]
    for k, v in (d1.get("a_to_hr_396_audit") or {}).items():
        d1_rows.append([f"a_to_hr:{k}", v])
    d1_rows.append(["local_foundry_locator_process_count", d1.get("local_foundry_locator_process_count")])
    style_sheet(ws_d1, ["D1 保真度指标", "计数"], d1_rows)

    # Sheet 4: D2 Closure & Schema
    ws_d2 = wb.create_sheet("D2 Closure & Schema")
    d2_rows: list[list[Any]] = []
    for tbl, info in (d2.get("dual_schema_by_table") or {}).items():
        d2_rows.append(["dual_schema", tbl, info.get("total"), info.get("dual_schema_pass"), info.get("dual_schema_fail"), info])
    for tbl, info in (d2.get("referential_closure") or {}).items():
        res_cnt = int(info.get("exact_resolved", 0)) + int(info.get("uuid_only_version_mismatch", 0))
        d2_rows.append(["ref_closure", tbl, info.get("total", 0), res_cnt, info.get("unresolved", 0), info])
    for tbl, info in (d2.get("orphan_bafu_entities") or {}).items():
        d2_rows.append(["orphans", tbl, info.get("total_bafu_rows"), info.get("referenced_by_bafu"), info.get("unreferenced_by_bafu_orphans"), info.get("sample_orphans", [])[:3]])
    if d2_cli:
        d2_rows.append(["cli_validate_200", "processes_sample", d2_cli.get("sample_size"), (d2_cli.get("overall_outcomes") or {}), "", d2_cli.get("top_issue_codes", [])[:5]])
    style_sheet(ws_d2, ["类别", "表/对象", "总数", "通过/已解析/被引用", "失败/断链/孤儿", "详情"], d2_rows)

    # Sheet 5: D3 Public Fusion
    ws_d3 = wb.create_sheet("D3 Public Fusion")
    d3_rows = [[k, v] for k, v in (d3.get("headline_reuse_rates") or {}).items()]
    for k, v in ((d3.get("private_ef_canonical_matching") or {}).get("by_tier_flow_count") or {}).items():
        d3_rows.append([f"private_ef_match_tier_flows:{k}", v])
    for k, v in ((d3.get("private_ef_canonical_matching") or {}).get("by_tier_exchange_refs") or {}).items():
        d3_rows.append([f"private_ef_match_tier_exchanges:{k}", v])
    style_sheet(ws_d3, ["D3 公共库融合指标", "数值"], d3_rows)

    # Sheet 6: D4 Matrix & R13
    ws_d4 = wb.create_sheet("D4 Matrix & R13")
    d4_rows: list[list[Any]] = []
    vmr_c = d4.get("validate_matrix_readiness_bafu_core_11947") or {}
    for k in (
        "status",
        "process_count",
        "a_nnz",
        "m_min_diag",
        "max_scc_spectral_radius",
        "qref_invalid_count",
        "non_positive_diagonals_count",
        "raw_self_loops_ge_one_count",
        "diluted_raw_self_loops_count",
        "scc_blocking_count",
        "scc_warnings_count",
    ):
        d4_rows.append(["matrix_core_11947", k, vmr_c.get(k)])
    tpc = d4.get("technosphere_provider_coverage") or {}
    for k in (
        "bafu_only_11947",
        "bafu_plus_public_st100_union",
        "distinct_cutoff_flows_in_bafu_only",
        "total_cutoff_exchange_instances_bafu_only",
        "cutoff_flows_resolved_by_public_st100",
        "cross_db_provider_collision_distinct_flows",
        "negative_technosphere_exchanges",
    ):
        d4_rows.append(["provider_coverage", k, tpc.get(k)])
    r13 = d4.get("r13_geography_collapse_audit") or {}
    for k in (
        "collapsed_target_flows_total_in_crosswalk",
        "collapsed_target_flows_referenced_in_live_db",
        "collapsed_target_flows_with_multi_bafu_providers",
        "exchanges_referencing_collapsed_flows",
        "processes_referencing_collapsed_flows",
        "live_ex_location_present",
        "live_ex_location_missing",
        "when_ex_loc_missing_consumer_loc_vs_orig_loc",
        "live_routing_exact_match_orig_loc",
        "live_routing_wrong_geo_or_diluted",
        "hypothetical_option_b_exact_1to1_same_geo",
        "hypothetical_option_b_still_ambiguous_or_wrong_geo",
        "option_b_ambiguity_reasons",
        "provider_same_flow_same_loc_collision_groups",
    ):
        d4_rows.append(["r13_geo_collapse", k, r13.get(k)])
    style_sheet(ws_d4, ["模块", "指标", "实测值"], d4_rows)

    # Sheet 7: D5 LCIA Coverage
    ws_d5 = wb.create_sheet("D5 LCIA Coverage")
    d5_rows = [
        [
            "DB st=100",
            m.get("method_id"),
            m.get("name_en"),
            m.get("total_factors_in_method"),
            m.get("matched_distinct_ef_dir"),
            m.get("matched_distinct_pct"),
            m.get("matched_exchange_instances"),
            m.get("matched_instances_pct"),
            m.get("direction_mismatch_lost_pairs"),
            m.get("hit_bafu_private_pairs"),
        ]
        for m in d5.get("db_st100_method_coverage", [])
    ] + [
        [
            "Platform Cache",
            m.get("method_id"),
            m.get("name_en"),
            "",
            m.get("matched_distinct_ef_dir"),
            m.get("matched_distinct_pct"),
            m.get("matched_exchange_instances"),
            m.get("matched_instances_pct"),
            m.get("direction_mismatch_lost_pairs"),
            m.get("hit_bafu_private_pairs"),
        ]
        for m in d5.get("platform_cache_method_coverage", [])
    ]
    style_sheet(
        ws_d5,
        ["来源", "Method UUID", "方法名称", "方法总因子数", "命中去重 EF×方向", "去重覆盖%", "命中交换实例", "实例覆盖%", "方向不匹配损失", "命中私有EF数"],
        d5_rows,
    )

    # Sheet 8: D6 EF3.1 Summary & 30 Stratified
    ws_d6s = wb.create_sheet("D6 EF3.1 All Categories")
    d6_cat_rows = []
    for src_name, cat_map in (
        ("DB st=100", d6.get("ef31_results_using_db_st100_methods") or {}),
        ("Platform Cache", d6.get("ef31_results_using_platform_cache_methods") or {}),
    ):
        for cname, info in cat_map.items():
            rs = info.get("ratio_stats_unchanged_2025_2026") or {}
            d6_cat_rows.append(
                [
                    src_name,
                    cname,
                    info.get("status"),
                    info.get("matched_unchanged_2025_2026"),
                    info.get("within_5pct_unchanged_pct"),
                    info.get("within_10pct_unchanged_pct"),
                    rs.get("p10"),
                    rs.get("p25"),
                    rs.get("median"),
                    rs.get("p75"),
                    rs.get("p90"),
                ]
            )
    if not d6_cat_rows:
        d6_cat_rows.append(
            [
                "Live DB (st=0)",
                "ALL 16 EF 3.1 Categories",
                "UNSOLVABLE: (I-A) Factor is exactly singular (R13) & EF CF coverage = 0.00%",
                0,
                0.0,
                0.0,
                None,
                None,
                None,
                None,
                None,
            ]
        )
        for cname, info in ((d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}).get("ef31_summary") or {}).items():
            rs = info.get("ratio_stats") or {}
            d6_cat_rows.append(
                [
                    "Counterfactual Sim-S2 (Platform Cache)",
                    cname,
                    "counterfactual_solved_post_R13A_plus_2308_EF",
                    info.get("matched_unchanged"),
                    info.get("within_25pct_pct"),
                    info.get("within_10pct_pct"),
                    rs.get("p10"),
                    rs.get("p25"),
                    rs.get("median"),
                    rs.get("p75"),
                    rs.get("p90"),
                ]
            )
    style_sheet(
        ws_d6s,
        ["CF 来源", "EF 3.1 类别", "状态", "未变更过程匹配数", "±5% (±25% for Sim-S2) 吻合%", "±10% 吻合%", "比值 P10", "比值 P25", "比值中位数", "比值 P75", "比值 P90"],
        d6_cat_rows,
    )

    ws_d6 = wb.create_sheet("D6 Counterfactual & Units")
    s30_cf = (d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}).get("stratified_30_counterfactual") or []
    if s30_cf:
        cols30 = list(s30_cf[0].keys())
        style_sheet(ws_d6, cols30, [[r.get(c) for c in cols30] for r in s30_cf])
    else:
        style_sheet(ws_d6, ["Note"], [["Live matrix singular; counterfactual not available"]])

    ws_d6u = wb.create_sheet("D6 Sim-S2 EF3.1 & Units")
    cf_rows: list[list[Any]] = []
    s1 = d6_cf.get("sim_s1_post_r13a_matrix_readiness") or {}
    cf_rows.append(["Sim-S1 Post-R13-A", "status / blockers / solve", s1.get("status"), s1.get("blocking_count"), (s1.get("solve") or {}).get("status"), s1.get("metrics")])
    for cname, info in ((d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}).get("ef31_summary") or {}).items():
        rs = info.get("ratio_stats") or {}
        cf_rows.append(["Sim-S2 EF 3.1", cname, info.get("matched_unchanged"), f"±10%={info.get('within_10pct_pct')}%", f"med={fmt_num(rs.get('median'), 4)}", info.get("buckets")])
    for u, info in ((d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}).get("cc_ratio_by_benchmark_unit") or {}).items():
        cf_rows.append(["Sim-S2 By Unit", u, info.get("count"), f"p25={info.get('p25')}", f"med={info.get('median_ratio')}", f"p75={info.get('p75')}"])
    ua = d6_cf.get("post_0725_unit_scale_audit") or {}
    cf_rows.append(["Unit Audit", "nov23_365_flows_qref_1_vs_1000", ua.get("nov23_migrated_flows_count"), f"qref=1: {ua.get('nov23_supplier_qrefs_at_1_tkm')}", f"qref=1000: {ua.get('nov23_supplier_qrefs_at_1000_unit_mismatch')}", ua.get("nov23_migrated_365_flows_exchange_ratios")])
    style_sheet(ws_d6u, ["类别", "指标/项目", "样本/总数", "关键值1", "关键值2", "详情"], cf_rows)

    # Sheet 9: D7 Metadata & Hygiene
    ws_d7 = wb.create_sheet("D7 Metadata & Hygiene")
    d7_rows = [[f"proc_11947:{k}", v] for k, v in (d7.get("processes_bafu_11947") or {}).items()]
    d7_rows += [[f"flow_11608:{k}", v] for k, v in (d7.get("flows_bafu_11608") or {}).items()]
    d7_rows += [[f"hygiene_proc:{k}", v] for k, v in (d7.get("workbench_content_hygiene_processes") or {}).items()]
    d7_rows += [[f"typeOfDataSet:{k}", v] for k, v in (d7.get("typeOfDataSet_distribution") or {}).items()]
    style_sheet(ws_d7, ["D7 指标", "计数"], d7_rows)

    # Sheet 10: D9a Regression
    ws_d9a = wb.create_sheet("D9a Regression")
    d9a_rows = [
        [r["source_baseline"], r["finding_code"], r["baseline_count"], r["current_status"], r["current_metric"], r["evidence_note"]]
        for r in (d9.get("d9a_baseline_20260714_23_codes") or []) + (d9.get("d9a_baseline_20260715_blockers_and_reviews") or [])
    ]
    for nf in d9.get("d9a_new_findings_20261204") or []:
        d9a_rows.append(["2026-12-04", nf["finding_code"], 0, nf["status"], nf["count"], nf["evidence_note"]])
    style_sheet(ws_d9a, ["来源基线", "问题代码", "基线计数", "当前状态", "当前实测", "证据说明"], d9a_rows)

    # Sheet 11: D9b Post-0725 Full Diff
    ws_d9b = wb.create_sheet("D9b Post-0725 Diff")
    d9b_rows = []
    for tbl, tinfo in (d9.get("d9b_full_post_0725_diff") or {}).items():
        for bname, binfo in (tinfo.get("batches") or {}).items():
            for tp in (binfo.get("top_changed_paths") or [])[:15]:
                ex0 = tp["examples"][0] if tp.get("examples") else {}
                d9b_rows.append(
                    [
                        tbl,
                        bname,
                        binfo.get("row_count"),
                        tp["path"],
                        tp["change_kind"],
                        tp["distinct_rows"],
                        tp["total_occurrences"],
                        ex0.get("before", ""),
                        ex0.get("after", ""),
                    ]
                )
            if not binfo.get("top_changed_paths"):
                d9b_rows.append([tbl, bname, binfo.get("row_count"), "<no_0725_base_or_identical>", "", 0, 0, "", ""])
    style_sheet(ws_d9b, ["表", "变更批次", "批次总行数", "变更 JSON 路径", "变更类型", "涉及行数", "总变更次", "变更前样例", "变更后样例"], d9b_rows)

    # Sheet 12: Issue Ledger
    ws_iss = wb.create_sheet("Issue Ledger")
    iss_cols = ["issue_id", "dimension", "severity", "theme_id", "entity_scope", "count", "title", "evidence_file", "root_cause", "recommended_action"]
    style_sheet(ws_iss, iss_cols, [[r[c] for c in iss_cols] for r in ledger])

    # Sheet 13: T1-T12 Themes
    ws_t = wb.create_sheet("T1-T12 Themes")
    t_cols = ["theme_id", "priority", "risk", "execution_mode", "dimension", "count", "title", "action"]
    style_sheet(ws_t, t_cols, [[r[c] for c in t_cols] for r in themes])

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_xlsx)


def build_markdown(
    grades: list[dict[str, str]],
    p1_cat: dict[str, Any],
    p1_prov: dict[str, Any],
    p1_rec: dict[str, Any],
    p1_snap: dict[str, Any],
    ro_delta: dict[str, Any],
    d1: dict[str, Any],
    d2: dict[str, Any],
    d2_cli: dict[str, Any],
    d3: dict[str, Any],
    d4: dict[str, Any],
    d5: dict[str, Any],
    d6: dict[str, Any],
    d6_cf: dict[str, Any],
    d7: dict[str, Any],
    d8: dict[str, Any],
    d9: dict[str, Any],
    ledger: list[dict[str, Any]],
    themes: list[dict[str, Any]],
) -> str:
    cur_v = p1_rec.get("current_db_full_view") or {}
    base_v = p1_rec.get("baseline_20260725") or {}
    cli_rls = p1_rec.get("cli_rls_reconciliation") or {}
    r13 = d4.get("r13_geography_collapse_audit") or {}
    vmr_c = d4.get("validate_matrix_readiness_bafu_core_11947") or {}
    vmr_a = d4.get("validate_matrix_readiness_bafu_all_11954") or {}
    tpc = d4.get("technosphere_provider_coverage") or {}
    hl3 = d3.get("headline_reuse_rates") or {}
    ef_m = d3.get("private_ef_canonical_matching") or {}
    sup3 = d3.get("support_reuse") or {}
    d5_inv = d5.get("bafu_elementary_inventory_summary") or {}
    d7p = d7.get("processes_bafu_11947") or {}
    d7f = d7.get("flows_bafu_11608") or {}
    d7h = d7.get("workbench_content_hygiene_processes") or {}
    d9b = d9.get("d9b_full_post_0725_diff") or {}
    sent = d9.get("d9a_targeted_sentinels") or {}

    lines: list[str] = []
    lines.append("# BAFU 数据库融合质量全面评估报告 (v1)")
    lines.append("")
    lines.append(f"- **生成时间 (UTC)**：{datetime.now(timezone.utc).isoformat()}")
    lines.append("- **评估范围**：`user_id = dab05739-1a42-421b-8170-3b77146d1d64`（BAFU 私有草稿账号，`state_code = 0` 草稿域）及其与公共库 `state_code = 100`、BAFU 2026 v1 源包、BAFU 2025 V2 官方 LCIA 基准的交叉验证")
    ro_win = ro_delta.get("audit_id_window") or {}
    lines.append(
        f"- **只读合规证明**：所有远程 PostgreSQL 查询均在 `BEGIN TRANSACTION READ ONLY` + `SHOW transaction_read_only = 'on'` 护栏内执行；"
        f"66 分钟快照窗口内全局 `private.command_audit_log` 最大 ID 从 `{ro_win.get('before')}` 增至 `{ro_win.get('after')}`（+{ro_win.get('delta_rows')} 条），"
        f"经独立只读审计（`p1_readonly_delta_audit.json`）证实全部为共享生产库上其他账号并发活动（主要为 `governed_archive_and_physical_delete_wave1b`），"
        f"BAFU `actor_user_id` 写入 **`{ro_delta.get('bafu_actor_rows_after_before_id')}`** 条、全 6 表 BAFU `target_id` 写入 **`{ro_delta.get('total_bafu_target_rows_after_before_id')}`** 条（`{ro_delta.get('verdict')}`），零写入、零晋升、零公共库触碰。"
    )
    lines.append("- **关联追踪**：[tiangong-lca/foundry#338](https://github.com/tiangong-lca/foundry/issues/338) | Console 授权域 MR 分支：`feat/bafu-authorized-scope-v3.6`")
    lines.append("")

    # 1. Executive Summary
    lines.append("## 1. 执行摘要与九维总评 (A–D)")
    lines.append("")
    lines.append("| 维度 | 评级 | 核心量化结论 |")
    lines.append("| --- | :---: | --- |")
    for g in grades:
        lines.append(f"| {g['dim']} | **{g['grade']}** | {g['headline']} |")
    lines.append("")
    lines.append("### 总体定性判断")
    lines.append("")
    ua = d6_cf.get("post_0725_unit_scale_audit") or {}
    sim_s1 = d6_cf.get("sim_s1_post_r13a_matrix_readiness") or {}
    sim_s2 = d6_cf.get("sim_s2_post_r13a_plus_t4_lcia") or {}
    ny_cnt = sent.get("nylon6_public_d2af8e23_ref_count")
    fp118_cnt = sent.get("flows_still_referencing_118f2a40_count")
    miss_tod_cnt = d7p.get("missing_typeOfDataSet", 0)
    miss_md_cnt = (p1_cat.get("bafu_process_quick_stats") or {}).get("missing_extracted_md")
    lines.append(
        f"1. **当前底座与三端可见性完好，但数据库整体处于“不可计算、未融合”状态**：BAFU 2026 v1 全部 `{fmt_int(cur_v.get('processes_matching_2026_source_uuids'))} / 11,947` 个源过程在库，正式引用 100% 闭环（0 断链），派生 `extracted_md`/`embedding_ft` 缺失 `{fmt_int(miss_md_cnt)}`，SQL / CLI (RLS) / Web UI 三端计数精确一致（`11,954` 过程 / `11,608` 流），历史致命缺陷（Nylon 66→公共 Nylon 6 误映射=`{fmt_int(ny_cnt)}`、废弃 FP `118f2a40`=`{fmt_int(fp118_cnt)}`、缺失 `typeOfDataSet`=`{fmt_int(miss_tod_cnt)}`）已清零；**但现库无法直接用于平台 LCA 求解与跨库融合**。"
    )
    lines.append(
        "2. **三大致命结构性阻断（均为 P0 级）**："
        f"(a) **R13 跨地理产品流折叠直接导致技术圈矩阵奇异不可解**：767 条跨地理目标流波及 `{fmt_int(r13.get('exchanges_referencing_collapsed_flows'))}` 条交换，其中 **`{fmt_int(r13.get('live_ex_location_missing'))}`（99.98%）缺失 `exchange.location`**，导致 `{fmt_int(r13.get('live_routing_wrong_geo_or_diluted'))}` 条交换路由失真/稀释，在天然气/电力/热力市场混合过程制造 **21 个 `M_ii <= 0`、17 个 `rho >= 1` 阻塞 SCC 与 32 个原始自环>=1**，使 `(I - A)` **精确奇异**；反事实仿真 `Sim-S1` 证明仅恢复 R13-A 即可使阻塞一键清零为 **`{sim_s1.get('blocking_count')}`**（`min M_ii=0.686`, `max_rho=0.686`, `splu` 通过）！"
        f" (b) **基本流公共融合率倒退至 `0.00%` 导致 LCIA 特征化覆盖率为 `0.00%`**：2026-07-25 升级重写使全部 `{fmt_int(hl3.get('elementary_flow_private_exchanges'))}` 条基本流交换全部指向 `{fmt_int(hl3.get('elementary_flow_private_total_owned'))}` 条 BAFU 私有基本流，与 DB `st=100`（20 方法）及平台缓存（25 方法）完全断联；"
        f" (c) **09-14 与 11-23 批处理叠加制造 `1000×` 货运量纲冲突及 `kWh/MJ` 部分缩放**：11-23 将 365 条货运流迁至 `838aaa20 (t*km)` 但未回退 09-14 按 `kg*km` 放大 1000× 的 **{ua.get('nov23_supplier_qrefs_at_1000_unit_mismatch')} 条骨干货运 QRef（`meanAmount=1000`）及 6,157 条消费交换**（`Sim-S2` 实测直接需求比值 `0.0003`）；且 1,943 个 `kWh` 电力过程中仅 243 个缩放为 `3.6 MJ`。"
    )
    lines.append(
        f"3. **其余高优治理项**：11,297 / 11,608 条流（97.3%）携带 `1900-01-01T00:00:00.000Z` 哨兵时间戳触发 Console 方法学门禁失败；账号内混入 7 条 2026-10 非源测试草稿（`rv=false`，含仅有的 2 条断链）及 1 条 `rv=null` 流；全库中文 `baseName` 为 0 导致 Web UI 中文搜“电力”仅命中 2 条非源草稿。"
    )
    lines.append("")

    # 2. P1 Census, Dual Perspective & Post-07-25 Provenance
    lines.append("## 2. 数据盘点、双视角对账与 2026-07-25 后变更溯源")
    lines.append("")
    lines.append("> **双视角严格区分**：下表显式区分 **全库服务视角（Postgres 只读查询，绕过 RLS）** 与 **BAFU 账号可见视角（`@tiangong-lca/cli` 受 RLS 约束）**，并单独隔离 3 条已被晋升至 `state_code = 100` 的只读支持资产。")
    lines.append("")
    lines.append("| 实体表 | 2026-07-25 终态基线 | 2026-12-04 全库视角 (`st=0`) | 2026-12-04 全库视角 (`st=100` 只读) | CLI BAFU 账号可见 (RLS) | 差异解释 |")
    lines.append("| --- | ---: | ---: | ---: | --- | --- |")
    cli_spots = cli_rls.get("spot_checks_by_table") or {}
    lines.append(
        f"| `processes` | {fmt_int(base_v.get('processes'))} | **{fmt_int(cur_v.get('processes_st0_total'))}** (11,947 源 + 7 非源) | 0 | **{fmt_int(cli_rls.get('cli_visible_process_count'))}** (精确一致={cli_rls.get('process_count_exact_match')}) | +7 为 10 月非源演练/对比草稿（`v01.01.000`, `rv=false`, 含 387 条交换） |"
    )
    lines.append(
        f"| `flows` | {fmt_int(base_v.get('flows'))} | **{fmt_int(cur_v.get('flows_st0_total'))}** (`rv=true`: 11,607; `rv=null`: 1) | 0 | 可见抽检通过 (`returned={ (cli_spots.get('flow_st0') or {}).get('returned') }`, `hasMore=true`) | 总数完全一致；1 条 `DummyWasteTreatment` `rv=null` |"
    )
    lines.append(
        f"| `sources` | 191 (`st=0`) | **{fmt_int(cur_v.get('sources_st0'))}** | **{fmt_int(cur_v.get('sources_st100_public_read_only'))}** | `st=0` 可见；`st=100` 返回 **{(cli_spots.get('source_st100') or {}).get('returned')}** | 2 条（`16938856` ILCD format、`82bc2e49` External LCA source）于 2026-08-02 晋升 `st=100` |"
    )
    lines.append(
        f"| `contacts` | 1 | 0 | **{fmt_int(cur_v.get('contacts_st100_public_read_only'))}** | `st=100` 返回 **{(cli_spots.get('contact_st100') or {}).get('returned')}** | `a6db11f5` FOEN (BAFU) 于 2026-08-02 晋升 `st=100`（只读边界） |"
    )
    lines.append(
        f"| `flowproperties` | 10 | **{fmt_int(cur_v.get('flowproperties_st0'))}** | 0 | `st=0` 返回 **{(cli_spots.get('flowproperty_st0') or {}).get('returned')}** | 3 条于 2026-09-21 修正归属描述（Foundry #60） |"
    )
    lines.append(
        f"| `unitgroups` | 10 | **{fmt_int(cur_v.get('unitgroups_st0'))}** | 0 | `st=0` 返回 **{(cli_spots.get('unitgroup_st0') or {}).get('returned')}** | 3 条于 2026-09-21 修正归属描述（Foundry #60） |"
    )
    lines.append("")
    lines.append(
        f"- **混合快照复用验证**：基于 `2026-07-25T00:55:48Z` 前置时间戳与零 post-`T_snap` 审计日志双重护栏，复用未变更快照（`6,075` 过程 + `10,921` 流 + `189` 来源），并完成 **30 过程 + 30 流**随机/极值抽样回读校验（**60/60 完全一致，`mismatches = 0`**），仅增量下载全部变更行（`5,879` 过程 + `687` 流 + 支持表）。"
    )
    lines.append("")

    # 3. D1 Fidelity
    d1s = d1.get("stats") or {}
    d1a = d1.get("a_to_hr_396_audit") or {}
    lines.append("## 3. D1：源包保真度 (BAFU 2026 v1 XML vs 现库)")
    lines.append("")
    lines.append(f"- **过程集合对账**：源包 `11,947` 个过程 100% 落库（缺失 `0`）；现库 11,947 源过程共 `{fmt_int(cur_v.get('exchanges_on_2026_source_processes'))}` 条交换（相对 07-25 基线 `420,063` 差异 `{cur_v.get('exchanges_on_2026_source_processes', 0) - 420063:+d}`）。")
    lines.append(f"- **交换数量精确匹配**：`{fmt_int(d1s.get('exchange_count_exact_match'))} / 11,947`（{pct(d1s.get('exchange_count_exact_match', 0), 11947)}）")
    lines.append(f"- **方向 + 数值多重集精确匹配**：`{fmt_int(d1s.get('dir_and_amount_multiset_exact'))} / 11,947`（{pct(d1s.get('dir_and_amount_multiset_exact', 0), 11947)}）；差异 `{fmt_int(d1s.get('dir_and_amount_multiset_diff'))}` 个过程均源于 2026-09-13/14 与 2026-09-21/22 单位换算批处理（`×1000`、`×3.6`、`÷8760`）。")
    lines.append(
        f"- **重大单位量纲冲突（D9b + D6 交叉审计）**："
        f"`2026-09-14` 按旧 `118f2a40 (kg*km)` 放大 `×1000` 的 `{fmt_int((ua.get('nov23_migrated_365_flows_exchange_ratios') or {}).get('x1000_tkm_or_t_to_kg', 0))}` 条货运交换（含 `{ua.get('nov23_supplier_qrefs_at_1000_unit_mismatch')}` 条供应方 QRef），在 `2026-11-23` 365 条货运流迁至 `838aaa20 (t*km)` 后未同步回退，导致与其余 `{ua.get('nov23_supplier_qrefs_at_1_tkm')}` 条 `1.0 t*km` 货运过程存在 **1000× 单位定义不一致**；另 1,943 个 `kWh` 电力过程中仅 `243` 个缩放为 `3.6 MJ`。"
    )
    lines.append(f"- **396 条 `a → hr` 单位变更审计**：`{json.dumps(d1a, ensure_ascii=False)}`（395/396 已在库按 `1/8760` 换算为 `a`，与 Web UI `printer` 详情 `0.0001141 a` 实测吻合）。")
    lines.append(f"- **本地 `.foundry` 不可持久路径残留**：`{fmt_int(d1.get('local_foundry_locator_process_count'))}` 个过程")
    lines.append(f"- **交换注释 500 字符截断核查**：确认截断过程 `{fmt_int(d1s.get('confirmed_truncated_exchange_comments_procs'))}` 个（库内恰为 500 字符注释 `{fmt_int(d1s.get('db_exchange_comments_exact_500'))}` 条 vs 源包 >500 字符 `{fmt_int(d1s.get('source_exchange_comments_gt_500'))}` 条）。")
    lines.append("")

    # 4. D2 Closure & Dual Schema
    lines.append("## 4. D2：引用闭环、孤儿实体与双 Schema + CLI 校验")
    lines.append("")
    lines.append("### 4.1 双 Schema 全量校验 (`tidas-toolkit` + `tidas-spec`)")
    lines.append("")
    lines.append("| 表/子集 | 总行数 | 双 Schema 通过 | 双 Schema 失败 | 通过率 |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for tbl, info in (d2.get("dual_schema_by_table") or {}).items():
        tot = info.get("total", 0)
        ps = info.get("dual_schema_pass", 0)
        fl = info.get("dual_schema_fail", 0)
        lines.append(f"| `{tbl}` | {fmt_int(tot)} | {fmt_int(ps)} | {fmt_int(fl)} | {pct(ps, tot)} |")
    lines.append("")
    if d2_cli:
        lines.append(f"### 4.2 `@tiangong-lca/cli dataset process validate` 200 过程分层抽样校验")
        lines.append("")
        lines.append(f"- 抽样总数：`{d2_cli.get('sample_size')}`；校验分层结果：`{json.dumps(d2_cli.get('validation_layers_summary'), ensure_ascii=False)}`（193/193 源过程 CLI Schema 100% 通过，仅 7 条非源草稿 Schema 失败；`content` 与 `multilingual` 200/200 通过；180 条失败系因缺失年产量触发 `authoring_evidence`）。")
        lines.append("")
        lines.append("| 分层 | 抽样数 | Schema 通过 | `ok=true` | 含问题数 | 结果分布 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
        for st_name, sb in (d2_cli.get("by_stratum") or {}).items():
            lines.append(f"| `{st_name}` | {sb.get('total')} | {sb.get('schema_pass')} | {sb.get('ok_true')} | {sb.get('with_issues')} | `{json.dumps(sb.get('outcomes'), ensure_ascii=False)}` |")
        if d2_cli.get("top_issue_codes"):
            lines.append("")
            lines.append(f"- Top CLI 校验问题码：`{json.dumps(d2_cli.get('top_issue_codes')[:10], ensure_ascii=False)}`")
        lines.append("")

    lines.append("### 4.3 引用闭环与未引用孤儿实体")
    lines.append("")
    lines.append("| 目标表 | 正式引用总次 | 精确匹配 (`id@ver`) | 仅 UUID 匹配 (版本差) | 断链 (`Unresolved`) | BAFU 私有总数 | BAFU 内被引用 | BAFU 内孤儿 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    d2_ref = d2.get("referential_closure") or {}
    d2_orph = d2.get("orphan_bafu_entities") or {}
    for tbl in ("flows", "flowproperties", "unitgroups", "sources", "contacts"):
        t_tot = sum(int(v.get("total", 0)) for k, v in d2_ref.items() if isinstance(v, dict) and k.endswith(f"->{tbl}"))
        t_ex = sum(int(v.get("exact_resolved", 0)) for k, v in d2_ref.items() if isinstance(v, dict) and k.endswith(f"->{tbl}"))
        t_vm = sum(int(v.get("uuid_only_version_mismatch", 0)) for k, v in d2_ref.items() if isinstance(v, dict) and k.endswith(f"->{tbl}"))
        t_un = sum(int(v.get("unresolved", 0)) for k, v in d2_ref.items() if isinstance(v, dict) and k.endswith(f"->{tbl}"))
        op = d2_orph.get(tbl) or {}
        lines.append(
            f"| `{tbl}` | {fmt_int(t_tot)} | {fmt_int(t_ex)} | {fmt_int(t_vm)} | **{fmt_int(t_un)}** | {fmt_int(op.get('total_bafu_rows', 0))} | {fmt_int(op.get('referenced_by_bafu', 0))} | {fmt_int(op.get('unreferenced_by_bafu_orphans', 0))} |"
        )
    lines.append("")

    # 5. D3 Public Fusion
    lines.append("## 5. D3：公共库融合度与规范复用")
    lines.append("")
    lines.append(f"- **基本流公共复用率**：按交换实例 **{hl3.get('elementary_flow_public_reuse_by_exchanges_pct')}%**（公共 `{fmt_int(hl3.get('elementary_flow_public_exchanges'))}` vs BAFU 私有 `{fmt_int(hl3.get('elementary_flow_private_exchanges'))}`）；按去重基本流 **{hl3.get('elementary_flow_public_reuse_by_distinct_flows_pct')}%**（公共 `{fmt_int(hl3.get('elementary_flow_public_distinct'))}` vs BAFU 私有被引用 `{fmt_int(hl3.get('elementary_flow_private_distinct_referenced'))}`，名下共拥有 `{fmt_int(hl3.get('elementary_flow_private_total_owned'))}` 条私有基本流）。")
    lines.append(f"- **产品流公共复用率**：按交换实例 **{hl3.get('product_flow_public_reuse_by_exchanges_pct')}%**（公共 `{fmt_int(hl3.get('product_flow_public_exchanges'))}` vs BAFU 私有 `{fmt_int(hl3.get('product_flow_private_exchanges'))}`）。")
    lines.append(f"- **私有基本流 vs 公共 `st=100` 候选池（池大小 `{fmt_int(ef_m.get('public_st100_ef_pool_size'))}`）匹配分层**：")
    lines.append(f"  - 按流条数：`{json.dumps(ef_m.get('by_tier_flow_count'), ensure_ascii=False)}`")
    lines.append(f"  - 按交换引用次：`{json.dumps(ef_m.get('by_tier_exchange_refs'), ensure_ascii=False)}`")
    lines.append(f"- **支持资产复用**：Flow→FP `{json.dumps(sup3.get('bafu_flows_to_flowproperty'), ensure_ascii=False)}`；FP→UG `{json.dumps(sup3.get('bafu_flowproperties_to_unitgroup'), ensure_ascii=False)}`；Process→Source `{json.dumps(sup3.get('bafu_processes_to_sources_instances'), ensure_ascii=False)}`；Process→Contact `{json.dumps(sup3.get('bafu_processes_to_contacts_instances'), ensure_ascii=False)}`。")
    ov3 = d3.get("public_process_overlap_candidates") or {}
    lines.append(f"- **与公共 `st=100` 过程重叠候选**：归一化 `(baseName + location)` 精确匹配 `{fmt_int(ov3.get('exact_normalized_name_and_location_matches'))}` 对，仅名称匹配异地 `{fmt_int(ov3.get('normalized_name_only_different_location'))}` 对。")
    lines.append("")

    # 6. D4 Technosphere Matrix & R13 Deep Audit
    lines.append("## 6. D4：技术圈矩阵可解性与 R13 地理折叠深度审计（决策点 1 核心依据）")
    lines.append("")
    lines.append("### 6.1 Hawkins-Simon 与稀疏 LU 矩阵健康度（对齐 `worker` `split_by_process_volume` 语义）")
    lines.append("")
    lines.append(f"- **BAFU 核心 11,947 矩阵**：状态 = **`{vmr_c.get('status')}`**，非零元 `a_nnz = {fmt_int(vmr_c.get('a_nnz'))}`，最小对角元 `min(M_ii) = {fmt_num(vmr_c.get('m_min_diag'), 6)}`，最大 SCC 谱半径 `max_rho = {fmt_num(vmr_c.get('max_scc_spectral_radius'), 6)}`。")
    lines.append(f"  - 阻塞项：`{len(vmr_c.get('blockers') or [])}`（QRef 无效={vmr_c.get('qref_invalid_count')}，对角元<=0={vmr_c.get('non_positive_diagonals_count')}，SCC 谱半径>=1={vmr_c.get('scc_blocking_count')}）")
    lines.append(f"  - 告警项：原始自环>=1（被多供应方稀释）=`{vmr_c.get('diluted_raw_self_loops_count')}`，高放大 SCC (`rho>=0.8`) = `{vmr_c.get('scc_warnings_count')}`")
    lines.append(f"  - 稀疏 LU 求解检验：`{json.dumps(vmr_c.get('solve_summary'), ensure_ascii=False)}`")
    lines.append(f"- **含 7 条非源草稿全集 11,954 矩阵**：状态 = **`{vmr_a.get('status')}`**，阻塞项 = `{vmr_a.get('blockers_count')}`。")
    lines.append(f"- **技术圈供应方覆盖**：")
    lines.append(f"  - BAFU-only (11,947)：`{json.dumps(tpc.get('bafu_only_11947'), ensure_ascii=False)}`（0-供应方截断交换 `{fmt_int(tpc.get('total_cutoff_exchange_instances_bafu_only'))}` 次 / `{fmt_int(tpc.get('distinct_cutoff_flows_in_bafu_only'))}` 条去重流）")
    lines.append(f"  - BAFU + Public `st=100` 并集：`{json.dumps(tpc.get('bafu_plus_public_st100_union'), ensure_ascii=False)}`（公共库补齐 `{fmt_int(tpc.get('cutoff_flows_resolved_by_public_st100'))}` 条截断流 / `{fmt_int(tpc.get('cutoff_instances_resolved_by_public_st100'))}` 次交换；跨库双供应方碰撞 `{fmt_int(tpc.get('cross_db_provider_collision_distinct_flows'))}` 条流 / `{fmt_int(tpc.get('cross_db_provider_collision_exchange_instances'))}` 次交换）")
    lines.append(f"  - 负值技术圈交换：`{fmt_int(tpc.get('negative_technosphere_exchanges'))}`；负值基本流交换：`{fmt_int(tpc.get('negative_elementary_exchanges'))}`；零值交换：`{fmt_int(tpc.get('zero_amount_exchanges'))}`。")
    lines.append("")

    lines.append("### 6.2 R13 跨地理产品流折叠深度审计（对照“信息量不缺失、信息层面绝对等效”原则）")
    lines.append("")
    lines.append("| 审计维度 | 实测数值 | 说明 |")
    lines.append("| --- | ---: | --- |")
    lines.append(f"| Crosswalk 跨地理多对一目标流总数 | {fmt_int(r13.get('collapsed_target_flows_total_in_crosswalk'))} | 2026-07-15 识别的 4,509 → 767 折叠目标 |")
    lines.append(f"| 现库被引用目标流 / 含多 BAFU 供应方目标流 | {fmt_int(r13.get('collapsed_target_flows_referenced_in_live_db'))} / {fmt_int(r13.get('collapsed_target_flows_with_multi_bafu_providers'))} | 几乎全部在活跃计算图中 |")
    lines.append(f"| 波及交换实例 / 波及过程数 | {fmt_int(r13.get('exchanges_referencing_collapsed_flows'))} / {fmt_int(r13.get('processes_referencing_collapsed_flows'))} | 占全库 11,947 过程的 {pct(r13.get('processes_referencing_collapsed_flows', 0), 11947)} |")
    lines.append(f"| 现库 `exchange.location` 有值 / **缺失** | {fmt_int(r13.get('live_ex_location_present'))} / **{fmt_int(r13.get('live_ex_location_missing'))}** | 缺失时 `worker` 退回消费过程自身地理 |")
    cons_vs_orig = r13.get("when_ex_loc_missing_consumer_loc_vs_orig_loc") or {}
    lines.append(f"| 缺失 `exchange.location` 时消费地 != 原意图地（静默跨国误路由） | **{fmt_int(cons_vs_orig.get('consumer_DIFFERS_from_orig', 0))}** | 消费地==原意图地={fmt_int(cons_vs_orig.get('consumer_equals_orig', 0))} |")
    lines.append(f"| 现库 `worker` 路由精确命中唯一原地理 vs **失真或稀释** | {fmt_int(r13.get('live_routing_exact_match_orig_loc'))} vs **{fmt_int(r13.get('live_routing_wrong_geo_or_diluted'))}** | 现库直接计算的地理路由误差规模 |")
    lines.append(f"| **反事实模拟方案 B**（仅回填 `exchange.location = orig_loc`）精确 1:1 等效 | {fmt_int(r13.get('hypothetical_option_b_exact_1to1_same_geo'))} | 仅依赖 `exchange.location` 可挽回的交换 |")
    lines.append(f"| **反事实模拟方案 B 仍无法达成 1:1 等效（残余失真/歧义）** | **{fmt_int(r13.get('hypothetical_option_b_still_ambiguous_or_wrong_geo'))}** | 原因拆解：`{json.dumps(r13.get('option_b_ambiguity_reasons'), ensure_ascii=False)}` |")
    lines.append(f"| 同折叠流且同供应方地理的多过程碰撞组 | {fmt_int(r13.get('provider_same_flow_same_loc_collision_groups'))} | 同 `(flow, loc)` 存在多个 BAFU 过程导致强制均分 |")
    lines.append("")
    lines.append("#### R13 三种治理路径对照（供决策点 1 拍板）")
    lines.append("")
    lines.append("- **方案 R13-A（推荐：按源地理恢复独立产品流 + 保留规范化 `exchange.location`）**：严格满足“信息量不缺失、信息层面绝对等效”的根本原则，100% 消除跨地理折叠导致的 `GLO/RoW`、`RER/DE/FR` 层级混叠与同流稀释；按 2026-07-15 crosswalk 核算，跨地理折叠缩减数为 `3,740`（由 2025-v2 基准的 `15,120` 流 + 2026 新增流形成），恢复独立地理流后需新增对应 ~3,740 条地理区分产品流并更新受影响交换引用。")
    lines.append("- **方案 R13-B（仅保留折叠流并回填 `exchange.location`）**：不新增流，但上述反事实模拟已定量证明在 `worker` 当前 `provider_geography_tier_rank` 规则下仍有残余非等效交换（例如 `GLO` 与 `RoW` 同属 `Global` 档、`RER` 与国家码在区域档混叠、或同流同地理多技术碰撞）。")
    lines.append("- **方案 R13-C（混合方案：回填全部 `exchange.location` + 仅对方案 B 残余非等效的碰撞流子集拆回独立地理流）**：在控制流膨胀与实现 100% 路由等效之间取得工程折中，但需逐一验证 `GLO`/`RoW` 等跨档边界。")
    lines.append("")

    # 7. D5 LCIA Coverage
    lines.append("## 7. D5：LCIA 特征化覆盖率")
    lines.append("")
    lines.append(f"- **BAFU 基本流清单**：共 `{fmt_int(d5_inv.get('total_distinct_ef_uuids'))}` 个去重 UUID（`{fmt_int(d5_inv.get('total_distinct_ef_dir_pairs'))}` 个 `(flow, direction)` 对、`{fmt_int(d5_inv.get('total_ef_exchange_instances'))}` 条交换实例）；按归属分布（实例）：`{json.dumps(d5_inv.get('instances_by_owner'), ensure_ascii=False)}`。")
    lines.append(f"- **DB `st=100`（{d5.get('db_st100_methods_total')} 个方法）任一方法特征化覆盖**：去重对 **{d5_inv.get('characterized_by_any_db_st100_method_pct')}%**，按交换实例 **{d5_inv.get('characterized_by_any_db_st100_instances_pct')}%**。")
    lines.append(f"- **Platform 缓存（25 个方法）任一方法特征化覆盖**：按交换实例 **{d5_inv.get('characterized_by_any_platform_cache_instances_pct')}%**。")
    al5 = d5.get("db_st100_vs_platform_cache_alignment") or {}
    lines.append(f"- **EF 3.1 16 大类方法就绪核对**：DB `st=100` 含 `{len(al5.get('ef31_16_present_in_db_st100') or [])}/16` 个（缺失 `{len(al5.get('ef31_16_missing_from_db_st100') or [])}` 个），Platform 缓存含 `{len(al5.get('ef31_16_present_in_platform_cache') or [])}/16` 个。")
    lines.append("")
    lines.append("| DB `st=100` 方法名称 | 方法总因子 | 命中去重 EF×方向 | 去重覆盖% | 命中交换实例 | 实例覆盖% | 方向不匹配损失 | 命中私有 EF |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for m in d5.get("db_st100_method_coverage", []):
        lines.append(
            f"| {m.get('name_en') or m.get('method_id')} | {fmt_int(m.get('total_factors_in_method'))} | {fmt_int(m.get('matched_distinct_ef_dir'))} | {m.get('matched_distinct_pct')}% | {fmt_int(m.get('matched_exchange_instances'))} | {m.get('matched_instances_pct')}% | {m.get('direction_mismatch_lost_pairs')} | {m.get('hit_bafu_private_pairs')} |"
        )
    lines.append("")
    lines.append("### Top 15 高频未特征化基本流（DB `st=100` 全方法零命中）")
    lines.append("")
    lines.append("| Flow UUID | 归属 | 方向 | 交换出现次 | 名称 | CAS | 隔室 | Platform 缓存有 CF? |")
    lines.append("| --- | --- | --- | ---: | --- | --- | --- | :---: |")
    for u in (d5.get("top_50_uncharacterized_elementary_flows_in_db_st100") or [])[:15]:
        lines.append(
            f"| `{u['flow_id'][:8]}…` | `{u['owner_cat']}` | {u['direction']} | {fmt_int(u['exchange_occurrences'])} | {u['base_name'][:45]} | {u['cas_number'] or '-'} | {u['compartment'][:35]} | {'是' if u['characterized_in_platform_cache'] else '否'} |"
        )
    lines.append("")

    # 8. D6 End-to-End LCIA Benchmark Validation
    lines.append("## 8. D6：端到端摇篮到大门 LCIA 数值验证 (vs BAFU 2025 官方基准)")
    lines.append("")
    lines.append(f"- **数值验证方法**：使用与 `worker` 完全一致的 `(I - A)` 稀疏 LU 分解（`splu` 成功=`{d6.get('matrix_splu_solved')}`，转置批解与直接前向解最大绝对误差 `{fmt_num(d6.get('max_transpose_abs_diff'), 2)}`），对全部 `{fmt_int(d6.get('benchmark_matched_processes'))}` 个匹配到官方 `BAFU-2025 version2_LCIA Results.xlsx` 的过程进行全图 EF 3.1 16 类对比。")
    lines.append(f"- **CLI `study` 状态说明**：{d6.get('cli_study_note')}")
    lines.append("- **方法学透明声明**：未特征化基本流不等于零环境影响；官方基准基于 BAFU 2025 V2（含 212 个 2025→2026 发生数值/单位修订的过程），且不同软件平台的 EF 3.1 特征化因子版本（如生物源 CO₂、区域化 AWARE 水足迹）可能存在方法实现差异，故下表专门拆分“2025→2026 未变更过程”统计吻合率。")
    lines.append("")
    lines.append("### 8.1 现库全量 EF 3.1 16 项指标对齐概览（2025→2026 未变更过程）")
    lines.append("")
    db_cats = d6.get("ef31_results_using_db_st100_methods") or {}
    pl_cats = d6.get("ef31_results_using_platform_cache_methods") or {}
    if d6.get("matrix_splu_solved") and db_cats:
        lines.append("| EF 3.1 影响类别 | DB `st=100` ±5% 吻合 | DB `st=100` ±10% 吻合 | DB 比值中位数 | Platform 缓存 ±10% 吻合 | Platform 比值中位数 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for cname in db_cats:
            di = db_cats.get(cname) or {}
            pi = pl_cats.get(cname) or {}
            d_med = (di.get("ratio_stats_unchanged_2025_2026") or {}).get("median")
            p_med = (pi.get("ratio_stats_unchanged_2025_2026") or {}).get("median")
            d5p = f"{di.get('within_5pct_unchanged_pct')}%" if di.get("status") == "solved" else "方法缺失"
            d10p = f"{di.get('within_10pct_unchanged_pct')}%" if di.get("status") == "solved" else "方法缺失"
            p10p = f"{pi.get('within_10pct_unchanged_pct')}%" if pi.get("status") == "solved" else "方法缺失"
            lines.append(f"| {cname} | {d5p} | {d10p} | {fmt_num(d_med, 4)} | {p10p} | {fmt_num(p_med, 4)} |")
        lines.append("")
        att = d6.get("cc_gt10pct_deviation_attribution") or {}
        lines.append(f"- **EF 3.1 气候变化 >10% 偏差归因（共 `{fmt_int(att.get('total_gt10pct_processes'))}` 个过程，标签可叠加）**：`{json.dumps(att.get('cause_tag_counts_non_exclusive'), ensure_ascii=False)}`")
    else:
        lines.append(
            "> **现库不可直接求解**：当前 BAFU `st=0` 核心 11,947 技术圈矩阵因 R13 地理折叠呈**严格奇异**（`splu(I - A)` 报错 `Factor is exactly singular`：`21` 个 `M_ii <= 0`、`17` 个 `rho >= 1` 阻塞 SCC），且现库 3,329 条私有基本流在 DB `st=100`（20 方法）与 Platform 缓存（25 方法）中的特征化因子覆盖率均为 **`0.00%`**，因此无法生成现库端到端 EF 3.1 数值对照表（现库已解过程 = `0`）。下文 **8.2 节（`Sim-S1` / `Sim-S2`）与 8.3 节** 给出严格去奇异与基础 EF 映射后的全量 11,947 过程反事实仿真结果与精确诊断。"
        )
    lines.append("")
    lines.append("### 8.2 现库不可解的根因证明与反事实仿真 (`Sim-S1` / `Sim-S2`)")
    lines.append("")
    lines.append(
        f"- **反事实 `Sim-S1`（仅在内存中恢复 R13-A 独立地理流，零数据库写入）**："
        f"`validate_matrix_readiness` 立即从现库 **`blocked`（3 阻塞：21 个 `M_ii<=0`、17 个 `rho>=1`、32 个原始自环、`splu` 奇异失败）** 翻转为 **`{sim_s1.get('status')}`（`blockers={sim_s1.get('blocking_count')}`、`advisories={sim_s1.get('advisory_count')}`、最小对角元 `min M_ii={fmt_num((sim_s1.get('metrics') or {}).get('m_min_diagonal'), 4)}`、最大谱半径 `max_rho={fmt_num((sim_s1.get('metrics') or {}).get('max_scc_spectral_radius'), 4)}`、原始自环=0、`splu` 求解 200/200 通过）**！直接构成 R13 折叠引发矩阵奇异的决定性因果证明。"
    )
    lines.append(
        f"- **反事实 `Sim-S2`（`Sim-S1` 可解矩阵 + 套用 D3 严格/中等名称匹配 `{fmt_int(sim_s2.get('ef_remapped_high_plus_med_flows'))} / 3,329` 条公共 `st=100` 基本流与平台 EF 3.1 CF）**："
        f"全量 `11,947` 过程稀疏 LU 求解成功，覆盖 `{fmt_int(sim_s2.get('ef_remapped_exchange_instances'))}` 条基本流实例（仍有 `{fmt_int(sim_s2.get('ef_unmapped_exchange_instances'))}` 条未映射，含 `Carbon dioxide, fossil`、`Methane, fossil`、`Water (Mass vs Volume)` 等高频物质），精确暴露出："
    )
    lines.append("  1. 剩余 860 条未简单匹配的高频基本流（尤其是化石 CO₂/CH₄、SO₂/NOₓ、水 `kg→m³` 换算）是导致 `Sim-S2` 气候变化中位比值 `0.677`、酸化 `0.066`、水足迹 `0.000` 的直接原因，必须在 T4 中用同义词+隔室+量纲映射补齐；")
    lines.append("  2. 按单位分组比值直接捕获单位尺度错位：`tkm` 中被 09-14 放大 1000× 且 11-23 迁至 `t*km` 的 9 条货运过程比值低至 `0.0003`（`0.001×`），`h`（17 条，在库转 `a`）中位比值 `4,371`（`~8760×` 尺度），`kmy`（13 条，在库转 `m*a`）中位比值 `0.00082`（`~0.001×` 尺度）。")
    lines.append("")
    lines.append("| 反事实 Sim-S2 EF 3.1 类别（仅套用 2,308 简单匹配 EF） | 未变更过程数 | ±10% 吻合 | ±25% 吻合 | 比值 P25 | 比值中位数 | 比值 P75 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for cname, info in (sim_s2.get("ef31_summary") or {}).items():
        rs = info.get("ratio_stats") or {}
        lines.append(
            f"| {cname} | {fmt_int(info.get('matched_unchanged'))} | {info.get('within_10pct_pct')}% | {info.get('within_25pct_pct')}% | {fmt_num(rs.get('p25'), 3)} | {fmt_num(rs.get('median'), 3)} | {fmt_num(rs.get('p75'), 3)} |"
        )
    lines.append("")
    lines.append("### 8.3 反事实分层 30 过程基准对照样本（完整表见 Excel `D6 Counterfactual & Units`）")
    lines.append("")
    lines.append("| 分层 | 过程名称 | 地理 | 基准单位 / 库单位 (`QRef`) | 官方 GWP (kg CO₂e) | Sim-S2 计算 | 比值 |")
    lines.append("| --- | --- | :---: | :---: | ---: | ---: | ---: |")
    for row in (sim_s2.get("stratified_30_counterfactual") or [])[:30]:
        lines.append(
            f"| `{row['stratum']}` | {str(row['name'])[:40]} | {row['location'] or '-'} | {row['bench_unit']} / {row['db_qref_unit'] or '-'} (`{row['db_qref_amt']}`) | {fmt_num(row['bench_cc_kg_co2eq'], 4)} | {fmt_num(row['sim_s2_cc_kg_co2eq'], 4)} | {row['sim_s2_ratio']} |"
        )
    lines.append("")

    # 9. D7 & D8
    lines.append("## 9. D7 元数据/内容卫生 & D8 平台可用性")
    lines.append("")
    lines.append(f"- **过程 `typeOfDataSet` 分布**：`{json.dumps(d7.get('typeOfDataSet_distribution'), ensure_ascii=False)}`（11,947 源过程中缺失 `typeOfDataSet` = `{fmt_int(d7p.get('missing_typeOfDataSet', 0))}`，对照 2026-07-14 基线缺失 11,740 条）。")
    lines.append(f"- **多语言覆盖（11,947 过程）**：英文 `baseName` = `{fmt_int(d7p.get('baseName_has_en', 0))}`，中文 `baseName` = `{fmt_int(d7p.get('baseName_has_zh', 0))}`（{pct(d7p.get('baseName_has_zh', 0), 11947)}），德语同义词 = `{fmt_int(d7p.get('synonyms_has_de', 0))}`；11,608 流中文 `baseName` = `{fmt_int(d7f.get('baseName_has_zh', 0))}`。")
    lines.append(f"- **Workbench 内容卫生检查 (`content_hygiene.py`)**：过程洁净 `{fmt_int(d7h.get('clean', 0))}` / 含告警 `{fmt_int(d7h.get('with_issues', 0))}`；高频告警：`{json.dumps({k: v for k, v in d7h.items() if k.startswith('code:')}, ensure_ascii=False)}`。")
    lines.append(f"- **Console 过程命名作者校验**：`{json.dumps(d7.get('console_process_name_authoring'), ensure_ascii=False)}`。")
    lines.append(f"- **ILCD Review & DQR 画像（描述性）**：`{json.dumps(d7.get('ilcd_review_and_dqr_profile'), ensure_ascii=False)}`。")
    web = d8.get("web_ui_spot_checks") or {}
    lines.append(
        f"- **D8 派生与平台可用性**：`extracted_md`、`embedding_ft`、`json_ordered` 同步 100% 完整且 0 待处理队列；"
        f"三端对账完全一致（SQL=`11,954` 过程 / `11,608` 流；CLI RLS=`11,954` 过程；Web UI 实测=`{fmt_int(web.get('processes_list_total'))}` 过程 / `{fmt_int(web.get('flows_list_total'))}` 流，主机验证访问域 `{web.get('visited_origin_host_verified')}`，0 控制台报错与 0 渲染错误）；"
        f"检索体验实测：Web 搜索英文 `electricity` 命中 **`{fmt_int(web.get('search_en_electricity_hits'))}`** 条，搜索中文 `电力` 仅命中 **`{web.get('search_zh_dianli_hits')}`** 条（均为 10 月非源测试草稿）；另观察到个别过程时间代表性字段存在 `text=undefined` 文本泄漏；CLI `study capabilities` 对 BAFU 账号返回 `FORBIDDEN`。"
    )
    lines.append("")

    # 10. D9 Historical Regression & Full Post-07-25 Diff
    lines.append("## 10. D9：历史问题回归与 2026-07-25 后全量 Diff 审计")
    lines.append("")
    d9_sum = d9.get("d9a_regression_summary") or {}
    lines.append(f"- **2026-07-14 23 项历史问题回归统计**：`{json.dumps(d9_sum.get('baseline_20260714_status_counts'), ensure_ascii=False)}`")
    lines.append(f"- **2026-07-15 5 阻塞 + 2 复核项回归统计**：`{json.dumps(d9_sum.get('baseline_20260715_status_counts'), ensure_ascii=False)}`")
    lines.append(f"- **关键哨兵复核**：Nylon 66→公共 Nylon 6 误映射残留 = **`{sent.get('nylon6_public_d2af8e23_ref_count')}`**（BAFU 自有 Nylon 66 流数=`{len(sent.get('bafu_own_nylon66_named_flows') or [])}`）；废弃流属性 `118f2a40` 残留 = **`{sent.get('flows_still_referencing_118f2a40_count')}`**。")
    lines.append("")
    lines.append("### 10.1 D9b：2026-07-25 后 100% 变更行全量结构化 Diff 摘要")
    lines.append("")
    lines.append("| 表 | 变更批次 | 批次数 | 载荷变化 | 载荷未变 | 高频变更 JSON 路径 (Top 3) | 缺陷哨兵 |")
    lines.append("| --- | --- | ---: | ---: | ---: | --- | --- |")
    for tbl, tinfo in d9b.items():
        for bname, binfo in (tinfo.get("batches") or {}).items():
            tps = ", ".join(
                f"`{p['path']}` ({p['change_kind']}:{p['distinct_rows']})"
                for p in (binfo.get("top_changed_paths") or [])[:3]
            ) or "-"
            def_s = json.dumps(binfo.get("defect_sentinel_counts") or {}, ensure_ascii=False)
            lines.append(
                f"| `{tbl}` | `{bname}` | {fmt_int(binfo.get('row_count'))} | {fmt_int(binfo.get('payload_changed_count'))} | {fmt_int(binfo.get('payload_identical_count'))} | {tps} | `{def_s}` |"
            )
    lines.append("")

    # 11. Preliminary Cleaning Themes T1-T12 & Decision Point 1
    lines.append("## 11. 初步清洗主题清单 (T1–T12) 与决策点 1 待拍板事项")
    lines.append("")
    lines.append("| 主题 | 优先级 | 风险 | 维度 | 影响量 | 主题描述 | 建议治理动作 |")
    lines.append("| :---: | --- | --- | :---: | ---: | --- | --- |")
    for t in themes:
        lines.append(
            f"| **{t['theme_id']}** | {t['priority']} | {t['risk']} | {t['dimension']} | {fmt_int(t['count'])} | {t['title']} | {t['action']} |"
        )
    lines.append("")
    lines.append("### 决策点 1 需要您确认的事项（确认后进入 P3 清洗方案定型与 P4 沙箱预演）")
    lines.append("")
    lines.append("1. **R13 跨地理产品流治理方案选型（T1）**：基于第 6.2 节与 `Sim-S1` 反事实证明（恢复 R13-A 使矩阵阻塞 3→0、奇异→可解；而方案 B 仍有 650 条非等效），对照“信息量不缺失、信息层面绝对等效”原则，确认采用 **方案 R13-A（强烈推荐：恢复独立地理产品流）** 还是 **方案 R13-C（混合方案）**。")
    lines.append("2. **清洗主题纳入范围与分批优先级（T1–T12）**：确认第一波 P0 推进 **T12（前置治理）→ T2（7 条测试草稿清理）→ T1（R13 解除矩阵奇异）→ T6（修正 09-14/11-23 1000× 货运与 kWh/MJ 3.6× 单位量纲冲突）→ T4/T5（3,329 私有基本流公共融合与 EF 3.1 基准对齐）→ T8（11,297 流哨兵时间戳与双 Schema 清零）**，主清洗完成后按独立批次清理孤儿（T11）。")
    lines.append("3. **`tiangong-lca-data-console` v3.6 授权域合并与团队协同**：确认合并 `feat/bafu-authorized-scope-v3.6` MR，并**务必通知同事 `chukeaa`**（本次只读采样已观测到生产库今日正活跃执行 `governed_archive_and_physical_delete_wave1b` 任务，清洗前必须做好写入窗口协同）。")
    lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    p1_cat = load_json("p1_catalog_check.json")
    p1_prov = load_json("p1_post_baseline_provenance.json")
    p1_rec = load_json("p1_reconciliation.json")
    p1_snap = load_json("p1_snapshot_summary.json")
    ro_delta = load_json("p1_readonly_delta_audit.json")
    d1 = load_json("d1_fidelity_summary.json")
    d2 = load_json("d2_closure_summary.json")
    d2_cli = load_json("d2_cli_validate_200.json")
    d3 = load_json("d3_public_fusion_summary.json")
    d4 = load_json("d4_matrix_r13_report.json")
    d5 = load_json("d5_lcia_coverage_report.json")
    d6 = load_json("d6_lcia_validation_report.json")
    d6_cf = load_json("d6_counterfactual_and_units.json")
    d7 = load_json("d7_metadata_summary.json")
    d8 = load_json("d8_usability_summary.json")
    web_ui = load_json("web_ui_spot_check.json")
    if web_ui:
        d8["web_ui_spot_checks"] = web_ui
    d9 = load_json("d9_regression_and_diff_report.json")

    grades = compute_grades(d1, d2, d3, d4, d5, d6, d6_cf, d7, d8, d9)
    ledger = build_issue_ledger(p1_cat, p1_rec, d1, d2, d2_cli, d3, d4, d5, d6, d6_cf, d7, d8, d9)
    themes = build_themes_t1_t12(ledger)

    # 1. Write issue-ledger.csv
    ledger_csv = WS_OUT / "issue-ledger.csv"
    iss_cols = [
        "issue_id",
        "dimension",
        "severity",
        "theme_id",
        "entity_scope",
        "count",
        "title",
        "evidence_file",
        "root_cause",
        "recommended_action",
    ]
    with ledger_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=iss_cols)
        w.writeheader()
        w.writerows(ledger)

    # 2. Write Markdown report v1
    md_path = WS_OUT / "BAFU-融合质量评估报告-v1.md"
    md_text = build_markdown(
        grades, p1_cat, p1_prov, p1_rec, p1_snap, ro_delta, d1, d2, d2_cli, d3, d4, d5, d6, d6_cf, d7, d8, d9, ledger, themes
    )
    md_path.write_text(md_text, encoding="utf-8")

    # 3. Write Excel report v1
    xlsx_path = WS_OUT / "BAFU-融合质量评估报告-v1.xlsx"
    build_excel(
        xlsx_path, grades, p1_cat, p1_prov, p1_rec, p1_snap, ro_delta, d1, d2, d2_cli, d3, d4, d5, d6, d6_cf, d7, d8, d9, ledger, themes
    )

    # 4. Write manifest with SHA-256 hashes for sanitized GitHub Issue #338 sync
    rep_manifest = {
        "schema_version": "bafu.fusion_report_v1_manifest.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "grades": grades,
        "outputs": {
            "markdown": {"path": str(md_path), "bytes": md_path.stat().st_size, "sha256": sha256_file(md_path)},
            "excel": {"path": str(xlsx_path), "bytes": xlsx_path.stat().st_size, "sha256": sha256_file(xlsx_path)},
            "issue_ledger_csv": {"path": str(ledger_csv), "bytes": ledger_csv.stat().st_size, "sha256": sha256_file(ledger_csv)},
        },
        "themes_count": len(themes),
        "issues_count": len(ledger),
    }
    (WS_OUT / "report_v1_manifest.json").write_text(
        json.dumps(rep_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(rep_manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
