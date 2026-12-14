"""Synthetic BAFU archive / workbook reconciliation. No database required."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bafu-fusion"))
import p1_source_and_benchmark as p1
from benchmark_table import load_benchmark
from analyze_d9_regression import benchmark_evidence


def uid(i):
    return f"00000000-0000-4000-8000-{i:012d}"


def xml(name, number, location="SE", unit="MJ", group="power", sub="gas"):
    root = ET.Element("ecoSpold")
    dataset = ET.SubElement(root, "dataset", number=str(number))
    info = ET.SubElement(ET.SubElement(dataset, "metaInformation"), "processInformation")
    ET.SubElement(info, "geography", location=location)
    ET.SubElement(info, "referenceFunction", name=name, unit=unit, category=group, subCategory=sub)
    ref = ET.SubElement(ET.SubElement(dataset, "flowData"), "exchange", name=name,
                        number=str(number), unit=unit, location=location)
    ET.SubElement(ref, "outputGroup").text = "0"
    return ET.tostring(root)


def row(name, unit="MJ", group="power", sub="gas", score=1):
    return [name, unit, group, sub, None, None, None, score]


class BenchmarkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.csv = self.root / "benchmark-bafu2025-lcia.csv"
        self.report = self.root / "benchmark-bafu2025-match-report.json"
        (self.root / "raw-diff").mkdir()

    def run_case(self, catalog, sheet):
        book = openpyxl.Workbook()
        tab = book.active
        tab.title = "BAFU_2025"
        tab.append([None] * 7 + ["EF 3.1"])
        tab.append(["Product", "Unit", "Category", "Sub-category 1", "Sub-category 2",
                    "Sub-category 3", "Sub-category 4", "Climate change"])
        for record in sheet:
            tab.append(record)
        data = io.BytesIO()
        book.save(data)
        old, new = self.root / "prior.zip", self.root / "next.zip"
        with ZipFile(old, "w") as a, ZipFile(new, "w") as b, (
            self.root / "raw-diff/process-changes.csv"
        ).open("w", newline="") as fh:
            a.writestr(p1.LCIA_XLSX_MEMBER, data.getvalue())
            writer = csv.writer(fh)
            writer.writerow(["process_uuid", "source_member_old", "source_member_new",
                             "raw_sha256_old", "raw_sha256_new", "review_required",
                             "unit_old", "unit_new", "name_new", "location_new"])
            for index, (before, after) in enumerate(catalog, 1):
                name = f"process_{uid(index)}.xml"
                a.writestr(name, before)
                b.writestr(name, after)
                rf = ET.fromstring(after).find(".//referenceFunction")
                writer.writerow([uid(index), name, name, hashlib.sha256(before).hexdigest(),
                                 hashlib.sha256(after).hexdigest(), True, "MJ", rf.get("unit"),
                                 rf.get("name"), ET.fromstring(after).find(".//geography").get("location")])
        with patch.multiple(p1, ZIP_2025=old, ZIP_2026=new, COMPARE_DIR=self.root):
            summary = p1.build_benchmark_table(self.csv, self.report)
        with self.csv.open() as f:
            result = list(csv.DictReader(f))
        return result, summary

    def test_terminal_marker_with_both_regional_spellings_and_global_case(self):
        catalog = [(xml("Heat {SE} U - SE", 1), xml("Heat", 1)),
                   (xml("Steam {SE} - SE", 2), xml("Steam", 2)),
                   (xml("Demo", 3, "GLO"), xml("Demo", 3, "GLO"))]
        rows, report = self.run_case(catalog, [row("Heat {SE} - SE U"), row("Steam {SE} - SE U"),
                                               row("Demo U", score=0)])
        self.assertEqual([x["process_uuid"] for x in rows], [uid(1), uid(2), uid(3)])
        self.assertEqual(report["unique_matched_uuids"], 3)
        self.assertTrue(all(r["has_2025_to_2026_substantive_change"] == "True" for r in rows))
        self.assertEqual(rows[-1]["EF 3.1 | Climate change"], "0")

    def test_duplicate_rows_and_duplicate_candidates_are_unresolved(self):
        x = xml("Heat {SE}", 1)
        rows, rep = self.run_case([(x,x)], [row("Heat {SE}"), row("Heat {SE}", score=2)])
        self.assertEqual(rep["matched_rows"], 0)
        self.assertFalse(any(r["process_uuid"] for r in rows))
        for order in [[1, 2], [2, 1]]:
            rows, rep = self.run_case([(xml("Heat {SE}", i),x) for i in order], [row("Heat {SE}")])
            self.assertEqual(rep["unmatched_rows"], 1)
            self.assertFalse(rows[0]["process_uuid"])
            self.assertEqual(rows[0]["match_ambiguous_count"], "2")

    def test_exact_claim_beats_marker_in_either_order(self):
        x = xml("Heat {SE} - SE", 1)
        sheet = [row("Heat {SE} - SE"), row("Heat {SE} - SE U")]
        for order in [sheet, sheet[::-1]]:
            rows, _ = self.run_case([(x,xml("Heat",1))], order)
            self.assertEqual({r["Product"]: r["process_uuid"] for r in rows},
                             {"Heat {SE} - SE":uid(1), "Heat {SE} - SE U":""})

    def test_conflicts_do_not_turn_into_name_only_matches(self):
        x = xml("Steam {SE}", 1)
        for values in [row("Steam {SE}", unit="kg"), row("Steam {SE}", group="unrelated"),
                       row("Steam {SE}", sub="coal"), row("Steam {SE}", sub="")]:
            rows, _ = self.run_case([(x,x)], [values])
            self.assertEqual(rows[0]["process_uuid"], "")

    def test_export_unit_labels_never_change_values(self):
        for label, exported in [("Nm3","m3"),("personkm","pkm"),("a","y"),("hr","h"),("unit","p")]:
            x = xml("Gas {SE}", 1, unit=label)
            rows, _ = self.run_case([(x,x)],[row("Gas {SE}", unit=exported, score=-42)])
            self.assertEqual(rows[0]["process_uuid"], uid(1))
            self.assertEqual(rows[0]["Unit"], exported)
            self.assertEqual(rows[0]["EF 3.1 | Climate change"], "-42")

    def test_exact_name_with_conflicting_geography_keeps_review_signal(self):
        x = xml("Steam {CH}", 1, "RER")
        rows, report = self.run_case([(x, x)], [row("Steam {CH}")])
        self.assertEqual(rows[0]["process_uuid"], uid(1))
        self.assertEqual(report["geography_label_conflict_rows"], [3])

    def test_marker_needs_consistent_location_number_and_release(self):
        sheet = [row("Heat {SE} - SE U")]
        x = xml("Heat {SE} - SE", 1)
        for old, new in [(x,xml("Heat",1,"CH")), (x,xml("Other",1)), (x,xml("Heat",2)),
                         (xml("Heat {SE} - SE",1,"CH"),xml("Heat",1)),
                         (xml("Heat {SE} - DK",1),xml("Heat",1)),
                         (x,xml("Heat",1,unit="kg")), (x,xml("Heat",1,sub="coal"))]:
            rows, _ = self.run_case([(old,new)],sheet)
            self.assertEqual(rows[0]["process_uuid"], "")


    def test_ambiguous_marker_cannot_be_decided_by_zip_order(self):
        old = ["Heat {SE} U - SE", "Heat {SE} - SE"]
        for names in (old, old[::-1]):
            catalog = [(xml(name, i), xml("Heat", i)) for i, name in enumerate(names, 1)]
            rows, report = self.run_case(catalog, [row("Heat {SE} - SE U")])
            self.assertFalse(rows[0]["process_uuid"])
            self.assertEqual(report["ambiguous_samples"][0]["reason"], "ambiguous_source")

    def test_unverified_marker_does_not_hide_a_missing_identity(self):
        x = xml("Steam {SE} - SE", 1)
        self.run_case([(x,xml("Steam",1))], [row("Steam {SE} - SE U")])
        path = self.root / "raw-diff/process-changes.csv"
        path.write_text(path.read_text().replace(hashlib.sha256(x).hexdigest(), "0"*64))
        with patch.multiple(p1, ZIP_2025=self.root / "prior.zip", ZIP_2026=self.root / "next.zip",
                            COMPARE_DIR=self.root):
            report = p1.build_benchmark_table(self.csv, self.report)
        self.assertEqual(report["matched_rows"], 0)

    def test_counts_are_derived_from_rows_and_bound_to_the_report(self):
        x = xml("Steam {SE}", 1)
        self.run_case([(x,x)], [row("Steam {SE}"),row("Missing {SE}")])
        metric, status, note = benchmark_evidence(
            self.root, {"inputs":{"candidate":{"non_xml_attachments":9}}})
        self.assertEqual(metric["official_2025_lcia_xlsx_matched"], 1)
        self.assertEqual(metric["official_2025_lcia_xlsx_rows"], 2)
        self.assertEqual(metric["2026_zip_attachments"], 9)
        self.assertEqual(status, "部分解决")
        self.assertIn("50.0000%", note)
        self.csv.write_bytes(self.csv.read_bytes().replace(b"Missing",b"Changed"))
        with self.assertRaisesRegex(ValueError,"disagree"):
            load_benchmark(self.root)
        self.csv.unlink()
        metric, status, _ = benchmark_evidence(self.root,{})
        self.assertIsNone(metric["official_2025_lcia_xlsx_matched"])
        self.assertIsNone(metric["2026_zip_attachments"])
        self.assertEqual(status, "仍存在")

    def test_duplicate_or_ambiguous_legacy_mapping_is_rejected(self):
        x = xml("Steam {SE}", 1)
        y = xml("Heat {SE}", 2)
        self.run_case([(x,x),(y,y)], [row("Steam {SE}"),row("Heat {SE}")])
        self.report.unlink()
        original = self.csv.read_text()
        self.csv.write_text(original.replace(uid(2),uid(1)))
        with self.assertRaisesRegex(ValueError,"Duplicate benchmark process"):
            load_benchmark(self.root)
        self.csv.write_text(original.replace("exact_name_unit_cat_subcat","exact_name_ambiguous"))
        with self.assertRaisesRegex(ValueError,"Unresolved benchmark"):
            load_benchmark(self.root)
        self.csv.write_text(original.replace("4,"+uid(2),"3,"+uid(2)))
        with self.assertRaisesRegex(ValueError,"duplicate workbook row"):
            load_benchmark(self.root)

    def test_exact_duplicate_leaf_is_distinct_from_conflicting_subcategory(self):
        x = xml("Steam {SE}", 1, sub="fuel\\gas")
        same = row("Steam {SE}", sub="fuel")
        same[4:6] = ["gas","gas"]
        rows, _ = self.run_case([(x,x)],[same])
        self.assertEqual(rows[0]["process_uuid"], uid(1))
        same[5] = "wood"
        rows, _ = self.run_case([(x,x)],[same])
        self.assertFalse(rows[0]["process_uuid"])


if __name__ == "__main__":
    unittest.main()
