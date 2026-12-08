"""Bitset inverted index builder and generation-bound read-view cache."""

from __future__ import annotations

from typing import Any

from .contracts import (
    BitmapQueryFilter,
    BitmapSegmentSnapshot,
    ChamberSlotRecord,
    IndexBuildStats,
    StaleBitmapViewError,
    humidity_bucket,
    nacl_bucket,
    temp_bucket,
)


def _iter_set_bit_indices(mask: int) -> list[int]:
    """Extract ascending bit positions from an arbitrary-precision Python bitmask."""
    indices: list[int] = []
    remaining = mask
    while remaining:
        lsb = remaining & -remaining
        indices.append(lsb.bit_length() - 1)
        remaining ^= lsb
    return indices


class CorrosionSlotBitmapService:
    """Builds config_hash-isolated bitmap segments and serves cached filter lookups."""

    def __init__(self) -> None:
        self._active_segment: BitmapSegmentSnapshot | None = None
        self._query_cache: dict[tuple[str, tuple[str | None, ...]], tuple[ChamberSlotRecord, ...]] = {}
        self._invalidation_count: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    @property
    def active_config_hash(self) -> str:
        """Return the config_hash of the currently loaded bitmap segment."""
        return self._active_segment.config_hash if self._active_segment is not None else ""

    @property
    def active_epoch(self) -> int:
        """Return the epoch_id of the currently loaded bitmap segment."""
        return self._active_segment.epoch_id if self._active_segment is not None else 0

    def build_segment(
        self,
        epoch_id: int,
        config_hash: str,
        raw_slots: list[dict[str, Any]] | list[ChamberSlotRecord],
    ) -> IndexBuildStats:
        """Compile slots into bitwise postings and swap the active segment atomically."""
        records = tuple(
            sorted(
                (item if isinstance(item, ChamberSlotRecord) else ChamberSlotRecord.from_dict(item) for item in raw_slots),
                key=lambda rec: (rec.chamber_id, rec.slot_id),
            )
        )
        standard_bits: dict[str, int] = {}
        nacl_bits: dict[str, int] = {}
        temp_bits: dict[str, int] = {}
        humidity_bits: dict[str, int] = {}
        bay_bits: dict[str, int] = {}
        channel_bits: dict[str, int] = {}
        all_open_mask = 0

        for idx, rec in enumerate(records):
            if rec.status != "OPEN":
                continue
            bit = 1 << idx
            all_open_mask |= bit
            standard_bits[rec.standard] = standard_bits.get(rec.standard, 0) | bit
            nb = nacl_bucket(rec.nacl_pct)
            tb = temp_bucket(rec.temp_c)
            hb = humidity_bucket(rec.humidity_pct)
            nacl_bits[nb] = nacl_bits.get(nb, 0) | bit
            temp_bits[tb] = temp_bits.get(tb, 0) | bit
            humidity_bits[hb] = humidity_bits.get(hb, 0) | bit
            bay_bits[rec.bay_zone] = bay_bits.get(rec.bay_zone, 0) | bit
            channel_bits[rec.nozzle_channel] = channel_bits.get(rec.nozzle_channel, 0) | bit

        cleared = len(self._query_cache)
        if self._active_segment is not None and self._active_segment.config_hash != config_hash:
            self._query_cache.clear()
            self._invalidation_count += 1

        self._active_segment = BitmapSegmentSnapshot(
            epoch_id=int(epoch_id),
            config_hash=str(config_hash),
            records=records,
            standard_bits=standard_bits,
            nacl_bits=nacl_bits,
            temp_bits=temp_bits,
            humidity_bits=humidity_bits,
            bay_bits=bay_bits,
            channel_bits=channel_bits,
            all_open_mask=all_open_mask,
        )
        posting_terms = (
            len(standard_bits)
            + len(nacl_bits)
            + len(temp_bits)
            + len(humidity_bits)
            + len(bay_bits)
            + len(channel_bits)
        )
        return IndexBuildStats(
            epoch_id=int(epoch_id),
            config_hash=str(config_hash),
            slot_count=len(records),
            posting_terms=posting_terms,
            invalidated_entries=cleared,
        )

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Invalidate all cached bitmap read views (e.g. upon epoch switch/rollback)."""
        evicted = len(self._query_cache)
        self._query_cache.clear()
        self._invalidation_count += 1
        if new_config_hash is not None and self._active_segment is not None:
            if self._active_segment.config_hash != new_config_hash:
                self._active_segment = None
        return evicted

    def query_slots(self, filt: BitmapQueryFilter) -> list[ChamberSlotRecord]:
        """Execute bitwise intersection over the active config_hash segment."""
        segment = self._active_segment
        if segment is None:
            return []
        if filt.expected_config_hash and filt.expected_config_hash != segment.config_hash:
            raise StaleBitmapViewError(filt.expected_config_hash, segment.config_hash)

        cache_key = (segment.config_hash, filt.signature())
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            self._cache_hits += 1
            return list(cached)

        self._cache_misses += 1
        mask = segment.all_open_mask
        if filt.standard:
            mask &= segment.standard_bits.get(filt.standard.upper(), 0)
        if filt.nacl_band:
            mask &= segment.nacl_bits.get(filt.nacl_band.upper(), 0)
        if filt.temp_band:
            mask &= segment.temp_bits.get(filt.temp_band.upper(), 0)
        if filt.humidity_band:
            mask &= segment.humidity_bits.get(filt.humidity_band.upper(), 0)
        if filt.bay_zone:
            mask &= segment.bay_bits.get(filt.bay_zone.upper(), 0)
        if filt.nozzle_channel:
            mask &= segment.channel_bits.get(filt.nozzle_channel.upper(), 0)

        matched = tuple(segment.records[idx] for idx in _iter_set_bit_indices(mask))
        self._query_cache[cache_key] = matched
        return list(matched)

    def cache_diagnostics(self) -> dict[str, Any]:
        """Return current cache state and invalidation counters."""
        return {
            "active_epoch": self.active_epoch,
            "active_config_hash": self.active_config_hash,
            "cached_queries": len(self._query_cache),
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
            "invalidation_count": self._invalidation_count,
            "segment_loaded": self._active_segment is not None,
        }
