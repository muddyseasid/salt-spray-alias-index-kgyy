"""Data contracts and half-open [start, end) window primitives for nozzle faults."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID_FAULT_CODES = frozenset({
    "CLOGGED_NOZZLE",
    "FALLOUT_DRIFT",
    "PRESSURE_DROP",
    "HEATER_FAULT",
    "SATURATOR_LOW",
})


class NozzleFaultError(ValueError):
    """Raised when a nozzle revocation window or fault payload is invalid."""


@dataclass(frozen=True)
class HalfOpenWindow:
    """Strict half-open time interval [start_ts, end_ts) in UTC seconds."""

    start_ts: int
    end_ts: int

    def __post_init__(self) -> None:
        if int(self.start_ts) >= int(self.end_ts):
            raise NozzleFaultError(
                f"INVALID_HALF_OPEN_WINDOW: start_ts ({self.start_ts}) must be < end_ts ({self.end_ts})"
            )

    @property
    def duration_sec(self) -> int:
        """Exact duration in seconds without boundary double counting."""
        return self.end_ts - self.start_ts

    def contains_ts(self, ts: int) -> bool:
        """Return True iff start_ts <= ts < end_ts."""
        return self.start_ts <= ts < self.end_ts

    def overlaps(self, other: "HalfOpenWindow") -> bool:
        """Return True iff two half-open intervals share a non-empty intersection."""
        return self.start_ts < other.end_ts and other.start_ts < self.end_ts

    def intersection(self, other: "HalfOpenWindow") -> "HalfOpenWindow | None":
        """Return the overlapping half-open sub-interval, or None when disjoint."""
        lo = max(self.start_ts, other.start_ts)
        hi = min(self.end_ts, other.end_ts)
        return HalfOpenWindow(lo, hi) if lo < hi else None


@dataclass(frozen=True)
class NozzleFaultTombstone:
    """Emergency revocation tombstone blocking a chamber during [start_ts, end_ts)."""

    revoke_id: str
    chamber_id: str
    fault_code: str
    start_ts: int
    end_ts: int
    epoch_id: int = 1
    active: bool = True
    created_ts: int = 0
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.revoke_id.strip():
            raise NozzleFaultError("MISSING_REVOKE_ID: revoke_id must be non-empty")
        if not self.chamber_id.strip():
            raise NozzleFaultError("MISSING_CHAMBER_ID: chamber_id must be non-empty")
        if self.fault_code not in VALID_FAULT_CODES:
            raise NozzleFaultError(f"INVALID_FAULT_CODE: {self.fault_code!r}")
        HalfOpenWindow(self.start_ts, self.end_ts)

    @property
    def window(self) -> HalfOpenWindow:
        """Return the strict half-open revocation window."""
        return HalfOpenWindow(self.start_ts, self.end_ts)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_epoch: int = 1) -> "NozzleFaultTombstone":
        """Validate and parse a tombstone from a dictionary payload."""
        if not isinstance(raw, dict):
            raise NozzleFaultError("INVALID_REVOKE_PAYLOAD: payload must be an object")
        revoke_id = str(raw.get("revoke_id", "")).strip()
        chamber_id = str(raw.get("chamber_id", "")).strip().upper()
        fault_code = str(raw.get("fault_code", "")).strip().upper()
        start_ts = int(raw["start_ts"])
        end_ts = int(raw["end_ts"])
        return cls(
            revoke_id=revoke_id,
            chamber_id=chamber_id,
            fault_code=fault_code,
            start_ts=start_ts,
            end_ts=end_ts,
            epoch_id=int(raw.get("epoch_id", default_epoch)),
            active=bool(raw.get("active", True)),
            created_ts=int(raw.get("created_ts", 0)),
            notes=str(raw.get("notes", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize tombstone into a JSON-compatible dictionary."""
        return {
            "revoke_id": self.revoke_id,
            "chamber_id": self.chamber_id,
            "fault_code": self.fault_code,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "epoch_id": self.epoch_id,
            "active": self.active,
            "created_ts": self.created_ts,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class RevocationAudit:
    """Summary of a chamber availability check against fault tombstones."""

    chamber_id: str
    requested_window: HalfOpenWindow
    blocked: bool
    blocking_revokes: tuple[str, ...]
    remaining_windows: tuple[HalfOpenWindow, ...]
    revoked_duration_sec: int
