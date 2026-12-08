"""Compatibility package for the slot ranking sheet subsystem."""

from ..chamber_alias_ownership import *  # noqa: F401,F403
from ..chamber_alias_ownership import (  # noqa: F401
    ChamberAliasOwnershipService,
    SlotRankingSheet,
    SlotRankingSheetBuilder,
)

SlotRankingSheetService = SlotRankingSheetBuilder
SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetGenerator = ChamberAliasOwnershipService
RankingSheetBuilder = SlotRankingSheetBuilder
RankingSheetService = SlotRankingSheetBuilder

__all__ = [
    "SlotRankingSheet",
    "SlotRankingSheetBuilder",
    "SlotRankingSheetService",
    "SlotRankingService",
    "SlotRankingSheetGenerator",
    "RankingSheetBuilder",
    "RankingSheetService",
    "ChamberAliasOwnershipService",
]
