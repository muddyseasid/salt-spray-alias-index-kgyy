"""Compatibility module for alias-driven slot ranking.

Preferred implementation lives in
:mod:`salt_spray_index.chamber_alias_ownership`.
"""

from .chamber_alias_ownership import *  # noqa: F401,F403
from .chamber_alias_ownership.service import (  # noqa: F401
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
    build_slot_ranking_sheet,
)

AliasRankingService = ChamberAliasOwnershipService
SlotRankingService = SlotRankingSheetBuilder
RankingSheetService = SlotRankingSheetBuilder
