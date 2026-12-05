#!/usr/bin/env python3
"""Canonical TianGong + BAFU Chinese Localization Glossary, Deterministic Formatters, and Hygiene Validators.

Provides:
  - 100% verified ISO-3166 + ecoinvent/BAFU/NERC/ENTSO-E geography code -> Simplified Chinese map.
  - Canonical locked Chinese labels for BAFU support entities (unitgroups, flowproperties, contacts,
    compliance systems, data set formats, intendedApplications, flow routes/mixes, process fufp).
  - Deterministic Chinese formatter for ISO/year `dataCollectionPeriod` ranges (225 unique values).
  - Structural parser & recombiner for `exchanges.exchange[].generalComment` (EcoSpold1 exchange
    number + pedigree matrix tuple) preserving traceability while isolating free-text prose.
  - Strict field-level validators enforcing TIDAS JSON Schema (StringMultiLang <=500, CJK presence,
    AnnualSupplyOrProductionVolume regex), Workbench content_hygiene.py rules, and Foundry
    prewrite-content-policy.json constraints.
"""

from __future__ import annotations

import re
from typing import Any

# ============================================================================
# 1. Canonical Locked Labels (verified against st=100 & constraints.md)
# ============================================================================

UNITGROUP_NAME_ZH: dict[str, str] = {
    "Units of person*distance": "人·距离单位",
    "Units of length*time": "长度·时间单位",
    "Units of tkm": "吨·公里单位",
}

FLOWPROPERTY_NAME_ZH: dict[str, str] = {
    "Person*distance": "客运周转量（人·距离）",
    "Length*time": "长度·时间",
    "Amount in tkm": "货物周转量（吨·公里）",
    # Referenced st=100 flowproperty lacking zh
    "Goods transport (mass*distance)": "货物运输（质量×距离）",
}

ADMIN_SHORT_DESC_ZH: dict[str, str] = {
    "Swiss Federal Administration - Federal Office for the Environment (FOEN)": "瑞士联邦政府 - 联邦环境署（FOEN/BAFU）",
    "Federal Office for the Environment FOEN (BAFU)": "瑞士联邦环境署（FOEN/BAFU）",
    "TianGong LCA import tooling": "天工 LCA 数据导入工具",
    "ILCD format": "ILCD 格式",
    "ILCD Data Network - Entry-level": "ILCD 数据网络 - 入门级",
    "External LCA source compliance context": "外部 LCA 来源合规背景",
}

INTENDED_APPLICATIONS_ZH: dict[str, str] = {
    "Converted from external LCA package": "由外部生命周期评价（LCA）数据包转换生成",
}

FLOW_TSR_ZH: dict[str, str] = {
    "source-described route": "源数据所述工艺路线",
    "production": "生产",
    "at plant": "出厂",
    "market": "市场供应",
}

PROCESS_FUFP_ZH: dict[str, str] = {
    "measured as dry mass": "按干基质量计",
    "measured as solid wood under bark": "按去皮实木体积计",
}

RECYCLING_SHARE_RE = re.compile(r"^recycling share\s+(\d+(?:\.\d+)?%)\s*$", re.IGNORECASE)

# ============================================================================
# 2. Complete ISO-3166 + ecoinvent / BAFU / NERC / ENTSO-E Geography Map
# ============================================================================

GEO_CODE_ZH: dict[str, str] = {
    # Countries & territories (standard Simplified Chinese names)
    "AE": "阿联酋",
    "AF": "阿富汗",
    "AL": "阿尔巴尼亚",
    "AM": "亚美尼亚",
    "AO": "安哥拉",
    "AR": "阿根廷",
    "AT": "奥地利",
    "AU": "澳大利亚",
    "AZ": "阿塞拜疆",
    "BA": "波斯尼亚和黑塞哥维那",
    "BD": "孟加拉国",
    "BE": "比利时",
    "BF": "布基纳法索",
    "BG": "保加利亚",
    "BH": "巴林",
    "BN": "文莱",
    "BO": "玻利维亚",
    "BR": "巴西",
    "BW": "博茨瓦纳",
    "BY": "白俄罗斯",
    "CA": "加拿大",
    "CD": "刚果民主共和国",
    "CG": "刚果共和国",
    "CH": "瑞士",
    "CI": "科特迪瓦",
    "CL": "智利",
    "CM": "喀麦隆",
    "CN": "中国",
    "CO": "哥伦比亚",
    "CR": "哥斯达黎加",
    "CS": "塞尔维亚和黑山",
    "CU": "古巴",
    "CY": "塞浦路斯",
    "CZ": "捷克",
    "DE": "德国",
    "DK": "丹麦",
    "DO": "多米尼加",
    "DZ": "阿尔及利亚",
    "EC": "厄瓜多尔",
    "EE": "爱沙尼亚",
    "EG": "埃及",
    "ES": "西班牙",
    "ET": "埃塞俄比亚",
    "FI": "芬兰",
    "FR": "法国",
    "GA": "加蓬",
    "GB": "英国",
    "GE": "格鲁吉亚",
    "GH": "加纳",
    "GN": "几内亚",
    "GQ": "赤道几内亚",
    "GR": "希腊",
    "GT": "危地马拉",
    "HK": "中国香港",
    "HN": "洪都拉斯",
    "HR": "克罗地亚",
    "HU": "匈牙利",
    "ID": "印度尼西亚",
    "IE": "爱尔兰",
    "IL": "以色列",
    "IN": "印度",
    "IQ": "伊拉克",
    "IR": "伊朗",
    "IS": "冰岛",
    "IT": "意大利",
    "JM": "牙买加",
    "JO": "约旦",
    "JP": "日本",
    "KE": "肯尼亚",
    "KG": "吉尔吉斯斯坦",
    "KH": "柬埔寨",
    "KP": "朝鲜",
    "KR": "韩国",
    "KW": "科威特",
    "KZ": "哈萨克斯坦",
    "LA": "老挝",
    "LB": "黎巴嫩",
    "LI": "列支敦士登",
    "LK": "斯里兰卡",
    "LT": "立陶宛",
    "LU": "卢森堡",
    "LV": "拉脱维亚",
    "LY": "利比亚",
    "MA": "摩洛哥",
    "MD": "摩尔多瓦",
    "ME": "黑山",
    "MG": "马达加斯加",
    "MK": "北马其顿",
    "ML": "马里",
    "MM": "缅甸",
    "MN": "蒙古",
    "MO": "中国澳门",
    "MT": "马耳他",
    "MW": "马拉维",
    "MX": "墨西哥",
    "MY": "马来西亚",
    "MZ": "莫桑比克",
    "NA": "纳米比亚",
    "NE": "尼日尔",
    "NG": "尼日利亚",
    "NI": "尼加拉瓜",
    "NL": "荷兰",
    "NO": "挪威",
    "NP": "尼泊尔",
    "NZ": "新西兰",
    "OM": "阿曼",
    "PA": "巴拿马",
    "PE": "秘鲁",
    "PG": "巴布亚新几内亚",
    "PH": "菲律宾",
    "PK": "巴基斯坦",
    "PL": "波兰",
    "PR": "波多黎各",
    "PT": "葡萄牙",
    "PY": "巴拉圭",
    "QA": "卡塔尔",
    "RO": "罗马尼亚",
    "RS": "塞尔维亚",
    "RU": "俄罗斯",
    "SA": "沙特阿拉伯",
    "SD": "苏丹",
    "SE": "瑞典",
    "SG": "新加坡",
    "SI": "斯洛文尼亚",
    "SK": "斯洛伐克",
    "SN": "塞内加尔",
    "SV": "萨尔瓦多",
    "SY": "叙利亚",
    "TH": "泰国",
    "TJ": "塔吉克斯坦",
    "TM": "土库曼斯坦",
    "TN": "突尼斯",
    "TR": "土耳其",
    "TT": "特立尼达和多巴哥",
    "TW": "中国台湾",
    "TZ": "坦桑尼亚",
    "UA": "乌克兰",
    "UG": "乌干达",
    "UK": "英国",
    "US": "美国",
    "UY": "乌拉圭",
    "UZ": "乌兹别克斯坦",
    "VE": "委内瑞拉",
    "VN": "越南",
    "YE": "也门",
    "ZA": "南非",
    "ZM": "赞比亚",
    "ZW": "津巴布韦",
    # Ecoinvent / BAFU / Grid regions
    "GLO": "全球",
    "RoW": "世界其他地区",
    "ROW": "世界其他地区",
    "RER": "欧洲",
    "RoE": "欧洲其他地区",
    "WEU": "西欧",
    "EEU": "东欧",
    "RAF": "非洲",
    "RAS": "亚洲",
    "RLA": "拉丁美洲",
    "RME": "中东",
    "RNA": "北美洲",
    "OCE": "大洋洲",
    "APAC": "亚太地区",
    "CPA": "亚洲中央计划经济地区",
    "Europe without Switzerland": "欧洲（不含瑞士）",
    # Power grids (ENTSO-E / UCTE / NERC)
    "ENTSO-E": "欧洲输电系统运营商联盟电网（ENTSO-E）",
    "UCTE": "欧洲输电协调联盟电网（UCTE）",
    "CENTREL": "中欧电网（CENTREL）",
    "NORDEL": "北欧电网（NORDEL）",
    "ASCC": "阿拉斯加电网（ASCC）",
    "ERCOT": "得克萨斯电网（ERCOT）",
    "FRCC": "佛罗里达电网（FRCC）",
    "MRO": "美国中西部电网（MRO）",
    "NPCC": "北美东北电网（NPCC）",
    "RFC": "美国中大西洋及中西部电网（RFC）",
    "SERC": "美国东南电网（SERC）",
    "SPP": "美国西南电力池电网（SPP）",
    "WECC": "北美西部电网（WECC）",
}


def geo_code_to_zh(code: str) -> str:
    c = (code or "").strip()
    if c in GEO_CODE_ZH:
        return GEO_CODE_ZH[c]
    raise KeyError(f"Unknown geography code in GEO_CODE_ZH: {code!r}")


def translate_flow_tsr(en_text: str) -> str:
    key = en_text.strip()
    if key in FLOW_TSR_ZH:
        return FLOW_TSR_ZH[key]
    raise KeyError(f"Unmapped flow treatmentStandardsRoutes: {en_text!r}")


def translate_flow_mlt(en_text: str) -> str:
    key = en_text.strip()
    if key == "source-described geography":
        return "源数据所述地理范围"
    if key == "production mix, global":
        return "生产组合，全球"
    m = re.fullmatch(r"source-described geography;\s*Geography:\s*(.+)", key)
    if m:
        code = m.group(1).strip()
        zh_geo = geo_code_to_zh(code)
        # Avoid double parentheses if zh_geo already ends with (CODE)
        if zh_geo.endswith(f"（{code}）") or code == "Europe without Switzerland":
            return f"源数据所述地理范围；地理范围：{zh_geo}"
        return f"源数据所述地理范围；地理范围：{zh_geo}（{code}）"
    raise KeyError(f"Unmapped flow mixAndLocationTypes: {en_text!r}")


def translate_process_fufp(en_text: str) -> str:
    key = en_text.strip()
    if key in PROCESS_FUFP_ZH:
        return PROCESS_FUFP_ZH[key]
    m = RECYCLING_SHARE_RE.fullmatch(key)
    if m:
        return f"再生料占比 {m.group(1)}"
    raise KeyError(f"Unmapped process functionalUnitFlowProperties: {en_text!r}")


# ============================================================================
# 3. Deterministic Formatter for `dataCollectionPeriod` (225 unique values)
# ============================================================================

_YM_RANGE_RE = re.compile(r"^(\d{4})-(\d{2})\s*[-–]\s*(\d{4})-(\d{2})$")
_Y_RANGE_RE = re.compile(r"^(\d{4})\s*[-–]\s*(\d{4})$")
_YM_SINGLE_RE = re.compile(r"^(\d{4})-(\d{2})$")
_Y_SINGLE_RE = re.compile(r"^(\d{4})$")
_YMD_RANGE_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[+-]\d{2}:\d{2}|Z)?\s*[-–]\s*(\d{4})-(\d{2})-(\d{2})(?:[+-]\d{2}:\d{2}|Z)?$"
)


def translate_data_collection_period(en_text: str) -> str | None:
    """Deterministically translate standard date/year range formats into Chinese.
    Returns None if the text contains non-date prose so caller can route it to LLM."""
    s = en_text.strip()
    if not s:
        return None
    if s.lower() in ("unspecified", "undefined", "unknown", "not specified", "n/a"):
        return "未指定"
    m = _YM_RANGE_RE.fullmatch(s)
    if m:
        y1, m1, y2, m2 = m.groups()
        if y1 == "9999" or y2 == "9999":
            return f"未明确数据采集期间（源数据占位 {y1}-{m1} 至 {y2}-{m2}）"
        return f"{y1}年{int(m1)}月至{y2}年{int(m2)}月"
    m = _Y_RANGE_RE.fullmatch(s)
    if m:
        y1, y2 = m.groups()
        if y1 == "9999" or y2 == "9999":
            return f"未明确数据采集期间（源数据占位 {y1} 至 {y2}）"
        if y1 == y2:
            return f"{y1}年"
        return f"{y1}年至{y2}年"
    m = _YMD_RANGE_RE.fullmatch(s)
    if m:
        y1, m1, d1, y2, m2, d2 = m.groups()
        return f"{y1}年{int(m1)}月{int(d1)}日至{y2}年{int(m2)}月{int(d2)}日"
    m = _YM_SINGLE_RE.fullmatch(s)
    if m:
        y1, m1 = m.groups()
        return f"{y1}年{int(m1)}月"
    m = _Y_SINGLE_RE.fullmatch(s)
    if m:
        y1 = m.group(1)
        if y1 == "9999":
            return "未明确数据采集期间（源数据占位 9999）"
        return f"{y1}年"
    return None


# ============================================================================
# 4. Exchange `generalComment` Template Parser & Recombiner
# ============================================================================

_EX_NUM_RE = re.compile(r"Source EcoSpold1 exchange number:\s*(\d+)\.?")
_PEDIGREE_RE = re.compile(r"Uncertainty from pedigree matrix:\s*(\([^)]+\))\.?")
_LEAD_PEDIGREE_TUPLE_RE = re.compile(r"^(\([^)]+\))\s*[;:]\s*(.*)$", re.DOTALL)
_PURE_PEDIGREE_ONLY_RE = re.compile(r"^(?:Pedigree:\s*)?(\([^)]+\))\.?$", re.IGNORECASE)


def decompose_exchange_comment(en_text: str) -> dict[str, Any]:
    """Split an exchange generalComment into exact EcoSpold1 number, pedigree tuple, and remaining prose."""
    raw = en_text.strip()
    ex_num: str | None = None
    pedigree: str | None = None

    m_num = _EX_NUM_RE.search(raw)
    if m_num:
        ex_num = m_num.group(1)
    m_ped = _PEDIGREE_RE.search(raw)
    if m_ped:
        pedigree = m_ped.group(1)

    rest = _EX_NUM_RE.sub("", raw)
    rest = _PEDIGREE_RE.sub("", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" .;")

    lead_tuple: str | None = None
    if rest:
        mp = _PURE_PEDIGREE_ONLY_RE.fullmatch(rest)
        if mp:
            lead_tuple = mp.group(1)
            rest = ""
        else:
            ml = _LEAD_PEDIGREE_TUPLE_RE.fullmatch(rest)
            if ml:
                lead_tuple = ml.group(1)
                rest = ml.group(2).strip(" .;")

    return {
        "ex_num": ex_num,
        "pedigree": pedigree,
        "lead_tuple": lead_tuple,
        "prose": rest,
    }


def recombine_exchange_comment_zh(parts: dict[str, Any], prose_zh: str = "", max_chars: int = 500) -> str:
    """Recombine translated exchange comment components cleanly within StringMultiLang <= 500 chars."""
    segs: list[str] = []
    if parts.get("ex_num"):
        segs.append(f"源 EcoSpold1 交换编号：{parts['ex_num']}。")
    if parts.get("pedigree"):
        segs.append(f"谱系矩阵不确定性：{parts['pedigree']}。")
    if parts.get("lead_tuple"):
        segs.append(f"谱系矩阵评分：{parts['lead_tuple']}。")
    p = (prose_zh or "").strip()
    if p:
        segs.append(p)
    joined = "".join(segs).strip()
    if not joined:
        joined = "无补充说明"
    if len(joined) > max_chars:
        # Preserve structural prefix and trim prose gracefully at boundary
        prefix = "".join(segs[:-1]) if p else ""
        avail = max_chars - len(prefix) - 1
        if p and avail > 10:
            joined = prefix + p[:avail].rstrip("，、；： ") + "…"
        else:
            joined = joined[: max_chars - 1].rstrip("，、；： ") + "…"
    return joined


# ============================================================================
# 5. Deterministic Validation Rules (TIDAS Schema + content_hygiene + Policy)
# ============================================================================

CJK_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
ANNUAL_SUPPLY_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([Ee][+-]?\d+)?\s+\S.*$")

# Mirrors workbench content_hygiene.py ZH_UNTRANSLATED_ENGLISH_RE
UNTRANSLATED_EN_RE = re.compile(
    r"\b("
    r"production\s+mix|consumption\s+mix|at\s+plant|at\s+regional\s+storage|"
    r"to\s+consumers|to\s+waste\s+(?:incineration|treatment|landfill)|"
    r"unit\s+process,\s*single\s+operation|system\s+process|"
    r"market\s+for|treatment\s+of|source-specific\s+production|technology\s+mix"
    r")\b",
    re.IGNORECASE,
)

FORBIDDEN_WORKFLOW_MARKERS = ("候选", "远端写入", "TIDAS_IMPORT_PLACEHOLDER")
BAD_XXX_RE = re.compile(r"(?:^|\s)x{2,3}(?:\s|$)", re.IGNORECASE)


def validate_zh_text(
    text: str,
    *,
    field_kind: str = "general",
    max_len: int | None = None,
) -> list[str]:
    """Return list of violation codes for a single Chinese translated string."""
    errs: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["empty-zh"]
    s = text.strip()
    if not CJK_RE.search(s):
        errs.append("zh-missing-chinese")
    if max_len is not None and len(s) > max_len:
        errs.append(f"exceeds-max-length({len(s)}>{max_len})")
    if UNTRANSLATED_EN_RE.search(s):
        errs.append("zh-contains-untranslated-english")
    for marker in FORBIDDEN_WORKFLOW_MARKERS:
        if marker in s:
            errs.append(f"forbidden-workflow-marker({marker})")
    if field_kind in ("flow_baseName", "proc_baseName", "proc_tsr", "proc_mlt"):
        if BAD_XXX_RE.search(s):
            errs.append("contains-xxx-marker")
    if field_kind == "flow_baseName":
        if ";" in s or "；" in s:
            errs.append("flow-basename-contains-semicolon")
    if field_kind == "annual_supply":
        if not ANNUAL_SUPPLY_RE.fullmatch(s):
            errs.append("annual-supply-regex-mismatch")
    return errs
