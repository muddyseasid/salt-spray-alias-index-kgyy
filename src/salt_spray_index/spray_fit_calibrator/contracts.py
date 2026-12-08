"""Contracts for spray sensor telemetry and batch-invariant Welford calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CalibratorError(ValueError):
    """Raised when sensor telemetry series or masks are malformed."""


@dataclass(frozen=True)
class WelfordMetricSummary:
    """Single-pass online statistics for one sensor channel."""

    count: int
    mean: float
    variance: float
    stddev: float
    zero_variance_guarded: bool


@dataclass(frozen=True)
class SpraySensorSeries:
    """Per-chamber sensor readings with optional per-step validity masks."""

    chamber_id: str
    slot_id: str
    fallout_series: tuple[float, ...]
    pressure_series: tuple[float, ...]
    temp_series: tuple[float, ...]
    fallout_mask: tuple[bool, ...] | None = None
    pressure_mask: tuple[bool, ...] | None = None
    temp_mask: tuple[bool, ...] | None = None

    def __post_init__(self) -> None:
        if not self.chamber_id.strip():
            raise CalibratorError("EMPTY_CHAMBER_ID: chamber_id is required")
        pairs = (
            ("fallout", self.fallout_series, self.fallout_mask),
            ("pressure", self.pressure_series, self.pressure_mask),
            ("temp", self.temp_series, self.temp_mask),
        )
        for name, values, mask in pairs:
            if mask is not None and len(mask) != len(values):
                raise CalibratorError(
                    f"MASK_LENGTH_MISMATCH: {name} series len {len(values)} != mask len {len(mask)}"
                )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SpraySensorSeries":
        """Build a validated SpraySensorSeries from a JSON-like object."""
        if not isinstance(raw, dict):
            raise CalibratorError("INVALID_SERIES_PAYLOAD: expected object")
        f_vals = tuple(float(x) for x in raw.get("fallout_series", [1.5]))
        p_vals = tuple(float(x) for x in raw.get("pressure_series", [98.0]))
        t_vals = tuple(float(x) for x in raw.get("temp_series", [35.0]))
        f_mask = tuple(bool(x) for x in raw["fallout_mask"]) if raw.get("fallout_mask") is not None else None
        p_mask = tuple(bool(x) for x in raw["pressure_mask"]) if raw.get("pressure_mask") is not None else None
        t_mask = tuple(bool(x) for x in raw["temp_mask"]) if raw.get("temp_mask") is not None else None
        return cls(
            chamber_id=str(raw.get("chamber_id", "")).strip().upper(),
            slot_id=str(raw.get("slot_id", "SLOT-DEFAULT")).strip().upper(),
            fallout_series=f_vals,
            pressure_series=p_vals,
            temp_series=t_vals,
            fallout_mask=f_mask,
            pressure_mask=p_mask,
            temp_mask=t_mask,
        )


@dataclass(frozen=True)
class FitCalibratedScore:
    """Calibrated chamber spray fitness score with per-channel Welford diagnostics."""

    chamber_id: str
    slot_id: str
    fit_score: float
    fallout_z_dev: float
    fallout_stats: WelfordMetricSummary
    pressure_stats: WelfordMetricSummary
    temp_stats: WelfordMetricSummary
    zero_variance_guarded: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize calibrated score and summary statistics."""
        return {
            "chamber_id": self.chamber_id,
            "slot_id": self.slot_id,
            "fit_score": self.fit_score,
            "fallout_z_dev": self.fallout_z_dev,
            "zero_variance_guarded": self.zero_variance_guarded,
            "fallout": {
                "count": self.fallout_stats.count,
                "mean": self.fallout_stats.mean,
                "variance": self.fallout_stats.variance,
                "stddev": self.fallout_stats.stddev,
            },
            "pressure": {
                "count": self.pressure_stats.count,
                "mean": self.pressure_stats.mean,
                "variance": self.pressure_stats.variance,
                "stddev": self.pressure_stats.stddev,
            },
            "temp": {
                "count": self.temp_stats.count,
                "mean": self.temp_stats.mean,
                "variance": self.temp_stats.variance,
                "stddev": self.temp_stats.stddev,
            },
        }


@dataclass
class BatchCalibrationResult:
    """Output container preserving per-sample independence across mixed-length batches."""

    batch_size: int
    scores: list[FitCalibratedScore] = field(default_factory=list)
