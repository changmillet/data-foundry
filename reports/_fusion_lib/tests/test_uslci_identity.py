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
    def test_indoor_subcompartment_is_parsed_from_category_only(self):
        for category in ("Elementary flows/emission/air/indoor", "Emissions to air, indoors"):
            self.assertEqual(resolver.parse_medium_and_sub(category), ("air", "indoor"))
        self.assertEqual(resolver.parse_medium_and_sub("emission/air", "Indoor cleaning agent"),
                         ("air", "unspecified"))

    def test_indoor_boundary_rejects_missing_opposite_compartment(self):
        self.assertEqual(resolver.identity_conflict("chemical", "emission/air/indoor", "", {}),
                         "indoor_air_mismatch")
        self.assertEqual(resolver.identity_conflict("chemical", "", "",
                         {"cls_str": "Emissions to air, indoor"}), "indoor_air_mismatch")
        self.assertEqual(resolver.identity_conflict("chemical", "emission/water", "",
                         {"cls_str": "Emissions to soil, unspecified"}), "")

    def test_unsupported_specialization_cannot_return_via_uuid_v6_or_review(self):
        for source, target in [
            ("emission/water", "Emissions to sea water"),
            ("emission/water", "Emissions to fresh water"),
            ("emission/water/fresh water body", "Emissions to sea water"),
            ("emission/water/saline water body/ocean", "Emissions to fresh water"),
        ]:
            with self.subTest(source=source, target=target):
                wrong = candidate("old") | dict(cls_str=target, sub=resolver.parse_medium_and_sub(target)[1])
                dec, queue, fix = resolve([wrong], fid="old", category=source)
                self.assertIsNone(dec)
                self.assertEqual(queue["top_candidates"], [])
                self.assertIn("water", fix["rejected_reason"])

    def test_marine_source_prefers_a_compatible_target_and_blocks_stale_materialization(self):
        fresh = candidate("old") | dict(cls_str="Emissions to fresh water", sub="fresh")
        sea = candidate("sea") | dict(cls_str="Emissions to sea water", sub="sea")
        category = "emission/water/saline water body/ocean"
        decision, queue, fix = resolve([fresh, sea], category=category)
        self.assertEqual(decision["canonical_id"], "sea")
        self.assertIsNone(queue)
        self.assertIn("water_subcompartment_conflict", fix["rejected_reason"])
        stale = decision | dict(canonical_id="old", canonical_classification=fresh["cls_str"],
                                reference_pool="pool")
        source = dict(flowType="ELEMENTARY_FLOW", cas=fresh["cas"], name=fresh["base_name"],
                      category=category)
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(materialize, "reference_pool_key", return_value="pool"),
              patch.object(materialize, "fp_dim_from_olca_flow", return_value="Mass")):
            root = Path(tmp)
            (root / "ef_decisions_deterministic.jsonl").write_text(json.dumps(stale))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                materialize.load_ef_decisions(root, {"src": source})

    def test_unknown_air_location_does_not_imply_a_specific_release_height(self):
        for target in ("urban air close to ground", "non-urban air or from high stacks",
                       "lower stratosphere and upper troposphere"):
            with self.subTest(target=target):
                self.assertEqual(resolver.identity_conflict("X", "emission/air", "",
                    {"cls_str": "Emissions to " + target}), "unsupported_air_subcompartment")
        self.assertEqual(resolver.identity_conflict("X", "emission/air/troposphere/urban", "",
            {"cls_str": "Emissions to non-urban air or from high stacks"}), "air_subcompartment_conflict")

    def test_water_quality_evidence_and_compatible_locations_are_preserved(self):
        for name, source, target in [
            ("Water, saline", "emission/water", "Emissions to sea water"),
            ("Water, brackish", "emission/water", "Emissions to sea water"),
            ("Fresh water", "emission/water", "Emissions to fresh water"),
            ("X", "emission/water/fresh water body/river", "Emissions to fresh water"),
            ("X", "emission/air/troposphere/high", "Emissions to non-urban air or from high stacks"),
            ("X", "emission/air/stratosphere", "Emissions to lower stratosphere and upper troposphere"),
            ("X", "resource/water", "Resources from fresh water"),
        ]:
            with self.subTest(name=name, source=source):
                self.assertEqual(resolver.identity_conflict(name, source, "", {"cls_str": target}), "")
        self.assertTrue(resolver.identity_conflict("Water", "emission/water", "",
            {"cls_str": "Emissions to fresh water"}))
        self.assertTrue(resolver.identity_conflict("Water, brackish", "emission/water", "",
            {"cls_str": "Emissions to fresh water"}))

    def test_stale_specific_air_candidate_is_filtered_before_model_use(self):
        item = dict(source_flow_id="src", source_name="kresoxim methyl", source_category="emission/air",
                    source_cas="143390-89-0", source_dim="Mass", reference_pool="pool",
                    top_candidates=[candidate("specific") | dict(med="air", cls_str="Emissions to urban air")])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = root / "b4_resolution"
            res.mkdir()
            (res / "ef_ai_review_queue.jsonl").write_text(json.dumps(item))
            with (patch.object(matcher._common, "resolve_workspace_dir", return_value=root),
                  patch.object(sys, "argv", ["matcher"]),
                  patch.object(matcher, "call_codex", return_value="[]") as codex,
                  patch.object(matcher, "call_claude", return_value="[]") as claude):
                matcher.main()
            codex.assert_not_called()
            claude.assert_not_called()
            self.assertEqual((res / "ef_decisions_ai_verified.jsonl").read_text(), "")

    def test_null_ai_candidate_list_remains_unresolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); res = root / "b4_resolution"; res.mkdir()
            (res / "ef_ai_review_queue.jsonl").write_text(json.dumps({"source_flow_id": "src", "top_candidates": None}))
            with patch.object(matcher._common, "resolve_workspace_dir", return_value=root), \
                 patch.object(sys, "argv", ["matcher"]), patch.object(matcher, "call_codex") as codex, \
                 patch.object(matcher, "call_claude") as claude:
                matcher.main()
            codex.assert_not_called(); claude.assert_not_called()
            self.assertEqual((res / "ef_decisions_ai_verified.jsonl").read_text(), "")

    def test_air_boundary_applies_to_direct_v6_and_deterministic_candidates(self):
        for source_indoor in (False, True):
            category = "emission/air" + ("/indoor" if source_indoor else "")
            good = candidate("good") | dict(med="air", sub="indoor" if source_indoor else "unspecified",
                    cls_str="Emissions to air" + (", indoor" if source_indoor else ", unspecified"))
            bad = candidate("bad") | dict(med="air", sub="unspecified" if source_indoor else "indoor",
                    cls_str="Emissions to air" + (", unspecified" if source_indoor else ", indoor"))
            for fid in ("source", "bad"):
                for pool in ([bad], [good, bad]):
                    with self.subTest(indoor=source_indoor, fid=fid, count=len(pool)):
                        dec, queue, fix = resolver.resolve_single_uslci_ef(
                            fid=fid, src_name="kresoxim methyl", src_cat=category, src_cas="143390-89-0",
                            src_dim="Mass", freq=1, pub_by_id={v["id"]: v for v in pool},
                            pub_by_cas_med={("143390-89-0", "air"): pool},
                            pub_by_name_med={("kresoxim methyl", "air"): pool},
                            pub_by_med_dim={("air", "Mass"): pool},
                            v6={"decision": "reuse_existing_reference", "canonical_flow_id": "bad"})
                        if len(pool) == 2:
                            self.assertEqual(dec["canonical_id"], "good")
                        else:
                            self.assertIsNone(dec)
                            self.assertEqual(queue["top_candidates"], [])
                        self.assertIn("indoor_air", fix["rejected_reason"])

    def test_old_air_decision_cannot_reenter_materialization(self):
        src = dict(flowType="ELEMENTARY_FLOW", cas="143390-89-0", name="kresoxim methyl",
                   category="emission/air")
        for source_indoor in (False, True):
            source = src | dict(category="emission/air" + ("/indoor" if source_indoor else ""))
            det = dict(source_flow_id="src", decision="reuse_existing_reference", canonical_id="old",
                       canonical_version="03.00.004", canonical_name="kresoxim methyl",
                       canonical_cas=src["cas"], canonical_classification="Emissions to air" +
                       (", unspecified" if source_indoor else ", indoor"), source_name=src["name"],
                       source_category=source["category"], source_cas=src["cas"], source_dim="Mass",
                       reference_pool="pool")
            with tempfile.TemporaryDirectory() as tmp, patch.object(materialize, "reference_pool_key", return_value="pool"), \
                 patch.object(materialize, "fp_dim_from_olca_flow", return_value="Mass"):
                root = Path(tmp)
                (root / "ef_decisions_deterministic.jsonl").write_text(json.dumps(det))
                with self.assertRaisesRegex(ValueError, "conflicting"):
                    materialize.load_ef_decisions(root, {"src": source})

    def test_stale_ai_shortlist_cannot_restore_indoor_mismatch(self):
        item = dict(source_flow_id="src", source_name="kresoxim methyl", source_category="emission/air",
                    source_cas="143390-89-0", source_dim="Mass", reference_pool="pool", top_candidates=[
                    candidate("indoor") | dict(med="air", cls_str="Emissions to air, indoor", sub="indoor")])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); res = root / "b4_resolution"; res.mkdir()
            (res / "ef_ai_review_queue.jsonl").write_text(json.dumps(item))
            work = res / "ai_batches"; work.mkdir()
            proposal = dict(source_flow_id="src", canonical_id="indoor", canonical_version="03.00.004",
                            canonical_name="kresoxim methyl", review_key=matcher.review_key(item))
            audit = dict(source_flow_id="src", approve=True, review_key=matcher.review_key(item, proposal=proposal))
            (work / "engine1_codex_proposals.jsonl").write_text(json.dumps(proposal))
            (work / "engine2_claude_audits.jsonl").write_text(json.dumps(audit))
            with patch.object(matcher._common, "resolve_workspace_dir", return_value=root), \
                 patch.object(sys, "argv", ["matcher"]), patch.object(matcher, "call_codex") as codex, \
                 patch.object(matcher, "call_claude") as claude:
                matcher.main()
            codex.assert_not_called(); claude.assert_not_called()
            self.assertEqual((res / "ef_decisions_ai_verified.jsonl").read_text(), "")

    def test_cached_proposal_must_belong_to_filtered_shortlist(self):
        compatible = candidate("outside") | dict(med="air", cls_str="Emissions to air, unspecified")
        item = dict(source_flow_id="src", source_name="kresoxim methyl", source_category="emission/air",
                    source_cas=compatible["cas"], source_dim="Mass", top_candidates=[compatible])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = root / "b4_resolution"
            work = res / "ai_batches"
            work.mkdir(parents=True)
            (res / "ef_ai_review_queue.jsonl").write_text(json.dumps(item))
            proposal = dict(source_flow_id="src", canonical_id="indoor", canonical_version=compatible["version"],
                            canonical_name=compatible["base_name"], review_key=matcher.review_key(item))
            (work / "engine1_codex_proposals.jsonl").write_text(json.dumps(proposal))
            with patch.object(matcher._common, "resolve_workspace_dir", return_value=root), \
                 patch.object(sys, "argv", ["matcher"]), patch.object(matcher, "call_codex", return_value="[]") as codex, \
                 patch.object(matcher, "call_claude") as claude:
                matcher.main()
            codex.assert_called_once()
            claude.assert_not_called()
            self.assertEqual((res / "ef_decisions_ai_verified.jsonl").read_text(), "")

    def test_mixed_legacy_air_queue_approves_only_original_eligible_candidates(self):
        src = dict(flowType="ELEMENTARY_FLOW", cas="143390-89-0", name="kresoxim methyl",
                   category="emission/air")
        good = candidate("outside") | dict(med="air", cls_str="Emissions to air, unspecified")
        bad = candidate("inside") | dict(med="air", cls_str="Emissions to air, indoor")
        seventh = good | dict(id="seventh")
        item = dict(source_flow_id="src", source_name=src["name"], source_category=src["category"],
                    source_cas=src["cas"], source_dim="Mass", reference_pool="pool",
                    top_candidates=[bad | dict(id=f"inside-{i}") for i in range(5)] + [good, seventh])
        proposal = json.dumps([dict(source_flow_id="src", canonical_id="outside")])
        audit = json.dumps([dict(source_flow_id="src", approve=True)])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = root / "b4_resolution"
            res.mkdir()
            (res / "ef_ai_review_queue.jsonl").write_text(json.dumps(item))
            (res / "ef_decisions_deterministic.jsonl").write_text("")
            with patch.object(matcher._common, "resolve_workspace_dir", return_value=root), \
                 patch.object(sys, "argv", ["matcher"]), patch.object(matcher, "call_codex", return_value=proposal) as codex, \
                 patch.object(matcher, "call_claude", return_value=audit) as claude:
                matcher.main()
                matcher.main()  # Reuse the identical reviewed question.
            codex.assert_called_once()
            claude.assert_called_once()
            prompt = json.loads(codex.call_args.args[0].split("ITEMS:\n")[-1])
            self.assertEqual([c["id"] for c in prompt[0]["top_candidates"]], ["outside"])
            with patch.object(materialize, "reference_pool_key", return_value="pool"), \
                 patch.object(materialize, "fp_dim_from_olca_flow", return_value="Mass"):
                loaded = materialize.load_ef_decisions(res, {"src": src})
            self.assertEqual(loaded["src"]["canonical_id"], "outside")

    def test_ai_materialization_rechecks_boundary_with_a_current_review_key(self):
        for source_indoor in (False, True):
            for candidate_indoor in (False, True):
                category = "emission/air" + ("/indoor" if source_indoor else "")
                src = dict(flowType="ELEMENTARY_FLOW", cas="143390-89-0", name="kresoxim methyl",
                           category=category)
                target = candidate("target") | dict(med="air",
                         sub="indoor" if candidate_indoor else "unspecified",
                         cls_str="Emissions to air" + (", indoor" if candidate_indoor else ", unspecified"))
                item = dict(source_flow_id="src", source_name=src["name"], source_category=category,
                            source_cas=src["cas"], source_dim="Mass", reference_pool="pool",
                            top_candidates=[target])
                approved = dict(source_flow_id="src", decision="reuse_existing_reference",
                                canonical_id="target", canonical_version=target["version"],
                                canonical_name=target["base_name"], canonical_dim="Mass",
                                unit_multiplier=1.0, review_key=matcher.review_key(item))
                with tempfile.TemporaryDirectory() as tmp, \
                     patch.object(materialize, "reference_pool_key", return_value="pool"), \
                     patch.object(materialize, "fp_dim_from_olca_flow", return_value="Mass"):
                    root = Path(tmp)
                    (root / "ef_decisions_deterministic.jsonl").write_text("")
                    (root / "ef_ai_review_queue.jsonl").write_text(json.dumps(item))
                    (root / "ef_decisions_ai_verified.jsonl").write_text(json.dumps(approved))
                    if source_indoor == candidate_indoor:
                        self.assertEqual(materialize.load_ef_decisions(root, {"src": src}), {"src": approved})
                    else:
                        with self.assertRaisesRegex(ValueError, "conflicting"):
                            materialize.load_ef_decisions(root, {"src": src})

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
        with patch.object(matcher, "PROPOSE_RULES", matcher.PROPOSE_RULES + " changed indoor policy"):
            self.assertNotEqual(before, matcher.review_key({"source_flow_id": "x", "top_candidates": [candidate("old")]}))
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
