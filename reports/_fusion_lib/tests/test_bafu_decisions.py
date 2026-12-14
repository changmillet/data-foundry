"""Local artifacts only. No database, model or historical executor is imported."""
from __future__ import annotations

from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

BAFU = Path(__file__).resolve().parents[2] / "bafu-fusion"
sys.path.insert(0, str(BAFU))
try:
    import decision_evidence as evidence
    import zh_prepare_decisions as zh
finally:
    sys.path.pop(0)


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "pending.csv"
        self.row = dict(id="11111111-1111-4111-8111-111111111111", version="01.00.000", json_ordered={"name": "water"})
        self.item = evidence.entity_row("test-1", "flows", self.row, evidence.digest({}))

    def test_no_overwrite_and_no_prepopulated_decisions(self):
        original = evidence.write_pending(self.path, [self.item])
        self.assertEqual(evidence.write_pending(self.path, [self.item]), original)
        self.assertEqual(evidence.check_correspondence(self.path, [self.item]), original)
        self.assertEqual(self.item["human_verdict"], "PENDING")
        self.assertEqual(self.item["human_note"], "")
        for update in ({"human_verdict": "HOLD"}, {"human_note": "prefilled"}):
            with self.assertRaises(ValueError):
                evidence.write_pending(self.path, [dict(self.item, **update)])
        self.path.write_bytes(b"review in progress")
        with self.assertRaises(FileExistsError):
            evidence.write_pending(self.path, [self.item])
        self.assertEqual(self.path.read_bytes(), b"review in progress")
        alias = self.folder / "link.csv"
        alias.symlink_to(self.path)
        with self.assertRaises(FileExistsError):
            evidence.write_pending(alias, [self.item])
        self.assertEqual(self.path.read_bytes(), b"review in progress")

    def test_reconciliation_does_not_accept_identity_or_content_substitution(self):
        other = dict(self.item, decision_id="test-2", entity_key="flows:other@01.00.000")
        expected = [self.item, other]
        evidence.write_pending(self.path, expected)
        self.assertTrue(evidence.check_correspondence(self.path, expected[::-1]))
        for field in evidence.COLUMNS[:-2]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                evidence.check_correspondence(self.path, [dict(self.item, **{field: "altered"}), other])
        for invalid in ([], [self.item], [self.item, self.item]):
            with self.assertRaises(ValueError):
                evidence.check_correspondence(self.path, invalid)
        header, line, _ = self.path.read_bytes().splitlines(keepends=True)
        for bad in (header, header + line * 2, header + b"incomplete\n", b"invalid-header\n"):
            self.path.write_bytes(bad)
            with self.assertRaises(ValueError):
                evidence.check_correspondence(self.path, expected)

    def test_orphan_version_is_read_from_the_retained_record(self):
        uid = self.row["id"]
        state = {
            "r2_proc_changes": {},
            "r2_retired_flows": [uid],
            "r2_orphan_candidates": {uid: self.row},
        }
        _, orphans = evidence.round2_rows(state)
        self.assertEqual(orphans[0]["entity_key"], f"flows:{uid}@01.00.000")
        self.assertEqual(orphans[0]["human_verdict"], "PENDING")
        self.assertNotIn("DELETED", orphans[0]["after_raw"])
        self.assertNotIn("EXEC_NOW", orphans[0]["next_route"])
        state["r2_orphan_candidates"][uid] = dict(self.row, id="different")
        with self.assertRaises(ValueError):
            evidence.round2_rows(state)

    def test_changed_process_and_ledger_are_bound(self):
        uid = self.row["id"]
        state = {
            "r2_proc_changes": {uid: [{"iid": "1"}]}, "r2_retired_flows": [],
            "r2_preimages": {uid: evidence.digest({})}, "cleaned_procs": {uid: self.row},
        }
        rows, _ = evidence.round2_rows(state)
        evidence.write_pending(self.path, rows)
        state["r2_proc_changes"][uid][0]["iid"] = "2"
        with self.assertRaises(ValueError):
            evidence.check_correspondence(self.path, evidence.round2_rows(state)[0])
        state["r2_proc_changes"][uid][0]["iid"] = "1"
        self.row["json_ordered"]["name"] = "ice"
        with self.assertRaises(ValueError):
            evidence.check_correspondence(self.path, evidence.round2_rows(state)[0])

    def test_pilot_intent_is_never_an_approval(self):
        target = SimpleNamespace(item_id="test-1", entity_key=self.item["entity_key"], action=self.item["action"])
        intent = SimpleNamespace(entity_writes=[target], unreconciled_writes=[], edge_rewrites=[],
                                 rewire_proc_keys=set(), mutates_flow_type=False,
                                 mutates_elementary_flow_type=False, model_updates_json_ordered=False,
                                 model_updates_json_tg=False)
        self.assertFalse(evidence.compare_pilot([self.item], intent)["approval_reconciled"])
        for writes in ([], [target, target], [SimpleNamespace(item_id="x", entity_key="unexpected", action="other")]):
            intent.entity_writes = writes
            with self.assertRaises(ValueError):
                evidence.compare_pilot([self.item], intent)

    def test_assembly_is_bound_and_exact(self):
        for folder in ["snapshot", "assembled", "qa"]:
            (self.folder / folder).mkdir()
        checks = {}
        for table in zh.TABLES:
            body = json.dumps(self.row).encode() + b"\n"
            checks[table] = hashlib.sha256(body).hexdigest()
            (self.folder / "assembled" / f"{table}_zh.jsonl.gz").write_bytes(gzip.compress(body))
            (self.folder / "snapshot" / f"bafu_{table}.jsonl.gz").write_bytes(gzip.compress(body))
        report = {"total_gate_failures": 0, "total_records": len(checks),
                  "tables": {k: {"rows": 1} for k in checks}}
        path = self.folder / "qa/p3_verification_report.json"
        path.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            zh.proposals(self.folder)
        report["assembly_sha256"] = evidence.digest(checks)
        path.write_text(json.dumps(report))
        rows = zh.proposals(self.folder)
        self.assertEqual(Counter(r["human_verdict"] for r in rows), {"PENDING": 5})
        frozen = self.folder / "assembled/flows_zh.jsonl.gz"
        # Changing only a non-key field invalidates the recorded evidence.
        frozen.write_bytes(gzip.compress(body.replace(b"water", b"ice")))
        with self.assertRaises(ValueError):
            zh.proposals(self.folder)
        frozen.write_bytes(gzip.compress(body + body))
        with self.assertRaises(ValueError):
            zh.proposals(self.folder)
        with self.assertRaises(ValueError):
            zh.identity(dict(self.row, id=next(iter(zh.READ_ONLY))))

    def test_executor_records_are_verbatim_and_not_importable(self):
        hashes = {
            "p5_execute_bafu_waves": "57483a252196a726276241d661b074bc065750926d15552dad010771321382d3",
            "p5b_execute_round2_fusion": "f6b4c3eea190f34dad4eb435a54ff58d4de1efe267a19e8bf8e2f841885731c8",
            "zh_p4_execute_zh_waves": "345aec972e74440dea1ff350f9083dd986110fd21fb521c3f5839d0c04c5728f",
        }
        for stem, expected in hashes.items():
            self.assertFalse((BAFU / f"{stem}.py").exists())
            raw = (BAFU / f"{stem}.frozen-source.md").read_bytes()
            body = raw.split(b"````python\n", 1)[1].removesuffix(b"````\n")
            self.assertEqual(hashlib.sha256(body).hexdigest(), expected)
