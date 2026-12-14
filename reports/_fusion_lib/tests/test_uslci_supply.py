"""Scoped USLCI inventory and source evidence, with no database or network."""

from pathlib import Path
import json
import sys
import tempfile
import unittest
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "uslci-fusion"))
from supply_evidence import assess_exchanges, validate_inventory


P, Q, F, G = [str(UUID(int=i)) for i in range(1, 5)]


def flow(fid=F, version="v1", kind="Product flow"):
    return {"id": fid, "version": version, "state_code": 0,
            "json_ordered": {"flowDataSet": {"modellingAndValidation": {"LCIMethod": {"typeOfDataSet": kind}}}}}


def exchange(i, fid, version="v1", direction="Input", amount=1):
    return {"@dataSetInternalID": str(i), "referenceToFlowDataSet": {
        "@refObjectId": fid, "@version": version,
        "common:shortDescription": {"@xml:lang": "en", "#text": "CUTOFF forestry USEEIO"}},
        "exchangeDirection": direction, "meanAmount": 2, "resultingAmount": amount}


def process(*exchanges, pid=P, version="v1", pivot=G):
    return {"state_code": 0, "id": pid, "version": version, "json_ordered": {"processDataSet": {
        "processInformation": {"dataSetInformation": {"common:UUID": pid}, "quantitativeReference": {"referenceToReferenceFlow": "0"}},
        "exchanges": {"exchange": [exchange(0, pivot, direction="Output"), *exchanges]}}}}


class SupplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.src = {}

    def assess(self, processes, flows=(), public=(), methods=()):
        reuse, gaps = assess_exchanges(processes, [flow(G), *flows], public, methods, self.src, self.ws)
        validate_inventory(gaps)
        return reuse, gaps

    def test_public_product_is_not_elementary_and_provider_must_match_revision(self):
        a = process(exchange(1, F), exchange(2, F, "v2"))
        b = process(pid=Q, pivot=F)
        reuse, gaps = self.assess([a, b], [flow()], [
            {"id": F, "version": "v2", "flow_type": "Product flow", "state_code": 100}])
        self.assertEqual(reuse["ef_exchanges_public_st100"], 0)
        self.assertEqual(gaps["disconnected_unique_flows_count"], 1)
        self.assertEqual(gaps["unmatched_demands"][0]["flow_version"], "v2")
        self.assertEqual(gaps["unmatched_demands"][0]["visibility"], "public")
        self.assertEqual(gaps["unmatched_demands"][0]["bucket"], "unverified")

    def test_two_revisions_and_metadata_conflicts(self):
        a = process(exchange(1, F), exchange(2, F, "v2", "Output"), exchange(3, F, "v3"))
        _, gaps = self.assess([a], [flow(), flow(F, "v2", "Waste flow")])
        self.assertEqual(gaps["disconnected_unique_flows_count"], 2)
        self.assertEqual(gaps["untyped_exchanges"], 1)
        with self.assertRaisesRegex(ValueError, "duplicate flow"):
            self.assess([a], [flow(), flow(kind="Elementary flow")])
        with self.assertRaisesRegex(ValueError, "duplicate exchange"):
            self.assess([process(exchange(1, F), exchange(1, F))], [flow()])

    def test_method_coverage_needs_version_and_direction(self):
        a = process(exchange(1, F), exchange(2, F, "v2"), exchange(3, F, direction="Output"))
        public = [{"id": F, "version": v, "flow_type": "Elementary flow", "state_code": 100}
                  for v in ("v1", "v2")]
        factor = {**exchange(1, F), "meanValue": 0}
        methods = [{"json_ordered": {"LCIAMethodDataSet": {"characterisationFactors": {"factor": factor}}}}]
        reuse, gaps = self.assess([a], public=public, methods=methods)
        self.assertEqual(reuse["ef_exchanges_public_st100"], 3)
        self.assertEqual(reuse["ef_unique_public_st100"], 2)
        self.assertEqual(reuse["ef_lcia_any_method_hit_exchanges"], 1)
        self.assertEqual(gaps["unmatched_demands"], [])

    def trace(self, category, process_category="", *, valid=True):
        raw = {"flow": {"@id": F, "flowType": "PRODUCT_FLOW", "category": category},
               "internalId": 87, "isInput": True}
        self.src[P] = {"@id": P, "category": process_category, "exchanges": [raw]}
        source = self.ws / "merged_source_09_elci/flows"
        source.mkdir(parents=True, exist_ok=True)
        (source / f"{F}.json").write_text(json.dumps(raw["flow"]))
        evidence = dict(raw, internalId=87 if valid else 1)
        item = exchange(1, F)
        item["common:other"] = {"tidasimport:sourceTrace": {"payload": {"sourceTrace": {"exchange": evidence}}}}
        path = self.ws / "b2_tidas_import_raw/tidas/processes"
        path.mkdir(parents=True, exist_ok=True)
        (path / f"{P}.json").write_text(json.dumps(process(item)["json_ordered"]))

    def test_source_trace_controls_classes_and_ancestry(self):
        for category, parent, expected in [
            ("Technosphere flows/CUTOFF Flows/Waste", "", "cutoff"),
            ("Ecosystem Services", "", "ecosystem_product"),
            ("Technosphere flows/Wood", "Bridge Processes/USLCI to USFS", "USFS"),
            ("Technosphere flows", "Bridge Processes/Forestry and Forest Products to USEEIO", "USEEIO"),
            ("Technosphere flows/Other", "", "other"),
        ]:
            with self.subTest(expected=expected):
                self.trace(category, parent)
                _, d = self.assess([process(exchange(1, F))], [flow()])
                item, = d["unmatched_demands"]
                self.assertEqual(item["source_internal_id"], "87")
                self.assertEqual(item["bucket"], expected)
                self.assertEqual(item["flow_type"], "Product flow")
        self.trace("Ecosystem Services", valid=False)
        _, bad = self.assess([process(exchange(1, F))], [flow()])
        self.assertEqual(bad["unmatched_demands"][0]["bucket"], "unverified")

    def test_zero_and_negative_are_declared_exchanges_only(self):
        _, d = self.assess([process(exchange(1, F, amount=0), exchange(2, F, amount=-1e-24))], [flow()])
        self.assertEqual([v["amount_sign"] for v in d["unmatched_demands"]], ["zero", "negative"])
        self.assertEqual(d["disconnected_upstream_exchanges_by_bucket"], {"unverified": 2})
        d["unmatched_demands"].pop()
        with self.assertRaises(ValueError):
            validate_inventory(d)

    def test_exact_held_port_is_separate_from_an_absent_port(self):
        _, d = assess_exchanges(
            [process(exchange(1, F), exchange(2, F, "v2"))],
            [flow(), flow(G), flow(F, "v2")], [], [], {}, self.ws,
            held_reference_flows=frozenset({(F, "v1")}),
        )
        validate_inventory(d)
        self.assertEqual([x["exchange_id"] for x in d["held_demands"]], ["1"])
        self.assertEqual([x["exchange_id"] for x in d["unmatched_demands"]], ["2"])
        d["held_demands"][0]["exchange_id"] = "2"
        with self.assertRaises(ValueError):
            validate_inventory(d)

    def test_flow_definition_conflicts_with_cutoff_annotation(self):
        self.trace("Technosphere flows/CUTOFF Flows")
        definition = self.ws / "merged_source_09_elci/flows" / f"{F}.json"
        definition.write_text(json.dumps({"@id": F, "category": "Manufacturing", "flowType": "PRODUCT_FLOW"}))
        _, d = self.assess([process(exchange(1, F))], [flow()])
        self.assertEqual(d["unmatched_demands"][0]["bucket"], "source_conflict")
        definition.unlink()
        _, d = self.assess([process(exchange(1, F))], [flow()])
        self.assertEqual(d["unmatched_demands"][0]["bucket"], "unverified")

    def test_coproduct_reuses_parent_source_but_preserves_consuming_process(self):
        self.trace("Ecosystem Services")
        manifest = self.ws / "b3_candidates/b3_materialization_manifest.json"
        manifest.parent.mkdir()
        item = {"coprod_process_id": Q, "parent_process_id": P}
        manifest.write_text(json.dumps({"coproduct_specs": [item]}))
        _, d = self.assess([process(exchange(1, F), pid=Q)], [flow()])
        row, = d["unmatched_demands"]
        self.assertEqual((row["process_id"], row["source_process"], row["bucket"]), (Q, P, "ecosystem_product"))
        manifest.write_text(json.dumps({"coproduct_specs": [item, item]}))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.assess([process(exchange(1, F), pid=Q)], [flow()])

    def test_all_demand_rows_are_exported_as_text_and_empty_population_has_no_rate(self):
        from openpyxl import Workbook, load_workbook
        from c2_build_stage_c_deliverables import demand_sheet

        items = [exchange(i, F) for i in range(1, 32)]
        items[0]["@dataSetInternalID"] = "=1+2"
        reuse, d = self.assess([process(*items)], [flow()])
        self.assertIsNone(reuse["ef_exchange_public_reuse_pct"])
        wb = Workbook()
        demand_sheet(wb, d)
        path = self.ws / "test.xlsx"
        wb.save(path)
        output = load_workbook(path)
        sheet = output["03_未匹配需求交换"]
        self.assertEqual(sheet.max_row, 32)
        self.assertEqual(sheet["C2"].data_type, "s")
        self.assertEqual(sheet["C2"].value, "=1+2")
        output.close()
        with self.assertRaisesRegex(ValueError, "rerun"):
            demand_sheet(wb, {"top_disconnected_flows": []})

    def test_duplicate_original_id_and_wrong_b2_identity_are_not_proof(self):
        self.trace("Ecosystem Services")
        self.src[P]["exchanges"] *= 2
        _, d = self.assess([process(exchange(1, F))], [flow()])
        self.assertEqual(d["unmatched_demands"][0]["bucket"], "unverified")
        path = self.ws / f"b2_tidas_import_raw/tidas/processes/{P}.json"
        path.write_text(json.dumps(process(exchange(1, F), pid=Q)["json_ordered"]))
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.assess([process(exchange(1, F))], [flow()])
