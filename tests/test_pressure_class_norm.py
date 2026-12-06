"""Unit tests for M2 pressure_class_norm."""

from __future__ import annotations

import unittest

from hydraulic_hose_query.pressure_class_norm import PressureClassNormService


class TestPressureClassNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = PressureClassNormService()

    def test_psi_to_mpa_and_burst_ratio(self) -> None:
        res = self.svc.normalize(series="SAE100R2AT", dash="08", pressure_value=4000.0, pressure_unit="PSI")
        self.assertEqual(res.canonical_series, "EN853_2SN")
        self.assertIsNotNone(res.envelope)
        assert res.envelope is not None
        self.assertAlmostEqual(res.envelope.working_mpa, 27.579, places=3)
        self.assertAlmostEqual(res.envelope.required_burst_mpa, 27.579 * 4.0, places=2)
        self.assertFalse(res.burst_ratio_ok)  # 27.5 MPa < 27.579 MPa

    def test_bar_to_mpa_exact_conversion(self) -> None:
        res = self.svc.normalize(series="4SP", dash="12", pressure_value=350.0, pressure_unit="bar")
        # Direct short name 4SP resolves to EN856_4SP only when canonicalized; test EN856_4SP
        res2 = self.svc.normalize(series="EN856_4SP", dash="12", pressure_value=350.0, pressure_unit="bar")
        self.assertIsNotNone(res2.envelope)
        assert res2.envelope is not None
        self.assertAlmostEqual(res2.envelope.working_mpa, 35.0, places=4)
        self.assertAlmostEqual(res2.envelope.required_burst_mpa, 140.0, places=4)
        self.assertTrue(res2.burst_ratio_ok)
        self.assertEqual(res.canonical_series, "4SP")

    def test_sae_alias_mapping_to_en_series(self) -> None:
        res = self.svc.normalize(series="SAE100R13", dash="12")
        self.assertEqual(res.canonical_series, "EN856_4SH")
        self.assertIsNotNone(res.series_spec)
        assert res.series_spec is not None
        self.assertEqual(res.series_spec.working_mpa, 42.0)
        self.assertEqual(res.series_spec.burst_mpa, 168.0)

    def test_recommend_compliant_series_filters_low_pressure(self) -> None:
        specs = self.svc.recommend_compliant_series(required_working_mpa=30.0, dash="12")
        series_names = [s.series for s in specs]
        self.assertIn("EN856_4SP", series_names)
        self.assertIn("EN856_4SH", series_names)
        self.assertNotIn("EN853_1SN", series_names)
        self.assertNotIn("EN853_2SN", series_names)

    def test_is_downrate_detection(self) -> None:
        self.assertTrue(self.svc.is_downrate(42.0, 21.5))
        self.assertFalse(self.svc.is_downrate(27.5, 35.0))
        self.assertFalse(self.svc.is_downrate(35.0, 35.0))

    def test_rejects_non_positive_pressure(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.normalize(series="EN856_4SH", dash="12", pressure_value=0.0, pressure_unit="MPa")


if __name__ == "__main__":
    unittest.main()


class TestPressureTableSnapshot(unittest.TestCase):
    """Edition-bound pressure snapshots: dash-exact lookup and whole-table hot swap."""

    def setUp(self) -> None:
        self.table = {
            "EN856_4SH": {"working_mpa": {"12": 42.0, "16": 38.0}, "burst_ratio": 4.0, "min_impulse_cycles": 500000},
            "EN856_4SP": {"working_mpa": {"12": 35.0, "16": 45.0}, "burst_ratio": 4.0, "min_impulse_cycles": 400000},
        }
        self.svc = PressureClassNormService(pressure_overrides=self.table, edition_id="ed-1", config_hash="h1")

    def test_lookup_never_substitutes_other_dash(self) -> None:
        """A series with no rating at the queried dash returns None, not another dash's rating."""
        snap = self.svc.snapshot()
        self.assertEqual(snap.lookup_mpa("EN856_4SH", "12"), 42.0)
        self.assertEqual(snap.lookup_mpa("EN856_4SH", "16"), 38.0)
        self.assertIsNone(snap.lookup_mpa("EN856_4SH", "20"))
        self.assertFalse(snap.has_dash_spec("EN856_4SH", "20"))

    def test_same_series_cross_dash_rating_differs(self) -> None:
        """Same series, different dash -> different rated pressure is observable at the bore."""
        snap = self.svc.snapshot()
        self.assertNotEqual(snap.lookup_mpa("EN856_4SH", "12"), snap.lookup_mpa("EN856_4SH", "16"))

    def test_invalidate_swaps_entire_table_atomically(self) -> None:
        """Reissuing the pressure dictionary changes ratings without leaking the old table."""
        new_table = {
            "EN856_4SH": {"working_mpa": {"12": 44.0}, "burst_ratio": 4.0},
        }
        self.svc.invalidate_edition("ed-2", "h2", pressure_table=new_table)
        snap = self.svc.snapshot()
        self.assertEqual(snap.config_hash, "h2")
        self.assertEqual(snap.lookup_mpa("EN856_4SH", "12"), 44.0)
        # Series absent from the new edition must NOT fall back to the built-in table.
        self.assertFalse(snap.is_series("EN856_4SP"))
        self.assertIsNone(snap.lookup_mpa("EN853_2SN", "12"))

    def test_config_style_working_mpa_by_dash_key(self) -> None:
        """Editions may use the config file's working_mpa_by_dash key."""
        svc = PressureClassNormService(
            pressure_overrides={"EN853_2SN": {"working_mpa_by_dash": {"12": 21.5}}},
            edition_id="ed-cfg",
            config_hash="hcfg",
        )
        self.assertEqual(svc.snapshot().lookup_mpa("EN853_2SN", "12"), 21.5)

    def test_edition_bound_snapshot_carries_identity(self) -> None:
        snap = self.svc.snapshot()
        self.assertEqual(snap.edition_id, "ed-1")
        self.assertEqual(snap.config_hash, "h1")
