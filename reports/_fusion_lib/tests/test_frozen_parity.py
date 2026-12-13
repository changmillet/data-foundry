"""Offline regressions for the independent frozen reference solve."""
import math
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

import numpy as np
from scipy import sparse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _fusion_lib import parity


def exchange(i, fid, amount, direction="Output", version="1", **kw):
    return {"@dataSetInternalID": str(i), "referenceToFlowDataSet": {
        "@refObjectId": fid, "@version": version}, "exchangeDirection": direction,
        "resultingAmount": amount, "meanAmount": 999, **kw}


def process(name, *items, location="RER", volume=None):
    return SimpleNamespace(process_id=name, version="1", doc={"processDataSet": {
        "processInformation": {"quantitativeReference": {"referenceToReferenceFlow": "0"},
            "geography": {"locationOfOperationSupplyOrProduction": {"@location": location}}},
        "volume": volume, "exchanges": {"exchange": list(items)}}})


def calculate(rows):
    vmr = SimpleNamespace(
        parse_location_descriptor=lambda raw: SimpleNamespace(
            canonical=raw.upper() if raw else None, country_code="CH" if raw and raw.upper() == "CH" else None,
            is_global=False, region_group="Europe" if raw == "RER" else None),
        provider_geography_tier_rank=lambda anchor, loc: 1 if anchor == "CH" == loc else 2,
        parse_annual_supply_or_production_volume=lambda doc: doc["processDataSet"]["volume"],
    )
    return parity.solve(rows, {"p": "Product flow", "q": "Product flow", "f": "Elementary flow",
                               "w": "Waste flow"}, {("f", "1", "OUTPUT"): {"impact": 1e16}},
                        ["impact"], vmr)


class TestFrozenParity(unittest.TestCase):
    def test_prefer_resulting_amount_volume_and_exact_revisions(self):
        rows = [
            process("a", exchange(0, "p", 2), exchange(1, "f", 2e-16)),
            process("b", exchange(0, "p", 1), exchange(1, "f", 3e-16), location="CH", volume=3),
            process("c", exchange(0, "q", 2), exchange(1, "p", 2, "Input"),
                    exchange(2, "p", 8, "Input", version="2"),
                    exchange(3, "f", 8, version="2"), exchange(4, "f", 1, "Input")),
        ]
        result = calculate(rows)
        self.assertEqual(result.cutoffs, 1)
        np.testing.assert_allclose(result.scores["impact"], [1, 3, 2.5])
        rows[2].doc["processDataSet"]["exchanges"]["exchange"][1]["location"] = "CH"
        self.assertAlmostEqual(calculate(rows).scores["impact"][2], 3)

    def test_exchange_geography_uses_first_nonempty_value_then_consumer_fallback(self):
        for raw, expected in [
            ("plant floor", 3), ("水厂废物", 3), ({"#text": "RER"}, 2),
            ([None, " ", {"@location": " RER "}], 2), (["unknown", "RER"], 3),
            ({"@location": None, "#text": "RER"}, 3), ("ch", 3),
        ]:
            with self.subTest(raw=raw):
                rows = [
                    process("a", exchange(0, "p", 1), exchange(1, "f", 1e-16)),
                    process("b", exchange(0, "p", 1), exchange(1, "f", 3e-16), location="CH"),
                    process("c", exchange(0, "q", 1), exchange(1, "p", 1, "Input", location=raw), location="CH"),
                ]
                self.assertAlmostEqual(calculate(rows).scores["impact"][2], expected)

    def test_provider_total_uses_binary64_order_and_scales_only_on_overflow(self):
        def split(volumes):
            providers = [process(str(i), exchange(0, "p", 1), volume=v)
                         for i, v in enumerate(volumes)]
            output = process("c", exchange(0, "q", 1), exchange(1, "p", 1, "Input"))
            return calculate([*providers, output]).supply.toarray()[:-1, -1]

        np.testing.assert_array_equal(split([1e16, 1, 1]), [1, 1e-16, 1e-16])
        np.testing.assert_array_equal(split([1e308, 1e308]), [0.5, 0.5])

    def test_signed_credit_and_opposing_residuals(self):
        result = calculate([
            process("a", exchange(0, "p", 1), exchange(1, "f", 1e-16)),
            process("w", exchange(0, "w", 1, "Input"), exchange(1, "f", 2e-16)),
            process("b", exchange(0, "q", 1), exchange(1, "p", -1, "Input"),
                    exchange(2, "w", -2), exchange(3, "q", 1, "Input"),
                    exchange(4, "q", -1 + 1e-14, "Input")),
        ])
        self.assertEqual(result.cutoffs, 0)
        self.assertEqual(result.supply.nnz, 2)
        self.assertAlmostEqual(result.scores["impact"][2], -5)

    def test_allocation_sparse_zero_and_tiny_term(self):
        declaration = {"allocation": {"@internalReferenceToCoProduct": "2", "@allocatedFraction": "100"}}
        r = process("a", exchange(0, "p", 1), exchange(1, "f", 1, allocations=declaration),
                    exchange(2, "q", 1), exchange(3, "f", 1e-16))
        self.assertAlmostEqual(calculate([r]).scores["impact"][0], 1)
        declaration["allocation"]["@allocatedFraction"] = "25"
        with self.assertRaises(ValueError):
            calculate([r])

    def test_legacy_output_shares_apply_once_and_cannot_mix_with_targeted(self):
        row = process("a", exchange(0, "p", 2, allocations={"allocation": {"@allocatedFraction": "25%"}}),
                      exchange(1, "q", 1, allocations={"allocation": {"@allocatedFraction": 75}}),
                      exchange(2, "f", 8e-16))
        self.assertAlmostEqual(calculate([row]).scores["impact"][0], 1.0)
        item = row.doc["processDataSet"]["exchanges"]["exchange"][2]
        item["allocations"] = {"allocation": {"@internalReferenceToCoProduct": "0", "@allocatedFraction": 100}}
        with self.assertRaisesRegex(ValueError, "mixed"):
            calculate([row])

    def test_invalid_quantities_and_duplicate_ids_are_not_imputed(self):
        for amount in [0, float("nan"), float("inf"), None]:
            with self.assertRaises(ValueError):
                calculate([process("a", exchange(0, "p", amount))])
        with self.assertRaises(ValueError):
            calculate([process("a", exchange(0, "p", 1), exchange(0, "f", 1))])

    def test_factor_defaults_are_versioned_and_duplicate_values_fail(self):
        entry = {"@refObjectId": "f", "@version": "1", "exchangeDirection": "Output",
                 "factor": [{"key": "k", "value": 2}]}
        alternate = dict(entry, **{"@version": "2", "factor": [{"key": "k", "value": 3},
                                                               {"key": "k", "value": 4}]})
        cache = {"a": entry, "b": alternate}
        override = {"methods": [{"method_id": "k", "factor_count": 3, "default_count": 2, "alternatives": [
            {"flow_id": "f", "flow_version": "2", "direction": "Output", "value_bits": "4008000000000000", "alternative_count": 2}]}]}
        values = parity.static_factors(cache, override, ["k"])
        self.assertEqual(values[("f", "1", "OUTPUT")]["k"], 2)
        self.assertEqual(values[("f", "2", "OUTPUT")]["k"], 3)
        override["methods"][0]["alternatives"][0]["value_bits"] = "4000000000000000"
        with self.assertRaises(ValueError):
            parity.static_factors(cache, override, ["k"])
        override["methods"][0]["alternatives"] = []
        with self.assertRaises(ValueError):
            parity.static_factors(cache, override, ["k"])

    def test_refinement_recovers_small_residual_and_rejects_nonfinite(self):
        m = sparse.csc_matrix([[1.0, 1e16, 0.0], [0, 1.0, 0.0], [0, 1.0, 1.0]])
        x = parity.solve_transposed(m, np.array([[1.0], [1e16], [-1.0]]))
        self.assertTrue(math.isclose(x[1, 0], 1))
        with self.assertRaises(ValueError):
            parity.solve_transposed(m, np.array([[1.0], [np.nan], [2.0]]))
