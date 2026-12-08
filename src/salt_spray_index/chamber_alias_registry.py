"""Compatibility module for the chamber alias ownership registry.

Preferred implementation lives in
:mod:`salt_spray_index.chamber_alias_ownership`.
"""

from .chamber_alias_ownership import *  # noqa: F401,F403
from .chamber_alias_ownership.service import (  # noqa: F401
    AliasOwnershipRegistry,
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
)

ChamberAliasRegistry = AliasOwnershipRegistry
AliasOwnershipService = ChamberAliasOwnershipService
AliasRegistry = AliasOwnershipRegistry
AliasManager = AliasOwnershipRegistry
