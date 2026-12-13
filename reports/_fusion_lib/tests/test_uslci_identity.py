"""Keep source identity constraints across historical, deterministic and AI paths."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

REPORTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPORTS / "uslci-fusion"), str(REPORTS)]
import b4_elementary_flow_resolver as resolver
import b3_b4_materialize_candidates as materialize
import b4_ai_ef_matcher as matcher


def candidate(fid, cas="143390-89-0", horizon=""):
    return dict(id=fid, version="03.00.004", base_name="kresoxim methyl",
                norm_name="kresoxim methyl", cas=cas, med="water", sub="unspecified",
                dim="Mass", orig="unqualified", lcia_hits=4,
                cls_str="Emissions to water, unspecified" + horizon)


def resolve(pool, *, fid="src", category="emission/water", previous="old"):
    return resolver.resolve_single_uslci_ef(
        fid=fid, src_name="kresoxim methyl", src_cat=category, src_cas="143390-89-0",
        src_dim="Mass", freq=1, pub_by_id={v["id"]: v for v in pool},
        pub_by_cas_med={("143390-89-0", "water"): [v for v in pool if v["cas"] == "143390-89-0"]},
        pub_by_name_med={("kresoxim methyl", "water"): pool}, pub_by_med_dim={("water", "Mass"): pool},
        v6={"decision": "reuse_existing_reference", "canonical_flow_id": previous},
    )


class IdentityTests(unittest.TestCase):
    def test_v6_long_term_is_replaced_only_by_compatible_candidate(self):
        long = candidate("old", horizon=" (long-term)")
        regular = candidate("regular")
        dec, _, fix = resolve([long, regular])
        self.assertEqual(dec["canonical_id"], "regular")
        self.assertIn("time_horizon", fix["rejected_reason"])
        dec, _, _ = resolve([regular, long], category="emission/water/long term", previous="regular")
        self.assertEqual(dec["canonical_id"], "old")

    def test_conflicts_cannot_reenter_by_uuid_name_or_ai(self):
        for bad in (candidate("old", cas="79-00-5"), candidate("old", horizon=" (long-term)")):
            for fid in ("src", "old"):
                with self.subTest(target=bad, source=fid):
                    dec, queue, _ = resolve([bad], fid=fid)
                    self.assertIsNone(dec)
                    self.assertEqual(queue["top_candidates"], [])
                    self.assertTrue(queue["v6_rejected_reason"])

    def test_cas_padding_is_not_a_conflict(self):
        dec, _, _ = resolve([candidate("old", cas="0143390-89-0")])
        self.assertEqual(dec["canonical_id"], "old")

    def test_stale_consensus_cannot_override_current_deterministic_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            det = dict(source_flow_id="src", decision="reuse_existing_reference", canonical_id="new",
                       canonical_version="01", canonical_name="current")
            (root / "ef_decisions_deterministic.jsonl").write_text("")
            (root / "ef_ai_review_queue.jsonl").write_text("")
            (root / "ef_decisions_ai_verified.jsonl").write_text(json.dumps(dict(det, canonical_id="old")))
            with self.assertRaisesRegex(ValueError, "stale|duplicate"):
                with patch.object(materialize, "reference_pool_key", return_value="current"):
                    materialize.load_ef_decisions(root, {})

    def test_ai_cache_keys_change_with_version_and_rules(self):
        item = {"source_flow_id": "x", "top_candidates": [candidate("old")]}
        before = matcher.review_key(item)
        item["top_candidates"][0]["version"] = "04.00.001"
        self.assertNotEqual(before, matcher.review_key(item))
        self.assertNotEqual(matcher.review_key(item), matcher.review_key(item, proposal={"canonical_id": "old"}))

    def test_unreviewed_deterministic_file_is_not_grandfathered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            det = dict(source_flow_id="src", decision="reuse_existing_reference",
                       canonical_id="old", source_cas="79-00-5")
            (root / "ef_decisions_deterministic.jsonl").write_text(json.dumps(det))
            with self.assertRaisesRegex(ValueError, "stale"):
                with patch.object(materialize, "reference_pool_key", return_value="current"):
                    materialize.load_ef_decisions(root, {})

    def test_review_needed_is_not_a_complete_classification(self):
        for report in ({}, {"status": "completed_with_manual_review", "decisions": {}},
                       {"status": "completed", "manual_review_count": 1, "decisions": {}}):
            with self.assertRaises(ValueError):
                materialize.checked_cpc_decisions(report, {})

    def test_deterministic_decision_requires_current_source_and_public_pool(self):
        src = {"flowType": "ELEMENTARY_FLOW", "cas": "143390-89-0", "name": "kresoxim methyl",
               "category": "emission/water"}
        decision = resolve([candidate("old")])[0]
        decision["reference_pool"] = "pool"
        with tempfile.TemporaryDirectory() as tmp, patch.object(materialize, "reference_pool_key", return_value="pool"), \
             patch.object(materialize, "fp_dim_from_olca_flow", return_value="Mass"):
            root = Path(tmp)
            path = root / "ef_decisions_deterministic.jsonl"
            path.write_text(json.dumps(decision))
            self.assertEqual(materialize.load_ef_decisions(root, {"src": src}), {"src": decision})
            with self.assertRaises(ValueError):
                materialize.load_ef_decisions(root, {"src": dict(src, cas="71-55-6")})
            for bad in (dict(decision, reference_pool="stale"), dict(decision, canonical_cas="71-55-6")):
                path.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    materialize.load_ef_decisions(root, {"src": src})

    def test_cpc_rejects_changed_source_even_when_id_and_count_are_identical(self):
        import b4_classification_and_location as cpc
        row = {"@id": "same", "name": "Cattle feed", "category": "farm", "flowType": "PRODUCT_FLOW"}
        chain = [{"@level": "4", "@classId": "23319", "#text": "Prepared feed"}]
        report = cpc.classify_flow_records([row], {}, {"23319": chain})
        self.assertEqual(materialize.checked_cpc_decisions(report, {"same": row}), report["decisions"])
        for change in ({"name": "Cattle"}, {"category": "other"}, {"flowType": "WASTE_FLOW"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "stale"):
                materialize.checked_cpc_decisions(report, {"same": row | change})
