"""Unit tests for spray_fit_calibrator Welford stability and batch invariance."""

from __future__ import annotations

import unittest

from salt_spray_index.spray_fit_calibrator.contracts import (
    CalibratorError,
    SpraySensorSeries,
)
from salt_spray_index.spray_fit_calibrator.service import (
    SprayFitCalibratorService,
    welford_reduce,
    welford_reduce_decimal_oracle,
)


class TestSprayFitCalibrator(unittest.TestCase):
    """Verify Welford numerical stability, div-by-zero protection, and batch invariance."""

    def test_welford_high_offset_parity_with_decimal_oracle(self) -> None:
        values = [1_000_000.0 + i * 1e-4 for i in (1.0, 2.0, 1.5, 1.2, 1.8, 1.4)]
        actual = welford_reduce(values, eps=1e-9)
        oracle = welford_reduce_decimal_oracle(values, eps=1e-9)
        self.assertGreaterEqual(actual.variance, 0.0)
        self.assertLess(abs(actual.mean - oracle.mean), 1e-9)
        self.assertLess(abs(actual.variance - oracle.variance), 1e-9)
        self.assertLess(abs(actual.stddev - oracle.stddev), 1e-9)

    def test_zero_variance_constant_series_guards_div_by_zero(self) -> None:
        svc = SprayFitCalibratorService(eps=1e-9)
        series = SpraySensorSeries(
            chamber_id="CH-CONST-01",
            slot_id="SLOT-1",
            fallout_series=(1.5, 1.5, 1.5, 1.5),
            pressure_series=(100.0, 100.0, 100.0, 100.0),
            temp_series=(35.0, 35.0, 35.0, 35.0),
        )
        score = svc.score_single(series)
        self.assertTrue(score.zero_variance_guarded)
        self.assertAlmostEqual(score.fallout_stats.variance, 0.0, places=12)
        self.assertGreater(score.fallout_stats.stddev, 0.0)
        self.assertGreater(score.fit_score, 0.99)

        z_vals = svc.z_normalize_channel(series.fallout_series)
        self.assertEqual(z_vals, [0.0, 0.0, 0.0, 0.0])

    def test_batch_invariance_with_mixed_padding(self) -> None:
        svc = SprayFitCalibratorService()
        short_unpadded = SpraySensorSeries(
            chamber_id="CH-SHORT",
            slot_id="S1",
            fallout_series=(1.48, 1.51, 1.50),
            pressure_series=(98.1, 98.3),
            temp_series=(35.0, 35.1, 34.9),
        )
        short_padded = SpraySensorSeries(
            chamber_id="CH-SHORT",
            slot_id="S1",
            fallout_series=(1.48, 1.51, 1.50, -999.0, 0.0, 0.0, 0.0, 0.0),
            pressure_series=(98.1, 98.3, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            temp_series=(35.0, 35.1, 34.9, 999.0, 0.0, 0.0, 0.0, 0.0),
            fallout_mask=(True, True, True, False, False, False, False, False),
            pressure_mask=(True, True, False, False, False, False, False, False),
            temp_mask=(True, True, True, False, False, False, False, False),
        )
        long_neighbor = SpraySensorSeries(
            chamber_id="CH-LONG",
            slot_id="S2",
            fallout_series=(2.4, 2.6, 2.5, 2.7, 2.3, 2.8, 2.5, 2.4),
            pressure_series=(115.0, 118.0, 112.0, 120.0, 114.0, 119.0, 113.0, 117.0),
            temp_series=(50.0, 51.0, 49.5, 50.5, 50.2, 50.8, 49.9, 50.1),
        )

        single_score = svc.score_single(short_unpadded)
        batch_result = svc.score_batch([short_padded, long_neighbor, short_padded])

        self.assertEqual(batch_result.batch_size, 3)
        self.assertLess(abs(batch_result.scores[0].fit_score - single_score.fit_score), 1e-12)
        self.assertLess(abs(batch_result.scores[2].fit_score - single_score.fit_score), 1e-12)
        self.assertLess(abs(batch_result.scores[0].fallout_stats.mean - single_score.fallout_stats.mean), 1e-12)

    def test_empty_mask_returns_safe_zero_fit_score(self) -> None:
        svc = SprayFitCalibratorService()
        masked_out = SpraySensorSeries(
            chamber_id="CH-EMPTY",
            slot_id="S1",
            fallout_series=(1.5, 1.6),
            pressure_series=(98.0,),
            temp_series=(35.0,),
            fallout_mask=(False, False),
        )
        res = svc.score_single(masked_out)
        self.assertEqual(res.fallout_stats.count, 0)
        self.assertEqual(res.fit_score, 0.0)
        self.assertTrue(res.zero_variance_guarded)

    def test_invalid_mask_length_and_non_finite_raise_error(self) -> None:
        with self.assertRaises(CalibratorError):
            SpraySensorSeries(
                chamber_id="CH-BAD",
                slot_id="S1",
                fallout_series=(1.5, 1.6),
                pressure_series=(98.0,),
                temp_series=(35.0,),
                fallout_mask=(True,),
            )
        with self.assertRaises(CalibratorError):
            welford_reduce([1.5, float("nan"), 1.6])

    def test_z_normalize_preserves_masked_positions_as_zero(self) -> None:
        normed = SprayFitCalibratorService.z_normalize_channel(
            [10.0, 20.0, 999.0],
            valid_mask=[True, True, False],
        )
        self.assertAlmostEqual(normed[0], -normed[1], places=9)
        self.assertEqual(normed[2], 0.0)

    def test_serialization_contains_all_channel_stats(self) -> None:
        svc = SprayFitCalibratorService()
        score = svc.score_single(
            SpraySensorSeries.from_dict(
                {
                    "chamber_id": "CH-SER",
                    "slot_id": "S1",
                    "fallout_series": [1.4, 1.6],
                    "pressure_series": [98.0, 99.0],
                    "temp_series": [35.0, 35.2],
                }
            )
        ).to_dict()
        self.assertIn("fallout", score)
        self.assertIn("pressure", score)
        self.assertIn("temp", score)
        self.assertEqual(score["fallout"]["count"], 2)
