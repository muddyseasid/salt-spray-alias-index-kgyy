"""Contracts and environmental bucketizers for corrosion chamber bitmap segments."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class BitmapCacheError(Exception):
    """Base error for bitmap segment operations."""


class StaleBitmapViewError(BitmapCacheError):
    """Raised when a query targets an outdated config_hash generation."""

    def __init__(self, requested_hash: str, active_hash: str) -> None:
        super().__init__(
            f"STALE_CONFIG_HASH: requested {requested_hash!r}, active {active_hash!r}"
        )
        self.requested_hash = requested_hash
        self.active_hash = active_hash


def nacl_bucket(nacl_pct: float) -> str:
    """Map NaCl concentration percentage into discrete inverted index buckets."""
    val = float(nacl_pct)
    if val < 4.5:
        return "NACL_LOW"
    if val <= 5.5:
        return "NACL_STD_5"
    return "NACL_HIGH"


def temp_bucket(temp_c: float) -> str:
    """Map chamber operating temperature (Celsius) into discrete buckets."""
    val = float(temp_c)
    if val < 30.0:
        return "TEMP_COOL"
    if val <= 40.0:
        return "TEMP_35C"
    return "TEMP_50C_PLUS"


def humidity_bucket(humidity_pct: float) -> str:
    """Map relative humidity percentage into discrete saturation bands."""
    val = float(humidity_pct)
    if val < 90.0:
        return "RH_MODERATE"
    if val < 97.5:
        return "RH_SATURATED"
    return "RH_DENSE_FOG"


@dataclass(frozen=True)
class ChamberSlotRecord:
    """Indexed chamber slot entry materialized for bitmap and search scoring."""

    chamber_id: str
    slot_id: str
    standard: str
    nacl_pct: float
    temp_c: float
    humidity_pct: float
    bay_zone: str
    nozzle_channel: str
    avail_start: int
    avail_end: int
    fit_score: float = 0.5
    status: str = "OPEN"
    fallout_series: tuple[float, ...] = (1.5,)
    pressure_series: tuple[float, ...] = (98.0,)
    temp_series: tuple[float, ...] = (35.0,)

    @property
    def doc_key(self) -> str:
        """Stable composite document identifier."""
        return f"{self.chamber_id}::{self.slot_id}"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChamberSlotRecord":
        """Create a ChamberSlotRecord from a normalized dictionary."""
        return cls(
            chamber_id=str(raw["chamber_id"]).strip().upper(),
            slot_id=str(raw["slot_id"]).strip().upper(),
            standard=str(raw["standard"]).strip().upper(),
            nacl_pct=float(raw["nacl_pct"]),
            temp_c=float(raw["temp_c"]),
            humidity_pct=float(raw["humidity_pct"]),
            bay_zone=str(raw.get("bay_zone", "BAY_A")).strip().upper(),
            nozzle_channel=str(raw.get("nozzle_channel", "MANIFOLD_0")).strip().upper(),
            avail_start=int(raw["avail_start"]),
            avail_end=int(raw["avail_end"]),
            fit_score=float(raw.get("fit_score", 0.5)),
            status=str(raw.get("status", "OPEN")).strip().upper(),
            fallout_series=tuple(float(x) for x in raw.get("fallout_series", [1.5])),
            pressure_series=tuple(float(x) for x in raw.get("pressure_series", [98.0])),
            temp_series=tuple(float(x) for x in raw.get("temp_series", [raw["temp_c"]])),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize record into a JSON-friendly dictionary."""
        return {
            "chamber_id": self.chamber_id,
            "slot_id": self.slot_id,
            "standard": self.standard,
            "nacl_pct": self.nacl_pct,
            "temp_c": self.temp_c,
            "humidity_pct": self.humidity_pct,
            "bay_zone": self.bay_zone,
            "nozzle_channel": self.nozzle_channel,
            "avail_start": self.avail_start,
            "avail_end": self.avail_end,
            "fit_score": self.fit_score,
            "status": self.status,
            "fallout_series": list(self.fallout_series),
            "pressure_series": list(self.pressure_series),
            "temp_series": list(self.temp_series),
        }


@dataclass(frozen=True)
class BitmapQueryFilter:
    """Filter predicates evaluated via bitwise inverted index intersection."""

    standard: str | None = None
    nacl_band: str | None = None
    temp_band: str | None = None
    humidity_band: str | None = None
    bay_zone: str | None = None
    nozzle_channel: str | None = None
    expected_config_hash: str | None = None

    def signature(self) -> tuple[str | None, ...]:
        """Return a hashable tuple key for read-view caching."""
        return (
            self.standard,
            self.nacl_band,
            self.temp_band,
            self.humidity_band,
            self.bay_zone,
            self.nozzle_channel,
        )


@dataclass
class BitmapSegmentSnapshot:
    """Generation-bound inverted bitmap segment over active chamber slots."""

    epoch_id: int
    config_hash: str
    records: tuple[ChamberSlotRecord, ...]
    standard_bits: dict[str, int] = field(default_factory=dict)
    nacl_bits: dict[str, int] = field(default_factory=dict)
    temp_bits: dict[str, int] = field(default_factory=dict)
    humidity_bits: dict[str, int] = field(default_factory=dict)
    bay_bits: dict[str, int] = field(default_factory=dict)
    channel_bits: dict[str, int] = field(default_factory=dict)
    all_open_mask: int = 0


@dataclass(frozen=True)
class IndexBuildStats:
    """Summary metrics emitted when a bitmap segment is built or invalidated."""

    epoch_id: int
    config_hash: str
    slot_count: int
    posting_terms: int
    invalidated_entries: int = 0
