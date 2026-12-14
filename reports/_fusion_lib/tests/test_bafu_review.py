"""Coverage, score and evidence invariants without an external reviewer."""
from __future__ import annotations

import gzip
import importlib.util
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "bafu-fusion" / "zh_review.py"
SPEC = importlib.util.spec_from_file_location("bafu_review", SCRIPT)
qa = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qa)


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.cards = [
            dict(kind="flowproperty", id="same", version=v, name="length")
            for v in ("00.00.001", "01.00.000")
        ]
        self.reviews = [
            dict(**c, verdict="DEFECT", naturalness=2, accuracy=3)
            for c in self.cards
        ]

    def test_coverage_is_distinct_from_a_passing_verdict(self):
        summary = qa.summarize(self.cards, self.reviews, "a")
        result = qa.verified_summary(
            dict(summary, reviews=self.reviews[::-1]), self.cards, "a"
        )
        self.assertEqual(result["evidence"], "MATCHED")
        self.assertEqual(result["defect_count"], 2)
        self.assertEqual(result["avg_naturalness_1_to_5"], 2)
        self.assertEqual(result["avg_accuracy_1_to_5"], 3)

    def test_wrong_missing_or_duplicate_versions_are_not_complete(self):
        a, b = self.reviews
        legacy = {k: v for k, v in b.items() if k != "version"}
        for bad in [[], [a], [a, a], [a, legacy], [a, dict(b, version="03.00.000")]]:
            with self.assertRaises((KeyError, ValueError)):
                qa.check_replies(self.cards, bad)
        with self.assertRaises(ValueError):
            qa.check_replies([a, a], [a, b])

    def test_only_finite_in_range_scores_and_known_verdicts_count(self):
        a, b = self.reviews
        for invalid in [True, "4", None, 6, 0, float("nan"), float("inf")]:
            for field in ("naturalness", "accuracy"):
                with self.assertRaises(ValueError):
                    qa.check_replies(self.cards, [a, dict(b, **{field: invalid})])
        with self.assertRaises(ValueError):
            qa.check_replies(self.cards, [a, dict(b, verdict="UNKNOWN")])

    def test_stale_artifact_changed_text_and_altered_aggregate_fail_closed(self):
        report = dict(qa.summarize(self.cards, self.reviews, "a"), reviews=self.reviews)
        self.assertEqual(qa.verified_summary({}, self.cards, "a"), {"evidence": "MISSING"})
        for r, c, h in [
            (report, self.cards, "b"),
            (report, [dict(t, name="changed") for t in self.cards], "a"),
            (dict(report, avg_accuracy_1_to_5=5), self.cards, "a"),
            (dict(report, reviews=[dict(t, note="changed") for t in self.reviews]), self.cards, "a"),
            ({"reviews": self.reviews}, self.cards, "a"),
            ({"reviews": [None, None]}, self.cards, "a"),
        ]:
            self.assertEqual(qa.verified_summary(r, c, h), {"evidence": "UNVERIFIED"})

    def test_all_tables_bound_independently_of_gzip_headers(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for table in ["processes", "flows", "sources", "flowproperties", "unitgroups"]:
                (folder / f"{table}_zh.jsonl.gz").write_bytes(gzip.compress(b"{}\n", mtime=10))
            before = qa.assembly_digest(folder)
            f = folder / "unitgroups_zh.jsonl.gz"
            f.write_bytes(gzip.compress(b"{}\n", mtime=12))
            self.assertEqual(qa.assembly_digest(folder), before)
            f.write_bytes(gzip.compress(b'{"unsampled":"changed"}\n'))
            self.assertNotEqual(qa.assembly_digest(folder), before)
