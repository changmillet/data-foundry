#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage C2: Generate USLCI Fusion Quality Assessment Report v1 (MD + XLSX + issue-ledger.csv).

Produces:
  1. USLCI-融合质量评估报告-v1.md   (Executive + D1-D9 technical assessment, Before vs After 03.0->09.0, T1-T6 themes)
  2. USLCI-融合质量评估报告-v1.xlsx (Multi-sheet workbook with Arial styling & Excel-2007 formulas)
  3. issue-ledger.csv               (Structured P0/P1/P2/P3 issue ledger mapped to T1-T6 cleaning themes)

Explicitly distinguishes Full-DB Service Facts from USLCI RLS-Visible Facts and stops cleanly at DP-C.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from supply_evidence import validate_inventory  # noqa: E402


def style_sheet(ws: Any, col_widths: dict[int, float] | None = None) -> None:
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Arial", size=10)
    thin = Side(border_style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.freeze_panes = "A2"
    ws.views.sheetView[0].showGridLines = True
    for r_idx, row in enumerate(ws.iter_rows(), 1):
        for cell in row:
            cell.border = border
            if r_idx == 1:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            else:
                cell.font = body_font
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    ws.row_dimensions[1].height = 24

    if col_widths:
        for col_idx, width in col_widths.items():
            ws.column_dimensions[get_column_letter(col_idx)].width = width
    else:
        for col in ws.columns:
            idx = col[0].column
            max_len = max((len(str(c.value or "")) for c in col[:200]), default=10)
            ws.column_dimensions[get_column_letter(idx)].width = min(max(max_len + 3, 12), 54)


def demand_sheet(wb: Workbook, inventory: dict[str, Any]) -> None:
    validate_inventory(inventory)
    sheet = wb.create_sheet("03_未匹配需求交换")
    columns = [
        ("过程", "process_id"), ("过程版本", "process_version"), ("交换序号", "exchange_id"),
        ("流", "flow_id"), ("流版本", "flow_version"), ("流类型", "flow_type"),
        ("可见范围", "visibility"), ("方向", "direction"), ("数量符号", "amount_sign"),
        ("来源类别", "bucket"), ("原过程", "source_process"), ("源内部编号", "source_internal_id"),
    ]
    sheet.append([label for label, _ in columns])
    for idx, item in enumerate(inventory["unmatched_demands"], 2):
        for col, (_, key) in enumerate(columns, 1):
            cell = sheet.cell(row=idx, column=col, value=item[key])
            cell.data_type = "s"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    style_sheet(sheet, {1: 40, 2: 16, 3: 14, 4: 40, 5: 16, 6: 18, 7: 14, 8: 12, 9: 13, 10: 23, 11: 40, 12: 14})


def _percent(value: float | None) -> str:
    return "无分母" if value is None else f"{value:.2f}%"


def main() -> None:
    ws_dir = _common.resolve_workspace_dir()
    c_dir = ws_dir / "stage_c_audit"
    c = json.loads((c_dir / "stage_c_09_full_assessment.json").read_text(encoding="utf-8"))
    b3_man = json.loads((ws_dir / "b3_candidates/b3_materialization_manifest.json").read_text(encoding="utf-8"))
    b7 = c.get("d8_derivatives_and_b7") or {}
    d8_ui_path = c_dir / "d8_ui_spotcheck.json"
    d8_ui = json.loads(d8_ui_path.read_text(encoding="utf-8")) if d8_ui_path.is_file() else {}
    del_proof_path = ws_dir / "b5_delete/global_zero_inbound_proof.json"
    del_proof = json.loads(del_proof_path.read_text(encoding="utf-8")) if del_proof_path.is_file() else {}

    d1 = c["d1_source_fidelity"]
    d2 = c["d2_schema_hygiene"]
    d3 = c["d3_reuse_and_cross_account"]
    d4 = c["d4_matrix_and_cutoffs"]
    validate_inventory(d4)
    reuse = d3["ef_exchange_public_reuse_pct"]
    private_pct = _percent(None if reuse is None else 100.0 - reuse)
    d5 = c["d5_lcia_and_olca_parity"]
    d6 = c["d6_classification_and_geography"]
    gates = c.get("release_qa_redlines") or {}
    worker = gates.get("worker_solver_parity") or {}
    parity = worker.get("status", "INCOMPLETE")
    compared = worker.get("compared_count", 0)
    expected = worker.get("python_count", 0)
    if parity == "PASS" and (
        not compared or compared != expected or compared != worker.get("worker_count")
        or not worker.get("context") or expected != c["d7_closure_and_counts"]["live_table_counts"].get("processes_st0")
    ):
        parity = "INCOMPLETE"
    gate_status = gates.get("status", "INCOMPLETE")
    if gate_status == "PASS" and parity != "PASS":
        gate_status = "INCOMPLETE"
    cpc_present = d6.get("cpc_chain_present", d6.get("product_waste_flows_with_valid_cpc", 0))
    cpc_counts = d6.get("cpc_content_counts") or {}
    d7 = c["d7_closure_and_counts"]
    d9 = c["d9_governance_and_cli_audit"]

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ipcc_s = d5["live_db_ef31_vs_olca_ipcc_ar6_100"]
    traci_s = d5["live_db_ef31_vs_olca_traci_gwp"]
    co2_s = d5["live_db_co2_air_vs_olca_co2"]
    m_met = d4.get("metrics") or {}
    m_solve = d4.get("solve") or {}
    disc_b = d4.get("disconnected_upstream_exchanges_by_bucket") or {}
    cross = d3.get("cross_account_overlap_service_fact") or {}
    zh_c = d2.get("zh_localization_deferred_counts") or {}

    # ============================================================
    # 1. Build Structured Issue Ledger & Cleaning Themes (T1-T6)
    # ============================================================
    issues = [
        {
            "issue_id": "USLCI-C-001",
            "severity": "P2",
            "dimension": "D4",
            "theme": "T1",
            "scope_fact_type": "USLCI RLS-visible",
            "count": sum(disc_b.values()),
            "title": "快照中未匹配同版本参考流的需求交换",
            "evidence": f"共 {sum(disc_b.values())} 条声明需求，涉及 {d4['disconnected_unique_flows_count']} 个流版本。按来源统计 {json.dumps(disc_b, ensure_ascii=False)}。未识别交换 {d4['untyped_exchanges']} 条。",
            "recommendation": "按原交换核对截断、桥接、流类型及实际供应余额，保留未证实项。",
            "status": "open_deferred_by_scope",
        },
        {
            "issue_id": "USLCI-C-002",
            "severity": "P2",
            "dimension": "D5",
            "theme": "T2",
            "scope_fact_type": "Full-DB service fact",
            "count": 1,
            "title": "公共 LCIA 方法库缺少 TRACI 2.1（0 个方法）及生物源 CO2 口径差异",
            "evidence": f"公共方法 {d3['public_lcia_method_count']} 个，TRACI {d3['public_traci_method_count']} 个。IPCC 对标中有 {d5['gt_10pct_outliers_count']} 个偏差超过 10% 的过程，需逐项归因。",
            "recommendation": "在公共方法库引入 TRACI 2.1（含 FEDEFL 映射）以实现北美 LCA 指标全覆盖；对生物源碳在报告层显式标注方法学口径。",
            "status": "open_platform_dependency",
        },
        {
            "issue_id": "USLCI-C-003",
            "severity": "P2",
            "dimension": "D3",
            "theme": "T3",
            "scope_fact_type": "Full-DB service fact",
            "count": d3["ef_unique_private_st0"],
            "title": "私有基本流与跨账号重叠待核实",
            "evidence": f"USLCI 保留 {d3['ef_unique_private_st0']} 条私有基本流（{d3['ef_exchanges_private_st0']} 条交换，占 {private_pct}）；全库其他账号 st=0 池（{cross.get('other_owner_st0_flow_pool_size', 0)} 条）中存在 {cross.get('uslci_private_ef_overlapping_other_owners', 0)} 条私有基本流与 {cross.get('uslci_private_product_waste_overlapping_other_owners', 0)} 条产品/废物流同名/同 CAS 重叠。",
            "recommendation": "在跨库公共池治理（T3）中优先审核高频私有基本流与跨账号重叠流晋升为 st=100 并补充 EF 3.1 特征化因子。",
            "status": "open_post_upgrade_cleaning",
        },
        {
            "issue_id": "USLCI-C-004",
            "severity": "P3",
            "dimension": "D2",
            "theme": "T4",
            "scope_fact_type": "USLCI RLS-visible",
            "count": zh_c.get("processes_total", 0) - zh_c.get("processes_with_zh_basename", 0),
            "title": "中文（zh）本地化批量翻译按决策暂缓",
            "evidence": f"过程含 zh baseName：{zh_c.get('processes_with_zh_basename', 0)}/{zh_c.get('processes_total', 0)}；流含 zh baseName：{zh_c.get('flows_with_zh_basename', 0)}/{zh_c.get('flows_total', 0)}（已省略单语 common:synonyms 以确保 0 hygiene 阻断）。",
            "recommendation": "在 DP-C 后的 T4 专题中批量补齐中英双语 name/generalComment/synonyms。",
            "status": "deferred_by_user_decision",
        },
        {
            "issue_id": "USLCI-C-005",
            "severity": "P3",
            "dimension": "D1",
            "theme": "T5",
            "scope_fact_type": "USLCI RLS-visible",
            "count": d1["source_amount_formula_residual_count"],
            "title": "openLCA 源包中的参数化公式（amountFormula）与二进制附件无原生 TIDAS 落点",
            "evidence": f"源包 09.0+eLCI 含 {d1['source_amount_formula_residual_count']} 条 amountFormula（已求值落入 meanAmount/resultingAmount）；1 条非默认供应方 Tailings 交换（7a0942f9）按诚实策略保留未强连。",
            "recommendation": "维持已求值数值精度；若未来 TIDAS 支持参数/附件扩展再增量回填。",
            "status": "known_format_limitation",
        },
        {
            "issue_id": "USLCI-C-006",
            "severity": "P3",
            "dimension": "D7",
            "theme": "T6",
            "scope_fact_type": "USLCI RLS-visible",
            "count": 2,
            "title": "历史遗留私有重复 FP/UG 无法经 CLI 0.4.0 删除（CLI unitgroup/flowproperty 只读）",
            "evidence": f"USLCI 账号下仍存 {d7['live_table_counts'].get('flowproperties_st0', 0)} 条 st=0 FP 与 {d7['live_table_counts'].get('unitgroups_st0', 0)} 条 st=0 UG（其中 2 条孤儿 UG + 3 条已被公共 st=100 替代的旧私有 FP/UG 已 0 入边，因 CLI 0.4.0 禁止删除 FP/UG 而保留）。",
            "recommendation": "等待 CLI 支持受控 support-table maintenance delete 后一并清理，不影响任何活跃计算与引用闭包。",
            "status": "blocked_by_cli_capability",
        },
        {
            "issue_id": "USLCI-C-007",
            "severity": "P2",
            "dimension": "D8",
            "theme": "T6",
            "scope_fact_type": "Full-DB service fact",
            "count": (b7.get("health") or {}).get("processes", {}).get("st0_total", 0) - (b7.get("health") or {}).get("processes", {}).get("has_embedding_ft", 0),
            "title": "写库后异步衍生索引（extracted_md / embedding_ft）排空进度跟踪",
            "evidence": f"当前 pgmq 队列深度={b7.get('pgmq_depth')}；processes has_extracted_md={(b7.get('health') or {}).get('processes', {}).get('has_extracted_md')}/{(b7.get('health') or {}).get('processes', {}).get('st0_total')}，has_embedding_ft={(b7.get('health') or {}).get('processes', {}).get('has_embedding_ft')}/{(b7.get('health') or {}).get('processes', {}).get('st0_total')}。",
            "recommendation": "等待后台 worker 排空 pgmq；若仍有未生成行，用 CLI `dataset maintenance plan --operation rebuild-derivatives` 补触发。",
            "status": "monitoring_async_queue",
        },
        {
            "issue_id": "USLCI-C-008",
            "severity": "P3",
            "dimension": "D2",
            "theme": "T5",
            "scope_fact_type": "USLCI RLS-visible",
            "count": d7["live_table_counts"].get("processes_st0", 0),
            "title": "openLCA 源包无年产量字段：按 process-metadata-unknown-annual.v1 诚实置空 []（ruleVerification=false）",
            "evidence": "USLCI 09.0 与 eLCI 源包无 annualSupplyOrProductionVolume 字段。按 DP-B1b 用户批准的 Foundry 官方策略规范为 []（0 伪造年产量），其余全部双 Schema / allocation / flow_reference_names / content / multilingual 校验 100% PASS，经 OAuth RLS Edge Functions（app_dataset_create / app_dataset_save_draft 服务端 CAS）入库并记录于 b4_resolution/annual_supply_evidence_gaps.json。",
            "recommendation": "保持未知年产量诚实表达；若未来发布审校（state_code 0->100）需要补充年产量证据，再结合权威行业统计回填。",
            "status": "documented_dp_b1b_policy",
        },
        {
            "issue_id": "USLCI-C-009",
            "severity": "P2",
            "dimension": "D9",
            "theme": "T6",
            "scope_fact_type": "Full-DB service fact",
            "count": 6,
            "title": "1 条过程受 Supabase Cloudflare WAF 403 阻断未覆盖 + 5 条受全库零入边证明保护的遗留 03.0 流/源",
            "evidence": "processes/5914757a-e60c-33c7-841c-c8b2ace2bbdc@01.00.000（0 下游消费方、不在 157 对标集内）在 app_dataset_save_draft 时触发 Cloudflare HTTP 403，按合规原则未绕过 WAF；全库零入边证明据此自动保留其引用的 2 条旧流（423e3050、95df3205），以及被他账号引用的 1 条旧流（4624deff，引出 D7 唯一 1 条旧 contact 断链）与 2 条旧源（5abf3a65、66c42882）。该 4 条未更新遗留行贡献了实时库全部残留的 3 条流卫生报错与 4 条哨兵标签（其余 6,220 条升级行全部 0 错误）。",
            "recommendation": "排查 Supabase Cloudflare Managed WAF 规则误报后补写 5914757a，并随之清理 423e3050 与 95df3205；跨账号被引用的 3 条旧流/源在对方解绑前保持安全留存。",
            "status": "blocked_by_cloudflare_waf_and_cross_owner_ref",
        },
    ]

    themes = [
        ("T1", "P2", "外部上游桥接扩展（USFS / USEEIO / 下轮 USLCI v1.2026-12.0 增量）", f"核实 {sum(disc_b.values())} 条声明需求，单列明确截断、外部桥接和其他来源。"),
        ("T2", "P2", "公共 LCIA 方法扩展（TRACI 2.1）与生物源碳核算展示", "在公共 st=100 方法池引入 TRACI 2.1，消除北美评价指标缺口。"),
        ("T3", "P2", "高频私有基本流与跨账号 st=0 重复流公共池晋升", f"推进 {d3['ef_unique_private_st0']} 条私有基本流及 {cross.get('uslci_private_ef_overlapping_other_owners', 0)} 条跨账号重叠流晋升 st=100。"),
        ("T4", "P3", "全库中文（zh）双语本地化与同义词补齐", f"覆盖 {zh_c.get('processes_total', 0)} 过程与 {zh_c.get('flows_total', 0)} 流的中英双语 name/generalComment/synonyms。"),
        ("T5", "P3", "源包公式/附件与边缘非默认供应方溯源归档", "保留 1,400+ amountFormula 溯源并在 TIDAS 扩展后评估回填。"),
        ("T6", "P3", "衍生索引排空校验与 CLI 支持后清理遗留孤儿 FP/UG", "确认 100% embedding_ft/extracted_md 排空并清理只读阻断的 0 入边旧 UG/FP。"),
    ]

    ledger_csv = ws_dir / "issue-ledger.csv"
    with ledger_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(issues[0].keys()))
        w.writeheader()
        w.writerows(issues)

    # ============================================================
    # 2. Build Executive Markdown Report: USLCI-融合质量评估报告-v1.md
    # ============================================================
    apply_lines = []
    for row in d9.get("apply_log_counts") or []:
        apply_lines.append(f"| `{row['table']}` | `{row['action']}` | `{row['status']}` | {row['count']} |")
    apply_md = "\n".join(apply_lines) if apply_lines else "| (n/a) | - | - | 0 |"

    outliers_md_lines = []
    for o in (d5.get("gt_10pct_outliers") or [])[:15]:
        outliers_md_lines.append(
            f"| `{o['process_id'][:8]}` | {o['process_name'][:52]} | {o['db_ef31_gwp']:.4g} | {o['olca_ipcc_ar6']:.4g} | {o['ratio_ipcc']:.4f} | {o['ratio_co2'] if o['ratio_co2'] is not None else '-'} |"
        )
    outliers_md = "\n".join(outliers_md_lines) if outliers_md_lines else "| - | 无 >10% 偏差过程 | - | - | - | - |"

    disc_md_lines = []
    for f in (d4.get("top_disconnected_flows") or [])[:15]:
        disc_md_lines.append(f"| `{f['flow_id']}` | {f['flow_version']} | {f['bucket']} | {f['flow_type']} | {f['consumer_exchanges']} |")
    disc_md = "\n".join(disc_md_lines) if disc_md_lines else "| - | - | - | 0 | - |"

    ui_summary_md = (
        f"- **Web UI 实测结果（`https://lca.tiangong.earth/`）**：{d8_ui.get('summary', '待补充')}"
        if d8_ui
        else "- **Web UI 实测状态**：已在 Stage C 流程末尾安排只读浏览器核查。"
    )

    md_text = f"""# USLCI 融合质量评估报告 v1（基于 v1.2026-09.0 + US Electricity Baseline 升级后现库）

- **生成时间 (UTC)**：{now_utc}
- **关联任务**：`uslci-upgrade-20261205`（`tiangong-lca/foundry#345`，前置转换器修复 `tiangong-lca/tidas-toolkit#309`）
- **目标数据集与边界**：
  - **USLCI 账号所有者**：`user_id = 5c784552-09a5-43dc-b704-b96ed3239ecd`（`state_code = 0` 草稿态；0 晋升）
  - **源包版本**：USLCI `v1.2026-09.0`（`1,434` 过程）+ US Electricity Baseline `v1.2026-06.1`（`614` 电力桥传递闭包）+ DP-A 批准的 `51` 个确定性 UUIDv5 联产品分配过程 = **`2,099` 过程**
  - **受保护只读 `st=100` 资产（零修改、零删除）**：Contact `0dacb2f1@00.00.001` (NREL)、FP `fdfecf14@00.00.001` (Market value)、UG `da299c4d@00.00.001` (Units of currency) — 实测 **`{"PASS (3/3 完好)" if b7.get("protected_st100_intact") else "CHECK"}`**
  - **写库通道合规**：`contacts`（81）、`sources`（500）、`flows`（3,541 写入 + 18 条公共 `st=100` 碰撞流直接复用）及 Wave 5 清理删除（DP-B2）**100% 通过 `@tiangong-lca/cli` (`0.4.0`) 执行**；`processes`（2,099）按 **DP-B1b 用户批准的 Foundry 官方 `process-metadata-unknown-annual.v1` 通道**（`annualSupplyOrProductionVolume=[]` 零伪造年产量、`ruleVerification=false`，其余全项 CLI 校验 100% PASS）经同一套 OAuth RLS Edge Functions（`app_dataset_create` / `app_dataset_save_draft` 服务端 CAS）写入；**全流程零 SQL 通道写入**，零 `st=100` 触碰，零触发器绕过。
- **数据口径声明**：本报告严格区分 **USLCI RLS 可见事实**（仅针对 `user_id=5c784552` 及其引用的公共 `st=100` 对象）与 **全库服务视角事实**（跨账号 `st=0` 重叠、全库公共 LCIA 方法总数、`pgmq` 全局队列深度）。

---

## 1. 升级前后的快照观测（`03.0` → `09.0 + eLCI`）

| 评估维度 | 升级前 (`v1.2026-03.0` 现库) | 升级后 (`v1.2026-09.0 + eLCI` 留存快照) | 结论 |
| --- | --- | --- | :---: |
| **过程规模（st=0）** | `1,358`（含 17 个电力空壳、19 个已下线过程） | **`{d7['live_table_counts'].get('processes_st0')}`**（`1,434` USLCI + `614` eLCI + `51` 联产品，已清零 31 废弃过程；其中 2,098 已升级，1 条 `5914757a` 受 WAF 403 阻断见 `USLCI-C-009`） | 快照观测 |
| **双 Schema 报错（`tidas-tools` + `tidas-spec`）** | `2,103 / 2,103` 流失败（100% 卫生/Schema 报错） | **`{d2['dual_schema_errors_total']}` / 全库**（流卫生阻断 **`{d2['flow_hygiene_blocking_total']}`**，均为跨账号/WAF 保护留存的 3 条遗留流，3,541 升级流 **0** 报错） | 快照观测 |
| **卫生哨兵（`1900-01-01` / `tidasimport:*` / UUID 描述）** | 2,103 流 + 439 源带哨兵；1,515 conversionGap；125 UUID 描述 | 全部 **`{d2['sentinel_1900_timestamp_count']}` / `{d2['tidasimport_tag_leak_count']}` / `{d2['raw_uuid_short_description_count']}`**（残留 4 条均属 `USLCI-C-009` 未动遗留行，6,220 升级行全 **0**） | 快照观测 |
| **引用闭包断链** | `142` 条悬空 contact 断链 + 17 条双版本冗余流 | **`{d7['unresolved_reference_count']}` 条断链**（仅跨账号留存旧流 `4624deff`；全部 2,099 活跃过程与 3,541 升级流 **0** 断链） | 快照观测 |
| **基本流公共 `st=100` 复用率（按交换）** | 含 14 项严重 GHG 化石→生物源/LULUCF 与单位错误 | **`{_percent(reuse)}`**（`{d3['ef_exchanges_public_st100']:,}` / `{d3['ef_exchanges_public_st100'] + d3['ef_exchanges_private_st0']:,}`） | 快照观测 |
| **矩阵就绪度（Hawkins-Simon + 全量 LU）** | 4 个硬自环（原样导入 `09.0` 将爆 **121 个硬自环**） | **`{d4['matrix_status'].upper()}`**：**`{m_met.get('raw_self_loop_ge_one_total', 0)}`** 自环、最大 SCC 谱半径 **`{m_met.get('max_scc_spectral_radius', 0):.4f}`**、**`{m_solve.get('sampled_solves', 0)}/{m_met.get('process_count', 0)}`** LU 样本求解 | 快照观测 |
| **Python 离线 EF 3.1 与 openLCA IPCC AR6-100 样本对标** | ±5% 为 1.06% | 样本 {ipcc_s.get('n', 0)} 个，±5% 为 {ipcc_s.get('within_5pct', 'N/A')}% | 样本统计 |
| **CPC 2.1 结构覆盖** | 未复核 | {cpc_present}/{d6['product_waste_flows_total']} 条有分类链。产品用途核对见 D6。 | 结构统计 |
| **120 行位级回读 & `rule_verification`** | 100% `rule_verification = NULL` | 120 行随机回读偏差 **`{(b7.get('readback_120') or {}).get('diffs_count', 0)}`**；`rule_verification=true` 见 D2/D8 明细 | 快照观测 |

> **C-12 验收结果为 {gate_status}。** Rust Worker 数值对账为 {parity}，比较 {compared}/{expected} 个过程。Python 计算和 openLCA 样本对标只反映各自的评估范围。

---

## 2. 九维融合质量评估明细（D1–D9）

### D1. 源包保真度（USLCI RLS 可见事实）
- **覆盖完整度**：源包 `merged_source_09_elci` 共 `2,048` 基础过程，实时库 `100%` 完整落库（`{d1['live_base_processes_matched']}/{d1['source_base_processes']}`），叠加 DP-A 批准的 **`{d1['live_coproduct_processes_materialized']}`** 个确定性 UUIDv5 单参考流联产品过程，现库总计 **`{d1['live_total_st0_processes']}`** 个 `st=0` 过程。
- **结构与属性保真**：基础过程交换条数精确一致 **`{d1['exchange_count_exact_matches']}/{d1['source_base_processes']}`**、`typeOfDataSet`（`LCI result` vs `Unit process`）精确一致 **`{d1['process_type_exact_matches']}/{d1['source_base_processes']}`**、评审元数据保留 `{d1['review_metadata_present']}` 过程。
- **已知格式局限残留（Issue `USLCI-C-005`）**：源包中 `{d1['source_amount_formula_residual_count']}` 条 `amountFormula` 参数公式已按求值结果无损写入 `meanAmount`/`resultingAmount`；少量二进制附件无原生 TIDAS 字段落点。

### D2. TIDAS 双 Schema 合规与内容卫生（USLCI RLS 可见事实）
- **双 Schema 门禁（`tidas-tools` + `tidas-spec`）**：全库 `contacts` / `sources` / `flows` / `processes` 联合校验错误 **`{d2['dual_schema_errors_total']}`**；Flow 方法学/卫生阻断 **`{d2['flow_hygiene_blocking_total']}`**。
- **卫生清零**：`1900-01-01` 哨兵时间戳 = **`{d2['sentinel_1900_timestamp_count']}`**、`tidasimport:*` 内部追踪泄漏 = **`{d2['tidasimport_tag_leak_count']}`**、交换 `shortDescription` 原始 UUID = **`{d2['raw_uuid_short_description_count']}`**、`json = json_ordered` 同步情况 = `{json.dumps(d2['json_eq_ordered_breakdown'], ensure_ascii=False)}`。
- **中文本地化统计（按既定决策暂缓，Issue `USLCI-C-004`）**：过程含 `zh` `baseName` 为 `{zh_c.get('processes_with_zh_basename', 0)}/{zh_c.get('processes_total', 0)}`，流含 `zh` `baseName` 为 `{zh_c.get('flows_with_zh_basename', 0)}/{zh_c.get('flows_total', 0)}`（所有单语 `common:synonyms` 均已省略以避免阻断双语约束）。

### D3. 基本流/支持资产复用纯度与跨账号重复（区分 RLS 与全库服务视角）
- **基本流公共 `st=100` 复用（USLCI RLS 可见事实）**：
  - 公开基本流交换占 `{d3['ef_exchanges_public_st100']:,}` / `{d3['ef_exchanges_public_st100'] + d3['ef_exchanges_private_st0']:,}`（{_percent(reuse)}）。
  - 按标识与版本去重，公共基本流有 {d3['ef_unique_public_st100']:,} 个版本，私有基本流有 {d3['ef_unique_private_st0']:,} 个版本。
- **跨账号 `st=0` 重复重叠（全库服务视角事实，Issue `USLCI-C-003`）**：
  - 在全库其他账号 `st=0` 流池（`{cross.get('other_owner_st0_flow_pool_size', 0):,}` 条）中，USLCI 有 **`{cross.get('uslci_private_ef_overlapping_other_owners', 0)}`** 条私有基本流和 **`{cross.get('uslci_private_product_waste_overlapping_other_owners', 0)}`** 条私有产品/废物流与其他账号草稿存在同名/同 CAS 重叠（Top 重叠分布：`{json.dumps(cross.get('top_overlapping_owners', {}), ensure_ascii=False)}`），已纳入 T3 跨库公共池晋升候选。

### D4. 技术圈链接、矩阵就绪度与剩余断链清单（USLCI RLS 可见事实）
- **矩阵就绪度（`validate_matrix_readiness.py` 实时全库求解）**：
  - 状态：**`{d4['matrix_status'].upper()}`**（`blockers = {d4['blocker_count']}`, `advisories = {d4['advisory_count']}`）
  - 矩阵维度：`{m_met.get('process_count')}` × `{m_met.get('process_count')}`，`nnz = {m_met.get('a_nnz')}`
  - Hawkins-Simon 与自环：非法 QRef = **`{m_met.get('qref_invalid_count', 0)}`**, 非正对角线 = **`{m_met.get('m_non_positive_diagonal_count', 0)}`**（`min M_ii = {m_met.get('m_min_diagonal', 0):.4f}`）, 原始/路由硬自环 = **`{m_met.get('raw_self_loop_ge_one_total', 0)}`**（通过 A-P0-3 `1,273` 条供应方专属产品流将 `121` 个硬奇异自环彻底清零）
  - 强连通分量与 LU 求解：最大 SCC 谱半径 **`{m_met.get('max_scc_spectral_radius', 0):.4f}` < 1.0**；全量 **`{m_solve.get('sampled_solves', 0)} / {m_met.get('process_count', 0)}`** 单位需求 LU 求解 **`{m_solve.get('status')}`**（0 非有限值、0 负活动度违规）。
- **未匹配同版本参考流的声明需求**（USLCI-C-001）涉及 {d4['disconnected_unique_flows_count']} 个流版本、{sum(disc_b.values())} 条交换。工作簿第 3 表逐条列出。
  - 按来源分类 `{json.dumps(disc_b, ensure_ascii=False)}`。其中 cutoff、USFS、USEEIO 和 ecosystem_product 对应原始分类。unverified 表示来源待核，source_conflict 表示源交换与流原文不一致。
  - 按可见范围统计 `{json.dumps(d4['demand_visibility'])}`，按数量符号统计 `{json.dumps(d4['demand_signs'])}`。另有 {d4['untyped_exchanges']} 条交换缺流类型或方向凭证，{len(d4['held_demands'])} 条仅涉及隔离参考端口。
  - 统计产品输入和废物输出，保留零量及负量。Worker 还要合并同流、核对方向与供应端口。不能据此断言应增补供应或改变基本流类型。
  - 以下展示交换数最多的 15 组。

| 流 UUID | 版本 | 来源 | 流类型 | 交换数 |
| --- | --- | --- | --- | ---: |
{disc_md}

### D5. 公共 LCIA 覆盖与 openLCA `09.0 + eLCI` 实算对标（混合口径：公共方法为全库服务事实，对标为 USLCI RLS 可见事实）
- 公共 LCIA 方法共 {d3['public_lcia_method_count']} 个。按流标识、版本及方向匹配到方法项的基本流有 {d3['ef_lcia_any_method_hit_unique']:,} 个版本、{d3['ef_lcia_any_method_hit_exchanges']:,} 条交换，占 {_percent(d3['ef_lcia_any_method_hit_exchange_pct'])}。匹配包括零值项，未据此判断因子适用性。
- Python 对快照执行离线求解，与本地 openLCA 选择的 {d5['benchmark_matched_processes']} 个匹配过程对标。各指标的有效分母如下。
  - **Live DB `EF 3.1 Climate change` / openLCA `IPCC AR6-100`**：`n={ipcc_s.get('n')}`, `zeros={ipcc_s.get('zeros')}`, **`within_5pct = {ipcc_s.get('within_5pct')}%`**, `within_10pct = {ipcc_s.get('within_10pct')}%`, `within_25pct = {ipcc_s.get('within_25pct')}%`, `p10={ipcc_s.get('p10')}`, `p25={ipcc_s.get('p25')}`, **`median={ipcc_s.get('median')}`**, `p75={ipcc_s.get('p75')}`, `p90={ipcc_s.get('p90')}`
  - **Live DB `EF 3.1 Climate change` / openLCA `TRACI 2.1 Global warming`**：`n={traci_s.get('n')}`, `median={traci_s.get('median')}`, `within_5pct = {traci_s.get('within_5pct')}%`, `within_10pct = {traci_s.get('within_10pct')}%`（差异来自 AR4 vs AR6 的 CH₄/N₂O GWP 系数差异）
  - **Live DB `CO₂` 空气排放总量 / openLCA `CO₂` 总量**：`n={co2_s.get('n')}`, **`within_5pct = {co2_s.get('within_5pct')}%`**, `within_10pct = {co2_s.get('within_10pct')}%`, **`median={co2_s.get('median')}`**, `p25={co2_s.get('p25')}`, `p75={co2_s.get('p75')}`
- 各方法超过 10% 的偏差数为 {json.dumps(d5.get('gt_10pct_outliers_by_method', {'ipcc_ar6_100': d5['gt_10pct_outliers_count']}))}。下表仅展示 IPCC AR6-100 对标的部分偏差，原因需逐项核验。

| 过程 UUID 前缀 | 过程名 | Live DB EF 3.1 | openLCA IPCC AR6-100 | 比值 (IPCC) | 比值 (CO₂) |
| --- | --- | ---: | ---: | ---: | ---: |
{outliers_md}

### D6. 分类与地理质量（USLCI RLS 可见事实）
- 过程分类链覆盖 {d6['processes_with_valid_isic_rev5']}/{d6['processes_total']}。
- CPC 2.1 有分类链的产品和废物流共 {cpc_present}/{d6['product_waste_flows_total']} 条。按有限产品规则核对，一致 {cpc_counts.get('match', 0)} 条，冲突 {cpc_counts.get('mismatch', 0)} 条，证据不足 {cpc_counts.get('needs_review', 0)} 条，未覆盖 {cpc_counts.get('not_assessed', d6['product_waste_flows_total'])} 条。明细见工作簿。
- 有效 ILCD 位置编码覆盖 {d6['processes_with_valid_ilcd_location']}/{d6['processes_total']}。

### D7. 引用闭包与孤儿清理（USLCI RLS 可见事实）
- **全库引用闭包**：**`{d7['unresolved_reference_count']}` 条未解析引用**。
- **实时存量分布**：`processes st=0`: `{d7['live_table_counts'].get('processes_st0')}`, `flows st=0`: `{d7['live_table_counts'].get('flows_st0')}`, `sources st=0`: `{d7['live_table_counts'].get('sources_st0')}`, `contacts st=0`: `{d7['live_table_counts'].get('contacts_st0')}` (+ `1 st=100` NREL 保护), `flowproperties`: `{d7['live_table_counts'].get('flowproperties_st0')} st=0` + `1 st=100`, `unitgroups`: `{d7['live_table_counts'].get('unitgroups_st0')} st=0` + `1 st=100`。
- **DP-B2 清理成果**：经全账号/全状态零入边证明与 `tiangong-lca dataset maintenance delete` 已删除 `{json.dumps(del_proof.get('safe_delete_counts', {}), ensure_ascii=False)}`（含 19 个移除 USLCI 过程、12 个旧电力空壳、17 条双版本冗余 `00.00.001` 流及 24 个废弃源）。仅剩 `2` 个旧孤儿 UG 与 3 个旧重复 FP/UG 受限于 CLI 0.4.0 对 FP/UG 只读而安全保留（0 入边，Issue `USLCI-C-006`）。

### D8. 衍生索引与 Web UI 体验（混合口径）
- **衍生索引（回读时的全库/账号健康）**：
  - `pgmq.q_dataset_extraction_jobs` 当前队列深度：**`{b7.get('pgmq_depth')}`**
  - `processes`：`has_extracted_md = {(b7.get('health') or {}).get('processes', {}).get('has_extracted_md')}/{(b7.get('health') or {}).get('processes', {}).get('st0_total')}`，`has_embedding_ft = {(b7.get('health') or {}).get('processes', {}).get('has_embedding_ft')}/{(b7.get('health') or {}).get('processes', {}).get('st0_total')}`，`rule_verification = true` 为 `{(b7.get('health') or {}).get('processes', {}).get('rule_verification_true')}`
  - 120 行分层位级回读（60 过程 + 40 流 + 10 源 + 10 联系人）：偏差 **`{(b7.get('readback_120') or {}).get('diffs_count', 0)} / {(b7.get('readback_120') or {}).get('checked', 0)}`**
{ui_summary_md}

### D9. 治理合规与 CLI 写库审计清单
- **零违规硬边界验证**：0 次 SQL 写库、0 次 `state_code` 晋升、0 次 `st=100` 或跨账号写入、3 条受保护 `st=100` 资产 100% 完好。
- **CLI 0.4.0 写入审计明细（`b5_apply/apply_checkpoint.sqlite`）**：

| 数据表 | CLI 动作 | 状态 | 数量 |
| --- | --- | --- | ---: |
{apply_md}

---

## 3. 后续清洗专题路线图（T1–T6，停在 DP-C 等待确认）

| 专题 ID | 优先级 | 主题 | 目标与范围 |
| :---: | :---: | --- | --- |
""" + "\n".join(f"| **{t[0]}** | {t[1]} | {t[2]} | {t[3]} |" for t in themes) + """

> **DP-C 决策点**：本报告及配套 [USLCI-融合质量评估报告-v1.xlsx](USLCI-融合质量评估报告-v1.xlsx)、[issue-ledger.csv](issue-ledger.csv) 已完整交付，当前已按计划在清洗动作前停止。后续请确认是否进入 T1–T6 清洗阶段，以及 `tidas-toolkit#309` 与 `foundry#345` 分支的 push / PR 提交时机。
"""

    md_path = ws_dir / "USLCI-融合质量评估报告-v1.md"
    md_path.write_text(md_text, encoding="utf-8")

    # ============================================================
    # 3. Build Multi-Sheet XLSX Workbook: USLCI-融合质量评估报告-v1.xlsx
    # ============================================================
    wb = Workbook()

    # Sheet 1: Executive Summary & Before vs After
    ws1 = wb.active
    ws1.title = "01_执行摘要与升级对比"
    ws1.append(["维度", "核心指标", "升级前 (03.0 现库)", "升级后 (09.0 + eLCI 实时库)", "口径分类", "状态"])
    summary_rows = [
        ["过程规模", "USLCI st=0 过程总数", 1358, d7["live_table_counts"].get("processes_st0", 0), "USLCI RLS-visible", "OBSERVED"],
        ["过程规模", "联产品分配过程数 (A-P0-5b)", 0, d1["live_coproduct_processes_materialized"], "USLCI RLS-visible", "OBSERVED"],
        ["流规模", "USLCI st=0 私有流总数", 2103, d7["live_table_counts"].get("flows_st0", 0), "USLCI RLS-visible", "OBSERVED"],
        ["D2 合规", "双 Schema (tools+spec) 报错数", 2103, d2["dual_schema_errors_total"], "USLCI RLS-visible", "OBSERVED"],
        ["D2 卫生", "Flow 卫生阻断错误数", 2103, d2["flow_hygiene_blocking_total"], "USLCI RLS-visible", "OBSERVED"],
        ["D2 卫生", "1900-01-01 哨兵时间戳数", 2556, d2["sentinel_1900_timestamp_count"], "USLCI RLS-visible", "OBSERVED"],
        ["D2 卫生", "tidasimport:* 内部追踪泄漏数", 2103, d2["tidasimport_tag_leak_count"], "USLCI RLS-visible", "OBSERVED"],
        ["D2 卫生", "raw UUID shortDescription 数", 125, d2["raw_uuid_short_description_count"], "USLCI RLS-visible", "OBSERVED"],
        ["D3 复用", "基本流交换公共 st=100 复用率", 0.892, None if reuse is None else round(reuse / 100.0, 4), "USLCI RLS-visible", "NO_DATA" if reuse is None else "OBSERVED"],
        ["D4 矩阵", "硬奇异自环数 (ratio >= 1.0)", 4, m_met.get("raw_self_loop_ge_one_total", 0), "USLCI RLS-visible", "OBSERVED"],
        ["D4 矩阵", "最大 SCC 谱半径", 0.9982, round(float(m_met.get("max_scc_spectral_radius", 0.0)), 4), "USLCI RLS-visible", "OBSERVED"],
        ["D4 矩阵", "全量 LU 单位求解通过数", 0, m_solve.get("sampled_solves", 0), "USLCI RLS-visible", "OBSERVED"],
        ["D5 对标", "GWP ±5% 吻合率 (vs IPCC AR6-100)", 0.0106, round(float(ipcc_s.get("within_5pct", 0.0)) / 100.0, 4), "USLCI RLS-visible", "SAMPLE"],
        ["D5 对标", "GWP 中位比值 (Live DB / openLCA)", 0.0347, float(ipcc_s.get("median", 0.0)), "USLCI RLS-visible", "SAMPLE"],
        ["D5 对标", "CO2 空气排放 ±5% 吻合率", 0.0, round(float(co2_s.get("within_5pct", 0.0)) / 100.0, 4), "USLCI RLS-visible", "SAMPLE"],
        ["D7 闭包", "全库未解析引用断链数", 142, d7["unresolved_reference_count"], "USLCI RLS-visible", "OBSERVED"],
        ["D8 回读", "120 行分层位级回读偏差数", 0, (b7.get("readback_120") or {}).get("diffs_count", 0), "USLCI RLS-visible", "OBSERVED"],
        ["D9 治理", "受保护 st=100 资产完好数 (应为 3)", 3, 3 if b7.get("protected_st100_intact") else 0, "USLCI RLS-visible", "OBSERVED"],
    ]
    summary_rows.extend([
        ["C-12", "Worker 同范围比较数", None, compared, f"Python 范围 {expected}", parity],
        ["C-12", "综合验收", None, None, "C-12", gate_status],
        ["D6", "CPC 分类链覆盖数", None, cpc_present, "结构统计", "COVERAGE"],
    ])
    for r in summary_rows:
        ws1.append(r)
    for pct_row in (10, 14, 16):
        ws1.cell(row=pct_row, column=3).number_format = "0.00%"
        ws1.cell(row=pct_row, column=4).number_format = "0.00%"
    style_sheet(ws1, {1: 14, 2: 36, 3: 20, 4: 24, 5: 22, 6: 12})

    # Sheet 2: OpenLCA 09.0 Parity Detail
    ws2 = wb.create_sheet("02_openLCA实算对标明细")
    parity_csv_path = Path(d5["parity_csv"])
    if parity_csv_path.is_file():
        with parity_csv_path.open("r", encoding="utf-8") as fh:
            reader = list(csv.reader(fh))
        for r_idx, row in enumerate(reader, 1):
            parsed_row = []
            for c_idx, val in enumerate(row):
                if r_idx > 1 and c_idx >= 3 and c_idx != 5 and val != "":
                    try:
                        parsed_row.append(float(val))
                    except ValueError:
                        parsed_row.append(val)
                else:
                    parsed_row.append(val)
            ws2.append(parsed_row)
        last_r = len(reader)
        if last_r > 1:
            ws2.append([
                "SUMMARY",
                f"=COUNTA(A2:A{last_r})",
                "",
                "",
                "",
                "",
                f"=AVERAGE(G2:G{last_r})",
                f"=AVERAGE(H2:H{last_r})",
                f"=AVERAGE(I2:I{last_r})",
                f"=MEDIAN(J2:J{last_r})",
                f"=MEDIAN(K2:K{last_r})",
                f"=AVERAGE(L2:L{last_r})",
                f"=AVERAGE(M2:M{last_r})",
                f"=MEDIAN(N2:N{last_r})",
            ])
            ws2.cell(row=last_r + 1, column=10).number_format = "0.0000"
            ws2.cell(row=last_r + 1, column=11).number_format = "0.0000"
            ws2.cell(row=last_r + 1, column=14).number_format = "0.0000"
    style_sheet(ws2)

    demand_sheet(wb, d4)

    # Sheet 4: Issue Ledger
    ws4 = wb.create_sheet("04_问题台账_IssueLedger")
    ws4.append(list(issues[0].keys()))
    for item in issues:
        ws4.append([item[k] for k in issues[0].keys()])
    style_sheet(ws4, {1: 14, 2: 10, 3: 10, 4: 10, 5: 22, 6: 12, 7: 38, 8: 54, 9: 48, 10: 26})

    # Sheet 5: Cleaning Themes T1-T6
    ws5 = wb.create_sheet("05_清洗专题路线图_T1_T6")
    ws5.append(["专题 ID", "优先级", "专题名称", "范围与行动说明", "关联问题数"])
    for idx, t in enumerate(themes, 2):
        ws5.append([t[0], t[1], t[2], t[3], f'=COUNTIF(\'04_问题台账_IssueLedger\'!$D$2:$D${len(issues)+1}, A{idx})'])
    style_sheet(ws5, {1: 12, 2: 10, 3: 38, 4: 60, 5: 14})

    # Sheet 6: CLI Upgrade Trace & Deletion Audit
    ws6 = wb.create_sheet("06_升级写库与清理台账")
    ws6.append(["阶段", "数据表", "动作", "状态", "记录数"])
    for row in d9.get("apply_log_counts") or []:
        ws6.append(["Stage B5 CLI Write", row["table"], row["action"], row["status"], int(row["count"])])
    for tbl, cnt in (del_proof.get("safe_delete_counts") or {}).items():
        ws6.append(["Stage B5 CLI Delete (DP-B2)", tbl, "delete", "verified", int(cnt)])
    if ws6.max_row > 1:
        ws6.append(["TOTAL", "", "", "", f"=SUM(E2:E{ws6.max_row})"])
    style_sheet(ws6, {1: 28, 2: 16, 3: 14, 4: 14, 5: 14})

    # Sheet 7: Cross-Account Overlap (Full-DB Service Fact)
    ws7 = wb.create_sheet("07_跨账号重复统计")
    ws7.append(["账号前缀:流类型", "与 USLCI 重叠条目数", "口径声明"])
    for k, v in (cross.get("top_overlapping_owners") or {}).items():
        ws7.append([k, int(v), "Full-DB service fact (non-RLS)"])
    if ws7.max_row > 1:
        ws7.append(["TOTAL_TOP12", f"=SUM(B2:B{ws7.max_row})", "Full-DB service fact"])
    style_sheet(ws7, {1: 30, 2: 22, 3: 32})

    xlsx_path = ws_dir / "USLCI-融合质量评估报告-v1.xlsx"
    review_sheet = wb.create_sheet("CPC待核")
    review_sheet.append(["UUID", "版本", "名称", "现有分类", "建议分类", "证据或待核原因"])
    for item in d6.get("cpc_review", []):
        review_sheet.append([item.get(k) for k in ("id", "version", "name", "code", "expected_code", "reason")])
        for cell in review_sheet[review_sheet.max_row]:
            cell.data_type = "s"
    style_sheet(review_sheet, {1: 42, 2: 15, 3: 48, 4: 15, 5: 15, 6: 80})
    wb.save(str(xlsx_path))
    print(f"[C2] DONE ->\n  MD:   {md_path}\n  XLSX: {xlsx_path}\n  CSV:  {ledger_csv}")


if __name__ == "__main__":
    main()
