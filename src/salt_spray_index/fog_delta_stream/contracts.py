"""Data contracts and validation helpers for salt spray chamber delta events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_STANDARDS = frozenset({"NSS", "AASS", "CASS"})
VALID_EVENT_OPS = frozenset({"UPSERT_SLOT", "UPDATE_UNIFORMITY", "CLOSE_SLOT", "ALIAS_MERGE"})
STANDARD_PREFIX_ORDER = ("CH-NSS-", "CH-AASS-", "CH-CASS-", "CHAMBER-")


class FogDeltaError(ValueError):
    """Raised when a delta event violates schema or physical boundary constraints."""


def normalize_chamber_token(raw_id: str) -> str:
    """Normalize a raw chamber code or alias token to uppercase canonical format."""
    cleaned = str(raw_id or "").strip().upper().replace(" ", "_")
    if not cleaned:
        raise FogDeltaError("EMPTY_CHAMBER_ID: chamber_id must be non-empty")
    return cleaned


def normalize_standard(raw_std: str) -> str:
    """Validate and normalize the corrosion test standard (NSS/AASS/CASS)."""
    std = str(raw_std or "").strip().upper()
    if std not in VALID_STANDARDS:
        raise FogDeltaError(f"INVALID_STANDARD: {raw_std!r} not in {sorted(VALID_STANDARDS)}")
    return std


def representative_rank(token: str) -> tuple[int, str]:
    """Deterministic representative priority key for equivalence class merging."""
    for idx, prefix in enumerate(STANDARD_PREFIX_ORDER):
        if token.startswith(prefix):
            return (idx, token)
    return (len(STANDARD_PREFIX_ORDER), token)


@dataclass(frozen=True)
class ChamberAliasRule:
    """Explicit equivalence declaration mapping multiple chamber aliases to one unit."""

    canonical_id: str
    aliases: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChamberAliasRule":
        """Build a validated alias rule from a JSON dictionary."""
        canonical = normalize_chamber_token(raw.get("canonical_id", ""))
        aliases = tuple(normalize_chamber_token(a) for a in raw.get("aliases", []) if str(a).strip())
        return cls(canonical_id=canonical, aliases=aliases)


@dataclass(frozen=True)
class LateEventPolicy:
    """Watermark and late-arrival tolerance configuration for stream ingestion."""

    watermark_ts: int
    late_window_sec: int = 900

    def __post_init__(self) -> None:
        if self.late_window_sec < 0:
            raise FogDeltaError("INVALID_LATE_WINDOW: late_window_sec must be >= 0")


@dataclass(frozen=True)
class FogDeltaEvent:
    """Normalized incremental chamber slot event from laboratory telemetry."""

    event_id: str
    seq_no: int
    event_ts: int
    op: str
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
    aliases: tuple[str, ...] = ()
    fallout_series: tuple[float, ...] = ()
    pressure_series: tuple[float, ...] = ()
    temp_series: tuple[float, ...] = ()
    late_arrival: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FogDeltaEvent":
        """Parse and validate a raw dictionary into a FogDeltaEvent."""
        if not isinstance(raw, dict):
            raise FogDeltaError("INVALID_EVENT_PAYLOAD: event item must be an object")
        event_id = str(raw.get("event_id", "")).strip()
        if not event_id:
            raise FogDeltaError("MISSING_EVENT_ID: event_id is required")
        op = str(raw.get("op", "UPSERT_SLOT")).strip().upper()
        if op not in VALID_EVENT_OPS:
            raise FogDeltaError(f"INVALID_EVENT_OP: {op!r}")
        seq_no = int(raw["seq_no"])
        event_ts = int(raw["event_ts"])
        if seq_no < 0 or event_ts <= 0:
            raise FogDeltaError("INVALID_EVENT_TIMING: seq_no >= 0 and event_ts > 0 required")
        chamber_id = normalize_chamber_token(str(raw.get("chamber_id", "")))
        slot_id = str(raw.get("slot_id", "SLOT-DEFAULT")).strip().upper()
        if not slot_id:
            raise FogDeltaError("MISSING_SLOT_ID: slot_id must be non-empty")
        standard = normalize_standard(str(raw.get("standard", "NSS")))
        nacl_pct = float(raw.get("nacl_pct", 5.0))
        temp_c = float(raw.get("temp_c", 35.0))
        humidity_pct = float(raw.get("humidity_pct", 96.0))
        if not (0.0 < nacl_pct <= 26.0):
            raise FogDeltaError(f"NACL_OUT_OF_RANGE: {nacl_pct}")
        if not (10.0 <= temp_c <= 80.0):
            raise FogDeltaError(f"TEMP_OUT_OF_RANGE: {temp_c}")
        if not (50.0 <= humidity_pct <= 100.0):
            raise FogDeltaError(f"HUMIDITY_OUT_OF_RANGE: {humidity_pct}")
        avail_start = int(raw.get("avail_start", event_ts))
        avail_end = int(raw.get("avail_end", event_ts + 3600))
        if op != "CLOSE_SLOT" and avail_start >= avail_end:
            raise FogDeltaError(
                f"INVALID_SLOT_WINDOW: avail_start ({avail_start}) must be < avail_end ({avail_end})"
            )
        bay_zone = str(raw.get("bay_zone", "BAY_A")).strip().upper() or "BAY_A"
        nozzle_channel = str(raw.get("nozzle_channel", "MANIFOLD_0")).strip().upper() or "MANIFOLD_0"
        aliases = tuple(normalize_chamber_token(a) for a in raw.get("aliases", []) if str(a).strip())
        fallout_series = tuple(float(v) for v in raw.get("fallout_series", []))
        pressure_series = tuple(float(v) for v in raw.get("pressure_series", []))
        temp_series = tuple(float(v) for v in raw.get("temp_series", []))
        return cls(
            event_id=event_id,
            seq_no=seq_no,
            event_ts=event_ts,
            op=op,
            chamber_id=chamber_id,
            slot_id=slot_id,
            standard=standard,
            nacl_pct=nacl_pct,
            temp_c=temp_c,
            humidity_pct=humidity_pct,
            bay_zone=bay_zone,
            nozzle_channel=nozzle_channel,
            avail_start=avail_start,
            avail_end=avail_end,
            aliases=aliases,
            fallout_series=fallout_series,
            pressure_series=pressure_series,
            temp_series=temp_series,
        )


@dataclass(frozen=True)
class QuarantinedEvent:
    """Diagnostic record for an event rejected due to watermark expiration or schema error."""

    event_id: str
    chamber_id: str
    event_ts: int
    reason_code: str
    detail: str


@dataclass(frozen=True)
class ChamberEquivalenceGroup:
    """Merged chamber alias equivalence class and its deterministic canonical representative."""

    canonical_id: str
    members: tuple[str, ...]


@dataclass
class NormalizedDeltaBatch:
    """Aggregated result of delta ingestion, alias merging, and out-of-order reduction."""

    watermark_ts: int
    accepted_count: int
    late_accepted_count: int
    quarantined: list[QuarantinedEvent] = field(default_factory=list)
    equivalence_groups: list[ChamberEquivalenceGroup] = field(default_factory=list)
    alias_map: dict[str, str] = field(default_factory=dict)
    merged_slots: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    closed_keys: set[tuple[str, str]] = field(default_factory=set)
