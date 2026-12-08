"""Contracts for multi-channel RRF chamber search and fault-window filtering."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ChamberSearchError(ValueError):
    """Raised when a chamber search request violates parameter bounds."""


@dataclass(frozen=True)
class RRFConfig:
    """Reciprocal Rank Fusion parameters across heterogeneous recall channels."""

    k: int = 60
    standard_env_weight: float = 1.0
    spray_uniformity_weight: float = 1.0
    standard_channel_scale: float = 1.0
    uniformity_channel_scale: float = 1.0

    def __post_init__(self) -> None:
        if self.k <= 0:
            raise ChamberSearchError("INVALID_RRF_K: rrf k must be > 0")
        if self.standard_env_weight <= 0.0 or self.spray_uniformity_weight <= 0.0:
            raise ChamberSearchError("INVALID_RRF_WEIGHT: channel weights must be > 0")
        if self.standard_channel_scale <= 0.0 or self.uniformity_channel_scale <= 0.0:
            raise ChamberSearchError("INVALID_CHANNEL_SCALE: channel scale multipliers must be > 0")


@dataclass(frozen=True)
class ChamberSearchQuery:
    """Scheduling search query targeting corrosion standard, conditions, and time window."""

    standard: str
    req_start: int
    req_end: int
    target_temp_c: float | None = None
    target_nacl_pct: float = 5.0
    min_humidity_pct: float = 90.0
    preferred_bay: str | None = None
    top_k: int = 5
    expected_config_hash: str | None = None

    def __post_init__(self) -> None:
        std = str(self.standard or "").strip().upper()
        if std not in {"NSS", "AASS", "CASS"}:
            raise ChamberSearchError(f"INVALID_STANDARD: {self.standard!r}")
        if int(self.req_start) >= int(self.req_end):
            raise ChamberSearchError(
                f"INVALID_REQUEST_WINDOW: req_start ({self.req_start}) must be < req_end ({self.req_end})"
            )
        if int(self.top_k) <= 0:
            raise ChamberSearchError("INVALID_TOP_K: top_k must be > 0")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChamberSearchQuery":
        """Parse and validate a search query from a JSON payload."""
        if not isinstance(raw, dict):
            raise ChamberSearchError("INVALID_SEARCH_PAYLOAD: expected JSON object")
        std = str(raw.get("standard", "NSS")).strip().upper()
        default_temp = 50.0 if std == "CASS" else 35.0
        target_temp = float(raw["target_temp_c"]) if raw.get("target_temp_c") is not None else default_temp
        preferred_bay = str(raw["preferred_bay"]).strip().upper() if raw.get("preferred_bay") else None
        expected_hash = str(raw["expected_config_hash"]).strip() if raw.get("expected_config_hash") else None
        return cls(
            standard=std,
            req_start=int(raw["start_ts"]),
            req_end=int(raw["end_ts"]),
            target_temp_c=target_temp,
            target_nacl_pct=float(raw.get("target_nacl_pct", 5.0)),
            min_humidity_pct=float(raw.get("min_humidity_pct", 90.0)),
            preferred_bay=preferred_bay,
            top_k=int(raw.get("top_k", 5)),
            expected_config_hash=expected_hash,
        )

    def cache_signature(self) -> tuple[Any, ...]:
        """Return a hashable signature for config_hash-scoped result caching."""
        return (
            self.standard.upper(),
            int(self.req_start),
            int(self.req_end),
            self.target_temp_c,
            round(self.target_nacl_pct, 4),
            round(self.min_humidity_pct, 4),
            self.preferred_bay,
            int(self.top_k),
        )


@dataclass(frozen=True)
class ChannelScoreEntry:
    """Raw recall score from one heterogeneous retrieval channel."""

    chamber_id: str
    slot_id: str
    raw_score: float


@dataclass(frozen=True)
class ExcludedCandidate:
    """Diagnostic entry explaining why a chamber slot was filtered out."""

    chamber_id: str
    slot_id: str
    reason_code: str
    blocking_revokes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RankedChamberHit:
    """Final fused recommendation entry for an available salt spray chamber slot."""

    rank: int
    chamber_id: str
    slot_id: str
    standard: str
    bay_zone: str
    rrf_score: float
    standard_env_rank: int
    uniformity_rank: int
    standard_env_raw: float
    uniformity_raw: float
    avail_start: int
    avail_end: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize ranked hit into a JSON-friendly dictionary."""
        return {
            "rank": self.rank,
            "chamber_id": self.chamber_id,
            "slot_id": self.slot_id,
            "standard": self.standard,
            "bay_zone": self.bay_zone,
            "rrf_score": round(self.rrf_score, 8),
            "standard_env_rank": self.standard_env_rank,
            "uniformity_rank": self.uniformity_rank,
            "standard_env_raw": round(self.standard_env_raw, 6),
            "uniformity_raw": round(self.uniformity_raw, 6),
            "avail_start": self.avail_start,
            "avail_end": self.avail_end,
        }


@dataclass
class SearchResponse:
    """Complete search output including config_hash, ranked hits, and exclusions."""

    epoch_id: int
    config_hash: str
    cache_hit: bool
    hits: list[RankedChamberHit] = field(default_factory=list)
    excluded: list[ExcludedCandidate] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize search response for HTTP/CLI output."""
        return {
            "epoch_id": self.epoch_id,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "hit_count": len(self.hits),
            "hits": [h.to_dict() for h in self.hits],
            "excluded": [
                {
                    "chamber_id": ex.chamber_id,
                    "slot_id": ex.slot_id,
                    "reason_code": ex.reason_code,
                    "blocking_revokes": list(ex.blocking_revokes),
                }
                for ex in self.excluded
            ],
        }
