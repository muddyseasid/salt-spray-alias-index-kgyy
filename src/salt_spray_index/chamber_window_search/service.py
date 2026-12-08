"""Multi-channel RRF search engine with half-open fault revocation filtering."""

from __future__ import annotations

from typing import Any

from ..corrosion_slot_bitmap.contracts import BitmapQueryFilter, ChamberSlotRecord
from ..corrosion_slot_bitmap.service import CorrosionSlotBitmapService
from ..nozzle_fault_revoker.service import NozzleFaultRevokerService
from ..spray_fit_calibrator.contracts import SpraySensorSeries
from ..spray_fit_calibrator.service import SprayFitCalibratorService
from .contracts import (
    ChamberSearchQuery,
    ChannelScoreEntry,
    ExcludedCandidate,
    RRFConfig,
    RankedChamberHit,
    SearchResponse,
)


class ChamberWindowSearchService:
    """Executes RRF multi-channel recall and filters revoked half-open windows."""

    def __init__(
        self,
        bitmap_service: CorrosionSlotBitmapService,
        revoker_service: NozzleFaultRevokerService,
        calibrator_service: SprayFitCalibratorService,
        rrf_config: RRFConfig | None = None,
    ) -> None:
        self._bitmap = bitmap_service
        self._revoker = revoker_service
        self._calibrator = calibrator_service
        self._rrf_config = rrf_config or RRFConfig()
        self._search_cache: dict[tuple[str, tuple[Any, ...]], SearchResponse] = {}
        self._invalidation_count: int = 0
        self._cache_hits: int = 0

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Clear cached search responses upon epoch transition or rollback."""
        evicted = len(self._search_cache)
        self._search_cache.clear()
        self._invalidation_count += 1
        return evicted

    def cache_diagnostics(self) -> dict[str, Any]:
        """Inspect current search cache occupancy and invalidation counters."""
        return {
            "active_config_hash": self._bitmap.active_config_hash,
            "cached_searches": len(self._search_cache),
            "cache_hits": self._cache_hits,
            "invalidation_count": self._invalidation_count,
        }

    @staticmethod
    def _rank_channel(entries: list[ChannelScoreEntry]) -> dict[tuple[str, str], tuple[int, float]]:
        """Sort a single channel descending by raw score with deterministic tie-breaking."""
        ordered = sorted(
            entries,
            key=lambda item: (-item.raw_score, item.chamber_id, item.slot_id),
        )
        return {
            (item.chamber_id, item.slot_id): (idx + 1, item.raw_score)
            for idx, item in enumerate(ordered)
        }

    def fuse_heterogeneous_channels(
        self,
        standard_entries: list[ChannelScoreEntry],
        uniformity_entries: list[ChannelScoreEntry],
        slot_lookup: dict[tuple[str, str], ChamberSlotRecord],
        rrf_override: RRFConfig | None = None,
    ) -> list[RankedChamberHit]:
        """Fuse heterogeneous channel rankings via Reciprocal Rank Fusion."""
        cfg = rrf_override or self._rrf_config
        scaled_std = [
            ChannelScoreEntry(
                chamber_id=e.chamber_id,
                slot_id=e.slot_id,
                raw_score=e.raw_score * cfg.standard_channel_scale,
            )
            for e in standard_entries
        ]
        scaled_uni = [
            ChannelScoreEntry(
                chamber_id=e.chamber_id,
                slot_id=e.slot_id,
                raw_score=e.raw_score * cfg.uniformity_channel_scale,
            )
            for e in uniformity_entries
        ]
        rank_std = self._rank_channel(scaled_std)
        rank_uni = self._rank_channel(scaled_uni)

        fused_items: list[tuple[float, str, str, int, int, float, float]] = []
        for key, slot in slot_lookup.items():
            r1, s1 = rank_std[key]
            r2, s2 = rank_uni[key]
            rrf_val = (cfg.standard_env_weight / (cfg.k + r1)) + (
                cfg.spray_uniformity_weight / (cfg.k + r2)
            )
            fused_items.append((rrf_val, slot.chamber_id, slot.slot_id, r1, r2, s1, s2))

        fused_items.sort(key=lambda item: (-item[0], item[1], item[2]))
        hits: list[RankedChamberHit] = []
        for rank_idx, item in enumerate(fused_items, 1):
            rrf_val, ch_id, sl_id, r1, r2, s1, s2 = item
            slot = slot_lookup[(ch_id, sl_id)]
            hits.append(
                RankedChamberHit(
                    rank=rank_idx,
                    chamber_id=ch_id,
                    slot_id=sl_id,
                    standard=slot.standard,
                    bay_zone=slot.bay_zone,
                    rrf_score=rrf_val,
                    standard_env_rank=r1,
                    uniformity_rank=r2,
                    standard_env_raw=s1,
                    uniformity_raw=s2,
                    avail_start=slot.avail_start,
                    avail_end=slot.avail_end,
                )
            )
        return hits

    @staticmethod
    def _score_standard_env(slot: ChamberSlotRecord, query: ChamberSearchQuery) -> float:
        """Compute environment proximity score in physical standard units."""
        target_temp = query.target_temp_c if query.target_temp_c is not None else (50.0 if query.standard == "CASS" else 35.0)
        temp_diff = abs(slot.temp_c - target_temp)
        nacl_diff = abs(slot.nacl_pct - query.target_nacl_pct)
        humidity_bonus = max(0.0, slot.humidity_pct - query.min_humidity_pct) * 0.05
        bay_bonus = 1.5 if query.preferred_bay and slot.bay_zone == query.preferred_bay else 0.0
        return max(0.0, 20.0 - 2.0 * temp_diff - 4.0 * nacl_diff + humidity_bonus + bay_bonus)

    def search(
        self,
        query: ChamberSearchQuery,
        rrf_override: RRFConfig | None = None,
    ) -> SearchResponse:
        """Retrieve, filter half-open revocations, and RRF-rank available chamber slots."""
        active_hash = self._bitmap.active_config_hash
        active_epoch = self._bitmap.active_epoch

        # Cache lookup only when default RRF config is used and config_hash matches
        cache_key = (active_hash, query.cache_signature())
        if rrf_override is None and not query.expected_config_hash:
            cached = self._search_cache.get(cache_key)
            if cached is not None:
                self._cache_hits += 1
                return SearchResponse(
                    epoch_id=cached.epoch_id,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    hits=list(cached.hits),
                    excluded=list(cached.excluded),
                )

        filt = BitmapQueryFilter(
            standard=query.standard.upper(),
            expected_config_hash=query.expected_config_hash,
        )
        candidates = self._bitmap.query_slots(filt)

        eligible_slots: dict[tuple[str, str], ChamberSlotRecord] = {}
        excluded: list[ExcludedCandidate] = []

        for slot in candidates:
            if slot.humidity_pct < query.min_humidity_pct:
                excluded.append(
                    ExcludedCandidate(
                        chamber_id=slot.chamber_id,
                        slot_id=slot.slot_id,
                        reason_code="HUMIDITY_BELOW_MIN",
                    )
                )
                continue
            if not (slot.avail_start <= query.req_start and query.req_end <= slot.avail_end):
                excluded.append(
                    ExcludedCandidate(
                        chamber_id=slot.chamber_id,
                        slot_id=slot.slot_id,
                        reason_code="OUTSIDE_AVAILABLE_SLOT",
                    )
                )
                continue
            audit = self._revoker.inspect_window(slot.chamber_id, query.req_start, query.req_end)
            if audit.blocked:
                excluded.append(
                    ExcludedCandidate(
                        chamber_id=slot.chamber_id,
                        slot_id=slot.slot_id,
                        reason_code="REVOKED_NOZZLE_WINDOW",
                        blocking_revokes=audit.blocking_revokes,
                    )
                )
                continue
            eligible_slots[(slot.chamber_id, slot.slot_id)] = slot

        if not eligible_slots:
            return SearchResponse(
                epoch_id=active_epoch,
                config_hash=active_hash,
                cache_hit=False,
                hits=[],
                excluded=excluded,
            )

        std_entries: list[ChannelScoreEntry] = []
        uni_entries: list[ChannelScoreEntry] = []
        series_batch: list[SpraySensorSeries] = []
        ordered_keys = sorted(eligible_slots)
        for key in ordered_keys:
            slot = eligible_slots[key]
            series_batch.append(
                SpraySensorSeries(
                    chamber_id=slot.chamber_id,
                    slot_id=slot.slot_id,
                    fallout_series=slot.fallout_series,
                    pressure_series=slot.pressure_series,
                    temp_series=slot.temp_series,
                )
            )
            std_entries.append(
                ChannelScoreEntry(
                    chamber_id=slot.chamber_id,
                    slot_id=slot.slot_id,
                    raw_score=self._score_standard_env(slot, query),
                )
            )

        batch_scores = self._calibrator.score_batch(series_batch)
        for cal in batch_scores.scores:
            uni_entries.append(
                ChannelScoreEntry(
                    chamber_id=cal.chamber_id,
                    slot_id=cal.slot_id,
                    raw_score=cal.fit_score,
                )
            )

        ranked_all = self.fuse_heterogeneous_channels(
            std_entries,
            uni_entries,
            eligible_slots,
            rrf_override=rrf_override,
        )
        top_hits = ranked_all[: query.top_k]
        response = SearchResponse(
            epoch_id=active_epoch,
            config_hash=active_hash,
            cache_hit=False,
            hits=top_hits,
            excluded=excluded,
        )
        if rrf_override is None:
            self._search_cache[cache_key] = response
        return response
