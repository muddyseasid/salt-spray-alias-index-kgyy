"""Automotive salt spray corrosion chamber scheduling index and rollback engine."""

from .chamber_alias_ownership import (
    AliasOwnershipError,
    AliasOwnershipRecord,
    ChamberAliasOwnershipService,
    CollisionDecision,
    SlotRankingSheet,
    SlotRankingSheetBuilder,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ChamberAliasOwnershipService",
    "AliasOwnershipRecord",
    "AliasOwnershipError",
    "CollisionDecision",
    "SlotRankingSheet",
    "SlotRankingSheetBuilder",
]
