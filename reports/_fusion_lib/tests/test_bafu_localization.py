"""Offline regression tests for BAFU versioned Flow translations."""
from __future__ import annotations

import contextlib
import gzip
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

BAFU = Path(__file__).resolve().parents[2] / "bafu-fusion"
FLOW = "22222222-2222-4222-8222-222222222222"
OLD, NEW = "00.00.001", "00.00.002"


def flow(version, text="water"):
    info = {"name": {"baseName": {"@xml:lang": "en", "#text": text}}}
    return {"id": FLOW, "version": version, "json_ordered": {
        "flowDataSet": {"flowInformation": {"dataSetInformation": info}}
    }}


def process(version, target):
    return {
        "id": "11111111-1111-4111-8111-111111111111",
        "version": version,
        "json_ordered": {"processDataSet": {
            "processInformation": {
                "dataSetInformation": {"name": {"baseName": {"@xml:lang": "en", "#text": "test"}}},
                "quantitativeReference": {"referenceToReferenceFlow": "0"},
            },
            "exchanges": {"exchange": {
                "@dataSetInternalID": 0,
                "referenceToFlowDataSet": {"@refObjectId": FLOW, "@version": target},
            }},
        }},
    }


class TranslationTest(unittest.TestCase):
    def setUp(self):
        # P2 and the USLCI pipeline have modules with the same file names.
        patch = mock.patch.dict(sys.modules)
        patch.start()
        self.addCleanup(patch.stop)
        path = sys.path.copy()
        self.addCleanup(setattr, sys, "path", path)
        sys.path.insert(0, str(BAFU))
        for name in ("_db", "zh_p2_glossary_and_rules", "zh_p2_translate_full_context"):
            sys.modules.pop(name, None)
        import zh_p1_snapshot_and_profile
        import zh_p2_translate_full_context
        self.profile = zh_p1_snapshot_and_profile.analyze_process_flow_pairing
        self.p2 = zh_p2_translate_full_context
        self.evidence = self.p2.evidence
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.conn = self.p2.open_cache(self.folder / "translations.sqlite")
        self.addCleanup(self.conn.close)

    def standalone(self, items):
        snapshot = {"flows": [], "sources": [], "processes": [], "ref_st100_flows": [flow(NEW)]}
        with mock.patch.object(self.p2, "load_all_snapshots", return_value=snapshot), \
             mock.patch.object(self.p2, "call_llm_json", return_value=({"items": items}, "test")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.p2.run_stage1_support(self.folder, self.conn, workers=1, engine="test")
        return self.conn.execute("SELECT version, base_name_zh FROM standalone_flows_zh").fetchall()

    def unresolved(self, items):
        with self.assertRaisesRegex(RuntimeError, "unresolved translation"):
            self.standalone(items)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM standalone_flows_zh").fetchone(), (0,))

    def test_wrong_version_does_not_fill_cache(self):
        self.unresolved([{"id": FLOW, "version": OLD, "baseName_zh": "冰"}])

    def test_duplicate_replies_do_not_depend_on_order(self):
        items = [{"id": FLOW, "version": NEW, "baseName_zh": s} for s in ["水", "冰"]]
        for order in [items, items[::-1]]:
            self.unresolved(order)

    def test_missing_revision_is_unresolved(self):
        self.unresolved([{"id": FLOW, "baseName_zh": "冰"}])

    def test_correct_version_survives_an_unrelated_version(self):
        items = [{"id": FLOW, "version": v, "baseName_zh": s} for v, s in [(NEW, "水"), (OLD, "冰")]]
        self.assertEqual(self.standalone(items), [(NEW, "水")])

    def test_profile_separates_public_private_and_unavailable_revisions(self):
        report = self.profile(
            [process(OLD, NEW), process(NEW, OLD), process("00.00.003", "00.00.004")],
            [flow(NEW)], [flow(OLD)],
        )
        self.assertEqual(report["procs_with_bafu_ref_flow"], 1)
        self.assertEqual(report["procs_with_public_ref_flow"], 1)
        self.assertEqual(report["procs_with_unresolved_ref_flow"], 1)
        with self.assertRaises(ValueError):
            self.profile([], [flow(NEW), flow(NEW)], [])
        with self.assertRaises(ValueError):
            self.profile([], [flow(OLD)], [flow(OLD)])

    def test_flow_source_text_and_revision_must_match(self):
        cache = {(FLOW, OLD): ("ice", "冰")}
        self.assertEqual(self.evidence.cached_label(cache, (FLOW, OLD), "ice"), "冰")
        self.assertIsNone(self.evidence.cached_label(cache, (FLOW, NEW), "ice"))
        with self.assertRaises(ValueError):
            self.evidence.cached_label(cache, (FLOW, OLD), "water")

    def test_ambiguous_reference_exchange_fails_closed(self):
        data = process(OLD, OLD)
        entries = data["json_ordered"]["processDataSet"]["exchanges"]
        entries["exchange"] = [entries["exchange"]] * 2
        with self.assertRaises(ValueError):
            self.evidence.reference_flow(data)
        with self.assertRaises(ValueError):
            self.evidence.reference_flow(process(NEW, ""))

    def test_legacy_cache_needs_its_predecessor_process(self):
        data = process(OLD, OLD)
        key = data["id"], OLD
        self.conn.execute("DROP TABLE proc_core_zh")
        self.conn.execute("CREATE TABLE proc_core_zh (proc_id TEXT, version TEXT, ref_flow_id TEXT)")
        self.conn.execute("INSERT INTO proc_core_zh VALUES (?,?,?)", (*key, FLOW))
        archive = self.folder / "previous.jsonl.gz"
        self.assertEqual(self.evidence.paired_revisions(self.conn, archive), {})
        with gzip.open(archive, "wt") as fp:
            print(json.dumps(data), file=fp)
        versions = self.evidence.paired_revisions(self.conn, archive)
        cache = {key: {"f_baseName": "冰"}}
        self.assertEqual(self.evidence.paired_labels([data], cache, versions), {(FLOW, OLD): "冰"})
        with self.assertRaises(ValueError):
            self.evidence.paired_labels([process(OLD, NEW)], cache, versions)
        with gzip.open(archive, "at") as fp:
            print(json.dumps(data), file=fp)
        with self.assertRaises(ValueError):
            self.evidence.paired_revisions(self.conn, archive)

    def translate(self, processes, response):
        snapshot = {"flows": [flow(NEW), flow(OLD, "ice")], "processes": processes}
        with mock.patch.object(self.p2, "load_all_snapshots", return_value=snapshot), \
             mock.patch.object(self.p2, "call_llm_json", side_effect=response), \
             contextlib.redirect_stdout(io.StringIO()):
            self.p2.run_stage2_processes(self.folder, self.conn, workers=1, engine="test")

    def test_paired_process_and_flow_revisions_survive_reordered_replies(self):
        a, b = process(OLD, NEW), process(NEW, OLD)
        texts = {"p_baseName": "制水", "p_tsr": "生产", "p_mlt": "混合", "functionalUnit": "一千克"}
        def answer(prompt, **kwargs):
            payload = json.loads(prompt.split("输入记录：\n")[-1])
            self.assertEqual({x["version"]: x["translate"]["f_baseName"] for x in payload},
                             {OLD: "water", NEW: "ice"})
            return {"items": [
                {"id": a["id"], "version": k, "translated": {**texts, "f_baseName": v}}
                for k, v in [(NEW, "冰"), (OLD, "水")]
            ]}, "test"

        self.translate([a, b], answer)
        labels = self.conn.execute(
            "SELECT version,ref_flow_version,f_base_name_zh FROM proc_core_zh ORDER BY version"
        ).fetchall()
        self.assertEqual(labels, [(OLD, NEW, "水"), (NEW, OLD, "冰")])
        with self.assertRaisesRegex(ValueError, "Changed reference flow"):
            self.translate([process(OLD, OLD)], answer)

    def test_single_retry_cannot_accept_another_process_revision(self):
        a = process(NEW, NEW)
        def wrong(*args, **kwargs):
            return {"items": [{"id": a["id"], "version": OLD, "translated": {
                "p_baseName": "制水", "p_tsr": "生产", "p_mlt": "混合",
                "functionalUnit": "一千克", "f_baseName": "水",
            }}]}, "test"

        with self.assertRaisesRegex(RuntimeError, "unresolved translation"):
            self.translate([a], wrong)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM proc_core_zh").fetchone(), (0,))

    def test_private_pair_does_not_suppress_translation_of_second_version(self):
        snapshot = {
            "processes": [process(NEW, OLD)], "flows": [flow(OLD, "ice"), flow(NEW)],
            "sources": [], "ref_st100_flows": [],
        }
        def answer(prompt, **kwargs):
            payload = json.loads(prompt.split("输入流：\n")[-1])
            self.assertEqual([(x["version"], x["used_in_processes"]) for x in payload], [(NEW, [])])
            return {"items": [{"id": FLOW, "version": NEW, "baseName_zh": "水"}]}, "test"

        with mock.patch.object(self.p2, "load_all_snapshots", return_value=snapshot), \
             mock.patch.object(self.p2, "call_llm_json", side_effect=answer), \
             contextlib.redirect_stdout(io.StringIO()):
            self.p2.run_stage1_support(self.folder, self.conn, workers=1, engine="test")
        self.assertEqual(
            self.conn.execute("SELECT version, base_name_zh FROM standalone_flows_zh").fetchall(),
            [(NEW, "水")],
        )

    def test_missing_revision_does_not_use_an_available_sibling(self):
        snapshot = {
            "processes": [process(NEW, OLD)], "flows": [flow(NEW)],
            "sources": [], "ref_st100_flows": [],
        }
        with mock.patch.object(self.p2, "load_all_snapshots", return_value=snapshot), \
             mock.patch.object(self.p2, "call_llm_json") as call, \
             self.assertRaisesRegex(KeyError, "Missing flow evidence"):
            self.p2.run_stage1_support(self.folder, self.conn, workers=1, engine="test")
        call.assert_not_called()

    def test_paired_labels_bind_both_revisions(self):
        a, b = process(OLD, NEW), process(NEW, OLD)
        ak, bk = (a["id"], OLD), (b["id"], NEW)
        cache = {ak: {"f_baseName": "水"}, bk: {"f_baseName": "冰"}}
        bindings = {ak: (FLOW, NEW), bk: (FLOW, OLD)}
        self.assertEqual(self.evidence.paired_labels([b, a], cache, bindings),
                         {(FLOW, NEW): "水", (FLOW, OLD): "冰"})
