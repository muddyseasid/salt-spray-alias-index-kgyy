"""Compatibility package for the slot ranking subsystem."""

from ..chamber_alias_ownership import *  # noqa: F401,F403
from ..chamber_alias_ownership import SlotRankingSheet, SlotRankingSheetBuilder, ChamberAliasOwnershipService  # noqa: F401

SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetService = SlotRankingSheetBuilder
RankingService = SlotRankingSheetBuilder
