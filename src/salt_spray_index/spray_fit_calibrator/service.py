"""Welford single-pass reduction and batch-invariant chamber spray fit scoring."""

from __future__ import annotations

import math
from decimal import Decimal, getcontext
from typing import Sequence

from .contracts import (
    BatchCalibrationResult,
    CalibratorError,
    FitCalibratedScore,
    SpraySensorSeries,
    WelfordMetricSummary,
)


def welford_reduce(
    values: Sequence[float],
    valid_mask: Sequence[bool] | None = None,
    eps: float = 1e-9,
) -> WelfordMetricSummary:
    """Compute mean and variance in one numerically stable pass over masked values."""
    if eps <= 0.0:
        raise CalibratorError(f"INVALID_EPS: eps must be > 0, got {eps}")
    if valid_mask is not None and len(valid_mask) != len(values):
        raise CalibratorError("MASK_LENGTH_MISMATCH: valid_mask length must equal values length")

    count = 0
    mean = 0.0
    m2 = 0.0
    for idx, raw_val in enumerate(values):
        if valid_mask is not None and not valid_mask[idx]:
            continue
        x = float(raw_val)
        if not math.isfinite(x):
            raise CalibratorError(f"NON_FINITE_SENSOR_VALUE: value at index {idx} is {x!r}")
        count += 1
        delta = x - mean
        mean += delta / count
        delta2 = x - mean
        m2 += delta * delta2

    if count == 0:
        return WelfordMetricSummary(
            count=0,
            mean=0.0,
            variance=0.0,
            stddev=math.sqrt(eps),
            zero_variance_guarded=True,
        )

    variance = max(0.0, m2 / count)
    guarded = variance <= eps
    stddev = math.sqrt(variance + eps)
    return WelfordMetricSummary(
        count=count,
        mean=mean,
        variance=variance,
        stddev=stddev,
        zero_variance_guarded=guarded,
    )


def welford_reduce_decimal_oracle(
    values: Sequence[float],
    valid_mask: Sequence[bool] | None = None,
    eps: float = 1e-9,
) -> WelfordMetricSummary:
    """High-precision Decimal reference reduction for numerical parity verification."""
    getcontext().prec = 50
    filtered = [
        Decimal(str(v))
        for idx, v in enumerate(values)
        if valid_mask is None or valid_mask[idx]
    ]
    eps_dec = Decimal(str(eps))
    n = len(filtered)
    if n == 0:
        return WelfordMetricSummary(
            count=0,
            mean=0.0,
            variance=0.0,
            stddev=float(eps_dec.sqrt()),
            zero_variance_guarded=True,
        )
    mean_dec = sum(filtered) / Decimal(n)
    var_dec = sum((x - mean_dec) * (x - mean_dec) for x in filtered) / Decimal(n)
    if var_dec < Decimal("0"):
        var_dec = Decimal("0")
    std_dec = (var_dec + eps_dec).sqrt()
    return WelfordMetricSummary(
        count=n,
        mean=float(mean_dec),
        variance=float(var_dec),
        stddev=float(std_dec),
        zero_variance_guarded=float(var_dec) <= eps,
    )


class SprayFitCalibratorService:
    """Scores nozzle fallout stability and chamber fit with strict batch invariance."""

    def __init__(
        self,
        target_fallout: float = 1.5,
        fallout_tolerance: float = 0.5,
        eps: float = 1e-9,
    ) -> None:
        if fallout_tolerance <= 0.0:
            raise CalibratorError("INVALID_TOLERANCE: fallout_tolerance must be > 0")
        if eps <= 0.0:
            raise CalibratorError("INVALID_EPS: eps must be > 0")
        self.target_fallout = float(target_fallout)
        self.fallout_tolerance = float(fallout_tolerance)
        self.eps = float(eps)

    def score_single(self, series: SpraySensorSeries) -> FitCalibratedScore:
        """Compute a calibrated spray fit score strictly from one sample's valid mask."""
        f_stats = welford_reduce(series.fallout_series, series.fallout_mask, eps=self.eps)
        p_stats = welford_reduce(series.pressure_series, series.pressure_mask, eps=self.eps)
        t_stats = welford_reduce(series.temp_series, series.temp_mask, eps=self.eps)

        if f_stats.count == 0:
            fallout_z_dev = 2.0
            fit_score = 0.0
        else:
            fallout_z_dev = abs(f_stats.mean - self.target_fallout) / math.sqrt(
                self.fallout_tolerance * self.fallout_tolerance + self.eps
            )
            penalty = (
                fallout_z_dev
                + 0.5 * f_stats.stddev
                + 0.05 * p_stats.stddev
                + 0.2 * t_stats.stddev
            )
            fit_score = 1.0 / (1.0 + penalty)

        guarded = (
            f_stats.zero_variance_guarded
            or p_stats.zero_variance_guarded
            or t_stats.zero_variance_guarded
        )
        return FitCalibratedScore(
            chamber_id=series.chamber_id,
            slot_id=series.slot_id,
            fit_score=fit_score,
            fallout_z_dev=fallout_z_dev,
            fallout_stats=f_stats,
            pressure_stats=p_stats,
            temp_stats=t_stats,
            zero_variance_guarded=guarded,
        )

    def score_batch(self, batch: list[SpraySensorSeries]) -> BatchCalibrationResult:
        """Score a mixed-length padded batch with zero cross-sample interference."""
        scores = [self.score_single(item) for item in batch]
        return BatchCalibrationResult(batch_size=len(batch), scores=scores)

    @staticmethod
    def z_normalize_channel(
        values: Sequence[float],
        valid_mask: Sequence[bool] | None = None,
        eps: float = 1e-9,
    ) -> list[float]:
        """Standardize masked sensor points with eps inside sqrt(variance + eps)."""
        stats = welford_reduce(values, valid_mask, eps=eps)
        out: list[float] = []
        for idx, raw_val in enumerate(values):
            if valid_mask is not None and not valid_mask[idx]:
                out.append(0.0)
            else:
                out.append((float(raw_val) - stats.mean) / stats.stddev)
        return out
