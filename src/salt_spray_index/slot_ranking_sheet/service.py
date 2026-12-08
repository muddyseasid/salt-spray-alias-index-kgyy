"""Compatibility re-export of chamber_alias_ownership.service."""

from ..chamber_alias_ownership.service import *  # noqa: F401,F403
from ..chamber_alias_ownership.service import (  # noqa: F401
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
    build_slot_ranking_sheet,
)

SlotRankingSheetService = SlotRankingSheetBuilder
SlotRankingService = SlotRankingSheetBuilder
RankingSheetBuilder = SlotRankingSheetBuilder
RankingSheetService = SlotRankingSheetBuilder
SlotRankingSheetGenerator = ChamberAliasOwnershipService
