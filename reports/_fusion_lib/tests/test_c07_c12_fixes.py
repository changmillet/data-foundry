"""Offline unit tests for Foundry Phase 1 coding remediation items C-07 through C-12."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import unittest

_REPORTS_DIR = Path(__file__).resolve().parents[2]
_BAFU_DIR = _REPORTS_DIR / "bafu-fusion"
_USLCI_DIR = _REPORTS_DIR / "uslci-fusion"
for _p in (_REPORTS_DIR, _BAFU_DIR, _USLCI_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _fusion_lib import ef_guards, verify  # noqa: E402
import _common as uslci_common  # noqa: E402
import b3_b4_materialize_candidates as uslci_b3  # noqa: E402
import b4_elementary_flow_resolver as uslci_b4  # noqa: E402
import b4_verify_candidates_offline as uslci_b4_verify  # noqa: E402
import b5_patch_18_public_flow_collisions as uslci_b5  # noqa: E402
import c1_stage_c_audit_and_parity as uslci_c1  # noqa: E402
import p3_design_and_sim_all as bafu_p3  # noqa: E402
import p3b_round2_precision_fusion as bafu_p3b  # noqa: E402


def _make_tidas_process_doc(
    proc_id: str,
    *,
    qref_iid: str,
    exchanges: list[dict],
    base_name: str = "Test process",
) -> dict:
    return {
        "processDataSet": {
            "processInformation": {
                "dataSetInformation": {
                    "common:UUID": proc_id,
                    "name": {"baseName": [{"@xml:lang": "en", "#text": base_name}]},
                },
                "quantitativeReference": {
                    "@type": "Reference flow(s)",
                    "referenceToReferenceFlow": qref_iid,
                },
            },
            "exchanges": {"exchange": exchanges},
        }
    }


def _make_exchange(
    iid: str,
    flow_id: str,
    direction: str,
    amount: str,
    *,
    version: str = "01.00.000",
    short_desc: str = "Test flow",
    allocations: list[dict] | None = None,
) -> dict:
    ex: dict = {
        "@dataSetInternalID": iid,
        "exchangeDirection": direction,
        "meanAmount": amount,
        "resultingAmount": amount,
        "referenceToFlowDataSet": {
            "@type": "flow data set",
            "@refObjectId": flow_id,
            "@version": version,
            "@uri": f"../flows/{flow_id}_{version}.xml",
            "common:shortDescription": [{"@xml:lang": "en", "#text": short_desc}],
        },
    }
    if allocations:
        ex["allocations"] = {"allocation": allocations}
    return ex


class CoproductShareTests(unittest.TestCase):
    def split(self, entries, amount="1", *, reference="2", additional=None):
        parent = _make_tidas_process_doc("parent", qref_iid="1", exchanges=[
            _make_exchange("1", "main", "Output", "1"),
            _make_exchange("2", "co", "Output", reference),
            _make_exchange("3", "raw", "Input", amount),
        ])
        raw = parent["processDataSet"]["exchanges"]["exchange"][2]
        if entries is not None:
            raw["allocations"] = {"allocation": entries}
        raw.update(additional or {})
        before = json.dumps(parent, sort_keys=True)
        try:
            child = uslci_b3.build_coproduct_tidas_process(
                parent, coprod_proc_id="child", coprod_flow_id="co", coprod_flow_name="Other output",
                parent_src={"@id": "parent", "exchanges": []}, coprod_flow_type="PRODUCT_FLOW",
            )
        finally:
            self.assertEqual(json.dumps(parent, sort_keys=True), before)
        return {e["@dataSetInternalID"]: e for e in child["processDataSet"]["exchanges"]["exchange"]}

    @staticmethod
    def row(target, value):
        return {"@internalReferenceToCoProduct": target, "@allocatedFraction": value}

    def test_tiny_positive_share_is_never_a_cutoff(self):
        entries = [self.row("1", "99.999"), self.row("2", "0.001")]
        scaled = self.split(entries, "-2e-18", additional={"minimumAmount": "-3e-18", "maximumAmount": "1e18"})
        self.assertEqual(set(scaled), {"2", "3"})
        self.assertEqual(float(scaled["3"]["resultingAmount"]), -2e-23)
        self.assertEqual(float(scaled["3"]["minimumAmount"]), -3e-23)
        self.assertEqual(float(scaled["3"]["maximumAmount"]), 1e13)
        self.assertNotIn("allocations", scaled["3"])

    def test_precision_and_different_mean_and_result(self):
        from decimal import Decimal
        entries = [self.row("1", "50"), self.row("2", "50")]
        scaled = self.split(entries, "2.123456789012345", additional={"resultingAmount": "0"})
        self.assertEqual(Decimal(scaled["3"]["meanAmount"]), Decimal("1.0617283945061725"))
        self.assertEqual(Decimal(scaled["3"]["resultingAmount"]), 0)

    def test_undeclared_and_explicit_zero_do_not_invent_a_share(self):
        for entries in [None, {}, self.row("1", "100"), {"@allocatedFraction": "100%"},
                        [self.row("1", "100"), self.row("2", "0")]]:
            with self.subTest(entries=entries):
                self.assertEqual(set(self.split(entries)), {"2"})

    def test_invalid_target_or_share_aborts_the_whole_split(self):
        for entries in [
            [], "wrong", [None], {"@internalReferenceToCoProduct": "2"},
            self.row("2", "bad"), self.row("2", "NaN"), self.row("2", True),
            self.row("2", "1_0"), self.row("2", "100%"), self.row("2", "101"),
            [self.row("1", "99.99999999999999"), self.row("2", "1e-14")],
            [self.row("1", "100"), self.row("2", "0.0001")],
            self.row("2", "1e-9999"), self.row("2", "99"), self.row("missing", "100"),
            [self.row("2", "50"), self.row("2", "50")], {"@allocatedFraction": 70},
            [self.row("1", "-1"), self.row("2", "101")],
        ]:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.split(entries)

    def test_invalid_amount_or_unrepresentable_product_is_not_silently_retained(self):
        for value in ["broken", "1e999", "NaN", "Inf", None, False, "5e-324"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.split([self.row("1", 90), self.row("2", 10)], value)
        with self.assertRaises(ValueError):
            self.split(self.row("2", 100), additional={"maximumAmount": "bad"})

    def test_long_decimal_rounds_only_once_at_real_precision(self):
        value = "0.1234567890123456789012345678901234567851"
        child = self.split(self.row("2", "100"), value)
        self.assertEqual(child["3"]["resultingAmount"], "0.12345678901234567890123456789012345679")

    def test_invalid_pivot_does_not_fall_back_to_mean(self):
        for value in ["NaN", "inf", "1e-999", True, None]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.split(self.row("2", 100), reference=value)


class C07CoproductQRefDirectionTests(unittest.TestCase):
    """C-07: Co-product QRef selection must strictly enforce flow-type provider direction & prefer allocation targets."""

    def test_product_coproduct_skips_self_consumed_input_and_picks_allocated_output(self) -> None:
        """Reproduces fb9e1fbb (LPG) and e019e4fc (H2) where self-consumed Input had lower IID than Output."""
        lpg_fid = "813325ee-0000-0000-0000-000000000001"
        gasoline_fid = "11111111-0000-0000-0000-000000000001"
        crude_fid = "22222222-0000-0000-0000-000000000001"
        parent_doc = _make_tidas_process_doc(
            "0aaf1e13-0000-0000-0000-000000000001",
            qref_iid="1",
            base_name="Petroleum refining",
            exchanges=[
                _make_exchange("1", gasoline_fid, "Output", "0.5", short_desc="Gasoline"),
                # Self-consumed LPG Input (lower IID, NOT an allocation target!)
                _make_exchange("29", lpg_fid, "Input", "0.000034", short_desc="LPG"),
                # Crude oil allocated 10% to co-product iid=174, 90% to primary iid=1
                _make_exchange(
                    "50",
                    crude_fid,
                    "Input",
                    "1.0",
                    short_desc="Crude oil",
                    allocations=[
                        {"@internalReferenceToCoProduct": "1", "@allocatedFraction": "90.0"},
                        {"@internalReferenceToCoProduct": "174", "@allocatedFraction": "10.0"},
                    ],
                ),
                # True LPG co-product Output (higher IID, IS allocation target!)
                _make_exchange("174", lpg_fid, "Output", "0.00004908", short_desc="LPG"),
            ],
        )
        parent_src = {
            "@id": "0aaf1e13-0000-0000-0000-000000000001",
            "name": "Petroleum refining",
            "exchanges": [
                {"flow": {"@id": gasoline_fid, "flowType": "PRODUCT_FLOW"}, "isInput": False, "isQuantitativeReference": True},
                {"flow": {"@id": lpg_fid, "flowType": "PRODUCT_FLOW"}, "isInput": True},
                {"flow": {"@id": crude_fid, "flowType": "PRODUCT_FLOW"}, "isInput": True},
                {"flow": {"@id": lpg_fid, "flowType": "PRODUCT_FLOW"}, "isInput": False},
            ],
        }
        cdoc = uslci_b3.build_coproduct_tidas_process(
            parent_doc,
            coprod_proc_id="fb9e1fbb-0000-0000-0000-000000000001",
            coprod_flow_id=lpg_fid,
            coprod_flow_name="Liquefied petroleum gas",
            parent_src=parent_src,
            coprod_flow_type="PRODUCT_FLOW",
        )
        pds = cdoc["processDataSet"]
        qiid = pds["processInformation"]["quantitativeReference"]["referenceToReferenceFlow"]
        self.assertEqual(qiid, "174")
        exs = {e["@dataSetInternalID"]: e for e in pds["exchanges"]["exchange"]}
        self.assertEqual(exs["174"]["exchangeDirection"], "Output")
        self.assertNotIn("1", exs)  # parent QRef dropped
        # Crude oil scaled by 10%
        self.assertAlmostEqual(float(exs["50"]["meanAmount"]), 0.1, places=6)

    def test_waste_coproduct_requires_input_direction_and_excludes_avoided(self) -> None:
        waste_fid = "33333333-0000-0000-0000-000000000001"
        main_fid = "44444444-0000-0000-0000-000000000001"
        parent_doc = _make_tidas_process_doc(
            "aaaa0001-0000-0000-0000-000000000001",
            qref_iid="1",
            exchanges=[
                _make_exchange("1", main_fid, "Output", "1.0"),
                _make_exchange("2", waste_fid, "Output", "2.0"),  # waste output is consumer, not provider
                _make_exchange("3", waste_fid, "Input", "-5.0"),  # avoided waste negative amount -> rejected
                _make_exchange("4", waste_fid, "Input", "3.0"),  # true waste treatment provider
            ],
        )
        parent_src = {
            "@id": "aaaa0001-0000-0000-0000-000000000001",
            "name": "Waste co-treatment",
            "exchanges": [
                {"flow": {"@id": main_fid, "flowType": "PRODUCT_FLOW"}, "isInput": False, "isQuantitativeReference": True},
                {"flow": {"@id": waste_fid, "flowType": "WASTE_FLOW"}, "isInput": False},
                {"flow": {"@id": waste_fid, "flowType": "WASTE_FLOW"}, "isInput": True, "isAvoidedProduct": True},
                {"flow": {"@id": waste_fid, "flowType": "WASTE_FLOW"}, "isInput": True},
            ],
        }
        cdoc = uslci_b3.build_coproduct_tidas_process(
            parent_doc,
            coprod_proc_id="bbbb0001-0000-0000-0000-000000000001",
            coprod_flow_id=waste_fid,
            coprod_flow_name="Sludge treatment",
            parent_src=parent_src,
            coprod_flow_type="WASTE_FLOW",
        )
        qiid = cdoc["processDataSet"]["processInformation"]["quantitativeReference"]["referenceToReferenceFlow"]
        self.assertEqual(qiid, "4")

    def test_coproduct_raises_when_only_wrong_direction_exists(self) -> None:
        lpg_fid = "813325ee-0000-0000-0000-000000000002"
        parent_doc = _make_tidas_process_doc(
            "aaaa0002-0000-0000-0000-000000000001",
            qref_iid="1",
            exchanges=[
                _make_exchange("1", "11111111-0000-0000-0000-000000000002", "Output", "1.0"),
                _make_exchange("2", lpg_fid, "Input", "0.5"),
            ],
        )
        parent_src = {
            "@id": "aaaa0002-0000-0000-0000-000000000001",
            "name": "Refinery",
            "exchanges": [
                {"flow": {"@id": "11111111-0000-0000-0000-000000000002", "flowType": "PRODUCT_FLOW"}, "isInput": False},
                {"flow": {"@id": lpg_fid, "flowType": "PRODUCT_FLOW"}, "isInput": True},
            ],
        }
        with self.assertRaises(RuntimeError):
            uslci_b3.build_coproduct_tidas_process(
                parent_doc,
                coprod_proc_id="bbbb0002-0000-0000-0000-000000000001",
                coprod_flow_id=lpg_fid,
                coprod_flow_name="LPG",
                parent_src=parent_src,
                coprod_flow_type="PRODUCT_FLOW",
            )

    def test_compute_coproduct_specs_excludes_avoided_product_as_provider(self) -> None:
        fid = "55555555-0000-0000-0000-000000000001"
        src_procs = {
            "p1": {
                "@id": "p1",
                "exchanges": [
                    {"flow": {"@id": fid, "flowType": "PRODUCT_FLOW"}, "isInput": False, "isAvoidedProduct": True},
                ],
            },
            "p2": {
                "@id": "p2",
                "exchanges": [
                    {"flow": {"@id": fid, "flowType": "PRODUCT_FLOW"}, "isInput": True, "defaultProvider": {"@id": "p1"}},
                ],
            },
        }
        self.assertEqual(uslci_b3.compute_coproduct_specs(src_procs), [])


class C08BafuBlankLocationResolutionTests(unittest.TestCase):
    """C-08: Blank R13-A exchange locations resolve via exchange@number -> dataset_number before proc_loc fallback."""

    def test_resolves_744613_to_entsoe_instead_of_proc_loc_fallback(self) -> None:
        src2026 = {
            "290844ec-8f4e-45b2-b4f8-845a777e83a7": {
                "dataset_number": "744613",
                "name": "Electricity, production mix",
                "location": "ENTSO-E",
            },
            "11111111-1111-1111-1111-111111111111": {
                "dataset_number": "999999",
                "name": "Ambiguous dataset",
                "location": "DE",
            },
            "22222222-2222-2222-2222-222222222222": {
                "dataset_number": "999999",
                "name": "Ambiguous dataset",
                "location": "FR",
            },
        }
        ds_num_to_loc, ds_num_name_to_loc = bafu_p3.build_dataset_number_location_index(src2026)

        # Exact blank location -> resolved via dataset_number_name to ENTSO-E (NOT CH/IT/GLO!)
        loc, src = bafu_p3.resolve_r13a_exchange_location(
            {"location": "", "number": "744613", "name": "Electricity, production mix"},
            proc_loc="CH",
            ds_num_to_loc=ds_num_to_loc,
            ds_num_name_to_loc=ds_num_name_to_loc,
        )
        self.assertEqual(loc, "ENTSO-E")
        self.assertEqual(src, "dataset_number_name")

        # Explicit exchange location wins untouched
        loc2, src2 = bafu_p3.resolve_r13a_exchange_location(
            {"location": "RER", "number": "744613", "name": "Electricity, production mix"},
            proc_loc="CH",
            ds_num_to_loc=ds_num_to_loc,
            ds_num_name_to_loc=ds_num_name_to_loc,
        )
        self.assertEqual((loc2, src2), ("RER", "exchange_location"))

        # Ambiguous dataset_number falls back safely to proc_loc (and GLO if proc_loc empty)
        loc3, src3 = bafu_p3.resolve_r13a_exchange_location(
            {"location": "", "number": "999999", "name": "Ambiguous dataset"},
            proc_loc="IT",
            ds_num_to_loc=ds_num_to_loc,
            ds_num_name_to_loc=ds_num_name_to_loc,
        )
        self.assertEqual((loc3, src3), ("IT", "proc_loc_fallback"))

        loc4, src4 = bafu_p3.resolve_r13a_exchange_location(
            {"location": "", "number": "", "name": ""},
            proc_loc="",
            ds_num_to_loc=ds_num_to_loc,
            ds_num_name_to_loc=ds_num_name_to_loc,
        )
        self.assertEqual((loc4, src4), ("GLO", "proc_loc_fallback"))


class C09AndC10BafuEfGuardsAndMatcherTests(unittest.TestCase):
    """C-09 & C-10: XML entity unescape, ECHA tag strip, origin/CAS/EF-3.1 guards, fluorinated gases, Transformation to."""

    def test_double_encoded_xml_entities_and_echa_tag_stripping(self) -> None:
        raw = (
            "organic; 2,4&amp;#039;-DDT; 2&#x2013;methylbutane; inorganic; "
            "organometallic; ActiveSubstance; 100%ActiveMatter; PhaseIReachKandidat; "
            "element in USEtox; benzene"
        )
        tokens = ef_guards.parse_clean_synonyms(raw)
        for tag in ("organic", "inorganic", "organometallic", "activesubstance", "100%activematter", "phaseireachkandidat", "element in usetox"):
            self.assertNotIn(tag, tokens)
        # Double-encoded entity decoded BEFORE splitting on ';' (no broken `#039` or `#x2013` fragments!)
        self.assertIn("2,4'-ddt", tokens)
        self.assertIn("2–methylbutane", tokens)
        self.assertIn("benzene", tokens)
        self.assertFalse(any("#039" in t or "#x2013" in t for t in tokens))

    def test_ef31_risk_family_classification_covers_ef03_and_ef11_to_ef15(self) -> None:
        self.assertEqual(ef_guards.classify_ef31_risk_family("CFC-113", "26523-64-8"), "EF-03")
        self.assertEqual(ef_guards.classify_ef31_risk_family("Basic Violet 3", "8004-87-3"), "EF-11")
        self.assertEqual(ef_guards.classify_ef31_risk_family("turpentine", "8006-64-2"), "EF-12")
        self.assertEqual(ef_guards.classify_ef31_risk_family("butene", "9003-29-6"), "EF-13")
        self.assertEqual(ef_guards.classify_ef31_risk_family("methylene chloride", ""), "EF-15")

    def test_empty_cas_synonym_auto_match_and_cross_cas_blocked(self) -> None:
        # Carbon black (empty CAS) must NEVER auto-match Methane (74-82-8) via dirty synonym
        self.assertFalse(
            ef_guards.is_synonym_match_safe(
                src_name="Carbon black",
                src_cas="",
                cand_name="methane (fossil)",
                cand_cas="74-82-8",
                allow_unreviewed_empty_cas=False,
            )
        )
        # Cross-CAS dirty synonym collisions must be blocked
        for src_name, src_cas, cand_name, cand_cas in [
            ("Cumene", "98-82-8", "fenthion", "55-38-9"),
            ("Ethanol", "64-17-5", "arsenic", "7440-38-2"),
            ("Turpentine", "8006-64-2", "acetone", "67-64-1"),
            ("Benzidine", "92-87-5", "1,4-dichlorobenzene", "106-46-7"),
        ]:
            self.assertFalse(
                ef_guards.is_synonym_match_safe(
                    src_name=src_name,
                    src_cas=src_cas,
                    cand_name=cand_name,
                    cand_cas=cand_cas,
                )
            )

    def test_bafu_matcher_blocks_legacy_elcd_co2_and_routes_fluorinated_gases_and_land_trans_to(self) -> None:
        air_comp = "emissions / emissions to air / emissions to air, unspecified"
        air_high = "emissions / emissions to air / emissions to urban air close to ground"
        land_comp = "land use / land transformation"
        water_comp = "emissions / emissions to water / emissions to fresh water"

        legacy_co2 = {
            "id": "fe0acd60-3ddc-11dd-af57-0050c2490048",
            "version": "03.00.000",
            "en": "carbon dioxide",
            "cas": "124-38-9",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        fossil_co2 = {
            "id": "08a91e70-3ddc-11dd-9c13-0050c2490048",
            "version": "03.00.004",
            "en": "carbon dioxide (fossil)",
            "cas": "124-38-9",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        unchar_cfc113 = {
            "id": "08a91e70-3ddc-11dd-98af-0050c2490048",
            "version": "03.00.004",
            "en": "CFC-113",
            "cas": "26523-64-8",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        char_cfc113 = {
            "id": "a3fe3630-0000-0000-0000-000000000001",
            "version": "03.00.004",
            "en": "1,1,2-trichlorotrifluoroethane",
            "cas": "76-13-1",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        unchar_fc318 = {
            "id": "4d9a8790-3ddd-11dd-9359-0050c2490048",
            "version": "03.00.004",
            "en": "FC-318",
            "cas": "115-25-3",
            "comp": air_high,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        char_pfc318 = {
            "id": "a19c0c30-0000-0000-0000-000000000001",
            "version": "01.00.004",
            "en": "PFC-318",
            "cas": "",
            "comp": air_high,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        char_nf3 = {
            "id": "23bfd19e-0000-0000-0000-000000000001",
            "version": "03.00.004",
            "en": "nitrogen trifluoride",
            "cas": "7783-54-2",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        dinitrogen = {
            "id": "fe0acd60-0000-0000-0000-000000000009",
            "version": "03.00.004",
            "en": "dinitrogen",
            "cas": "7727-37-9",
            "comp": water_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        org_bound_n = {
            "id": "1afb7a07-e05e-4e54-8a19-5605f8801696",
            "version": "03.00.004",
            "en": "Nitrogen, organic bound",
            "cas": "7727-37-9",
            "comp": water_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        cr_vi = {
            "id": "4d9a8790-0000-0000-0000-000000000010",
            "version": "03.00.004",
            "en": "chromium (vi)",
            "cas": "18540-29-9",
            "comp": water_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        land_to_ag = {
            "id": "28e5f69f-0000-0000-0000-000000000001",
            "version": "03.00.004",
            "en": "to agriculture",
            "cas": "",
            "comp": land_comp,
            "fp_id": bafu_p3.FP_AREA,
            "ref_unit": "m2",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        methane = {
            "id": "08a91e70-0000-0000-0000-000000000099",
            "version": "03.00.004",
            "en": "methane (fossil)",
            "cas": "74-82-8",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }

        pub_by_name_comp = {
            ("carbon dioxide", air_comp): [legacy_co2],
            ("carbon dioxide (fossil)", air_comp): [fossil_co2],
            ("cfc-113", air_comp): [unchar_cfc113],
            ("1,1,2-trichlorotrifluoroethane", air_comp): [char_cfc113],
            ("fc-318", air_high): [unchar_fc318],
            ("pfc-318", air_high): [char_pfc318],
            ("nitrogen trifluoride", air_comp): [char_nf3],
            ("dinitrogen", water_comp): [dinitrogen],
            ("nitrogen, organic bound", water_comp): [org_bound_n],
            ("chromium (vi)", water_comp): [cr_vi],
            ("to agriculture", land_comp): [land_to_ag],
        }
        pub_by_cas_comp = {
            ("124-38-9", air_comp): [legacy_co2, fossil_co2],
            ("26523-64-8", air_comp): [unchar_cfc113],
            ("76-13-1", air_comp): [char_cfc113],
            ("115-25-3", air_high): [unchar_fc318],
            ("7783-54-2", air_comp): [char_nf3],
            ("7727-37-9", water_comp): [dinitrogen, org_bound_n],
            ("18540-29-9", water_comp): [cr_vi],
        }
        pub_by_syn_comp = {
            ("carbon black", air_comp): [methane],
            ("carbon", air_comp): [methane],
        }
        char_pairs = {
            (fossil_co2["id"], "OUTPUT"),
            (char_cfc113["id"], "OUTPUT"),
            (char_pfc318["id"], "OUTPUT"),
            (char_nf3["id"], "OUTPUT"),
            (cr_vi["id"], "OUTPUT"),
            (land_to_ag["id"], "OUTPUT"),
        }

        # 1. Carbon dioxide -> characterized fossil CO2 (NEVER legacy ELCD fe0acd60@03.00.000!)
        co2_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Carbon dioxide",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="unspecified",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(co2_hit)
        self.assertEqual(co2_hit["cand"]["id"], fossil_co2["id"])

        # 2. CFC-113 (empty CAS) -> 1,1,2-trichlorotrifluoroethane (76-13-1), NEVER literal CFC-113 (26523-64-8)
        cfc_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Ethane, 1,1,2-trichloro-1,2,2-trifluoro-, CFC-113",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="unspecified",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(cfc_hit)
        self.assertEqual(cfc_hit["cand"]["cas"], "76-13-1")
        self.assertNotEqual(cfc_hit["cand"]["id"], unchar_cfc113["id"])

        # 3. PFC-318 -> characterized PFC-318, NEVER uncharacterized FC-318; Propane, perfluorocyclo- stays unmatched!
        pfc_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Butane, perfluorocyclo-, PFC-318",
            bafu_fp=bafu_p3.FP_MASS,
            cas="115-25-3",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="high. pop.",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(pfc_hit)
        self.assertEqual(pfc_hit["cand"]["id"], char_pfc318["id"])
        propane_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Propane, perfluorocyclo-",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="high. pop.",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNone(propane_hit)

        # 4. Empty-CAS Nitrogen fluoride -> characterized nitrogen trifluoride (7783-54-2)
        nf3_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Nitrogen fluoride",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="unspecified",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(nf3_hit)
        self.assertEqual(nf3_hit["cand"]["id"], char_nf3["id"])

        # 5. Carbon black -> NEVER Methane!
        cb_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Carbon black",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="unspecified",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNone(cb_hit)

        # 6. Scientific guardrails: N2 (7727-37-9) -> dinitrogen (CF=0), NOT organic bound;
        #    Nitrogen, organic bound -> Nitrogen, organic bound, NOT dinitrogen;
        #    Chromium VI (18540-29-9) -> intact!
        n2_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Nitrogen",
            bafu_fp=bafu_p3.FP_MASS,
            cas="7727-37-9",
            src_dir="output",
            src_cat="emissions to water",
            src_sub="river",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(n2_hit)
        self.assertEqual(n2_hit["cand"]["id"], dinitrogen["id"])

        org_n_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Nitrogen, organic bound",
            bafu_fp=bafu_p3.FP_MASS,
            cas="7727-37-9",
            src_dir="output",
            src_cat="emissions to water",
            src_sub="river",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(org_n_hit)
        self.assertEqual(org_n_hit["cand"]["id"], org_bound_n["id"])

        cr_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Chromium VI",
            bafu_fp=bafu_p3.FP_MASS,
            cas="18540-29-9",
            src_dir="output",
            src_cat="emissions to water",
            src_sub="river",
            src_unit="kg",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(cr_hit)
        self.assertEqual(cr_hit["cand"]["cas"], "18540-29-9")

        # 7. C-10: Transformation, to agriculture -> target_exchange_direction == "Output"
        land_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Transformation, to agriculture",
            bafu_fp=bafu_p3.FP_AREA,
            cas="",
            src_dir="input",
            src_cat="resources",
            src_sub="land",
            src_unit="m2",
            pub_by_name_comp=pub_by_name_comp,
            pub_by_cas_comp=pub_by_cas_comp,
            pub_by_syn_comp=pub_by_syn_comp,
            char_platform_pairs=char_pairs,
        )
        self.assertIsNotNone(land_hit)
        self.assertEqual(land_hit["target_exchange_direction"], "Output")


class C10AndC11UslciResolverAndMaterializerTests(unittest.TestCase):
    """C-10 & C-11: USLCI water/uranium/CO2/land-use/BA-prefix fixes plus C-03/C-06 preservation."""

    def _build_min_pub_catalog(self) -> tuple[dict, dict, dict, dict]:
        entries = [
            {
                "id": "419682fe-60fb-4b43-be89-bf2824b51104",
                "version": "00.00.002",
                "base_name": "water",
                "norm_name": "water",
                "cas": "7732-18-5",
                "med": "resource",
                "sub": "water",
                "dim": "Volume",
                "orig": "unqualified",
                "lcia_hits": 1,
                "cls_str": "Resources / Resources from water",
                "clean_synonyms": [],
            },
            {
                "id": "a3876d9b-a3e8-4680-861a-4e08642f1392",
                "version": "01.00.008",
                "base_name": "Water",
                "norm_name": "water",
                "cas": "7732-18-5",
                "med": "water",
                "sub": "unspecified",
                "dim": "Volume",
                "orig": "unqualified",
                "lcia_hits": 1,
                "cls_str": "Emissions / Emissions to water / Emissions to water, unspecified",
                "clean_synonyms": [],
            },
            {
                "id": "37295016-4d20-4bbc-8bf8-b344933d8980",
                "version": "01.00.004",
                "base_name": "Water, salt, sole",
                "norm_name": "water, salt, sole",
                "cas": "7732-18-5",
                "med": "resource",
                "sub": "water",
                "dim": "Volume",
                "orig": "unqualified",
                "lcia_hits": 0,
                "cls_str": "Resources / Resources from water",
                "clean_synonyms": [],
            },
            {
                "id": "631ecf13-0e51-4e35-8235-c6f80c60d72c",
                "version": "02.00.004",
                "base_name": "Water",
                "norm_name": "water",
                "cas": "7732-18-5",
                "med": "water",
                "sub": "sea",
                "dim": "Volume",
                "orig": "unqualified",
                "lcia_hits": 0,
                "cls_str": "Emissions / Emissions to water / Emissions to sea water",
                "clean_synonyms": [],
            },
            {
                "id": "d73aff1b-0b31-434f-8e44-87a08c93e13f",
                "version": "01.00.004",
                "base_name": "Water, in air",
                "norm_name": "water, in air",
                "cas": "",
                "med": "resource",
                "sub": "air",
                "dim": "Volume",
                "orig": "unqualified",
                "lcia_hits": 0,
                "cls_str": "Resources / Resources from air",
                "clean_synonyms": [],
            },
            {
                "id": "3e4d2966-6556-11dd-ad8b-0800200c9a66",
                "version": "03.00.004",
                "base_name": "uranium",
                "norm_name": "uranium",
                "cas": "7440-61-1",
                "med": "resource",
                "sub": "ground",
                "dim": "Energy",
                "orig": "unqualified",
                "lcia_hits": 1,
                "cls_str": "Resources / Resources from ground",
                "clean_synonyms": [],
            },
            {
                "id": "da174fac-e567-42d3-99b5-a688913dc88e",
                "version": "03.01.004",
                "base_name": "carbon dioxide (biogenic)",
                "norm_name": "carbon dioxide (biogenic)",
                "cas": "124-38-9",
                "med": "resource",
                "sub": "air",
                "dim": "Mass",
                "orig": "biogenic",
                "lcia_hits": 2,
                "cls_str": "Resources / Resources from air",
                "clean_synonyms": [],
            },
            {
                "id": "e99843b7-e598-447a-ab73-d01f179f0f8c",
                "version": "01.00.002",
                "base_name": "carbon dioxide (fossil)",
                "norm_name": "carbon dioxide (fossil)",
                "cas": "124-38-9",
                "med": "resource",
                "sub": "air",
                "dim": "Mass",
                "orig": "fossil",
                "lcia_hits": 2,
                "cls_str": "Resources / Resources from air",
                "clean_synonyms": [],
            },
            {
                "id": "eb84226d-129f-49d8-8d69-cc484b7a6cbf",
                "version": "03.00.004",
                "base_name": "industrial area",
                "norm_name": "industrial area",
                "cas": "",
                "med": "resource",
                "sub": "land",
                "dim": "Area*time",
                "orig": "unqualified",
                "lcia_hits": 1,
                "cls_str": "Land use / Land occupation",
                "clean_synonyms": [],
            },
            {
                "id": "28e5f69f-0000-0000-0000-000000000001",
                "version": "03.00.004",
                "base_name": "to agriculture",
                "norm_name": "to agriculture",
                "cas": "",
                "med": "resource",
                "sub": "land",
                "dim": "Area",
                "orig": "unqualified",
                "lcia_hits": 1,
                "cls_str": "Land use / Land transformation",
                "clean_synonyms": [],
            },
        ]
        pub_by_id = {e["id"]: e for e in entries}
        pub_by_cas_med: dict = {}
        pub_by_name_med: dict = {}
        pub_by_med_dim: dict = {}
        for e in entries:
            e["norm_name"] = uslci_b4.norm_text(e["base_name"])
            if e["cas"]:
                pub_by_cas_med.setdefault((e["cas"], e["med"]), []).append(e)
            pub_by_name_med.setdefault((e["norm_name"], e["med"]), []).append(e)
            pub_by_med_dim.setdefault((e["med"], e["dim"]), []).append(e)
        return pub_by_id, pub_by_cas_med, pub_by_name_med, pub_by_med_dim

    def test_c11_1_saline_reclaimed_atmospheric_water_never_hit_freshwater(self) -> None:
        pub_by_id, pub_by_cas_med, pub_by_name_med, pub_by_med_dim = self._build_min_pub_catalog()
        # Saline resource -> salt water (NOT freshwater 419682fe)
        dec_sal, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="67297f72-0000-0000-0000-000000000001",
            src_name="Water, saline",
            src_cat="Elementary flows/resource/water",
            src_cas="7732-18-5",
            src_dim="Mass",
            freq=389,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec_sal)
        self.assertEqual(dec_sal["canonical_id"], "37295016-4d20-4bbc-8bf8-b344933d8980")

        # Reclaimed water emission -> NOT freshwater a3876d9b (stays unmapped)
        dec_rec, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="4c3207a0-0000-0000-0000-000000000001",
            src_name="Water, reclaimed",
            src_cat="Elementary flows/emission/non-FEDEFL/water",
            src_cas="7732-18-5",
            src_dim="Mass",
            freq=22,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNone(dec_rec)

        # Atmospheric resource/air water -> Water, in air d73aff1b (NOT freshwater 419682fe)
        dec_air, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="255001a2-0000-0000-0000-000000000001",
            src_name="Water",
            src_cat="Elementary flows/resource/air",
            src_cas="7732-18-5",
            src_dim="Mass",
            freq=1,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec_air)
        self.assertEqual(dec_air["canonical_id"], "d73aff1b-0b31-434f-8e44-87a08c93e13f")

    def test_c11_2_uranium_mass_to_energy_560000_mj_per_kg(self) -> None:
        pub_by_id, pub_by_cas_med, pub_by_name_med, pub_by_med_dim = self._build_min_pub_catalog()
        dec, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="94f485ec-0000-0000-0000-000000000001",
            src_name="Uranium",
            src_cat="Elementary flows/resource/ground/subterranean",
            src_cas="7440-61-1",
            src_dim="Mass",
            freq=33,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec)
        self.assertEqual(dec["canonical_id"], "3e4d2966-6556-11dd-ad8b-0800200c9a66")
        self.assertEqual(dec["unit_multiplier"], 560000.0)

    def test_c11_3_co2_uptake_biogenic_and_pla_input_rewire_and_c06_negative_preserved(self) -> None:
        pub_by_id, pub_by_cas_med, pub_by_name_med, pub_by_med_dim = self._build_min_pub_catalog()
        dec, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="58b5cd90-0000-0000-0000-000000000001",
            src_name="Carbon dioxide",
            src_cat="Elementary flows/resource/air",
            src_cas="124-38-9",
            src_dim="Mass",
            freq=69,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec)
        self.assertEqual(dec["canonical_id"], "da174fac-e567-42d3-99b5-a688913dc88e")

        # PLA e281027f Input 1.833 kg CO2 must reroute to da174fac@03.01.004 instead of fossil 08a91e70-...-923d
        pla_ex = _make_exchange("10", "b6f010fb-0000-0000-0000-000000000001", "Input", "1.833", short_desc="Carbon dioxide")
        stats: Counter[str] = Counter()
        rewired = uslci_b3.apply_elementary_exchange_rewire(
            pla_ex,
            orig_fid="b6f010fb-0000-0000-0000-000000000001",
            src_flow={"name": "Carbon dioxide", "category": "Elementary flows/emission/air"},
            ef_dec={"canonical_id": "08a91e70-3ddc-11dd-923d-0050c2490048", "canonical_version": "03.00.004", "canonical_name": "carbon dioxide (fossil)"},
            pub_ef_desc={},
            rewire_stats=stats,
        )
        self.assertTrue(rewired)
        self.assertEqual(pla_ex["referenceToFlowDataSet"]["@refObjectId"], "da174fac-e567-42d3-99b5-a688913dc88e")
        self.assertEqual(pla_ex["referenceToFlowDataSet"]["@version"], "03.01.004")

        # Post-C-06 negative elementary Output emission preserves sign and scaling cleanly
        neg_em = _make_exchange("11", "94f485ec-0000-0000-0000-000000000001", "Output", "-0.25", short_desc="Carbon dioxide")
        uslci_b3.apply_elementary_exchange_rewire(
            neg_em,
            orig_fid="94f485ec-0000-0000-0000-000000000001",
            src_flow={"name": "Carbon dioxide", "category": "Elementary flows/emission/air"},
            ef_dec={"canonical_id": "08a91e70-3ddc-11dd-923d-0050c2490048", "canonical_version": "03.00.004", "canonical_name": "carbon dioxide (fossil)", "unit_multiplier": 1.0},
            pub_ef_desc={},
            rewire_stats=stats,
        )
        self.assertEqual(neg_em["exchangeDirection"], "Output")
        self.assertEqual(float(neg_em["meanAmount"]), -0.25)

    def test_c11_4_and_c10_land_occupation_and_transformation_to_flip_output(self) -> None:
        pub_by_id, pub_by_cas_med, pub_by_name_med, pub_by_med_dim = self._build_min_pub_catalog()
        # Private USLCI FEDEFL Land use -> canonical EF 3.1 industrial area
        dec_occ, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="4b92c75e-0000-0000-0000-000000000001",
            src_name="Land use",
            src_cat="Elementary flows/resource/ground/human-dominated/industrial",
            src_cas="",
            src_dim="Area*time",
            freq=229,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec_occ)
        self.assertEqual(dec_occ["canonical_id"], "eb84226d-129f-49d8-8d69-cc484b7a6cbf")

        # Transformation, to agriculture -> target_exchange_direction == Output, and b3 + b5 flip Input -> Output
        dec_to, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="28e5f69f-0000-0000-0000-000000000001",
            src_name="Transformation, to agriculture",
            src_cat="Ecosystem Services",
            src_cas="",
            src_dim="Area",
            freq=20,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec_to)
        self.assertEqual(dec_to["target_exchange_direction"], "Output")

        ex_b3 = _make_exchange("5", "28e5f69f-0000-0000-0000-000000000001", "Input", "12.5", short_desc="Transformation, to agriculture")
        stats: Counter[str] = Counter()
        uslci_b3.apply_elementary_exchange_rewire(
            ex_b3,
            orig_fid="28e5f69f-0000-0000-0000-000000000001",
            src_flow={"name": "Transformation, to agriculture", "category": "Ecosystem Services"},
            ef_dec=dec_to,
            pub_ef_desc={},
            rewire_stats=stats,
        )
        self.assertEqual(ex_b3["exchangeDirection"], "Output")

        # b5 collision patcher also flips colliding `to ...` flows from Input -> Output
        ex_b5 = _make_exchange("6", "fae48449-0000-0000-0000-000000000001", "Input", "4.0", short_desc="Transformation, to forest")
        uslci_b5.rewrite_colliding_exchange_inplace(
            ex_b5,
            {
                "version": "03.00.004",
                "ftype": "Elementary flow",
                "shortDescription": [{"@xml:lang": "en", "#text": "to forest"}],
            },
        )
        self.assertEqual(ex_b5["exchangeDirection"], "Output")

    def test_c11_5_replaces_leaked_azps_miso_ba_prefixes_and_preserves_c03_avoided_product(self) -> None:
        # C-11(5): Replace bare/prefixed stale balancing-area tokens with provider's actual BA
        self.assertEqual(
            uslci_b3.build_provider_mix_and_location("AZPS", provider_suffix="Power plant [ERCO]", provider_loc_code="ERCO"),
            "ERCO, provider: Power plant [ERCO]",
        )
        self.assertEqual(
            uslci_b3.build_provider_mix_and_location("MISO; at plant", provider_suffix="Grid [PJM]", provider_loc_code="PJM"),
            "PJM; at plant, provider: Grid [PJM]",
        )
        self.assertEqual(
            uslci_b3.build_provider_mix_and_location("production mix", provider_suffix="Plant [US]", provider_loc_code="US"),
            "production mix, provider: Plant [US]",
        )

        # C-03 preservation: post-C-03 negative avoided product stays negative & canonical Input
        stats: Counter[str] = Counter()
        ex_post_c03 = _make_exchange("7", "99999999-0000-0000-0000-000000000001", "Input", "-0.75")
        is_av = uslci_b3.normalize_or_preserve_avoided_product_exchange(
            ex_post_c03,
            sex={"isAvoidedProduct": True},
            flow_type="PRODUCT_FLOW",
            rewire_stats=stats,
        )
        self.assertTrue(is_av)
        self.assertEqual(ex_post_c03["exchangeDirection"], "Input")
        self.assertEqual(float(ex_post_c03["meanAmount"]), -0.75)
        self.assertEqual(stats["avoided_product_preserved"], 1)

        # Pre-C-03 legacy positive avoided product normalized to negative Input
        ex_legacy = _make_exchange("8", "99999999-0000-0000-0000-000000000001", "Output", "0.75")
        is_av2 = uslci_b3.normalize_or_preserve_avoided_product_exchange(
            ex_legacy,
            sex={"isAvoidedProduct": True},
            flow_type="PRODUCT_FLOW",
            rewire_stats=stats,
        )
        self.assertTrue(is_av2)
        self.assertEqual(ex_legacy["exchangeDirection"], "Input")
        self.assertEqual(float(ex_legacy["meanAmount"]), -0.75)
        self.assertEqual(stats["avoided_product_legacy_normalized"], 1)


class C12ReleaseQaRedlineTests(unittest.TestCase):
    """C-12: All 5 mechanical release QA redlines + Rust worker solver parity & offline/Stage-C gates."""

    def test_dual_direction_ef_and_negative_technosphere_audits(self) -> None:
        co2_id = "08a91e70-3ddc-11dd-923d-0050c2490048"
        prod_id = "11111111-0000-0000-0000-000000000009"
        qref_id = "22222222-0000-0000-0000-000000000009"
        flow_types = {co2_id: "Elementary flow", prod_id: "Product flow", qref_id: "Product flow"}

        p1 = _make_tidas_process_doc(
            "p1",
            qref_iid="1",
            exchanges=[
                _make_exchange("1", qref_id, "Output", "1.0"),
                _make_exchange("2", co2_id, "Output", "2.5", version="03.00.004"),
                _make_exchange("3", prod_id, "Input", "-0.4"),  # legitimate avoided-product credit
            ],
        )
        p2 = _make_tidas_process_doc(
            "p2",
            qref_iid="1",
            exchanges=[
                _make_exchange("1", qref_id, "Output", "1.0"),
                _make_exchange("2", co2_id, "Input", "1.833", version="03.00.004"),  # dual-direction conflict!
            ],
        )

        # Clean single-process check passes worker C-01/C-02 compatibility (with avoided burden allowed)
        clean_res = uslci_b4_verify.run_offline_qa_redlines(
            [{"id": "p1", "version": "01.00.000", "doc": p1}],
            flow_types_by_id=flow_types,
            characterized_flow_ids={co2_id},
            allow_avoided_burden=True,
        )
        self.assertEqual(clean_res["status"], "PASS")
        self.assertEqual(clean_res["worker_aligned_compatibility"]["negative_technosphere_exchanges"]["net_negative_avoided_channel_count"], 1)

        # Adding p2 triggers FAIL on dual-direction EF
        dual_res = verify.audit_dual_direction_elementary_flows(
            [p1, p2], flow_types_by_id=flow_types, characterized_flow_ids={co2_id}
        )
        self.assertEqual(dual_res["status"], "FAIL")
        self.assertEqual(dual_res["dual_direction_flow_count"], 1)
        self.assertEqual(dual_res["characterized_dual_direction_count"], 1)

        # Negative QRef fails closed
        p_bad_qref = _make_tidas_process_doc(
            "p3", qref_iid="1", exchanges=[_make_exchange("1", qref_id, "Output", "-1.0")]
        )
        neg_res = verify.audit_negative_technosphere_exchanges([p_bad_qref], flow_types_by_id=flow_types)
        self.assertEqual(neg_res["status"], "FAIL")
        self.assertEqual(neg_res["negative_qref_count"], 1)

    def test_zero_benchmark_unit_mismatch_and_fail_closed_10pct_deviation_gate(self) -> None:
        records = [
            {
                "process_id": "e19204bc-0000-0000-0000-000000000001",
                "process_name": "Zero benchmark spike",
                "benchmark_value": 0.0,
                "calculated_value": 9.5,
                "benchmark_unit": "kg",
                "calculated_unit": "kg",
            },
            {
                "process_id": "67a9453e-0000-0000-0000-000000000001",
                "process_name": "Year vs hour unit mismatch",
                "benchmark_value": 100.0,
                "calculated_value": 101.0,
                "benchmark_unit": "y",
                "calculated_unit": "hr",
            },
            {
                "process_id": "a176e34a-0000-0000-0000-000000000001",
                "process_name": "Large deviation outlier",
                "benchmark_value": 10.0,
                "calculated_value": 32.5,
                "benchmark_unit": "kg",
                "calculated_unit": "kg",
            },
        ]
        zero_unit = verify.audit_zero_benchmark_and_unit_mismatch(records)
        self.assertEqual(zero_unit["status"], "FAIL")
        self.assertEqual(zero_unit["zero_benchmark_spike_count"], 1)
        self.assertEqual(zero_unit["same_value_unit_mismatch_count"], 1)

        # Blanket/empty waivers MUST be rejected by fail-closed >10% gate!
        dev_blanket = verify.evaluate_benchmark_deviation_gate(
            records,
            threshold_pct=10.0,
            attributions={"a176e34a-0000-0000-0000-000000000001": {"root_cause_category": "waived", "evidence": "ok"}},
        )
        self.assertEqual(dev_blanket["status"], "FAIL")
        self.assertEqual(dev_blanket["unattributed_count"], 1)

        # Explicit evidence-backed attribution passes
        dev_explicit = verify.evaluate_benchmark_deviation_gate(
            records,
            threshold_pct=10.0,
            attributions={
                "a176e34a-0000-0000-0000-000000000001": {
                    "root_cause_category": "EF31_vs_IPCC_CH4_biogenic_diff",
                    "evidence": "Verified MSW landfill biogenic CH4 CF difference in Stage C ledger.",
                }
            },
        )
        self.assertEqual(dev_explicit["status"], "PASS")
        self.assertEqual(dev_explicit["attributed_count"], 1)

    def test_stale_multiversion_st100_and_worker_solver_parity_and_stage_c_bundle(self) -> None:
        stale = verify.audit_stale_multiversion_st100(
            [
                {"id": "aaaa", "version": "03.00.000", "state_code": 100},
                {"id": "aaaa", "version": "03.00.004", "state_code": 100},
                {"id": "bbbb", "version": "01.00.000", "state_code": 100},
                {"id": "bbbb", "version": "00.00.001", "state_code": 0},  # non-100 ignored
            ],
            table_name="flows",
        )
        self.assertEqual(stale["status"], "FAIL")
        self.assertEqual(stale["multiversion_id_count"], 1)
        self.assertEqual(stale["stale_version_row_count"], 1)
        sql = verify.build_stale_multiversion_st100_sql("processes")
        self.assertIn("FROM public.processes", sql)
        self.assertIn("HAVING count(*) > 1", sql)

        # Worker parity PASS vs FAIL vs SKIPPED
        self.assertEqual(
            verify.compare_solver_parity({"p1": 10.0}, {"p1": 10.0005}, rel_tol=1e-4)["status"],
            "PASS",
        )
        self.assertEqual(
            verify.compare_solver_parity({"p1": 10.0}, {"p1": 10.5}, rel_tol=1e-4)["status"],
            "FAIL",
        )
        self.assertEqual(
            verify.compare_solver_parity({"p1": 10.0}, None, require_worker_scores=True)["status"],
            "FAIL",
        )

        # Stage C bundled redline helper passes when all 5 redlines & parity are clean
        bundle = uslci_c1.evaluate_stage_c_qa_redlines(
            process_rows=[{"id": "p1", "version": "01.00.000", "state_code": 0, "doc": _make_tidas_process_doc("p1", qref_iid="1", exchanges=[_make_exchange("1", "f1", "Output", "1.0")])}],
            flow_types_by_id={"f1": "Product flow"},
            characterized_flow_ids=set(),
            benchmark_records=[{"process_id": "p1", "benchmark_value": 10.0, "calculated_value": 10.2, "benchmark_unit": "kg", "calculated_unit": "kg"}],
            python_scores={"p1": 10.2},
            st100_tables={"flows": [{"id": "f1", "version": "01.00.000", "state_code": 100}]},
            worker_scores={"p1": 10.2001},
            require_worker_parity=True,
        )
        self.assertEqual(bundle["status"], "PASS")

    def test_stage_c_directional_gwp_cf_lookup_and_edge_cases(self) -> None:
        lcia_rows = [
            {
                "id": "6209b35f-9447-40b5-b68c-a1099e3674a0",
                "json_ordered": {
                    "LCIAMethodDataSet": {
                        "LCIAMethodInformation": {
                            "dataSetInformation": {
                                "common:name": [{"@xml:lang": "en", "#text": "Climate change"}]
                            }
                        },
                        "characterisationFactors": {
                            "factor": [
                                {
                                    "referenceToFlowDataSet": {"@refObjectId": "aaaa0000-0000-0000-0000-000000000001"},
                                    "exchangeDirection": "Output",
                                    "meanValue": "29.8",
                                },
                                {
                                    "referenceToFlowDataSet": {"@refObjectId": "bbbb0000-0000-0000-0000-000000000002"},
                                    "exchangeDirection": "Input",
                                    "meanValue": "-1.0",
                                },
                            ]
                        },
                    }
                },
            }
        ]
        by_dir, _, _ = uslci_c1.extract_ef31_gwp_cfs_directional(lcia_rows)
        self.assertEqual(by_dir[("aaaa0000-0000-0000-0000-000000000001", "output")], 29.8)
        self.assertNotIn(("aaaa0000-0000-0000-0000-000000000001", "input"), by_dir)
        self.assertEqual(by_dir[("bbbb0000-0000-0000-0000-000000000002", "input")], -1.0)

        # Boundary / empty inputs on C-12 QA redlines and synonym parser
        self.assertEqual(ef_guards.parse_clean_synonyms(""), [])
        self.assertEqual(ef_guards.parse_clean_synonyms(None), [])
        self.assertEqual(verify.audit_zero_benchmark_and_unit_mismatch([])["status"], "PASS")
        self.assertEqual(verify.evaluate_benchmark_deviation_gate([], threshold_pct=10.0)["status"], "PASS")
        with self.assertRaises(ValueError):
            verify.evaluate_benchmark_deviation_gate([], threshold_pct=-1.0)

    def test_all_eight_bafu_empty_cas_fluorinated_gas_rules_and_wrong_cas_79_00_5_blocked(self) -> None:
        air_comp = "emissions / emissions to air / emissions to air, unspecified"
        candidates = [
            ("hfc-152a", "Ethane, 1,1-difluoro-, HFC-152a", "HFC-152a", "75-37-6"),
            ("hcfc-140", "Ethane, 1,1,1-trichloro-, HCFC-140", "HCFC-140", "71-55-6"),
            ("nf3", "Nitrogen fluoride", "nitrogen trifluoride", "7783-54-2"),
            ("hfc-143", "Ethane, 1,1,2-trifluoro-, HFC-143", "HFC-143", "430-66-0"),
            ("hcfc-124", "Ethane, 2-chloro-1,1,1,2-tetrafluoro-, HCFC-124", "HCFC-124", "2837-89-0"),
            ("cfc-113", "Ethane, 1,1,2-trichloro-1,2,2-trifluoro-, CFC-113", "1,1,2-trichlorotrifluoroethane", "76-13-1"),
            ("cfc-114", "Ethane, 1,2-dichloro-1,1,2,2-tetrafluoro-, CFC-114", "CFC-114", "76-14-2"),
            ("hfc-245fa", "Propane, 1,1,1,3,3-pentafluoro-, HFC-245fa", "1,1,1,3,3-pentafluoropropane", "460-73-1"),
        ]
        pub_by_name_comp: dict = {}
        pub_by_cas_comp: dict = {}
        char_pairs: set[tuple[str, str]] = set()
        # Add wrong-CAS 79-00-5 1,1,1-TCE trap to verify HCFC-140 blocks it!
        wrong_tce = {
            "id": "dead0000-0000-0000-0000-000000000079",
            "version": "03.00.004",
            "en": "1,1,1-trichloroethane",
            "cas": "79-00-5",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        pub_by_name_comp.setdefault(("1,1,1-trichloroethane", air_comp), []).append(wrong_tce)
        pub_by_cas_comp.setdefault(("79-00-5", air_comp), []).append(wrong_tce)
        char_pairs.add((wrong_tce["id"], "OUTPUT"))

        for idx, (rule_key, src_name, pub_name, cas) in enumerate(candidates, start=1):
            cid = f"f0000000-0000-0000-0000-00000000000{idx}"
            entry = {
                "id": cid,
                "version": "03.00.004",
                "en": pub_name,
                "cas": cas,
                "comp": air_comp,
                "fp_id": bafu_p3.FP_MASS,
                "ref_unit": "kg",
                "is_nonreg_default": True,
                "is_ef31_char": True,
                "is_platform_char": True,
            }
            pub_by_name_comp.setdefault((bafu_p3.norm_name(pub_name), air_comp), []).append(entry)
            pub_by_cas_comp.setdefault((cas, air_comp), []).append(entry)
            char_pairs.add((cid, "OUTPUT"))

        for idx, (rule_key, src_name, pub_name, cas) in enumerate(candidates, start=1):
            hit = bafu_p3.match_bafu_elementary_flow(
                bafu_en=src_name,
                bafu_fp=bafu_p3.FP_MASS,
                cas="",
                src_dir="output",
                src_cat="emissions to air",
                src_sub="unspecified",
                src_unit="kg",
                pub_by_name_comp=pub_by_name_comp,
                pub_by_cas_comp=pub_by_cas_comp,
                pub_by_syn_comp={},
                char_platform_pairs=char_pairs,
            )
            self.assertIsNotNone(hit, f"Expected CF-gated match for {rule_key}")
            self.assertEqual(hit["cand"]["cas"], cas, f"Wrong CAS for {rule_key}")
            self.assertEqual(hit["tier_name"], f"T4_tier1_fluoro_cf_gated:{rule_key}")
            self.assertNotEqual(hit["cand"]["cas"], "79-00-5")


class C07ToC12FollowUpRegressionTests(unittest.TestCase):
    """Adversarial regression tests for the 7 follow-up defects tracked in tiangong-lca/foundry#366."""

    def test_methane_resource_from_air_never_mapped_to_biogenic_co2(self) -> None:
        da174fac = {
            "id": "da174fac-e567-42d3-99b5-a688913dc88e",
            "version": "03.01.004",
            "base_name": "carbon dioxide (biogenic)",
            "norm_name": "carbon dioxide biogenic",
            "cas": "124-38-9",
            "med": "resource",
            "sub": "air",
            "dim": "Mass",
            "orig": "biogenic",
            "lcia_hits": 2,
            "cls_str": "Resources / Resources from air",
            "clean_synonyms": [],
        }
        pub_by_id = {da174fac["id"]: da174fac}
        pub_by_cas_med = {("124-38-9", "resource"): [da174fac]}
        pub_by_name_med = {("carbon dioxide biogenic", "resource"): [da174fac]}
        pub_by_med_dim = {("resource", "Mass"): [da174fac]}

        # Real USLCI Methane resource/air flows (8368dead, dd72517b) MUST NOT route to CO2 (biogenic) da174fac!
        for fid, cat in [
            ("8368dead-0000-0000-0000-000000000001", "Elementary flows/resource/air"),
            ("dd72517b-0000-0000-0000-000000000001", "Elementary flows/resource/air/subterranean"),
        ]:
            dec, _, _ = uslci_b4.resolve_single_uslci_ef(
                fid=fid,
                src_name="Methane",
                src_cat=cat,
                src_cas="74-82-8",
                src_dim="Mass",
                freq=41,
                pub_by_id=pub_by_id,
                pub_by_cas_med=pub_by_cas_med,
                pub_by_name_med=pub_by_name_med,
                pub_by_med_dim=pub_by_med_dim,
            )
            self.assertIsNone(dec, f"Methane in {cat} must never map to biogenic CO2")

        # Carbon dioxide resource/air STILL maps to da174fac cleanly
        dec_co2, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="58b5cd90-0000-0000-0000-000000000001",
            src_name="Carbon dioxide",
            src_cat="Elementary flows/resource/air",
            src_cas="124-38-9",
            src_dim="Mass",
            freq=69,
            pub_by_id=pub_by_id,
            pub_by_cas_med=pub_by_cas_med,
            pub_by_name_med=pub_by_name_med,
            pub_by_med_dim=pub_by_med_dim,
        )
        self.assertIsNotNone(dec_co2)
        self.assertEqual(dec_co2["canonical_id"], da174fac["id"])

    def test_post_c06_pla_co2_uptake_and_post_c03_avoided_product_no_double_negation(self) -> None:
        # 1) Build raw TIDAS doc mimicking post-C-06 & post-C-03 tidas-toolkit output with common:other.tidasimport:sourceTrace
        pla_ex_post_c06 = _make_exchange("94", "b6f010fb-0000-0000-0000-000000000001", "Output", "-1.833", short_desc="Carbon dioxide")
        pla_ex_post_c06["minimumAmount"] = "-2.0"
        pla_ex_post_c06["maximumAmount"] = "-1.5"
        pla_ex_post_c06["common:other"] = {
            "tidasimport:sourceTrace": {
                "payload": {
                    "exchangeMetadata": {
                        "elementaryDirectionNormalization": {
                            "sourceDirection": "Input",
                            "canonicalDirection": "Output",
                            "elementaryRootCategoryId": "1",
                            "amountNegated": True,
                        },
                        "sourceIsInput": True,
                        "sourceAmount": "1.833",
                    }
                }
            }
        }
        avoided_neg_src_post_c03 = _make_exchange("10", "55555555-0000-0000-0000-000000000010", "Input", "247.452", short_desc="Steel from combustion to recycling")
        avoided_neg_src_post_c03["common:other"] = {
            "tidasimport:sourceTrace": {
                "payload": {
                    "exchangeMetadata": {
                        "isAvoidedProduct": True,
                        "avoidedProductApplied": True,
                        "sourceIsInput": True,
                        "sourceAmount": "-247.452",
                        "avoidedProductNormalization": {
                            "sourceDirection": "Input",
                            "canonicalDirection": "Input",
                            "flowType": "Product flow",
                            "amountNegated": True,
                        },
                    }
                }
            }
        }
        raw_doc = _make_tidas_process_doc("e281027f", qref_iid="1", exchanges=[pla_ex_post_c06, avoided_neg_src_post_c03])
        flags = uslci_b3.extract_exchange_trace_flags(raw_doc)
        self.assertTrue(flags["94"]["elementary_direction_normalized"])
        self.assertTrue(flags["10"]["avoided_product_applied"])
        self.assertTrue(flags["10"]["is_avoided_product"])

        # Post-C-06 PLA Output -1.833 MUST reroute to da174fac@03.01.004 Input +1.833 (and un-negate min/max!)
        stats: Counter[str] = Counter()
        rewired = uslci_b3.apply_elementary_exchange_rewire(
            pla_ex_post_c06,
            orig_fid="b6f010fb-0000-0000-0000-000000000001",
            src_flow={"name": "Carbon dioxide", "category": "Elementary flows/emission/air"},
            ef_dec={"canonical_id": "08a91e70-3ddc-11dd-923d-0050c2490048", "canonical_version": "03.00.004", "canonical_name": "carbon dioxide (fossil)"},
            pub_ef_desc={},
            rewire_stats=stats,
            sex={"isInput": True, "amount": 1.833},
            elem_dir_normalized=flags["94"]["elementary_direction_normalized"],
        )
        self.assertTrue(rewired)
        self.assertEqual(pla_ex_post_c06["referenceToFlowDataSet"]["@refObjectId"], "da174fac-e567-42d3-99b5-a688913dc88e")
        self.assertEqual(pla_ex_post_c06["exchangeDirection"], "Input")
        self.assertAlmostEqual(float(pla_ex_post_c06["meanAmount"]), 1.833, places=6)
        self.assertAlmostEqual(float(pla_ex_post_c06["minimumAmount"]), 1.5, places=6)
        self.assertAlmostEqual(float(pla_ex_post_c06["maximumAmount"]), 2.0, places=6)

        # Genuine negative fossil CO2 Output (NOT normalized from Input) MUST remain Output -1.5 on fossil CO2
        ccs_ex = _make_exchange("95", "b6f010fb-0000-0000-0000-000000000001", "Output", "-1.5", short_desc="Carbon dioxide")
        uslci_b3.apply_elementary_exchange_rewire(
            ccs_ex,
            orig_fid="b6f010fb-0000-0000-0000-000000000001",
            src_flow={"name": "Carbon dioxide", "category": "Elementary flows/emission/air"},
            ef_dec={"canonical_id": "08a91e70-3ddc-11dd-923d-0050c2490048", "canonical_version": "03.00.004", "canonical_name": "carbon dioxide (fossil)"},
            pub_ef_desc={},
            rewire_stats=stats,
            sex={"isInput": False, "amount": -1.5},
            elem_dir_normalized=False,
        )
        self.assertEqual(ccs_ex["referenceToFlowDataSet"]["@refObjectId"], "08a91e70-3ddc-11dd-923d-0050c2490048")
        self.assertEqual(ccs_ex["exchangeDirection"], "Output")
        self.assertAlmostEqual(float(ccs_ex["meanAmount"]), -1.5, places=6)

        # Post-C-03 28277fb5 iid=10 (Input +247.452) MUST NOT be double-negated back to -247.452!
        is_av = uslci_b3.normalize_or_preserve_avoided_product_exchange(
            avoided_neg_src_post_c03,
            sex={"isAvoidedProduct": True, "amount": -0.27277},
            flow_type="PRODUCT_FLOW",
            rewire_stats=stats,
            avoided_applied=flags["10"]["avoided_product_applied"],
            is_avoided_meta=flags["10"]["is_avoided_product"],
        )
        self.assertTrue(is_av)
        self.assertEqual(avoided_neg_src_post_c03["exchangeDirection"], "Input")
        self.assertAlmostEqual(float(avoided_neg_src_post_c03["meanAmount"]), 247.452, places=6)

        # Pre-C-03 legacy 28277fb5 iid=10 (Input -247.452, avoided_applied=False) MUST negate to +247.452!
        legacy_neg_avoided = _make_exchange("10", "55555555-0000-0000-0000-000000000010", "Input", "-247.452")
        uslci_b3.normalize_or_preserve_avoided_product_exchange(
            legacy_neg_avoided,
            sex={"isAvoidedProduct": True, "amount": -0.27277},
            flow_type="PRODUCT_FLOW",
            rewire_stats=stats,
            avoided_applied=False,
        )
        self.assertAlmostEqual(float(legacy_neg_avoided["meanAmount"]), 247.452, places=6)

        # C-07 co-product builder must also respect trace-flag isAvoidedProduct even with sparse/non-ordinal IIDs
        coprod_flow = "77777777-0000-0000-0000-000000000001"
        av_ex = _make_exchange("99", coprod_flow, "Output", "10.0")
        av_ex["common:other"] = {
            "tidasimport:sourceTrace": {"payload": {"exchangeMetadata": {"isAvoidedProduct": True}}}
        }
        real_ex = _make_exchange("100", coprod_flow, "Output", "2.0")
        parent = _make_tidas_process_doc("p-sparse", qref_iid="1", exchanges=[_make_exchange("1", "88888888-0000-0000-0000-000000000001", "Output", "1.0"), av_ex, real_ex])
        cp_doc = uslci_b3.build_coproduct_tidas_process(
            parent,
            coprod_proc_id="cp-sparse",
            coprod_flow_id=coprod_flow,
            coprod_flow_name="Co-prod",
            parent_src={"@id": "p-sparse", "name": "Sparse parent", "exchanges": []},
            coprod_flow_type="PRODUCT_FLOW",
        )
        self.assertEqual(cp_doc["processDataSet"]["processInformation"]["quantitativeReference"]["referenceToReferenceFlow"], "100")

    def test_uslci_common_resolve_workspace_root_and_c1_canonical_ref_unit_and_versioned_cf(self) -> None:
        ws_root = uslci_common.resolve_workspace_root()
        self.assertIsInstance(ws_root, Path)
        self.assertTrue(ws_root.is_dir())

        # Canonical openLCA ref unit resolves MWh display exchange to MJ reference unit (eliminating 32 false positives!)
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp)
            for sub in ("unit_groups", "flow_properties", "flows", "processes"):
                (src_dir / sub).mkdir()
            (src_dir / "unit_groups/ug1.json").write_text(
                json.dumps({"@id": "ug-energy", "units": [{"name": "MJ", "isRefUnit": True}, {"name": "MWh", "isRefUnit": False}]}),
                encoding="utf-8",
            )
            (src_dir / "flow_properties/fp1.json").write_text(
                json.dumps({"@id": "fp-energy", "unitGroup": {"@id": "ug-energy"}}),
                encoding="utf-8",
            )
            (src_dir / "flows/f1.json").write_text(
                json.dumps({"@id": "fl-elec", "flowProperties": [{"isRefFlowProperty": True, "flowProperty": {"@id": "fp-energy"}}]}),
                encoding="utf-8",
            )
            (src_dir / "processes/p1.json").write_text(
                json.dumps({"@id": "proc-elec", "exchanges": [{"isQuantitativeReference": True, "flow": {"@id": "fl-elec"}, "unit": {"name": "MWh"}}]}),
                encoding="utf-8",
            )
            resolved = uslci_c1._resolve_olca_canonical_ref_unit_by_process(src_dir)
            self.assertEqual(resolved.get("proc-elec"), "MJ")
            qa = verify.audit_zero_benchmark_and_unit_mismatch(
                [
                    {
                        "process_id": "proc-elec",
                        "benchmark_value": 0.273,
                        "calculated_value": 0.273,
                        "benchmark_unit": resolved["proc-elec"],
                        "calculated_unit": "MJ",
                    }
                ]
            )
            self.assertEqual(qa["status"], "PASS")
            self.assertEqual(qa["same_value_unit_mismatch_count"], 0)

        # Versioned directional CF lookup does not leak @03.00.004 CFs onto retired @03.00.000
        lcia_rows = [
            {
                "id": "6209b35f-9447-40b5-b68c-a1099e3674a0",
                "json_ordered": {
                    "LCIAMethodDataSet": {
                        "LCIAMethodInformation": {"dataSetInformation": {"common:name": [{"@xml:lang": "en", "#text": "Climate change"}]}},
                        "characterisationFactors": {
                            "factor": [
                                {
                                    "referenceToFlowDataSet": {"@refObjectId": "aaaa0000-0000-0000-0000-000000000001", "@version": "03.00.004"},
                                    "exchangeDirection": "Output",
                                    "meanValue": "1.0",
                                }
                            ]
                        },
                    }
                },
            }
        ]
        by_ver_dir, _, _, _ = uslci_c1.extract_ef31_gwp_cfs_versioned_directional(lcia_rows)
        self.assertEqual(by_ver_dir.get(("aaaa0000-0000-0000-0000-000000000001", "03.00.004", "output")), 1.0)
        self.assertIsNone(by_ver_dir.get(("aaaa0000-0000-0000-0000-000000000001", "03.00.000", "output")))

    def test_p3b_round2_enforces_p3_risk_family_and_legacy_elcd_and_ef16_blocks(self) -> None:
        unchar_uranium_alpha = {
            "id": "11111111-0000-0000-0000-000000000099",
            "version": "03.00.004",
            "en": "uranium alpha",
            "cas": "",
            "comp": "emissions / emissions to air / emissions to air, unspecified",
            "medium": "air",
            "ref_unit": "kBq",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        blocked_soil_dup = {
            "id": "7bd57a67-e05a-426a-9b97-16638d41fad9",
            "version": "01.00.004",
            "en": "silicon",
            "cas": "7440-21-3",
            "comp": "emissions / emissions to soil / emissions to non-agricultural soil",
            "medium": "soil",
            "ref_unit": "kg",
            "is_nonreg_default": False,
            "is_ef31_char": False,
            "is_platform_char": False,
        }
        self.assertIsNone(
            bafu_p3b.pick_round2_public_ef(
                [unchar_uranium_alpha],
                "air",
                ["emissions / emissions to air"],
                "kBq",
                "uranium alpha",
                "Output",
                src_name="Uranium alpha",
                src_cas="",
                src_comp="emissions to air / unspecified",
            )
        )
        self.assertIsNone(
            bafu_p3b.pick_round2_public_ef(
                [blocked_soil_dup],
                "soil",
                ["emissions / emissions to soil"],
                "kg",
                "silicon",
                "Output",
                src_name="Silicon",
                src_cas="7440-21-3",
                src_comp="soil / industrial",
            )
        )

    def test_water_quality_tightening_air_emission_restoration_and_complete_ef12_ef13_ef16_and_cas(self) -> None:
        # Non-water flows must return None (zero false positives)
        for nm, cat in [
            ("Iodine, 0.03% in water", "Resources / Resources from water"),
            ("water bodies", "Land use / Land occupation"),
            ("inland water bodies", "Land use / Land occupation"),
            ("non used primary energy from water power", "Elementary flows/emission/non-FEDEFL/water"),
            ("reaction mass of potassium didodecylphosphate and dipotassium dodecylphosphate and water", "Emissions / Emissions to water"),
            ("raffinates (petroleum), catalytic reformer ethylene glycol-water countercurrent exts.", "Emissions / Emissions to water"),
        ]:
            self.assertIsNone(ef_guards.classify_water_quality(nm, cat), f"False positive water quality for {nm!r}")

        self.assertEqual(ef_guards.classify_water_quality("water vapour", "Emissions / Emissions to air"), "air_emission")
        self.assertEqual(ef_guards.classify_water_quality("Water, fresh", "Elementary flows/emission/air/troposphere/low"), "air_emission")
        self.assertEqual(ef_guards.classify_water_quality("Water, salt, sole", "Resources / Resources from water"), "saline")

        # USLCI Water, fresh [emission/air] (Mass) restored via Tier 3b -> 0342f5e5 (Volume, 0.001 m3/kg)
        pub_air_water = {
            "id": "0342f5e5-b53e-4cec-9e67-fb197f24fff0",
            "version": "01.00.004",
            "base_name": "Water",
            "norm_name": "water",
            "cas": "7732-18-5",
            "med": "air",
            "sub": "unspecified",
            "dim": "Volume",
            "orig": "unqualified",
            "lcia_hits": 1,
            "cls_str": "Emissions / Emissions to air / Emissions to air, unspecified",
            "clean_synonyms": [],
        }
        dec_air_em, _, _ = uslci_b4.resolve_single_uslci_ef(
            fid="871bc071-0000-0000-0000-000000000001",
            src_name="Water, fresh",
            src_cat="Elementary flows/emission/air",
            src_cas="7732-18-5",
            src_dim="Mass",
            freq=15,
            pub_by_id={pub_air_water["id"]: pub_air_water},
            pub_by_cas_med={("7732-18-5", "air"): [pub_air_water]},
            pub_by_name_med={("water", "air"): [pub_air_water]},
            pub_by_med_dim={("air", "Volume"): [pub_air_water]},
        )
        self.assertIsNotNone(dec_air_em)
        self.assertEqual(dec_air_em["canonical_id"], pub_air_water["id"])
        self.assertAlmostEqual(dec_air_em["unit_multiplier"], 0.001, places=9)

        # Complete EF-12 (10/10), EF-13 (10/10), and EF-16 coverage
        self.assertEqual(len(ef_guards.EF12_SPLIT_TOX_CAS), 10)
        self.assertEqual(len(ef_guards.EF13_AMBIGUOUS_BASE_NAMES), 10)
        for cas in ("114772-54-2", "140921-24-0", "4245-76-5", "89182-60-5"):
            self.assertEqual(ef_guards.classify_ef31_risk_family("test", cas), "EF-12")
        for nm in ("1-pentene", "tridemorph", "calcium dihydrogen phosphate", "carbon"):
            self.assertEqual(ef_guards.classify_ef31_risk_family(nm, ""), "EF-13")
        for nm in ("Silicon", "Phosphorus", "Oils, unspecified"):
            self.assertEqual(
                ef_guards.classify_ef31_risk_family(nm, "", compartment="Emissions / Emissions to soil / Emissions to non-agricultural soil"),
                "EF-16",
            )
            self.assertIsNone(ef_guards.classify_ef31_risk_family(nm, "", compartment="Emissions / Emissions to water"))

        # CAS hygiene: malformed CAS rejected; leading zeros stripped
        self.assertEqual(bafu_p3.norm_cas("2025884"), "")
        self.assertEqual(uslci_b4.clean_cas("000124-38-9"), "124-38-9")

    def test_c12_cross_dim_unit_mismatch_require_nonempty_and_bafu_stale_st100(self) -> None:
        # Cross-dimension unit mismatch disguised with ~1.0 ratio (kg vs m3) caught cleanly
        cross_dim = verify.audit_zero_benchmark_and_unit_mismatch(
            [
                {
                    "process_id": "cccc0000-0000-0000-0000-000000000001",
                    "process_name": "Cross-dim trap",
                    "benchmark_value": 12.0,
                    "calculated_value": 12.1,
                    "benchmark_unit": "kg",
                    "calculated_unit": "m3",
                }
            ]
        )
        self.assertEqual(cross_dim["status"], "FAIL")
        self.assertEqual(cross_dim["same_value_unit_mismatch_count"], 1)
        self.assertIsNone(cross_dim["sample_same_value_unit_mismatches"][0]["expected_unit_scale_factor"])

        # require_nonempty fail-closed gates
        self.assertEqual(verify.evaluate_benchmark_deviation_gate([], require_nonempty=True)["status"], "FAIL")
        self.assertEqual(verify.audit_dual_direction_elementary_flows([], require_nonempty=True)["status"], "FAIL")

        # BAFU stale_multiversion_st100 redline helper
        bafu_stale = bafu_p3.evaluate_bafu_stale_multiversion_st100(
            pub_ef_st100_rows=[
                {"id": "f1", "version": "03.00.000", "state_code": 100},
                {"id": "f1", "version": "03.00.004", "state_code": 100},
            ],
            pub_proc_st100_rows=[
                {"id": "p1", "version": "01.00.000", "state_code": 100},
            ],
        )
        self.assertEqual(bafu_stale["status"], "FAIL")
        self.assertEqual(bafu_stale["tables"]["flows"]["multiversion_id_count"], 1)
        self.assertEqual(bafu_stale["tables"]["processes"]["status"], "PASS")
        self.assertIn("FROM public.flows", bafu_stale["tables"]["flows"]["readonly_check_sql"])

    def test_origin_sensitive_methane_and_water_do_not_drop_halons_butane_or_ethene(self) -> None:
        # Unsubstituted methane & true water flows remain origin-sensitive
        for nm in (
            "Methane",
            "Methane, fossil",
            "Methane, biogenic",
            "Methane, land transformation",
            "methane (fossil)",
            "methane (biogenic)",
            "methane (land use change)",
            "Carbon dioxide",
            "Carbon monoxide, fossil",
            "Carbon",
            "Carbon black",
            "Water",
            "Water, river",
            "Water, salt, ocean",
            "Gas, natural",
        ):
            self.assertTrue(ef_guards.is_origin_sensitive_flow(nm), f"Expected origin-sensitive: {nm!r}")

        # Halogenated/substituted methanes and non-water flows MUST NOT be flagged as origin-sensitive
        for nm in (
            "Methane, bromotrifluoro-, Halon 1301",
            "Methane, bromochlorodifluoro-, Halon 1211",
            "Methane, tetrachloro-, CFC-10",
            "Methane, chlorodifluoro-, HCFC-22",
            "Methane, dichloro-, HCC-30",
            "Monosodium acid methanearsonate",
            "Nitromethane",
            "NMVOC, non-methane volatile organic compounds",
            "Occupation, water bodies, artificial",
            "Transformation, to water bodies, artificial",
            "Iodine, 0.03% in water",
        ):
            self.assertFalse(ef_guards.is_origin_sensitive_flow(nm), f"False origin-sensitive flag: {nm!r}")

        # Halon-1301, Halon-1211, CFC-10 (both CAS and empty-CAS), Butane -> n-butane (NOT hydrocarbons, c3-4),
        # and Ethene -> ethylene match characterized EF 3.1 flows cleanly.
        air_comp = "emissions / emissions to air / emissions to urban air close to ground"
        halon1301 = {
            "id": "fe0acd60-3ddc-11dd-98a0-0050c2490048",
            "version": "03.00.004",
            "en": "Halon-1301",
            "cas": "75-63-8",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        halon1211 = {
            "id": "fe0acd60-3ddc-11dd-98a1-0050c2490048",
            "version": "03.00.004",
            "en": "Halon-1211",
            "cas": "353-59-3",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        cfc10 = {
            "id": "fe0acd60-3ddc-11dd-98a2-0050c2490048",
            "version": "03.00.004",
            "en": "CFC-10",
            "cas": "56-23-5",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        n_butane = {
            "id": "4d9a8790-3ddd-11dd-9001-0050c2490048",
            "version": "03.00.004",
            "en": "n-butane",
            "cas": "106-97-8",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        dirty_c34 = {
            "id": "24587a26-0000-0000-0000-000000000001",
            "version": "01.00.004",
            "en": "hydrocarbons, c3-4",
            "cas": "68476-40-4",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        ethylene = {
            "id": "08a91e70-3ddc-11dd-9002-0050c2490048",
            "version": "03.00.004",
            "en": "ethylene",
            "cas": "74-85-1",
            "comp": air_comp,
            "fp_id": bafu_p3.FP_MASS,
            "ref_unit": "kg",
            "is_nonreg_default": True,
            "is_ef31_char": True,
            "is_platform_char": True,
        }
        pub_by_name_comp = {
            ("halon-1301", air_comp): [halon1301],
            ("halon-1211", air_comp): [halon1211],
            ("cfc-10", air_comp): [cfc10],
            ("n-butane", air_comp): [n_butane],
            ("hydrocarbons, c3-4", air_comp): [dirty_c34],
            ("ethylene", air_comp): [ethylene],
        }
        pub_by_cas_comp = {
            ("75-63-8", air_comp): [halon1301],
            ("353-59-3", air_comp): [halon1211],
            ("56-23-5", air_comp): [cfc10],
            ("106-97-8", air_comp): [n_butane],
            ("74-85-1", air_comp): [ethylene],
        }
        pub_by_syn_comp = {
            ("butane", air_comp): [dirty_c34],
            ("ethene", air_comp): [ethylene],
        }
        char_pairs = {(c["id"], "OUTPUT") for c in (halon1301, halon1211, cfc10, n_butane, dirty_c34, ethylene)}

        for src_name, src_cas, expected_id in [
            ("Methane, bromotrifluoro-, Halon 1301", "75-63-8", halon1301["id"]),
            ("Methane, bromotrifluoro-, Halon 1301", "", halon1301["id"]),
            ("Methane, bromochlorodifluoro-, Halon 1211", "353-59-3", halon1211["id"]),
            ("Methane, bromochlorodifluoro-, Halon 1211", "", halon1211["id"]),
            ("Methane, tetrachloro-, CFC-10", "", cfc10["id"]),
            ("Butane", "", n_butane["id"]),
            ("Ethene", "", ethylene["id"]),
        ]:
            hit = bafu_p3.match_bafu_elementary_flow(
                bafu_en=src_name,
                bafu_fp=bafu_p3.FP_MASS,
                cas=src_cas,
                src_dir="output",
                src_cat="emissions to air",
                src_sub="high. pop.",
                src_unit="kg",
                pub_by_name_comp=pub_by_name_comp,
                pub_by_cas_comp=pub_by_cas_comp,
                pub_by_syn_comp=pub_by_syn_comp,
                char_platform_pairs=char_pairs,
            )
            self.assertIsNotNone(hit, f"Expected match for {src_name!r} (cas={src_cas!r})")
            self.assertEqual(hit["cand"]["id"], expected_id, f"Wrong target for {src_name!r}")

        # Dirty EF-07 pair Butane -> hydrocarbons, c3-4 remains strictly blocked even if n-butane is absent
        dirty_only_hit = bafu_p3.match_bafu_elementary_flow(
            bafu_en="Butane",
            bafu_fp=bafu_p3.FP_MASS,
            cas="",
            src_dir="output",
            src_cat="emissions to air",
            src_sub="high. pop.",
            src_unit="kg",
            pub_by_name_comp={("hydrocarbons, c3-4", air_comp): [dirty_c34]},
            pub_by_cas_comp={},
            pub_by_syn_comp={("butane", air_comp): [dirty_c34]},
            char_platform_pairs=char_pairs,
        )
        self.assertIsNone(dirty_only_hit)


if __name__ == "__main__":
    unittest.main()
