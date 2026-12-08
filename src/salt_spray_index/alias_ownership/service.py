"""Compatibility re-export of chamber_alias_ownership.service."""

from ..chamber_alias_ownership.service import *  # noqa: F401,F403
from ..chamber_alias_ownership.service import (  # noqa: F401
    AliasCollisionArbiter,
    AliasOwnershipRegistry,
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
    build_slot_ranking_sheet,
    reduce_event_slots,
)

# Additional naming conventions used by downstream callers.
AliasOwnershipService = ChamberAliasOwnershipService
AliasRegistry = AliasOwnershipRegistry
ChamberAliasRegistry = AliasOwnershipRegistry
SlotRankingSheetService = SlotRankingSheetBuilder
SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetGenerator = ChamberAliasOwnershipService
RankingSheetService = SlotRankingSheetBuilder
