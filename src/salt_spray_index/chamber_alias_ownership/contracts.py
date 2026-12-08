"""Contracts for generation-scoped chamber alias ownership, collision arbitration, and slot ranking sheets.

The domain vocabulary mirrors the laboratory scheduling brief:

* ``AliasClaim``   - one source assertion that a colloquial name belongs to a chamber.
* ``AliasOwnershipRecord`` - the adjudicated, generation-bound owner of an alias.
* ``CollisionDecision``   - deterministic verdict when one alias is claimed by >= 2 chambers.
* ``RankingRow`` / ``SlotRankingSheet`` - the generation-marked slot ordering sheet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..fog_delta_stream.contracts import normalize_chamber_token, representative_rank


class AliasOwnershipError(ValueError):
    """Raised when alias ownership or ranking sheet construction receives invalid input."""


# ---------------------------------------------------------------------------
# Lifecycle / adjudication / admission vocabularies
# ---------------------------------------------------------------------------

OWNERSHIP_PUBLISHED = "PUBLISHED"
OWNERSHIP_PENDING = "PENDING"
OWNERSHIP_REVOKED = "REVOKED"

SOURCE_SEED_RULE = "seed_rule"
SOURCE_DECLARED_RULE = "declared_rule"
SOURCE_STREAM_CLAIM = "stream_claim"
SOURCE_ARBITRATION = "arbitration"
SOURCE_ALIAS_MAP = "alias_map"
SOURCE_SELF_DECLARED = "self_declared"

COLLISION_NONE = "NONE"
COLLISION_RESOLVED_INCUMBENT = "RESOLVED_INCUMBENT"
COLLISION_RESOLVED_RULE = "RESOLVED_DECLARED_RULE"
COLLISION_RESOLVED_EVIDENCE = "RESOLVED_EVIDENCE"
COLLISION_CONTESTED = "CONTESTED"

#: Conservative default: an unauthorised tie freezes the alias; only slots that
#: carry an independent unambiguous identity keep their place on the sheet.
POLICY_SAFE_HOLD = "safe_hold"
#: Deterministic evidence + canonical-priority adjudication always picks a winner.
POLICY_ADJUDICATE = "adjudicate"
VALID_COLLISION_POLICIES = frozenset({POLICY_SAFE_HOLD, POLICY_ADJUDICATE})

ADMISSION_LISTED = "LISTED"
ADMISSION_HELD_COLLISION = "HELD_COLLISION"
ADMISSION_EXCLUDED_LATE = "EXCLUDED_LATE_BEYOND_WINDOW"
ADMISSION_EXCLUDED_CLOSED = "EXCLUDED_CLOSED_SLOT"
ADMISSION_EXCLUDED_WINDOW = "EXCLUDED_OUTSIDE_QUERY_WINDOW"
ADMISSION_EXCLUDED_STANDARD = "EXCLUDED_STANDARD_MISMATCH"
ADMISSION_EXCLUDED_IDENTITY = "EXCLUDED_IDENTITY_CONFLICT"

REASON_LATE_BEYOND_WINDOW = "LATE_EVENT_BEYOND_WINDOW"
REASON_COLLISION_CONTESTED = "ALIAS_COLLISION_CONTESTED"
REASON_IDENTITY_CONFLICT = "ALIAS_IDENTITY_CONFLICT"
REASON_CLOSED_SLOT = "SLOT_CLOSED"
REASON_OUTSIDE_WINDOW = "SLOT_OUTSIDE_QUERY_WINDOW"
REASON_STANDARD_MISMATCH = "STANDARD_MISMATCH"
REASON_SCHEMA_ERROR = "ALIAS_EVENT_SCHEMA_ERROR"

ORDER_AVAIL_START = "avail_start:asc,chamber_id:asc,slot_id:asc"
ORDER_CHAMBER_SLOT = "chamber_id:asc,slot_id:asc"
ORDER_FIT_SCORE = "fit_score:desc,avail_start:asc,chamber_id:asc,slot_id:asc"
VALID_ORDER_BY = frozenset({"avail_start", "chamber_slot", "fit_score"})


def normalize_alias_token(raw: Any) -> str:
    """Normalize a colloquial alias / chamber token (shared normalization rules)."""
    return normalize_chamber_token(str(raw if raw is not None else ""))


def generation_label(generation: int) -> str:
    """Stable human-readable generation mark used on every sheet row."""
    return f"GEN-{int(generation)}"


@dataclass(frozen=True)
class AliasClaim:
    """A single source assertion ``alias -> claimant chamber``."""

    alias: str
    chamber_id: str
    source: str = SOURCE_STREAM_CLAIM
    event_id: str = ""
    event_ts: int = 0
    seq_no: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "chamber_id": self.chamber_id,
            "source": self.source,
            "event_id": self.event_id,
            "event_ts": self.event_ts,
            "seq_no": self.seq_no,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AliasClaim":
        return cls(
            alias=normalize_alias_token(raw.get("alias", "")),
            chamber_id=normalize_alias_token(raw.get("chamber_id", "")),
            source=str(raw.get("source") or SOURCE_STREAM_CLAIM),
            event_id=str(raw.get("event_id", "")),
            event_ts=int(raw.get("event_ts", 0) or 0),
            seq_no=int(raw.get("seq_no", 0) or 0),
        )


@dataclass(frozen=True)
class OwnershipRejection:
    """Diagnostic record for an alias-bearing event rejected before ownership mutation."""

    event_id: str
    chamber_id: str
    event_ts: int
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "chamber_id": self.chamber_id,
            "event_ts": self.event_ts,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AliasOwnershipRecord:
    """Generation-bound authoritative ownership of one normalized alias."""

    alias: str
    owner_chamber_id: str
    generation: int
    status: str = OWNERSHIP_PUBLISHED
    source: str = SOURCE_ARBITRATION
    introduced_generation: int | None = None
    evidence_count: int = 1
    updated_ts: int = 0
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.alias:
            raise AliasOwnershipError("EMPTY_ALIAS: alias must be non-empty")
        if not self.owner_chamber_id:
            raise AliasOwnershipError("EMPTY_OWNER: owner_chamber_id must be non-empty")
        if int(self.generation) < 0:
            raise AliasOwnershipError("INVALID_GENERATION: generation must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "owner_chamber_id": self.owner_chamber_id,
            "generation": int(self.generation),
            "status": self.status,
            "source": self.source,
            "introduced_generation": self.introduced_generation,
            "evidence_count": int(self.evidence_count),
            "updated_ts": int(self.updated_ts),
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AliasOwnershipRecord":
        introduced = raw.get("introduced_generation")
        return cls(
            alias=normalize_alias_token(raw.get("alias", "")),
            owner_chamber_id=normalize_alias_token(raw.get("owner_chamber_id", "")),
            generation=int(raw.get("generation", 0) or 0),
            status=str(raw.get("status") or OWNERSHIP_PUBLISHED),
            source=str(raw.get("source") or SOURCE_ARBITRATION),
            introduced_generation=int(introduced) if introduced is not None else None,
            evidence_count=int(raw.get("evidence_count", 1) or 1),
            updated_ts=int(raw.get("updated_ts", 0) or 0),
            detail=dict(raw.get("detail") or {}),
        )


@dataclass(frozen=True)
class CollisionClaimant:
    """Aggregated evidence for one chamber claiming a colliding alias."""

    chamber_id: str
    sources: tuple[str, ...]
    claim_count: int
    distinct_source_count: int
    earliest_event_ts: int
    earliest_seq_no: int
    event_ids: tuple[str, ...]
    priority_rank: tuple[int, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "sources": list(self.sources),
            "claim_count": self.claim_count,
            "distinct_source_count": self.distinct_source_count,
            "earliest_event_ts": self.earliest_event_ts,
            "earliest_seq_no": self.earliest_seq_no,
            "event_ids": list(self.event_ids),
            "priority_rank": list(self.priority_rank),
        }


@dataclass(frozen=True)
class CollisionDecision:
    """Deterministic verdict for a single alias claimed by multiple chambers."""

    alias: str
    status: str
    winner_chamber_id: str | None
    preferred_chamber_id: str | None
    incumbent_chamber_id: str | None
    reason_code: str
    reason: str
    claimants: tuple[CollisionClaimant, ...] = ()
    arbitration_basis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "status": self.status,
            "resolution": self.status,
            "winner_chamber_id": self.winner_chamber_id,
            "preferred_chamber_id": self.preferred_chamber_id,
            "incumbent_chamber_id": self.incumbent_chamber_id,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "arbitration_basis": self.arbitration_basis,
            "claimants": [c.to_dict() for c in self.claimants],
        }


@dataclass(frozen=True)
class RankingRow:
    """One admitted slot on the generation-marked ranking sheet."""

    rank: int
    generation: int
    generation_label: str
    chamber_id: str
    slot_id: str
    slot_key: str
    standard: str
    nacl_pct: float
    temp_c: float
    humidity_pct: float
    bay_zone: str
    nozzle_channel: str
    avail_start: int
    avail_end: int
    fit_score: float
    alias_match: str | None
    ownership_source: str
    admission: str = ADMISSION_LISTED
    reason_codes: tuple[str, ...] = ()
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": int(self.rank),
            "generation": int(self.generation),
            "epoch_id": int(self.generation),
            "generation_label": self.generation_label,
            "chamber_id": self.chamber_id,
            "slot_id": self.slot_id,
            "slot_key": self.slot_key,
            "standard": self.standard,
            "nacl_pct": self.nacl_pct,
            "temp_c": self.temp_c,
            "humidity_pct": self.humidity_pct,
            "bay_zone": self.bay_zone,
            "nozzle_channel": self.nozzle_channel,
            "avail_start": int(self.avail_start),
            "avail_end": int(self.avail_end),
            "fit_score": float(self.fit_score),
            "alias_match": self.alias_match,
            "ownership_source": self.ownership_source,
            "admission": self.admission,
            "reason_codes": list(self.reason_codes),
            "source": self.source,
        }


@dataclass
class SlotRankingSheet:
    """The ordered slot ranking sheet for one generation plus collision diagnostics."""

    generation: int
    watermark_ts: int
    generated_ts: int
    ordering: str
    rows: list[RankingRow] = field(default_factory=list)
    held_slots: list[dict[str, Any]] = field(default_factory=list)
    collisions: list[CollisionDecision] = field(default_factory=list)
    ownership: dict[str, AliasOwnershipRecord] = field(default_factory=dict)
    quarantine: list[OwnershipRejection] = field(default_factory=list)
    collision_policy: str = POLICY_SAFE_HOLD
    truncated_count: int = 0

    @property
    def generation_label(self) -> str:
        return generation_label(self.generation)

    @property
    def listed_count(self) -> int:
        return len(self.rows)

    @property
    def held_count(self) -> int:
        return len(self.held_slots)

    def listed_keys(self) -> set[tuple[str, str]]:
        return {(row.chamber_id, row.slot_id) for row in self.rows}

    def to_dict(self) -> dict[str, Any]:
        collisions = []
        for decision in self.collisions:
            item = decision.to_dict()
            affected = sorted(
                {
                    str(h.get("slot_key"))
                    for h in self.held_slots
                    if decision.alias in (h.get("colliding_aliases") or [])
                }
            )
            item["affected_held_slot_keys"] = affected
            collisions.append(item)
        return {
            "sheet_type": "slot_ranking_sheet",
            "generation": int(self.generation),
            "epoch_id": int(self.generation),
            "generation_label": self.generation_label,
            "watermark_ts": int(self.watermark_ts),
            "generated_ts": int(self.generated_ts),
            "ordering": self.ordering,
            "collision_policy": self.collision_policy,
            "total_slot_records": self.listed_count + self.held_count,
            "listed_count": self.listed_count,
            "held_count": self.held_count,
            "collision_count": len(self.collisions),
            "contested_alias_count": sum(
                1 for c in self.collisions if c.status == COLLISION_CONTESTED
            ),
            "rows": [row.to_dict() for row in self.rows],
            # Convenience aliases used by downstream consumers.
            "ranked_slots": [row.to_dict() for row in self.rows],
            "entries": [row.to_dict() for row in self.rows],
            "rankings": [row.to_dict() for row in self.rows],
            "held_slots": list(self.held_slots),
            "excluded_slots": list(self.held_slots),
            "collisions": collisions,
            "alias_collisions": collisions,
            "ownership": {alias: rec.to_dict() for alias, rec in sorted(self.ownership.items())},
            "alias_ownership": {alias: rec.to_dict() for alias, rec in sorted(self.ownership.items())},
            "quarantined": [q.to_dict() for q in self.quarantine],
            "stats": {
                "listed": self.listed_count,
                "held": self.held_count,
                "truncated_by_top_k": int(self.truncated_count),
                "collisions": len(self.collisions),
                "contested": sum(1 for c in self.collisions if c.status == COLLISION_CONTESTED),
                "quarantined_late": len(self.quarantine),
            },
        }
