"""Multi-channel RRF chamber window search with half-open fault filtering."""

from .contracts import (
    ChamberSearchError,
    ChamberSearchQuery,
    ChannelScoreEntry,
    ExcludedCandidate,
    RRFConfig,
    RankedChamberHit,
    SearchResponse,
)
from .service import ChamberWindowSearchService

__all__ = [
    "ChamberSearchError",
    "ChamberSearchQuery",
    "ChamberWindowSearchService",
    "ChannelScoreEntry",
    "ExcludedCandidate",
    "RRFConfig",
    "RankedChamberHit",
    "SearchResponse",
]
