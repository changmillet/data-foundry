"""No hosted data or openLCA IPC required."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "uslci-fusion"))
import benchmark_evidence as evidence
from c2_build_stage_c_deliverables import _ratio_text


class BenchmarkEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "detail.csv"
        self.source = {"@id": "p", "exchanges": [
            {"flow": {"@id": "f"}, "unit": {"name": "kg"}, "amount": 2.5, "isQuantitativeReference": True},
        ]}
        self.row = {"process_id": "p", "status": "ok", "ref_amount": "2.5", "ref_flow_id": "f", "ref_unit": "kg", "total_lci_nonzero": "3",
                    "IPCC:AR6-100": "-10", "TRACI:Global warming": "0", "LCI:CO2_air_kg": ""}
        self.model = (1.0, -2.0, 0.0)

    def compare(self, **updates):
        return evidence.compare({**self.row, **updates}, self.source, model=self.model)

    def test_signed_ratio_zero_and_sparse_unlisted_are_distinct(self):
        result = self.compare()
        self.assertEqual(result["ratio_db_vs_ipcc"], 0.5)
        self.assertEqual(result["ipcc_status"], "ok")
        self.assertEqual(result["traci_status"], "zero")
        self.assertEqual(result["olca_traci_gwp"], 0)
        self.assertIsNone(result["ratio_db_vs_traci"])
        self.assertEqual(result["co2_status"], "sparse_unlisted")
        self.assertIsNone(result["olca_co2_air"])
        self.assertEqual(self.compare(**{"LCI:CO2_air_kg": "1"})["ratio_co2"], 0)

    def test_unknown_reference_does_not_produce_a_calculated_score(self):
        for key, value in [("ref_amount", ""), ("ref_amount", "0"), ("ref_amount", "NaN"),
                           ("ref_amount", "2.500000000000000001"), ("ref_flow_id", "g"), ("ref_unit", "g"),
                           ("process_id", "other"), ("status", "failed")]:
            with self.subTest(key=key, value=value):
                result = self.compare(**{key: value})
                self.assertIsNone(result["db_ef31_gwp"])
                self.assertIsNone(result["ratio_db_vs_ipcc"])
        self.assertEqual(evidence.compare(self.row, None, model=self.model)["ipcc_status"], "missing_source")
        self.assertEqual(evidence.compare(self.row, self.source, model=None)["ipcc_status"], "unmatched_process")

    def test_exclusion_reasons_and_no_premature_rounding(self):
        for raw, expected in [("", "missing"), ("-1e-12", "below_threshold"), ("3e-20", "below_threshold"),
                              ("inf", "invalid"), ("NaN", "invalid"), ("1_2", "invalid"), ("1e-700", "invalid")]:
            with self.subTest(raw=raw):
                result = self.compare(**{"IPCC:AR6-100": raw})
                self.assertEqual(result["ipcc_status"], expected)
                self.assertIsNone(result["ratio_db_vs_ipcc"])
                if expected == "below_threshold":
                    self.assertEqual(result["olca_ipcc_ar6_100"], float(raw))
        self.assertEqual(self.compare(**{"IPCC:AR6-100": "2e-12"})["ratio_db_vs_ipcc"], -2.5e12)
        self.assertEqual(_ratio_text({"n": 0}), "无有效比值。")

    def test_missing_required_value_cannot_pass_or_override_failure(self):
        invalid = self.compare(**{"IPCC:AR6-100": ""})
        for start, rows, expected in [("PASS", [self.compare(), invalid], "INCOMPLETE"),
                                      ("FAIL", [invalid], "FAIL"), ("PASS", [], "INCOMPLETE"),
                                      ("PASS", [self.compare(**{"IPCC:AR6-100": "0"})], "PASS")]:
            gate = {"status": start}
            evidence.record_completeness(gate, rows)
            self.assertEqual(gate["status"], expected)

    def test_reader_rejects_duplicate_ids_and_headers(self):
        for text in ["process_id,status\np,ok\nP,ok\n", "process_id,status,status\np,ok,ok\n",
                     "process_id,status\n,ok\n", "process_id,status\np,ok,extra\n"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.path.write_text(text)
                evidence.read_benchmarks(self.path)

    def test_detail_integrity_and_denominators(self):
        summary = evidence.write_detail(self.path, [self.compare()])
        summary.update(live_db_ef31_vs_olca_ipcc_ar6_100={"n": 1}, live_db_ef31_vs_olca_traci_gwp={"n": 0},
                       live_db_co2_air_vs_olca_co2={"n": 0})
        header, row = evidence.read_detail(summary)
        self.assertEqual(row[header.index("olca_co2_air")], "")
        self.assertEqual(row[header.index("olca_traci_gwp")], "0.0")
        summary["live_db_ef31_vs_olca_traci_gwp"]["n"] = 1
        with self.assertRaisesRegex(ValueError, "denominator"):
            evidence.read_detail(summary)
        self.path.write_text("stale")
        with self.assertRaisesRegex(ValueError, "digest"):
            evidence.read_detail(summary)

    def test_legacy_co2_and_absent_columns(self):
        self.row["LCI:carbon dioxide"] = "5"
        self.assertEqual(self.compare()["co2_status"], "sparse_unlisted")
        self.row.pop("LCI:CO2_air_kg")
        self.assertEqual(self.compare()["co2_status"], "ok")
        self.row.pop("LCI:carbon dioxide")
        self.assertEqual(self.compare()["co2_status"], "missing")

    def test_nonfinite_and_underflowing_scores_are_not_zero(self):
        for score in [float("inf"), float("nan")]:
            self.model = (1.0, score, 0.0)
            self.assertEqual(self.compare()["ipcc_status"], "invalid_model")
        self.model = (1.0, 5e-324, 0.0)
        self.row["ref_amount"] = "0.01"
        self.source["exchanges"][0]["amount"] = 0.01
        self.assertEqual(self.compare()["ipcc_status"], "invalid_model")
