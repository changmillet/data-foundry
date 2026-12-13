"""Offline checks for measured solver parity and review coverage."""
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPORTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPORTS / name) for name in ("uslci-fusion", "bafu-fusion", ".")]

from _fusion_lib import verify
import c1_stage_c_audit_and_parity as stage_c
import p3b_round2_precision_fusion as round_two
import zh_p3b_semantic_qa_deepseek as translation


class FusionEvidenceTests(unittest.TestCase):
    def test_unresolved_total_is_independent_of_sample_bound(self):
        counts = Counter({(f"source-{i}", "contact"): 1 for i in range(130)})
        counts["source-0", "contact"] += 2
        result = stage_c.unresolved_summary(counts)
        self.assertEqual(result["unresolved_reference_count"], 132)
        self.assertEqual(result["distinct_unresolved_targets"], 1)
        self.assertEqual(len(result["sample_unresolved"]), 15)
        self.assertEqual(result["sample_unresolved"][0]["occurrences"], 3)

    def stage(self, worker=None, **overrides):
        args = dict(
            process_rows=[], flow_types_by_id={}, characterized_flow_ids=set(),
            benchmark_records=[{"process_id": "p", "calculated_value": 1, "benchmark_value": 1}],
            python_scores={"p": 1}, worker_scores=worker, st100_tables={},
        )
        return stage_c.evaluate_stage_c_qa_redlines(**(args | overrides))

    def test_skipped_parity_is_not_measured_and_never_hides_a_failure(self):
        self.assertEqual(self.stage()["status"], "INCOMPLETE")
        self.assertEqual(self.stage(require_worker_parity=True)["status"], "FAIL")
        self.assertEqual(self.stage({"p": 1})["status"], "PASS")
        self.assertEqual(self.stage({"p": 1}, benchmark_records=[])["status"], "FAIL")
        self.assertEqual(self.stage(benchmark_records=[
            {"process_id": "p", "calculated_value": 5, "benchmark_value": 1}
        ])["status"], "FAIL")

    def test_same_scope_and_finite_scores_required(self):
        for invalid in ({"p": 1, "q": 1}, {"p": 1, "P ": 2}, {"p": 1, "q": float("nan")}):
            with self.subTest(invalid=invalid):
                self.assertEqual(verify.compare_solver_parity({"p": 1}, invalid)["status"], "FAIL")
        self.assertEqual(verify.compare_solver_parity({"p": 1, "q": 2}, {"p": 1})["status"], "FAIL")
        self.assertEqual(verify.compare_solver_parity({"p": 1, "q": False}, {"p": 1})["status"], "FAIL")
        self.assertEqual(verify.compare_solver_parity({"p": 0}, {" P ": 0})["status"], "PASS")

    def test_loader_does_not_hide_invalid_or_duplicate_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scores.json"
            for obj in ({"scores": {"P": 2}}, {"P": 2}, [{"process_id": "P", "value": 2}]):
                path.write_text(json.dumps(obj))
                self.assertEqual(verify.load_worker_scores(path), {"p": 2})
            for raw in ('{"p":1,"p":2}', '{"p":true}', '{"scores":{"p":NaN}}', '[{}]',
                        '[{"process_id":"p","value":1},{"process_id":" P ","value":1}]'):
                path.write_text(raw)
                with self.assertRaises(ValueError):
                    verify.load_worker_scores(path)

    def test_bafu_strict_mode_requires_measured_worker_scores(self):
        for state, code in (("FAIL", 1), ("SKIPPED_NO_WORKER_SCORES", 1), ("PASS", 0)):
            report = {"sim_all": {"release_qa_redlines": {"worker_solver_parity": {"status": state}}}}
            with patch.object(round_two, "build_round2_state", return_value={}), \
                 patch.object(round_two, "run_sim_all_and_export", return_value=report):
                self.assertEqual(round_two.main(["--fail-on-qa-redlines"]), code)
                self.assertEqual(round_two.main([]), 0)

    def test_review_quality_and_defect_count_are_distinct(self):
        cards = [{"kind": "flow", "id": "a"}, {"kind": "flow", "id": "b"}]
        rows = [dict(c, verdict="PASS", accuracy=5, naturalness=5) for c in cards]
        self.assertEqual(translation.review_targets(cards, rows)["status"], "PASS")
        rows[0].update(accuracy=3, naturalness=4, verdict="MINOR_POLISH")
        self.assertEqual(translation.review_targets(cards, rows)["status"], "BELOW_TARGET")
        for bad in (rows[:1], rows + rows, [rows[0]] * 2, [rows[0], dict(rows[1], accuracy=True)],
                    [rows[0], dict(rows[1], verdict="UNKNOWN")]):
            self.assertEqual(translation.review_targets(cards, bad)["status"], "INCOMPLETE")

    def test_valid_cpc_chain_does_not_certify_the_wrong_product(self):
        def row(uid, name, code, flow_type="Product flow"):
            return {
                "id": uid, "state_code": 0,
                "json_ordered": {"flowDataSet": {
                    "modellingAndValidation": {"LCIMethod": {"typeOfDataSet": flow_type}},
                    "flowInformation": {"dataSetInformation": {
                        "name": {"baseName": name},
                        "classificationInformation": {"common:classification": {
                            "@name": "CPC", "common:class": [{"@classId": code}]
                        }}
                    }}
                }}
            }

        result = stage_c.audit_cpc_coverage([
            row("a", "Nitrogen fertilizer mix", "01122"),
            row("b", "Cattle feed", "23319"), row("c", "PVC", "34231"),
            row("d", "Other product", "00000"), row("e", "Copper", "", "Elementary flow")
        ])
        self.assertEqual(result["product_waste_flows_total"], 4)
        self.assertEqual(result["cpc_chain_present"], 4)
        self.assertEqual(result["cpc_content_counts"], {
            "mismatch": 1, "match": 1, "needs_review": 1, "not_assessed": 1
        })
        self.assertEqual({i["id"] for i in result["cpc_review"]}, {"a", "c"})

    def test_wrong_method_version_or_scope_cannot_validate_unchanged_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scores.json"
            path.write_text(json.dumps({"scores": {"p": 1}, "method_id": "wrong", "source_hash": "old"}))
            with self.assertRaises(ValueError):
                verify.load_worker_scores(path)
            context = verify.solver_context({"p": ("v1", {"amount": 1})}, "climate", "v1", "unit", {"axis": 1})
            path.write_text(json.dumps({"scores": {"p": 1}, "context": context}))
            self.assertEqual(verify.load_worker_scores(path, expected_context=context), {"p": 1})
            for field in context:
                with self.assertRaises(ValueError):
                    verify.load_worker_scores(path, expected_context={**context, field: "other"})
            path.write_text('{"p":1}')
            with self.assertRaises(ValueError):
                verify.load_worker_scores(path, expected_context=context)

    def test_translation_must_recheck_the_current_inputs_and_sample(self):
        cards = [dict(kind="flow", id=str(i), name="current") for i in range(100)]
        rows = [dict(kind=c["kind"], id=c["id"], naturalness=5, accuracy=5, verdict="PASS") for c in cards]
        report = dict(sample_size=100, reviewed_count=100, defect_count=0, reviews=rows,
                      quality_targets=translation.review_targets(cards, rows),
                      sample_sha256=translation.sample_digest(cards), assembled_sha256="current")
        self.assertTrue(translation.review_current(report, cards, "current"))
        self.assertFalse(translation.review_current(report, cards, "stale"))
        cards[0]["name"] = "changed"
        self.assertFalse(translation.review_current(report, cards, "current"))
