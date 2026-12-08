"""Generation-scoped chamber alias ownership, collision arbitration, and slot ranking sheets.

Public entry points::

    from salt_spray_index.chamber_alias_ownership import (
        ChamberAliasOwnershipService,
        AliasOwnershipRegistry,
        SlotRankingSheetBuilder,
        SlotRankingSheet,
        AliasOwnershipRecord,
        CollisionDecision,
    )
"""

from .contracts import (
    ADMISSION_EXCLUDED_CLOSED,
    ADMISSION_EXCLUDED_IDENTITY,
    ADMISSION_EXCLUDED_LATE,
    ADMISSION_EXCLUDED_STANDARD,
    ADMISSION_EXCLUDED_WINDOW,
    ADMISSION_HELD_COLLISION,
    ADMISSION_LISTED,
    COLLISION_CONTESTED,
    COLLISION_NONE,
    COLLISION_RESOLVED_EVIDENCE,
    COLLISION_RESOLVED_INCUMBENT,
    COLLISION_RESOLVED_RULE,
    ORDER_AVAIL_START,
    ORDER_CHAMBER_SLOT,
    ORDER_FIT_SCORE,
    OWNERSHIP_PENDING,
    OWNERSHIP_PUBLISHED,
    OWNERSHIP_REVOKED,
    POLICY_ADJUDICATE,
    POLICY_SAFE_HOLD,
    REASON_COLLISION_CONTESTED,
    REASON_IDENTITY_CONFLICT,
    SOURCE_DECLARED_RULE,
    SOURCE_SEED_RULE,
    SOURCE_SELF_DECLARED,
    SOURCE_STREAM_CLAIM,
    AliasClaim,
    AliasOwnershipError,
    AliasOwnershipRecord,
    CollisionClaimant,
    CollisionDecision,
    OwnershipRejection,
    RankingRow,
    SlotRankingSheet,
    generation_label,
    normalize_alias_token,
)
from .service import (
    AliasCollisionArbiter,
    AliasOwnershipRegistry,
    ChamberAliasOwnershipService,
    OwnershipIngestResult,
    PublishOwnershipResult,
    RollbackOwnershipResult,
    SlotRankingSheetBuilder,
    build_slot_ranking_sheet,
    generate_slot_ranking_sheet,
    reduce_event_slots,
)
from .store import SqliteAliasOwnershipRepository

# Ergonomic aliases for downstream callers / alternate naming conventions.
AliasOwnershipService = ChamberAliasOwnershipService
AliasRegistry = AliasOwnershipRegistry
ChamberAliasRegistry = AliasOwnershipRegistry
SlotRankingSheetService = SlotRankingSheetBuilder
SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetGenerator = ChamberAliasOwnershipService

__all__ = [
    # service / facade
    "ChamberAliasOwnershipService",
    "AliasOwnershipRegistry",
    "AliasCollisionArbiter",
    "SlotRankingSheetBuilder",
    "SqliteAliasOwnershipRepository",
    "build_slot_ranking_sheet",
    "generate_slot_ranking_sheet",
    "reduce_event_slots",
    "OwnershipIngestResult",
    "PublishOwnershipResult",
    "RollbackOwnershipResult",
    # contracts
    "AliasClaim",
    "AliasOwnershipError",
    "AliasOwnershipRecord",
    "CollisionClaimant",
    "CollisionDecision",
    "OwnershipRejection",
    "RankingRow",
    "SlotRankingSheet",
    "generation_label",
    "normalize_alias_token",
    # vocabularies
    "OWNERSHIP_PUBLISHED",
    "OWNERSHIP_PENDING",
    "OWNERSHIP_REVOKED",
    "COLLISION_NONE",
    "COLLISION_RESOLVED_INCUMBENT",
    "COLLISION_RESOLVED_RULE",
    "COLLISION_RESOLVED_EVIDENCE",
    "COLLISION_CONTESTED",
    "POLICY_SAFE_HOLD",
    "POLICY_ADJUDICATE",
    "ADMISSION_LISTED",
    "ADMISSION_HELD_COLLISION",
    "ADMISSION_EXCLUDED_LATE",
    "ADMISSION_EXCLUDED_CLOSED",
    "ADMISSION_EXCLUDED_WINDOW",
    "ADMISSION_EXCLUDED_STANDARD",
    "ADMISSION_EXCLUDED_IDENTITY",
    "REASON_COLLISION_CONTESTED",
    "REASON_IDENTITY_CONFLICT",
    "SOURCE_SEED_RULE",
    "SOURCE_DECLARED_RULE",
    "SOURCE_STREAM_CLAIM",
    "SOURCE_SELF_DECLARED",
    "ORDER_AVAIL_START",
    "ORDER_CHAMBER_SLOT",
    "ORDER_FIT_SCORE",
    # compatibility aliases
    "AliasOwnershipService",
    "AliasRegistry",
    "ChamberAliasRegistry",
    "SlotRankingSheetService",
    "SlotRankingService",
    "SlotRankingSheetGenerator",
]
