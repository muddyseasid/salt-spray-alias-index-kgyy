"""Welford online spray uniformity calibrator with batch-invariant masking."""

from .contracts import (
    BatchCalibrationResult,
    CalibratorError,
    FitCalibratedScore,
    SpraySensorSeries,
    WelfordMetricSummary,
)
from .service import (
    SprayFitCalibratorService,
    welford_reduce,
    welford_reduce_decimal_oracle,
)

__all__ = [
    "BatchCalibrationResult",
    "CalibratorError",
    "FitCalibratedScore",
    "SprayFitCalibratorService",
    "SpraySensorSeries",
    "WelfordMetricSummary",
    "welford_reduce",
    "welford_reduce_decimal_oracle",
]
