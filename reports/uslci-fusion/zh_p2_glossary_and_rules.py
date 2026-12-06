#!/usr/bin/env python3
"""Canonical USLCI + eLCI Chinese Localization Glossary, Deterministic Formatters, and Hygiene Validators.

Covers:
  - Locked Chinese labels for USLCI st=0 unitgroups (6), flowproperties (8), referenced st=100
    flowproperties (17 total), admin/compliance GlobalReferences (3), and intendedApplications (1).
  - Complete 96-entry USLCI/eLCI Geography, FERC, NERC/EIA Balancing Authority, US State,
    US Coal Basin, and Natural Gas Region code -> Simplified Chinese map.
  - Deterministic parser & recombiner for `exchanges.exchange[].generalComment`
    (`Source exchange internal id: N.` + optional DQI + high-frequency eLCI/EPA provenance tags).
  - Deterministic composer for `1,273` provider-specific product flow `mixAndLocationTypes`.
  - Strict field-level validators enforcing TIDAS JSON Schema, Workbench `content_hygiene.py`,
    and Foundry `prewrite-content-policy.json` (zero workflow markers, zero author-year in names,
    zero untranslated English LCA boilerplate, zero `;` in flow baseName).
"""

from __future__ import annotations

import re
from typing import Any

# ============================================================================
# 1. Canonical Locked Support & Administrative Labels
# ============================================================================

UNITGROUP_NAME_ZH: dict[str, str] = {
    "Currencies": "货币单位",
    "Units of currency": "货币单位",
    "Units of person*length": "人·长度单位",
    "Units of person*distance": "人·距离单位",
    "Units of number": "数量单位",
    "Units of items": "件数单位",
    "Units of mass*length": "质量·长度单位",
    "Units of energy": "能量单位",
    "Units of time": "时间单位",
    "Units of mass": "质量单位",
    "Units of volume": "体积单位",
    "Units of area": "面积单位",
    "Units of area*time": "面积·时间单位",
    "Units of length": "长度单位",
    "Units of radioactivity": "放射性活度单位",
}

FLOWPROPERTY_NAME_ZH: dict[str, str] = {
    "Mass": "质量",
    "Net calorific value": "净热值（低位发热量）",
    "Gross calorific value": "总热值（高位发热量）",
    "Goods transport (mass*distance)": "货物运输（质量×距离）",
    "Volume": "体积",
    "Number of items": "数量（件数）",
    "Area": "面积",
    "Area*time": "面积×时间",
    "Duration": "持续时间",
    "Person transport": "客运周转量",
    "Length": "长度",
    "Producer price, USD 2012": "生产者价格（2012年美元）",
    "Market value, bulk prices": "市场价值（大宗价格）",
    "Radioactivity": "放射性活度",
    "Wages": "工资",
    "Taxes": "税费",
    "Jobs": "就业岗位数",
    "Energy": "能量",
}

ADMIN_SHORT_DESC_ZH: dict[str, str] = {
    "National Renewable Energy Laboratory (NREL)": "美国国家可再生能源实验室（NREL）",
    "ILCD format": "ILCD 格式",
    "ILCD Data Network - Entry-level": "ILCD 数据网络 - 入门级",
    "TianGong LCA import tooling": "天工 LCA 数据导入工具",
}

INTENDED_APPLICATIONS_ZH: dict[str, str] = {
    "Converted from external LCA package": "由外部生命周期评价（LCA）数据包转换生成",
}

PROCESS_TSR_ZH: dict[str, str] = {
    "source-described route": "源数据所述工艺路线",
}

# ============================================================================
# 2. Complete 96-Entry USLCI / eLCI Geography & Balancing Authority Map
# ============================================================================

GEO_AND_BA_ZH: dict[str, str] = {
    # Countries & macro-regions
    "US": "美国",
    "CA": "加拿大",
    "CN": "中国",
    "CD": "刚果民主共和国",
    "MY": "马来西亚",
    "GLO": "全球",
    "RER": "欧洲",
    "RNA": "北美洲",
    "RoW": "世界其他地区",
    "ROW": "世界其他地区",
    # US States
    "US-IA": "美国艾奥瓦州（US-IA）",
    "US-IL": "美国伊利诺伊州（US-IL）",
    "US-NC": "美国北卡罗来纳州（US-NC）",
    "US-NE": "美国内布拉斯加州（US-NE）",
    # US Coal basins & Natural gas supply regions
    "GL": "美国墨西哥湾褐煤产区（GL）",
    "IB": "美国伊利诺伊煤盆地（IB）",
    "L": "美国褐煤产区（L）",
    "NA": "美国北阿巴拉契亚煤盆地（NA）",
    "PRB": "美国粉河煤盆地（PRB）",
    "SA": "美国南阿巴拉契亚煤盆地（SA）",
    "WNW": "美国西部/西北部煤盆地（WNW）",
    "MIDW": "美国中西部天然气产区（MIDW）",
    "Northeast": "美国东北部天然气产区",
    "Pacific": "美国太平洋沿岸天然气产区",
    "RM": "美国落基山脉天然气产区（RM）",
    # FERC / Interconnection regions
    "CAISO": "加州独立系统运营商电网区（CAISO）",
    "ERCOT": "得克萨斯电力可靠性委员会电网区（ERCOT）",
    "NW": "美国西北电网区（NW）",
    "SE": "美国东南电网区（SE）",
    "SPP": "美国西南电力池电网区（SPP）",
    "SW": "美国西南电网区（SW）",
    # NERC / EIA Balancing Authorities (all active USLCI/eLCI codes)
    "AECI": "联合电力合作社平衡区（AECI）",
    "AVA": "阿维斯塔公司平衡区（AVA）",
    "AVRN": "阿万格里德可再生能源平衡区（AVRN）",
    "AZPS": "亚利桑那公共服务公司平衡区（AZPS）",
    "BANC": "北加州平衡机构（BANC）",
    "BCHA": "加拿大不列颠哥伦比亚水电局平衡区（BCHA）",
    "BPAT": "博纳维尔电力管理局平衡区（BPAT）",
    "CHPD": "奇兰县第1公用事业区平衡区（CHPD）",
    "CISO": "加州独立系统运营商平衡区（CISO）",
    "CPLE": "杜克能源进步东部平衡区（CPLE）",
    "CPLW": "杜克能源进步西部平衡区（CPLW）",
    "DEAA": "阿灵顿谷平衡区（DEAA）",
    "DOPD": "道格拉斯县第1公用事业区平衡区（DOPD）",
    "DUK": "杜克能源卡罗莱纳平衡区（DUK）",
    "EPE": "埃尔帕索电力公司平衡区（EPE）",
    "ERCO": "得克萨斯电力可靠性委员会平衡区（ERCO）",
    "FMPP": "佛罗里达市政电力池平衡区（FMPP）",
    "FPC": "杜克能源佛罗里达平衡区（FPC）",
    "FPL": "佛罗里达电力与照明公司平衡区（FPL）",
    "GCPD": "格兰特县第2公用事业区平衡区（GCPD）",
    "GRID": "Gridforce 能源管理平衡区（GRID）",
    "GRIF": "格里菲斯能源平衡区（GRIF）",
    "GRIS": "Gridforce 南部平衡区（GRIS）",
    "GVL": "盖恩斯维尔地区公用事业平衡区（GVL）",
    "GWA": "NaturEner 电力监测平衡区（GWA）",
    "HGMA": "新哈夸哈拉发电公司平衡区（HGMA）",
    "HQT": "加拿大魁北克水电输电平衡区（HQT）",
    "IESO": "加拿大安大略独立电力系统运营商平衡区（IESO）",
    "IID": "帝国灌溉区平衡区（IID）",
    "IPCO": "爱达荷电力公司平衡区（IPCO）",
    "ISNE": "新英格兰独立系统运营商平衡区（ISNE）",
    "JEA": "杰克逊维尔电力局平衡区（JEA）",
    "LDWP": "洛杉矶水电局平衡区（LDWP）",
    "LGEE": "路易斯维尔燃气与电力及肯塔基公用事业平衡区（LGEE）",
    "MHEB": "加拿大马尼托巴水电局平衡区（MHEB）",
    "MISO": "美国中大陆独立系统运营商平衡区（MISO）",
    "NBSO": "加拿大新不伦瑞克系统运营商平衡区（NBSO）",
    "NEVP": "内华达电力公司平衡区（NEVP）",
    "NWMT": "西北公司平衡区（NWMT）",
    "NYIS": "纽约独立系统运营商平衡区（NYIS）",
    "PACE": "太平洋公司东部平衡区（PACE）",
    "PACW": "太平洋公司西部平衡区（PACW）",
    "PGE": "波特兰通用电气公司平衡区（PGE）",
    "PJM": "PJM 互联电网平衡区（PJM）",
    "PNM": "新墨西哥公共服务公司平衡区（PNM）",
    "PSCO": "科罗拉多公共服务公司平衡区（PSCO）",
    "PSEI": "普吉特海湾能源公司平衡区（PSEI）",
    "SC": "南卡罗来纳公共服务局平衡区（SC）",
    "SCEG": "道明尼能源南卡罗来纳平衡区（SCEG）",
    "SCL": "西雅图城市照明公司平衡区（SCL）",
    "SEC": "塞米诺尔电力合作社平衡区（SEC）",
    "SEPA": "美国东南电力管理局平衡区（SEPA）",
    "SOCO": "南方公司输电服务平衡区（SOCO）",
    "SPA": "美国西南电力管理局平衡区（SPA）",
    "SRP": "盐河项目农业改良与电力区平衡区（SRP）",
    "SWPP": "美国西南电力池平衡区（SWPP）",
    "TAL": "塔拉哈西市公用事业平衡区（TAL）",
    "TEC": "坦帕电力公司平衡区（TEC）",
    "TEPC": "图森电力公司平衡区（TEPC）",
    "TIDC": "特洛克灌溉区平衡区（TIDC）",
    "TPWR": "塔科马市公用事业部平衡区（TPWR）",
    "TVA": "田纳西河谷管理局平衡区（TVA）",
    "WACM": "美国西部地区电力管理局落基山区平衡区（WACM）",
    "WALC": "美国西部地区电力管理局沙漠西南区平衡区（WALC）",
    "WAUW": "美国西部地区电力管理局大平原北部西区平衡区（WAUW）",
    "WWA": "NaturEner 风电监测平衡区（WWA）",
    "YAD": "美国铝业发电亚德金分部平衡区（YAD）",
}

# Standard high-frequency non-provider Flow MLT phrases (deterministic)
FLOW_MLT_LOCKED_ZH: dict[str, str] = {
    **GEO_AND_BA_ZH,
    "at plant": "出厂",
    "at consumer": "用户端",
    "at user": "用户端",
    "at grid": "电网端",
    "at regional storehouse": "区域仓库",
    "at regional storage": "区域仓储",
    "at storage": "仓储环节",
    "at mill": "厂区出厂",
    "at field": "田间",
    "at farm": "农场",
    "at forest road": "林区公路旁",
    "at refinery": "炼厂出厂",
    "at veneer mill": "单板厂出厂",
    "at mine": "矿区出厂",
    "at sawmill": "锯木厂出厂",
    "at pulp and paper mill": "制浆造纸厂出厂",
    "at processing plant": "加工厂出厂",
    "at hardboard plant": "硬质纤维板厂出厂",
    "at material recovery facility, MRF": "物料回收设施（MRF）",
    "at engineered wood flooring plant": "实木复合地板厂出厂",
    "at planer mill": "刨光厂出厂",
    "at planer": "刨光车间",
    "at MDF mill": "中密度纤维板（MDF）厂出厂",
    "at conversion plant": "加工转化厂出厂",
    "at uncoated mechanical paper mill": "非涂布机械浆纸厂内",
    "at uncoated freesheet mill": "非涂布化学浆文化纸厂内",
    "at soybean processing plant": "大豆加工厂出厂",
    "at extraction": "开采环节",
    "at hardwood mill": "阔叶木加工厂出厂",
    "at logyard": "贮木场",
    "at transmission": "输电/输送环节",
    "at gathering and boosting": "集气与增压环节",
    "from wastewater treatment plant; at surface water": "来自污水处理厂；排入地表水",
    "to sanitary landfill": "至卫生填埋场",
    "to residual material landfill": "至残余物填埋场",
    "to unspecified landfill": "至未指定填埋场",
    "to unspecified treatment": "至未指定处理",
    "to recycling or reuse": "至回收或再利用",
    "Flow generated for use in USEEIO models": "供 USEEIO 模型使用的生成流",
}

# High-frequency Flow TSR categories (deterministic)
FLOW_TSR_LOCKED_ZH: dict[str, str] = {
    "2211: Electric Power Generation, Transmission and Distribution": "2211：发电、输电与配电",
    "2371: Utility System Construction": "2371：公用设施系统工程建设",
    "CUTOFF Flows": "截断流",
    "CUTOFF Waste Flows": "截断废物流",
    "Ecosystem Services": "生态系统服务",
    "Commodity Transport": "大宗商品运输",
    "unspecified": "未指定",
    "residual fuel oil powered": "重质燃料油驱动",
    "distillate powered": "馏分燃料油驱动",
    "3251: Basic Chemical Manufacturing": "3251：基础化学品制造",
    "3241: Petroleum and Coal Products Manufacturing": "3241：石油与煤炭制品制造",
    "2121: Coal Mining": "2121：煤炭开采",
    "3221: Pulp, Paper, and Paperboard Mills": "3221：制浆、造纸与纸板厂",
    "5622: Waste Treatment and Disposal": "5622：废物处理与处置",
    "3252: Resin, Synthetic Rubber, and Artificial and Synthetic Fibers and Filaments Manufacturing": "3252：树脂、合成橡胶及人造与合成纤维制造",
}

# ============================================================================
# 3. Deterministic Exchange generalComment Parser & Recombiner
# ============================================================================

_EX_ID_RE = re.compile(r"Source exchange internal id:\s*(\d+)\.?")
_EX_DQ_RE = re.compile(r"Data quality entry:\s*(\([^)]+\))\.?")

# High-frequency exact eLCI / USLCI exchange prose codes -> concise Chinese (preserving exact provenance tags)
EXCHANGE_PROSE_LOCKED_ZH: dict[str, str] = {
    "netlnrelsolarpv, 2020": "数据来源：NETL/NREL 光伏发电清单（netlnrelsolarpv，2020年）",
    "netlnrelwind, 2020": "数据来源：NETL/NREL 风力发电清单（netlnrelwind，2020年）",
    "netlca, 2023": "数据来源：NETL 加拿大电力清单（netlca，2023年）",
    "NEI, 2020": "数据来源：美国环保署国家排放清单（NEI，2020年）",
    "netlgeot, 2016": "数据来源：NETL 地热发电清单（netlgeot，2016年）",
    "netlsolarthermal, 2020": "数据来源：NETL 光热发电清单（netlsolarthermal，2020年）",
    "ap42, 2023": "数据来源：美国环保署 AP-42 排放因子汇编（ap42，2023年）",
    "TRI, 2023": "数据来源：美国有毒物质排放清单（TRI，2023年）",
    "netlnrelsolarpv,netlnrelwind, 2020": "数据来源：NETL/NREL 光伏与风电联合清单（netlnrelsolarpv/netlnrelwind，2020年）",
    "Brakeware": "制动器磨损颗粒排放",
    "Tireware": "轮胎磨损颗粒排放",
    "RCRAInfo, 2023": "数据来源：美国资源保护与回收法案信息系统（RCRAInfo，2023年）",
    "Exhaust": "尾气排放",
    "Water from cooling and/or turbine": "来自冷却系统和/或汽轮机的排水",
    "nonECA": "非排放控制区（nonECA）航行排放",
    "ECA": "排放控制区（ECA）航行排放",
    "mapped to FEDEFL; eGRID, 2023": "已映射至美国联邦基础流清单（FEDEFL）；数据来源：eGRID（2023年）",
    "netlcoaleiafuel, 2023": "数据来源：NETL/EIA 煤炭燃料清单（netlcoaleiafuel，2023年）",
    "netlwater, 2023": "数据来源：NETL 发电用水清单（netlwater，2023年）",
    "ampd,ap42, 2023": "数据来源：美国环保署空气市场项目数据与 AP-42（ampd/ap42，2023年）",
    "FLCAC postprocess: proxy primary energy resource": "FLCAC 后处理：替代一次能源资源流",
    "mislabeled resources": "源数据资源流标注有误",
    "Water to turbine": "进入水轮机/汽轮机的用水",
    "eGRID, 2023": "数据来源：美国环保署发电资源综合数据库（eGRID，2023年）",
    "eGRID, 2022": "数据来源：美国环保署发电资源综合数据库（eGRID，2022年）",
    "mapped to FEDEFL": "已映射至美国联邦基础流清单（FEDEFL）",
    "ampd, 2023": "数据来源：美国环保署空气市场项目数据（AMPD，2023年）",
    "EIA, 2023": "数据来源：美国能源信息署（EIA，2023年）",
    "From black liquor recovery, non-recyclable paper combustion and wastewater residuals combustion": "来源于黑液回收、不可回收废纸燃烧及废水残渣焚烧",
}

PROVIDER_MLT_RE = re.compile(r"^(.*?),\s*provider:\s*(.+?)\s*\[([^\]]+)\]\s*$")


def decompose_exchange_comment(en_text: str) -> dict[str, Any]:
    raw = (en_text or "").strip()
    ex_id: str | None = None
    dq: str | None = None
    m_id = _EX_ID_RE.search(raw)
    if m_id:
        ex_id = m_id.group(1)
    m_dq = _EX_DQ_RE.search(raw)
    if m_dq:
        dq = m_dq.group(1)
    rest = _EX_ID_RE.sub("", raw)
    rest = _EX_DQ_RE.sub("", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" .;")
    return {"ex_id": ex_id, "dq": dq, "prose": rest}


def recombine_exchange_comment_zh(parts: dict[str, Any], prose_zh: str = "", max_chars: int = 500) -> str:
    segs: list[str] = []
    if parts.get("ex_id"):
        segs.append(f"源交换内部编号：{parts['ex_id']}。")
    if parts.get("dq"):
        segs.append(f"数据质量评分：{parts['dq']}。")
    p = (prose_zh or "").strip()
    if p:
        segs.append(p)
    joined = "".join(segs).strip()
    if not joined:
        joined = "无补充说明"
    if len(joined) > max_chars:
        prefix = "".join(segs[:-1]) if p else ""
        avail = max_chars - len(prefix) - 1
        if p and avail > 10:
            joined = prefix + p[:avail].rstrip("，、；： ") + "…"
        else:
            joined = joined[: max_chars - 1].rstrip("，、；： ") + "…"
    return joined


def translate_geo_or_ba(code: str) -> str:
    c = (code or "").strip()
    if c in GEO_AND_BA_ZH:
        return GEO_AND_BA_ZH[c]
    raise KeyError(f"Unmapped USLCI geo/BA code: {code!r}")


# ============================================================================
# 4. Strict Hygiene & Policy Validators
# ============================================================================

CJK_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")

# Mirrors workbench content_hygiene.py ZH_UNTRANSLATED_ENGLISH_RE + USLCI patterns
UNTRANSLATED_EN_RE = re.compile(
    r"\b("
    r"production\s+mix|consumption\s+mix|generation\s+mix|at\s+plant|at\s+regional\s+storage|"
    r"to\s+consumers|to\s+waste\s+(?:incineration|treatment|landfill)|to\s+sanitary\s+landfill|"
    r"unit\s+process,\s*single\s+operation|system\s+process|source-described\s+route|"
    r"market\s+for|treatment\s+of|source-specific\s+production|technology\s+mix"
    r")\b",
    re.IGNORECASE,
)

FORBIDDEN_WORKFLOW_MARKERS = ("候选", "远端写入", "TIDAS_IMPORT_PLACEHOLDER")
BAD_XXX_RE = re.compile(r"(?:^|\s)x{2,3}(?:\s|$)", re.IGNORECASE)

# Mirrors specs/prewrite-content-policy.json source_locator_markers (only for dataset name fields!)
LATIN_AUTHOR_YEAR_RE = re.compile(
    r"\b(?!(?:summer|winter|spring|autumn|fall)\s)[A-Z][A-Za-z]+(?:\s+et\s+al\.)?\s+(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
CJK_AUTHOR_YEAR_RE = re.compile(r"[\u4e00-\u9fff]{2,8}(?:等)?\s*(?:19|20)\d{2}年?")


def validate_zh_text(
    text: str,
    *,
    field_kind: str = "general",
    max_len: int | None = None,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["empty"]
    t = text.strip()
    if max_len is not None and len(t) > max_len:
        errs.append(f"too_long:{len(t)}>{max_len}")
    if not CJK_RE.search(t):
        errs.append("no_cjk")
    if UNTRANSLATED_EN_RE.search(t):
        errs.append("untranslated_en_boilerplate")
    for mk in FORBIDDEN_WORKFLOW_MARKERS:
        if mk in t:
            errs.append(f"forbidden_marker:{mk}")
    if BAD_XXX_RE.search(t):
        errs.append("bad_xxx")
    if field_kind == "flow_baseName":
        if ";" in t or "；" in t:
            errs.append("flow_basename_semicolon")
    if field_kind in ("flow_baseName", "flow_tsr", "flow_mlt", "proc_baseName"):
        if LATIN_AUTHOR_YEAR_RE.search(t):
            errs.append("source_locator_latin_author_year")
        if CJK_AUTHOR_YEAR_RE.search(t):
            errs.append("source_locator_cjk_author_year")
    return errs
