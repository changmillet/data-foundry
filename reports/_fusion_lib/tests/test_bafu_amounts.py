"""Source-bound BAFU amounts across the two offline fusion rounds."""
from decimal import Decimal, localcontext
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bafu-fusion"))
try:
    import p3_design_and_sim_all as p3
    import p3b_round2_precision_fusion as second
finally:
    sys.path.remove(str(Path(__file__).resolve().parents[2] / "bafu-fusion"))


class AmountTests(unittest.TestCase):
    def test_nonzero_does_not_round_to_integer_zero(self):
        for x in (1.2e-18, -1.2e-18, 3.1e-13, -3.1e-13, 0.9999999999999):
            with self.subTest(x=x):
                self.assertEqual(Decimal(p3.format_amount_str(x)), Decimal(str(x)))
        self.assertEqual(p3.format_amount_str(-0.0), "0")

    def test_second_round_uses_the_source_digits(self):
        with localcontext() as ctx:
            ctx.prec = 7
            self.assertEqual(Decimal(second.scale_amount_str("1.40849980996119e-10", 3.6)),
                             Decimal("5.070599315860284e-10"))
            self.assertEqual(Decimal(second.scale_amount_str("-3.12345678901234567890123456789e-16", 0.001)),
                             Decimal("-3.12345678901234567890123456789e-19"))
        self.assertEqual(second.scale_amount_str("3.000", 1.0), "3.000")

    def test_neither_round_accepts_invalid_or_unrepresentable_amounts(self):
        for raw, factor in [("nan", 1), ("-Infinity", 3.6), ("", 1), ("1_000", 1),
                            ("1e-320", 1e-10), ("1e308", 1000), ("1", 0), ("1", -1)]:
            with self.subTest(raw=raw, factor=factor):
                with self.assertRaises(ValueError):
                    second.scale_amount_str(raw, factor)
                with self.assertRaises(ValueError):
                    p3.apply_source_amount({"meanAmount": "0", "resultingAmount": "0"}, raw, factor,
                                           relative_tolerance=1e-9)

    def test_source_scaling_has_no_absolute_floor_and_is_idempotent(self):
        for raw, factor, expected, tolerance in [
            ("1.40849980996119e-10", 3.6, "5.070599315860284e-10", 1e-9),
            ("2.03990410579898e-16", 3.6, "7.343654780876328e-16", 1e-9),
            ("-3e-19", 1000, "-3e-16", 1e-9),
            ("7e-15", 0.001, "7e-18", 1e-12),
            ("4e-10", 0.001, "4e-13", 1e-12),
        ]:
            with self.subTest(raw=raw):
                ex = {"meanAmount": raw, "resultingAmount": raw, "exchangeDirection": "Output"}
                self.assertTrue(p3.apply_source_amount(ex, raw, factor, relative_tolerance=tolerance))
                self.assertEqual(Decimal(ex["meanAmount"]), Decimal(expected))
                self.assertEqual(ex["meanAmount"], ex["resultingAmount"])
                self.assertEqual(ex["exchangeDirection"], "Output")
                self.assertFalse(p3.apply_source_amount(ex, raw, factor, relative_tolerance=tolerance))

    def test_preserves_equal_text_and_refuses_inconsistent_records(self):
        for x in ("0.00", "3.60000", "3.600000000001"):
            target = {"meanAmount": x, "resultingAmount": x}
            self.assertFalse(p3.apply_source_amount(target, "0" if x == "0.00" else "1", 3.6,
                                                    relative_tolerance=1e-9))
            self.assertEqual(target, {"meanAmount": x, "resultingAmount": x})
        for extra in ({"resultingAmount": "0"}, {"minimumAmount": "0.1"}, {"referenceToVariable": "var"}):
            ex = {"meanAmount": "1", "resultingAmount": "1", **extra}
            snapshot = ex.copy()
            with self.assertRaises(ValueError):
                p3.apply_source_amount(ex, "1", 3.6, relative_tolerance=1e-9)
            self.assertEqual(snapshot, ex)

    def test_only_the_verified_private_length_transition_changes_the_mapping(self):
        mapping = dict(matched=False, src_unit="km", target_public_unit="km",
                       target_public_fp=p3.PRIV_FP_AMT_KM, amount_scale_from_src=1.0, scale_rule="keep_private")
        p3.reconcile_retained_length(mapping, p3.FP_LENGTH, "m")
        self.assertEqual(mapping["target_public_fp"], p3.FP_LENGTH)
        self.assertEqual(mapping["target_public_unit"], "m")
        self.assertEqual(mapping["amount_scale_from_src"], 1000)
        self.assertEqual(mapping["scale_rule"], "T7_retained_km_to_m")
        snapshot = mapping.copy()
        p3.reconcile_retained_length(mapping, p3.FP_LENGTH, "m")
        self.assertEqual(snapshot, mapping)
        for initial in (dict(mapping, matched=True), dict(mapping, target_public_fp=p3.FP_LENGTH)):
            previous = initial.copy()
            p3.reconcile_retained_length(initial, p3.FP_LENGTH, "m")
            self.assertEqual(previous, initial)
        for bad in (dict(src_unit="m"), dict(target_public_unit="m"), dict(amount_scale_from_src=1000)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                p3.reconcile_retained_length(dict(snapshot, target_public_fp=p3.PRIV_FP_AMT_KM,
                                                target_public_unit="km", amount_scale_from_src=1.0,
                                                scale_rule="keep_private") | bad, p3.FP_LENGTH, "m")

    def test_source_order_is_checked_before_conversion(self):
        sources = [{"ordinal": 0}, {"ordinal": 1}]
        exchanges = [{"@dataSetInternalID": "1"}, {"@dataSetInternalID": "2"}]
        self.assertEqual(list(p3.source_exchanges(exchanges, sources)), list(zip(exchanges, sources)))
        for wrong in (list(reversed(sources)), sources[:1], sources * 2):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                list(p3.source_exchanges(exchanges, wrong))
        with self.assertRaises(ValueError):
            list(p3.source_exchanges(list(reversed(exchanges)), sources))

    def test_second_round_reconnects_the_original_key_using_the_current_amount_unit(self):
        import contextlib
        import io
        from unittest.mock import patch

        def flow(name, kind, prop):
            doc = {
                "modellingAndValidation": {"LCIMethod": {"typeOfDataSet": kind}},
                "flowInformation": {
                    "dataSetInformation": {"name": {"baseName": {"#text": name, "@xml:lang": "en"}}},
                    "quantitativeReference": {"referenceToReferenceFlowProperty": "1"},
                },
                "flowProperties": {"flowProperty": [
                    {"@dataSetInternalID": "1", "referenceToFlowPropertyDataSet": {"@refObjectId": prop}}
                ]},
            }
            return {"json_ordered": {"flowDataSet": doc}, "version": "01.00.000"}

        def process(fid, inputs):
            pivot = {"@dataSetInternalID": "1", "referenceToFlowDataSet": {"@refObjectId": fid}}
            return {"json_ordered": {"processDataSet": {
                "processInformation": {
                    "quantitativeReference": {"referenceToReferenceFlow": "1"},
                    "geography": {"locationOfOperationSupplyOrProduction": {"@location": "CH"}},
                },
                "exchanges": {"exchange": [pivot, *inputs]},
            }}}

        for source_unit, previous, target, expected in [
            ("km", 1000, "m", "0.00000000021"),
            ("km", 1, "m", "0.00000000021"),
            ("tkm", 1, "kg*km", "0.00000000021"),
        ]:
            with self.subTest(unit=source_unit, previous=previous):
                raw = "2.1e-13"
                source = {"number": "55", "name": "Transport", "location": "CH", "unit": source_unit}
                input_ex = {"@dataSetInternalID": "2", "exchangeDirection": "Input",
                            "referenceToFlowDataSet": {"@refObjectId": "private"},
                            "generalComment": {"#text": "Source EcoSpold1 exchange number: 55"},
                            "meanAmount": raw, "resultingAmount": raw}
                mapping = {"matched": False, "src_unit": source_unit, "target_public_unit": source_unit,
                           "amount_scale_from_src": 1.0, "scale_rule": "keep_private",
                           "target_public_fp": p3.PRIV_FP_AMT_KM if previous != 1 else "input"}
                if previous != 1:
                    p3.reconcile_retained_length(mapping, p3.FP_LENGTH, target)
                p3.apply_source_amount(input_ex, raw, mapping["amount_scale_from_src"], relative_tolerance=1e-12)
                state = {
                    "cleaned_procs": {"one": process("own", [input_ex]), "two": process("actual", [])},
                    "cleaned_flows": {"private": flow("Transport", "Elementary flow", mapping["target_public_fp"]),
                                      "actual": flow("Transport", "Product flow", "output")},
                    "src2026": {"one": {"exchanges": [dict(source, group_code="5")]},
                                "two": {"exchanges": [dict(source, group_tag="outputGroup", group_code="0")]}},
                    "ds_num_to_loc": {}, "ds_num_name_to_loc": {}, "platform_ff": {}, "char_platform_pairs": set(),
                    "t4_ef_map": {"private": mapping},
                    "fp_ref_unit": {p3.FP_LENGTH: "m", "input": source_unit, "output": target},
                    "pub_ef_by_id": {
                        second.PUBLIC_WATER_RES_ID: {"en": "Water", "comp": "resources / resources from water"},
                        second.PUBLIC_CO2_AIR_BIOGENIC_ID: {"en": "Carbon dioxide (biogenic)"},
                    },
                }
                with patch.object(p3, "build_cleaned_bafu_state", return_value=state), \
                        patch.object(second.gzip, "open", return_value=io.StringIO()), \
                        contextlib.redirect_stdout(io.StringIO()):
                    result = second.build_round2_state()
                self.assertEqual(input_ex["referenceToFlowDataSet"]["@refObjectId"], "actual")
                self.assertEqual(Decimal(input_ex["meanAmount"]), Decimal(expected))
                self.assertEqual(input_ex["meanAmount"], input_ex["resultingAmount"])
                self.assertEqual(result["r2_proc_changes"]["one"][0]["scale"], 1000 / previous)

    def test_public_remap_does_not_rescale_retained_radioactivity(self):
        evidence = dict(matched=False, src_unit="Bq", target_public_unit="kBq",
                        amount_scale_from_src=0.001, scale_rule="R3_Bq_to_kBq_div1000")
        unit = second.round2_amount_unit("Bq", "kBq", evidence)
        self.assertEqual(second.resolve_r3_unit_scale(unit, "kBq", "radioactivity")[0], 1.0)
        with self.assertRaises(ValueError):
            second.round2_amount_unit("Bq", "kg", evidence)
