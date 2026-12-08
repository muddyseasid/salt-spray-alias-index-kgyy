"""Compatibility package alias for :mod:`salt_spray_index.chamber_alias_ownership`."""

from ..chamber_alias_ownership import *  # noqa: F401,F403
from ..chamber_alias_ownership import (  # noqa: F401
    AliasOwnershipRegistry,
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
)

AliasOwnershipService = ChamberAliasOwnershipService
AliasRegistry = AliasOwnershipRegistry
ChamberAliasRegistry = AliasOwnershipRegistry
SlotRankingSheetService = SlotRankingSheetBuilder
SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetGenerator = ChamberAliasOwnershipService

__all__ = [
    "ChamberAliasOwnershipService",
    "AliasOwnershipService",
    "AliasOwnershipRegistry",
    "AliasRegistry",
    "ChamberAliasRegistry",
    "SlotRankingSheetBuilder",
    "SlotRankingSheetService",
    "SlotRankingService",
    "SlotRankingSheetGenerator",
]
