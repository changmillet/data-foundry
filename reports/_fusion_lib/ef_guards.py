"""Strictly read-only EF 3.1 synonym cleaning, risk-family guards, and direction helpers.

Zero hardcoded UUID literals, zero database writes, zero filesystem mutations.
Dataset-specific UUID allowlists remain in the calling fusion pipelines while this module
owns reusable EF 3.1 hygiene rules (`C-09`, `C-10`, `C-11`, `EF-02`, `EF-03`, `EF-07`,
`EF-11`..`EF-17`).
"""

from __future__ import annotations

from collections.abc import Collection
import html
import re

# 11+ ECHA / USEtox metadata tags polluted into EF 3.1 `<common:synonyms>` (EF-17).
ECHA_NON_SYNONYM_TAGS: frozenset[str] = frozenset(
    {
        "organic",
        "inorganic",
        "organometallic",
        "petroleum product",
        "element in usetox",
        "activesubstance",
        "phaseireachkandidat",
        "phaseiireachkandidat",
        "100%activematter",
        "notapplicable",
        "notavailable",
        "unknown",
        "reach",
    }
)

ECHA_NON_SYNONYM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d+(?:-\d+)?%activematter$", re.IGNORECASE),
    re.compile(r"^phase[ivx]+reachkandidat$", re.IGNORECASE),
    re.compile(r"^reach\d+[a-z]*$", re.IGNORECASE),
)

# Scientific guardrails (MUST NOT be altered or mischaracterized):
# - CAS 7727-37-9 is molecular dinitrogen (N2); EF 3.1 eutrophication excludes N2 (CF=0).
# - The 5 ionic metal CAS numbers represent exact oxidation states (Cr(VI), Hg(II), Ni(II), Pb(II), Cd(II)).
SCIENTIFIC_GUARDRAIL_N2_CAS = "7727-37-9"
SCIENTIFIC_GUARDRAIL_IONIC_METAL_CAS: frozenset[str] = frozenset(
    {
        "18540-29-9",  # Cr(VI)
        "14302-87-5",  # Hg(II)
        "14701-22-5",  # Ni(II)
        "14280-50-3",  # Pb(II)
        "22537-48-0",  # Cd(II)
    }
)

# Origin-sensitive unsubstituted gases, natural gas, and carbonaceous solids that must NEVER
# be auto-matched via dirty synonyms. Substituted/halogenated methanes (e.g., Halon 1301,
# Halon 1211, CFC-10, methanearsonate) and non-water flows (e.g., water bodies, water power)
# are handled via precise structural checks in `is_origin_sensitive_flow()` rather than raw
# `"methane"` / `"water"` substring matching.
ORIGIN_SENSITIVE_SUBSTRINGS: tuple[str, ...] = (
    "carbon dioxide",
    "carbon monoxide",
    "gas, natural",
)

_UNSUBSTITUTED_METHANE_RE = re.compile(
    r"^methane(?:\s*(?:[\(,]\s*(?:fossil|biogenic|non-?fossil|land\s+use|land\s+transformation|"
    r"from\s+soil|unspecified|in\s+air|air|water|soil|agricultural|rural|urban|high|low|long-term).*|\s*))?$",
    re.IGNORECASE,
)

CARBONACEOUS_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "carbon",
        "carbon black",
        "charcoal",
        "graphite",
        "diamond",
        "activated carbon",
    }
)

# EF-03: Split high-GWP PFC CAS numbers (old CAS flows have CF=0; new PFC-* flows have GWP without CAS).
EF03_SPLIT_PFC_CAS: frozenset[str] = frozenset(
    {
        "115-25-3",   # PFC-318 vs uncharacterized FC-318
        "76-19-7",    # PFC-218 vs perfluoropropane
        "355-25-9",   # PFC-31-10 vs perfluorobutane
        "678-26-2",   # PFC-41-12 vs dodecafluoropentane
        "355-42-0",   # PFC-51-14 vs perfluorohexane
    }
)

# EF-03: Wrong/isomer-mix CAS numbers on halogenated GHGs.
EF03_BAD_OR_UNCHAR_FLUORO_CAS: frozenset[str] = frozenset(
    {
        "79-00-5",     # Wrongly attached to 1,1,1-trichloroethane (actually 1,1,2-TCE)
        "26523-64-8",  # Uncharacterized literal CFC-113 isomer mix (true CFC-113 CF is on 76-13-1)
    }
)

# EF-03: Multi-GWP HFE isomer CAS families in Climate Change.
EF03_MULTI_GWP_HFE_CAS: frozenset[str] = frozenset(
    {
        "382-34-3",
        "1885-48-9",
        "406-78-0",
        "84011-06-3",
    }
)

# EF-11: Drag-increment corrupted Basic Violet 1..13 CAS.
EF11_CORRUPTED_CAS: frozenset[str] = frozenset({"8004-87-3"})

# EF-12: Toxicology-split CAS numbers sharing two distinct ECHA EC numbers / swapped EC-CAS / alpha emitters (10/10).
EF12_SPLIT_TOX_CAS: frozenset[str] = frozenset(
    {
        "114772-54-2",
        "140921-24-0",
        "143390-89-0",
        "31795-24-1",
        "371756-75-1",
        "42221-52-3",
        "4245-76-5",
        "55349-01-4",
        "8006-64-2",
        "89182-60-5",
    }
)

EF12_RISK_NAME_PREFIXES: tuple[str, ...] = (
    "basic violet",
    "jasmolin",
    "fluazifop",
    "plutonium-alpha",
    "curium alpha",
    "uranium alpha",
)

# EF-13: Ambiguous multi-CAS baseNames in EF 3.1 (10/10, e.g., polybutene vs 1-butene monomer).
EF13_AMBIGUOUS_BASE_NAMES: frozenset[str] = frozenset(
    {
        "1,3-benzenediamine",
        "1-pentene",
        "2,4-dihydroxy-n-(3-hydroxypropyl)-3,3-dimethylbutanamide",
        "3,6-dimethyl-1,4-dioxane-2,5-dione",
        "bis(2-ethylhexyl) but-2-enedioate",
        "butene",
        "calcium dihydrogen phosphate",
        "carbon",
        "methyl 2-hydroxypropanoate",
        "tridemorph",
    }
)

# EF-15: Duplicate missing-CAS monomer flows.
EF15_DUPLICATE_MONOMER_NAMES: frozenset[str] = frozenset(
    {
        "methylene chloride",
        "hfe-216",
    }
)

# EF-16: Duplicate non-agricultural / industrial soil flows introduced with CF=0 alongside characterized pairs.
EF16_DUPLICATE_SOIL_NAMES: frozenset[str] = frozenset(
    {
        "oils, unspecified",
        "phosphorus",
        "silicon",
    }
)

# Known dirty cross-substance synonym pairs (EF-02, EF-07, EF-14) blocked unconditionally.
BLOCKED_DIRTY_SYNONYM_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        # EF-02: Carbonaceous solids -> Methane
        ("carbon", "methane"),
        ("carbon black", "methane"),
        ("charcoal", "methane"),
        ("graphite", "methane"),
        ("diamond", "methane"),
        ("activated carbon", "methane"),
        # EF-07: 6 cross-substance dirty synonym families
        ("phenol, pentachloro-", "sodium pentachlorophenolate"),
        ("pentachlorophenol", "sodium pentachlorophenolate"),
        ("sulfur dioxide", "sulfur oxides"),
        ("sulphur dioxide", "sulfur oxides"),
        ("butane", "hydrocarbons, c3-4"),
        ("benzene, dichloro-", "1,2-dichlorobenzene"),
        ("kerosene", "distillates (petroleum), hydrotreated light"),
        ("anhydrite", "gypsum"),
        # EF-14: High-severity toxic cross-CAS synonym collisions
        ("cumene", "fenthion"),
        ("ethanol", "arsenic"),
        ("trans-1,2-dichloroethylene", "arsenic"),
        ("isopropanol", "citric acid"),
        ("4-pyridylamine", "nickel"),
        ("turpentine", "acetone"),
        ("benzidine", "1,4-dichlorobenzene"),
        ("phosphine", "phosphorus"),
        ("hydrocarbon waxes", "methanol"),
    }
)

_WS_RE = re.compile(r"\s+")
_LITERAL_NEWLINE_RE = re.compile(r"(?:\\n|/n)+")
_CAS_RE = re.compile(r"^[0-9]{2,7}-[0-9]{2}-[0-9]$")
_WATER_FLOW_NAME_RE = re.compile(
    r"^(?:water\b|fresh\s*water\b|sea\s*water\b|salt\s*water\b|saline\s*water\b|"
    r"brackish\s*water\b|ground\s*water\b|surface\s*water\b|river\s*water\b|"
    r"lake\s*water\b|rain\s*water\b|green\s*water\b|blue\s*water\b|gr[ae]y\s*water\b|"
    r"waste\s*water\b|reclaimed\s*water\b|recycled\s*water\b|cooling\s*water\b|"
    r"process\s*water\b|drinking\s*water\b|tap\s*water\b|turbine\s*water\b|"
    r"storm\s*water\b|fossil\s*water\b|deioni[sz]ed\s*water\b|distilled\s*water\b)",
    re.IGNORECASE,
)
_NON_WATER_SUBSTRINGS: tuple[str, ...] = (
    "water bodies",
    "water body",
    "water courses",
    "water course",
    "water power",
    "in water",
    "and water",
    "reaction mass",
    "raffinates",
    "water-soluble",
    "water soluble",
    "heavy water",
    "deuterium",
    "water glass",
    "ammonia water",
    "lime water",
)


def normalize_ef_name(text: str) -> str:
    """Normalize an elementary flow name to trimmed lowercase single-space form."""
    return _WS_RE.sub(" ", (text or "").strip().lower())


def normalize_cas_number(raw: str | None) -> str:
    """Normalize a CAS number by stripping whitespace, leading 'CAS ', and leading zeros."""
    if not raw:
        return ""
    cleaned = re.sub(r"\s+", "", str(raw))
    if cleaned.lower().startswith("cas"):
        cleaned = cleaned[3:].lstrip(":")
    cleaned = cleaned.lstrip("0")
    return cleaned if _CAS_RE.match(cleaned) else ""


def unescape_synonym_text(raw: str) -> str:
    """Decode single- and double-encoded XML/HTML entities before token splitting.

    Handles `&amp;#039;` -> `&#039;` -> `'`, `&#x2013;` -> en-dash, `&gt;`, `&lt;`,
    `&amp;`, `&#034;`, `&#x2014;` while leaving valid literal text such as `c&t;` intact.
    """
    if not raw:
        return ""
    text = str(raw)
    for _ in range(2):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def is_echa_non_synonym_tag(token: str) -> bool:
    """Return True when a normalized synonym token is an ECHA/USEtox metadata tag."""
    norm = normalize_ef_name(token)
    if not norm:
        return True
    if norm in ECHA_NON_SYNONYM_TAGS:
        return True
    return any(pat.match(norm) for pat in ECHA_NON_SYNONYM_PATTERNS)


def parse_clean_synonyms(raw_text: str, *, min_len: int = 3) -> list[str]:
    """Decode XML entities first, split on `;`, and filter ECHA/USEtox non-synonym tags."""
    if not raw_text:
        return []
    unescaped = unescape_synonym_text(raw_text)
    seen: set[str] = set()
    cleaned: list[str] = []
    for part in unescaped.split(";"):
        part_clean = _LITERAL_NEWLINE_RE.sub(" ", part)
        norm = normalize_ef_name(part_clean)
        if len(norm) < min_len:
            continue
        if is_echa_non_synonym_tag(norm):
            continue
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def is_origin_sensitive_flow(name: str) -> bool:
    """Return True for origin-sensitive unsubstituted GHGs, water flows, natural gas, or carbonaceous solids."""
    nl = normalize_ef_name(name)
    if not nl:
        return False
    if nl in CARBONACEOUS_EXACT_NAMES:
        return True
    if _UNSUBSTITUTED_METHANE_RE.match(nl):
        return True
    if classify_water_quality(nl) is not None:
        return True
    return any(sub in nl for sub in ORIGIN_SENSITIVE_SUBSTRINGS)


def is_legacy_uncharacterized_elcd_flow(
    version: str,
    *,
    is_ef31_char: bool,
    is_platform_char: bool = False,
) -> bool:
    """Detect retired uncharacterized legacy ELCD flows (e.g., `@03.00.000` with no EF 3.1 CF)."""
    ver = (version or "").strip()
    return ver == "03.00.000" and not is_ef31_char and not is_platform_char


def classify_ef31_risk_family(
    name: str,
    cas: str | None = None,
    compartment: str = "",
) -> str | None:
    """Classify whether a flow/CAS/compartment falls into an EF 3.1 risk family (`EF-03`, `EF-11`..`EF-16`)."""
    nl = normalize_ef_name(name)
    nc = normalize_cas_number(cas)
    comp_l = normalize_ef_name(compartment)
    if (
        nc in EF03_SPLIT_PFC_CAS
        or nc in EF03_BAD_OR_UNCHAR_FLUORO_CAS
        or nc in EF03_MULTI_GWP_HFE_CAS
        or any(
            tok in nl
            for tok in (
                "pfc-318",
                "fc-318",
                "octafluorocyclobutane",
                "pfc-218",
                "pfc-31-10",
                "pfc-41-12",
                "pfc-51-14",
                "cfc-113",
                "1,1,1-trichloroethane",
                "hcfc-140",
                "methyl chloroform",
            )
        )
    ):
        return "EF-03"
    if nc in EF11_CORRUPTED_CAS or nl.startswith("basic violet"):
        return "EF-11"
    if nc in EF12_SPLIT_TOX_CAS or any(nl.startswith(p) for p in EF12_RISK_NAME_PREFIXES):
        return "EF-12"
    if nl in EF13_AMBIGUOUS_BASE_NAMES:
        return "EF-13"
    if nl in EF15_DUPLICATE_MONOMER_NAMES or nc == "425-82-1":
        return "EF-15"
    if nl in EF16_DUPLICATE_SOIL_NAMES and "soil" in comp_l and (
        "industrial" in comp_l or "non-agricultural" in comp_l or "non agricultural" in comp_l
    ):
        return "EF-16"
    return None


def is_synonym_match_safe(
    src_name: str,
    src_cas: str | None,
    cand_name: str,
    cand_cas: str | None,
    *,
    allow_unreviewed_empty_cas: bool = False,
    reviewed_empty_cas_pairs: Collection[tuple[str, str]] = (),
) -> bool:
    """Gate synonym-tier matching against origin sensitivity, empty-CAS jumps, and dirty pairs."""
    src_l = normalize_ef_name(src_name)
    cand_l = normalize_ef_name(cand_name)
    if not src_l or not cand_l:
        return False

    if is_origin_sensitive_flow(src_l) or is_origin_sensitive_flow(cand_l):
        return False

    # Block known EF-02 / EF-07 / EF-14 dirty synonym pairs (including methane variants).
    cand_stem = re.sub(r"\s*\([^)]*\)$", "", cand_l).strip()
    if (src_l, cand_l) in BLOCKED_DIRTY_SYNONYM_PAIRS or (
        src_l,
        cand_stem,
    ) in BLOCKED_DIRTY_SYNONYM_PAIRS:
        return False
    if src_l in CARBONACEOUS_EXACT_NAMES and "methane" in cand_l:
        return False

    s_cas = normalize_cas_number(src_cas)
    c_cas = normalize_cas_number(cand_cas)

    # Reject explicit CAS mismatch unconditionally.
    if s_cas and c_cas and s_cas != c_cas:
        return False

    # Disallow unreviewed empty-CAS synonym auto-matching unless explicitly reviewed.
    if not s_cas or not c_cas:
        if not allow_unreviewed_empty_cas:
            reviewed = {(normalize_ef_name(a), normalize_ef_name(b)) for a, b in reviewed_empty_cas_pairs}
            if (src_l, cand_l) not in reviewed:
                return False

    # Guard EF-03 / EF-11..EF-15 risk families from uncontrolled synonym hops.
    if classify_ef31_risk_family(src_l, s_cas) is not None or classify_ef31_risk_family(cand_l, c_cas) is not None:
        return False

    return True


def is_land_transformation_to(
    source_name: str,
    target_name: str = "",
    target_compartment: str = "",
) -> bool:
    """Return True when an exchange represents EF 3.1 `Transformation, to ...` (`Output` direction)."""
    src_l = normalize_ef_name(source_name)
    tgt_l = normalize_ef_name(target_name)
    comp_l = normalize_ef_name(target_compartment)
    if src_l.startswith("transformation, to "):
        return True
    if tgt_l.startswith("to ") and ("land transformation" in comp_l or not comp_l):
        if "land transformation" in comp_l or src_l.startswith("transformation") or "ecosystem services" in comp_l:
            return True
    return False


def classify_water_quality(name: str, category: str = "") -> str | None:
    """Classify a water elementary flow as `saline`, `reclaimed`, `atmospheric`, `air_emission`, or `fresh`.

    Returns None if the flow is not a genuine water flow (e.g., land-use `water bodies`,
    hydropower energy `water power`, or solutes/mixtures `in water` / `and water`).
    """
    nl = normalize_ef_name(name)
    cl = normalize_ef_name(category)
    if "water" not in nl:
        return None
    if any(tok in cl for tok in ("land use", "land occupation", "land transformation")):
        return None
    if any(tok in nl for tok in _NON_WATER_SUBSTRINGS):
        return None
    if not _WATER_FLOW_NAME_RE.match(nl):
        return None
    if any(
        tok in nl
        for tok in ("wastewater", "waste water", "reclaimed", "recycled", "greywater", "graywater", "grey water", "gray water")
    ):
        return "reclaimed"
    if any(tok in cl for tok in ("wastewater", "waste water", "reclaimed")):
        return "reclaimed"
    if "water vapour" in nl or "water vapor" in nl or ("emission" in cl and "air" in cl):
        return "air_emission"
    if ("resource" in cl and "air" in cl) or "water, in air" in nl or "green water" in nl or "rain water" in nl or "rainwater" in nl:
        return "atmospheric"
    if (
        any(
            tok in nl or tok in cl
            for tok in ("saline", "brackish", "salt water", "water, salt", "sea water", "seawater", "ocean", "marine", "brine")
        )
        or re.search(r"\b(?:sea|salt|sole)\b", nl)
        or re.search(r"\b(?:sea|salt)\b", cl)
    ):
        return "saline"
    return "fresh"
