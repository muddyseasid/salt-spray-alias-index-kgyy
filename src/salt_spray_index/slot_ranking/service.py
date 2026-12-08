"""Compatibility re-export of chamber_alias_ownership.service."""

from ..chamber_alias_ownership.service import *  # noqa: F401,F403
from ..chamber_alias_ownership.service import SlotRankingSheetBuilder, ChamberAliasOwnershipService  # noqa: F401

SlotRankingService = SlotRankingSheetBuilder
SlotRankingSheetService = SlotRankingSheetBuilder
