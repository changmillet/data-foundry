"""USLCI CPC content regressions; offline candidates never authorize data writes."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

_USLCI = Path(__file__).resolve().parents[2] / "uslci-fusion"
if str(_USLCI) not in sys.path:
    sys.path.insert(0, str(_USLCI))
import b4_classification_and_location as cpc


class ProductEvidenceTests(unittest.TestCase):
    def test_historical_product_evidence_precedes_industry_hint(self):
        cases = [
            ("Nitrogen fertilizer mix; average production, at US regional storehouse; as N", "1111: Oilseed and Grain Farming", "34619"),
            ("Cattle feed; produced on farm; production mix; at farm", "1151: Support Activities for Crop Production", "23319"),
            ("Grow rations; mix with additives", "1122: Hog and Pig Farming", "23319"),
            ("Nursery rations; mix with additives", "1122: Hog and Pig Farming", "23319"),
            ("Sow rations; mix with additives", "1122: Hog and Pig Farming", "23319"),
            ("Trace minerals mixture; swine feed mineral mix; at processing plant", "3111: Animal Food Manufacturing", "23319"),
            ("Vitamin premix; swine feed vitamin mix; at processing plant gate", "3111: Animal Food Manufacturing", "23319"),
            ("Alfalfa hay; bailed, stored outside; on farm; dry matter", "1119: Other Crop Farming", "01912"),
        ]
        for name, category, expected in cases:
            with self.subTest(name=name):
                code, basis = cpc.map_net_new_flow_cpc(name, "PRODUCT_FLOW", "Technosphere flows/" + category)
                self.assertEqual(code, expected)
                self.assertIn("CPC 2.1", basis)
                self.assertIn("unstats.un.org", basis)

    def test_160_power_plant_provider_variants_are_power_plants(self):
        for provider in range(160):
            with self.subTest(provider=provider):
                code, _ = cpc.map_net_new_flow_cpc(
                    f"power plant construction; provider: generating plant {provider}",
                    "PRODUCT_FLOW", "Technosphere flows/23: Construction/2371: Utility System Construction",
                )
                self.assertEqual(code, "53262")

    def test_primary_pvc_needs_physical_form_evidence(self):
        for name in ("polyvinyl chloride (PVC)", "PVC pipe", "PVC waste"):
            with self.subTest(name=name):
                with self.assertRaises(cpc.CpcManualReviewRequired):
                    cpc.map_net_new_flow_cpc(name, "PRODUCT_FLOW", "Technosphere flows/CUTOFF Flows")
        code, _ = cpc.map_net_new_flow_cpc("polyvinyl chloride resin, in primary forms", "PRODUCT_FLOW", "")
        self.assertEqual(code, "34730")

    def test_feed_rule_does_not_swallow_raw_forage_or_live_animals(self):
        for name, expected in [("Alfalfa meal and pellets", "23320"), ("Calves; at farm", "02111"), ("Market pig; at farm", "02140")]:
            with self.subTest(name=name):
                self.assertEqual(cpc.map_net_new_flow_cpc(name, "PRODUCT_FLOW", "")[0], expected)
        self.assertEqual(cpc.map_net_new_flow_cpc("Cattle manure; fertilizer", "PRODUCT_FLOW", "")[0], "34654")
        with self.assertRaises(cpc.CpcManualReviewRequired):
            cpc.map_net_new_flow_cpc("Pig iron", "PRODUCT_FLOW", "")

    def test_unknown_or_service_product_is_not_guessed_from_industry(self):
        cases = [
            ("Unknown agricultural input", "1111: Oilseed and Grain Farming"),
            ("Unspecified utility construction", "2371: Utility System Construction"),
            ("Pigment blend, composition unknown", "1122: Hog and Pig Farming"),
            ("Natural gas combustion; small boiler", "Equipment"),
            ("Unknown industrial material", "CUTOFF Flows"),
        ]
        for name, category in cases:
            with self.subTest(name=name):
                with self.assertRaises(cpc.CpcManualReviewRequired):
                    cpc.map_net_new_flow_cpc(name, "PRODUCT_FLOW", category)

    def test_waste_boundary_precedes_product_rules(self):
        self.assertNotEqual(cpc.map_net_new_flow_cpc("Nitrogen fertilizer mix", "WASTE_FLOW", "")[0], "34619")

    def test_snapshot_counterexamples_do_not_classify_qualifier_as_product(self):
        cases = [
            ("Soybean meal; solvent-extracted; at soybean processing plant", "3112: Grain and Oilseed Milling", "21910"),
            ("Emissions; application of nitrogen fertilizer mix; at field", "1151: Support Activities for Crop Production", "86119"),
            ("Corn silage feed; strip tillage; at farm; dry matter", "1111: Oilseed and Grain Farming", "01911"),
        ]
        for name, category, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(cpc.map_net_new_flow_cpc(name, "PRODUCT_FLOW", category)[0], expected)
        with self.assertRaises(cpc.CpcManualReviewRequired):
            cpc.map_net_new_flow_cpc("Lean sow meat; deep pit manure mgmt; at farm", "PRODUCT_FLOW", "1122: Hog and Pig Farming")


class ClassificationLedgerTests(unittest.TestCase):
    def test_combustion_is_not_automatically_a_fuel_even_with_a_retained_code(self):
        report = cpc.classify_flow_records(
            [{"@id": "gas", "name": "Natural gas combustion; boiler", "flowType": "PRODUCT_FLOW"}],
            {"gas": {"code": "12020", "basis": "fuel"}}, {"12020": []},
        )
        self.assertEqual(report["manual_review_count"], 1)
        self.assertFalse(report["decisions"])

    def test_disproven_retained_decision_cannot_override_product_evidence(self):
        records = [
            {"@id": "feed", "name": "Cattle feed", "flowType": "PRODUCT_FLOW"},
            {"@id": "pvc", "name": "polyvinyl chloride (PVC)", "flowType": "PRODUCT_FLOW"},
        ]
        retained = {
            "feed": {"code": "02111", "basis": "old industry heuristic"},
            "pvc": {"code": "34231", "basis": "old generic fallback"},
        }
        report = cpc.classify_flow_records(records, retained, {"23319": [], "02111": [], "34231": []})
        self.assertEqual(report["decisions"]["feed"]["code"], "23319")
        self.assertEqual(report["decisions"]["feed"]["superseded_verified_decision"], retained["feed"])
        self.assertEqual(report["manual_review_flows"][0]["id"], "pvc")

    def test_independent_content_check_returns_unknown_outside_reviewed_families(self):
        self.assertIsNone(cpc.product_evidence_cpc("Unreviewed industrial widget", "PRODUCT_FLOW"))
        self.assertIsNone(cpc.product_evidence_cpc("Cattle feed", "WASTE_FLOW"))

    def test_manual_review_retains_resolved_rows_and_complete_roster(self):
        records = [
            {"@id": "feed", "name": "Cattle feed", "flowType": "PRODUCT_FLOW", "category": "1121:"},
            {"@id": "pvc", "name": "polyvinyl chloride (PVC)", "flowType": "PRODUCT_FLOW", "category": "CUTOFF Flows"},
            {"@id": "plant", "name": "power plant construction", "flowType": "PRODUCT_FLOW", "category": "2371:"},
            {"@id": "air", "name": "Air", "flowType": "ELEMENTARY_FLOW"},
        ]
        report = cpc.classify_flow_records(records, {}, {"23319": [], "53262": []})
        self.assertEqual(report["status"], "completed_with_manual_review")
        self.assertEqual(report["total_product_waste_flows"], 3)
        self.assertEqual(set(report["decisions"]), {"feed", "plant"})
        self.assertEqual(report["manual_review_count"], 1)
        self.assertEqual(report["manual_review_flows"][0]["id"], "pvc")
        self.assertIn("physical", report["manual_review_flows"][0]["reason"])
        reader_report = cpc.render_flow_classification_review(report)
        self.assertIn("completed_with_manual_review", reader_report)
        self.assertIn("`pvc`", reader_report)
        self.assertIn("decision task", reader_report)
        self.assertIn("block downstream materialization", reader_report)

    def test_complete_and_reused_decisions_preserve_contract(self):
        records = [{"@id": "retained", "name": "Existing", "flowType": "PRODUCT_FLOW"}]
        report = cpc.classify_flow_records(records, {"retained": {"code": "23319", "basis": "retained semantic review"}}, {"23319": []})
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["manual_review_count"], 0)
        self.assertEqual(report["decisions"]["retained"]["source"], "v6_verified")


if __name__ == "__main__":
    unittest.main()
