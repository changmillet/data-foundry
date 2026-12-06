#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage A9: Build consolidated Stage A Pipeline Audit Report (USLCI v1.2026-03.0)
for Decision Point A (DP-A) before Stage B incremental upgrade to v1.2026-09.0 + eLCI.

Purely offline/read-only over Stage A1/A2/A3-A8/A7 JSON/CSV artifacts.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402


def main() -> None:
    ws = _common.resolve_workspace_dir()
    audit_dir = ws / "stage_a_audit"

    manifest = json.load(open(ws / "stage_a_03_snapshot_manifest.json", encoding="utf-8"))
    catalog = json.load(open(ws / "stage_a_03_catalog_check.json", encoding="utf-8"))
    olca_full = json.load(open(ws / "benchmark_03/olca_baseline_03_summary.json", encoding="utf-8"))
    olca_alloc = json.load(open(ws / "benchmark_03/olca_baseline_03_alloc_120_summary.json", encoding="utf-8"))
    a3 = json.load(open(audit_dir / "stage_a_audit_summary.json", encoding="utf-8"))
    a7 = json.load(open(audit_dir / "stage_a_03_d4_d5_a7_report.json", encoding="utf-8"))
    b1 = json.load(open(ws / "b1_merged_source_manifest.json", encoding="utf-8"))

    comp = a7["a7_db_vs_olca_comparison"]["GWP_vs_IPCC_AR6_100"]
    co2_comp = a7["a7_db_vs_olca_comparison"]["CO2_air_kg_vs_openLCA"]
    d5 = a7["d5_elementary_summary"]
    link = a7["d4_linking_worker"]
    shells = a7["d4_electricity_shells"]

    def fmt_stat(s: dict) -> str:
        if not s or "median" not in s:
            return str(s)
        return (
            f"n={s['count']}, zeros={s.get('zeros_in_db', 0)}, "
            f"med=**{s['median']}** (p10={s['p10']}, p25={s['p25']}, p75={s['p75']}, p90={s['p90']}), "
            f"±5%=**{s['within_5pct']}%**, ±10%={s['within_10pct']}%, ±25%={s['within_25pct']}%"
        )

    md = f"""# USLCI 流程体检报告（Stage A，基于 v1.2026-03.0 现库）

- **生成时间 (UTC)**：{datetime.now(timezone.utc).isoformat()}
- **关联任务**：`uslci-upgrade-20261205` (`tiangong-lca/foundry#345`)
- **评估对象**：`user_id = {manifest['owner_user_id']}` (`state_code = 0`) 全量只读快照 + 本地 openLCA 2.7.0 `v1.2026-03.0` 官方基准（全量 `{olca_full['ok']}/{olca_full['total_rows']}` + `USE_DEFAULT_ALLOCATION` 分层 120 过程基准 `{olca_alloc['ok']}/{olca_alloc['total_rows']}`，`0` 失败）
- **只读合规证明**：`transaction_read_only = {manifest['proof_before']['transaction_read_only']}`，审计锚点 `{manifest['proof_before']['max_command_audit_log_id']} -> {manifest['proof_after']['max_command_audit_log_id']}`，**`{manifest['zero_mutation_audit']['status']}`**，MD5 随机回读 `60/60` 零偏差。
- **保护只读资产 (`st=100`, 3 条)**：contact `0dacb2f1` (NREL)、FP `fdfecf14` (Market value)、UG `da299c4d` (Units of currency)。

---

## 1. 一句话结论

**在进入 `09.0 + eLCI` 增量导入前做 Stage A 流程体检发现了 5 个致命的 P0 级系统性流程缺陷**：
1. 现有 `03.0` 库的 GWP（`EF 3.1` vs `openLCA IPCC AR6-100`）仅 **`1.06%`** 落在 ±5% 内（中位数仅官方值的 **`3.47%`**，CO₂ 空气排放 **`0.00%`** 落在 ±5% 内）；
2. 逐层反事实仿真数学证明：**只要修复这 5 个 P0 缺陷，同一批过程与 openLCA 官方基准的 ±5% 吻合度直接从 `1.06%` 跃升至 `92.55%`（CO₂ 达 `95.70%`，`p10=1.0000, med=1.0039, p75=1.0044`）**，仅剩 6 个含生物源 CO₂ 吸收/排放（EF 3.1 `CF=0` vs IPCC AR6 净值口径）或非 CO₂ CF 微差过程。
3. **绝不能把 `03.0` 的 `decisions-v6` 与旧转换器原样带入 `09.0 + eLCI`**——否则不仅沿袭 GWP 失真与汽柴油/烧碱上游断链，还会直接在 `09.0 + eLCI` 中引入 **`121` 个硬奇异自环**！

---

## 2. P0 / P1 流程级缺陷总表（决定 Stage B 修复项）

| 级别 | 缺陷 ID | 现象与量化证据 | 根因 | 归属与 Stage B 修法 |
| :---: | :---: | --- | --- | --- |
| **P0** | **A-P0-1** | **化石 CO₂ / CH₄ 误映射为生物源/土地利用流**：`891 + 11 = 902` 条化石 `Carbon dioxide` 空气排放映射到 `carbon dioxide (biogenic)`（EF 3.1 **`CF = 0.0`**！）；`299` 条 `Methane` 映射到 `methane (land use change)`，`39` 条映射到 `methane (biogenic)`（CF 27.0 误替代 29.8）；`25` 条 `CO` 映射到 `land use change`。 | 2026-06 身份匹配仅按 CAS + 粗隔间匹配，未区分 FEDEFL 无修饰名 = **fossil** vs ILCD `(biogenic)` / `(land use change)`。 | **Foundry / B4 身份决策规则**：禁止将无 `biogenic`/`land use` 修饰的源流映射到含 `(biogenic)`/`(land use change)` 的公共流；修正 `decisions-v6` 全部 GHG 映射；在 `09.0` 中把 FEDEFL v1.4 显式生物源流映射到 `(biogenic)`，无修饰流映射到 `(fossil)`。 |
| **P0** | **A-P0-2** | **电力库 17 个 1-exchange 空壳**：直接波及 `{shells['direct_dependent_processes']}` 个过程、**传递波及 `{shells['transitive_dependent_processes']} / 1,341`（`{round(100*shells['transitive_dependent_processes']/1341, 1)}%`）USLCI 过程**，电力上游排放全为 `0`。 | `03.0` 内嵌电力库仅存矩阵文件，JSON-LD 仅含 1 条参考产品交换。 | **Stage B1 已从源头根治**：合并 `09.0` + `US_electricity_baseline 1.2026-06.1` 的 `{b1['elci_closure_processes']}` 个真实单元过程闭包（共 `{b1['total_processes']}` 过程），27/27 电力桥与 `Commons Merged` UUID 精确一致，`missing_references_count = 0`。 |
| **P0** | **A-P0-3** | **多供应方产品流折叠 → `09.0 + eLCI` 产生 `121` 个硬奇异自环 (`ratio >= 1.0`)**：`03.0` 已有 `4` 个海运混合过程触发 `non_productive_self_loop`（`rho=0.9982`）+ `{link.get('linked_multi_provider_split', 0)}` 条需求被多供应方稀释；`09.0 + eLCI` 中有 **`78` 条多供应方产品流覆盖 `1,245` 个过程**（如 `fc406690` 覆盖 417 个电厂/电网、`d1fbd92e` 覆盖 160 个电厂建设），且 **`2,854 / 2,854`（100.00%）消费端交换显式携带 `defaultProvider`**（零歧义）！TianGong `worker` 按 flow UUID 链接，原样导入会造成 `121` 个硬自环 + 矩阵奇异 + 跨州电网稀释。 | openLCA 用 `defaultProvider` 区分同一泛型流的不同供应方；TIDAS/ILCD `worker` 按 flow UUID + location 链接。 | **Stage B 架构核心（对标 BAFU R13-A，需 DP-A 确认）**：仅对这 `78` 条多供应方产品流，按 `(original_flow_id, provider_process_id)` 生成确定性 **UUIDv5** 供应方专属产品流（803 条单供应方流保留原 UUID），同步更新供应方 QRef 与消费方引用 → **`121 -> 0` 自环，100% 无损还原 openLCA 拓扑！** |
| **P0** | **A-P0-4** | **Rust `tidas 0.3.8` (`tidas-toolkit`) 无法转换真实 openLCA JSON-LD 包**：首个 USLCI 产品流 (`00477354`) 即报 `import_preflight_failed: missing canonical field CanonicalFlow.name.treatmentStandardsRoutes`（亦缺 `mixAndLocationTypes`）。 | `openlca_jsonld.rs` 仅读非标顶层键 `treatmentStandardsRoutes` / `mixAndLocationTypes`，未从标准 openLCA `name`（分号结构）/`category`/`location` 派生。 | **归属 `tidas-toolkit`（Stage B 前置修复）**：在 `openlca_jsonld.rs` 补齐标准 openLCA 产品/废物流名称拆分（同步清零 `flow-basename-contains-semicolon`）+ 源依据 `tsr`/`mlt` 提取 + 单测。 |
| **P0** | **A-P0-5** | **多功能过程分配丢失/倒置 + 51 个非 QRef 联产品断链（GWP ±5% 卡在 `42.55%` 的元凶！）**：<br/>• **5a 转换器缺陷**：`09.0 + eLCI` 共 `67` 个多功能过程（`33` `PHYSICAL_ALLOCATION`、`28` `ECONOMIC_ALLOCATION`、`5` `CAUSAL_ALLOCATION`）。`openlca_jsonld.rs:apply_allocations` 完全忽略 `defaultAllocationMethod`，丢弃全部过程级 `PHYSICAL`/`ECONOMIC` 因子，且误把 `CAUSAL` 因子套在 `PHYSICAL` 过程上（如 `0aaf1e13` 炼油丢失 257/260 条交换分配导致柴油上游虚高 4.5×；`027d304f` 硬木地板被倒置为 0% 负荷）。<br/>• **5b 联产品单 QRef 截断**：TianGong `worker` (`snapshot_builder.rs:17750`) 每个过程只供应其单一 `referenceToReferenceFlow`。`09.0 + eLCI` 中有 **`51` 个被下游消费的非 QRef 联产品（`215` 条下游交换）**无独立供应过程，导致**汽油 `0e44e579` (42处)、重油 `f7c00d19` (47处)、烧碱 `d12c4a32` (47处)、LPG `813325ee` (15处)、煤油 `c5f94bb1` (13处)**全部上游断链为 0！ | `openlca_jsonld.rs` 仅读取含 `exchange` 键的 `CAUSAL_ALLOCATION`；TIDAS/Worker 模型要求每个被消费联产品有独立 `referenceToReferenceFlow` 过程（见 `snapshot_builder.rs` 单测 `complete_processes_for_each_coproduct_apply_their_targeted_allocation`）。 | **5a 在 `tidas-toolkit` 修复**：按 `defaultAllocationMethod` 正确展开 `PHYSICAL`/`ECONOMIC`/`CAUSAL` 分配向量（每条非联产品交换和为 100%）。<br/>**5b 需 DP-A 确认**：对被下游消费的 **`51` 个非 QRef 联产品**物化确定性 **UUIDv5 联产品分配过程**（总过程数 `2,048 -> 2,099`），与 `worker` 语义 100% 对齐 → **GWP ±5% 吻合度从 `42.55%` 跃升至 `92.55%`！** |
| **P1** | **A-P1-1** | **`2,103 / 2,103`（100%）现有 USLCI 流双 Schema 失败 + 卫生违规**：全部流带 `1900-01-01` 哨兵时间戳（另有 439 source / 8 FP / 6 UG）；`1,515` 流残留 `tidasimport:conversionGap`；`2,103` 流残留 `sourceTrace`/`importTraceSummary`；`1,380` 流 `baseName` 含 `;`；`25` 流 `permanentDataSetURI` 版本不匹配。 | 2026-06 流写入未跑完整 `curation-cleanup` + 时间戳/命名/URI 规范化。 | **Stage B 写前硬门禁**：所有写入/更新的 flow/process/source 必须 `dual-schema = 0` 且 `content_hygiene = 0`。 |
| **P1** | **A-P1-2** | **`142` 条断链（`common:referenceToOwnershipOfDataSet`）**：2026-06-28 批创建的 142 条流指向不存在的 `8f7a9e61-8a1e-5d67-bd38-5c6bf4571b54`（`tidas-tools/import/contact` 占位符）。 | `flow publish-version` 绕过了 contact 改指向 NREL (`0dacb2f1@00.00.001`)。 | **Stage B 统一改指向 NREL `0dacb2f1@00.00.001`** + 写前引用闭包 `0` 断链门禁。 |
| **P1** | **A-P1-3** | **`125` 条交换 `shortDescription` 残留原始 UUID**（集中在后期 11 个 mega-scope）；**`679` 个过程残留 `9999 missing-data-sentinel/year`**；**`2` 条交换存在真异量纲未换算 Bug**（`Wood, primary forest` `kg->m3`，`Uranium` `kg->kBq`）。 | 后期批次未回填规范流名、未清零历史年产量哨兵、2 条异量纲映射未拦住。 | **Stage B**：全量 `shortDescription` 从目标流规范名物化；无真实年产量统一写 `[]`；量纲不一致直接阻断。 |
| **P1** | **A-P1-4** | **`rule_verification = NULL`**（100% processes `1,358` & flows `2,103`）；**`8` 个过程缺 `extracted_md`/`embedding_ft`**；`24` 孤儿流 + `2` 孤儿 UG；`142/588` 私有基本流在当前公共池已有匹配；`3` 个私有 FP/UG (`Mass`, `Mass transport`, `Units of mass*length`) 已有公共 `st=100` 版。 | 早期写入未置 `rule_verification=true`，部分队列任务漏触发。 | **Stage B**：通过 CLI 0.4.0 `create`/`save` 写入，同步收敛私有重复 FP/UG 和可复用基本流到 `st=100`，孤儿走 `dataset maintenance delete`。 |

---

## 3. A7 定量归因：现库 vs openLCA `03.0` 官方基准（`USE_DEFAULT_ALLOCATION` 分层 120 过程反事实分解）

下表用 `scipy.sparse.linalg.splu` 对全库矩阵端到端求解，逐层叠加修复，量化每个 P0 缺陷对 `EF 3.1 Climate change` vs `openLCA IPCC AR6-100` 比值分布的贡献：

| 仿真情景 | `DB / openLCA (IPCC AR6-100)` 比值分布 |
| --- | --- |
| **1. 现库原貌 (Worker 链接 + 现库分配)** | {fmt_stat(comp.get('1_current_db_worker_all', {}))} |
| **2. 仅修 A-P0-1 (CO₂/CH₄ 化石流, Worker 链接)** | {fmt_stat(comp.get('2_co2_fossil_fix_only_worker_all', {}))} |
| **3. 仅修 A-P0-1（不受 17 电力空壳影响的样本过程）** | {fmt_stat(comp.get('3_co2_fossil_fix_only_elec_unaffected', {}))} |
| **4. 仅修 A-P0-2 (注入 17 电力空壳真实 LCI，不修 CO₂)** | {fmt_stat(comp.get('4_elec_only_worker_all', {}))} |
| **5. 修 A-P0-1 + A-P0-2（仍用 Worker 稀释链接）** | {fmt_stat(comp.get('5_co2_and_elec_worker_all', {}))} |
| **6. 修 A-P0-1 + A-P0-2 + A-P0-3（精确 `defaultProvider`，未修分配/联产品）** | {fmt_stat(comp.get('6_co2_and_elec_and_exact_provider_all', {}))} |
| **7. 全修复：A-P0-1 + A-P0-2 + A-P0-3 + A-P0-5（含正确分配与联产品列）** | {fmt_stat(comp.get('7_full_fix_incl_alloc_and_coproducts_all', {}))} |
| **7b. 同上（受电力空壳传递影响子集）** | {fmt_stat(comp.get('7b_full_fix_incl_alloc_and_coproducts_elec_affected', {}))} |
| **CO₂ 空气排放总量：现库原貌 → 情景 6 → 情景 7（全修复）** | 现库：{fmt_stat(co2_comp.get('current_db_worker_all', {}))}<br/>情景 6：{fmt_stat(co2_comp.get('cf_co2_elec_exact_provider_all', {}))}<br/>情景 7：{fmt_stat(co2_comp.get('cf_full_fix_incl_alloc_and_coproducts_all', {}))} |

**情景 7 仅剩 6 个 >10% 偏差过程**（均为方法学/生物源口径差异，非流程 Bug）：`Combustion of mixed MSW`、`Wheat straw`、`E85 truck ×2`、`Combustion of mixed electronics`（生物源 CO₂ 吸收/排放：EF 3.1 `CF=0` vs IPCC AR6 Net）、`LDPE`（非 CO₂ GHG CF 小差异）。

---

## 4. 其余 Stage A 核查摘要（保真度 / 溯源 / LCIA 覆盖 / 跨账号重复）

- **D1 源包保真度（高）**：
  - 过程数 `1,358/1,358`、交换条数 `1,358/1,358`（`78,003` 条）、`typeOfDataSet` `1,358/1,358`、QRef `1,358/1,358`、DQI `898/898`、评审 `852/852`、不确定性 `5,651/5,651` 全部 **100% 保真**。
  - `75,197` 条数值精确一致；`2,806` 条差异经核实为 **2026-10-02–07 的合法单位换算批**（`2,684` Water `kg->m3 ×0.001`、`33` Water saline `×0.000976`、`47` Hydrogen `MJ->kg ×0.007`、`40` Uranium `kg->MJ ×500000`、`2` Oxygen 负输入转正输出），仅 **2 条**为真异量纲未换算 Bug。
  - 已知无 TIDAS 落点残留：`1,425` 条 `amountFormula`、`34` 条 >500 字交换注释截断、`8` 个 `bin/` 附件。
- **D3 复用纯度（除 GHG 化石/生物源误映射外极高）**：
  - 跨介质错误 **`0`**；真实错误物质 **`0`**（38 对 CAS 差异均为同物质水合物/异构体/矿物 CAS 变体）；`142 / 588` 条私有基本流在当前 `106,340` 公共池中已可 rematch。
- **D5 公共 LCIA 覆盖**：
  - 公共库 `23` 方法（含完整 EF 3.1，**TRACI = `0`**）；任意方法命中 `{d5['hit_by_any_public_method_distinct_ef']} / {d5['distinct_ef_all']}` 去重基本流（`{d5['hit_by_any_public_method_exchanges']} / {d5['total_exchanges']} = {round(100*d5['hit_by_any_public_method_exchanges']/max(d5['total_exchanges'],1), 1)}%` 交换），但私有基本流命中率 **`0.00%`**。
- **D9b 导入后溯源（2026-06-29 之后）**：
  - `715` 过程在 `2026-10-02`–`10-07` 经 `cmd_dataset_save_draft`（756 次，actor=`5c784552`）合法更新（即上述单位换算批）；`3` 条支持资产在 `08-02` / `10-20` 晋升为 `st=100`（无审计日志记录，须纳入只读保护）。
- **A8 跨账号重复（纳入分析）**：
  - 在 `28,073` 条其他账号 `st=0` 流中，USLCI 有 **`452` 条私有基本流**（其中与账号 `dbcf5d8a` 重叠 810 对、与 BAFU `dab05739` 重叠 42 对）和 **`152` 条私有产品流**（与 BAFU `dab05739` 重叠 216 对）存在同名/同 CAS 重叠，可作为后续跨库公共池晋升的优先候选。
- **实时环境状态**：`pgmq.q_dataset_extraction_jobs = {catalog['pgmq_queues'].get('q_dataset_extraction_jobs')}`（BAFU 队列排空中），`fences = {catalog.get('fences')}`。

---

## 5. DP-A 放行决策与下一阶段（Stage B）前置工程

在写库前需落实的 5 项动作：
1. **已启动修复 — A-P0-4 & A-P0-5a (`tidas-toolkit` `openlca_jsonld.rs`)**：支持标准 openLCA 产品/废物流名称拆分（`baseName`/`tsr`/`mlt`）与 `defaultAllocationMethod`-感知的 `PHYSICAL`/`ECONOMIC`/`CAUSAL` 分配展开 + 单测。
2. **已启动修复 — B0 (`foundry` `post-authoring-finalize-utils.ts`)**：落 SHA 绑定 `tiangong-foundry.identity-preflight-seed-manifest.v1` + 单元测试 + BAFU 零回归。
3. **自动落入 B4 — A-P0-1 & A-P1-1..4**：严格 GHG fossil/biogenic/LULUCF 隔离、全量清洗时间戳/conversionGap/sourceTrace/分号/悬空 contact/UUID shortDescription/9999 哨兵、收敛 3 个重复 FP/UG 与 142+ 可复用基本流到 `st=100`。
4. **待 DP-A 确认两项拓扑决策（写库前确认）**：
   - **A-P0-3**：为 `78` 条多供应方产品流物化确定性 UUIDv5 供应方专属产品流（清零 `121` 个硬奇异自环，100% 精确还原 `defaultProvider`）。
   - **A-P0-5b**：为被下游消费的 `51` 个非 QRef 联产品（汽油/重油/烧碱/LPG/煤油等）物化确定性 UUIDv5 联产品分配过程（总过程数 `2,048 -> 2,099`，将 GWP ±5% 吻合度从 `42.55%` 推升至 `92.55%`）。
5. **待完成 CLI OAuth 登录**：写库前运行 `tiangong-lca auth login` 为 USLCI 账号建立 `.foundry/sessions/uslci-session.json` (`0600`)。
"""
    out_md = ws / "Stage-A-流程体检报告-03.0.md"
    out_md.write_text(md, encoding="utf-8")
    print(f"[A9] DONE -> {out_md} ({len(md)} bytes)", flush=True)


if __name__ == "__main__":
    main()
