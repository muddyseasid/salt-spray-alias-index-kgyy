"""Unit tests for corrosion_slot_bitmap bitwise inverted segments and config_hash isolation."""

from __future__ import annotations

import unittest

from salt_spray_index.corrosion_slot_bitmap.contracts import (
    BitmapQueryFilter,
    StaleBitmapViewError,
    humidity_bucket,
    nacl_bucket,
    temp_bucket,
)
from salt_spray_index.corrosion_slot_bitmap.service import CorrosionSlotBitmapService


def _sample_slots() -> list[dict[str, object]]:
    return [
        {
            "chamber_id": "CH-NSS-01",
            "slot_id": "SLOT-1",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.0,
            "humidity_pct": 96.0,
            "bay_zone": "BAY_A",
            "nozzle_channel": "MANIFOLD_N1",
            "avail_start": 1765000000,
            "avail_end": 1765040000,
            "status": "OPEN",
        },
        {
            "chamber_id": "CH-NSS-02",
            "slot_id": "SLOT-2",
            "standard": "NSS",
            "nacl_pct": 5.2,
            "temp_c": 35.5,
            "humidity_pct": 98.0,
            "bay_zone": "BAY_B",
            "nozzle_channel": "MANIFOLD_N2",
            "avail_start": 1765000000,
            "avail_end": 1765040000,
            "status": "OPEN",
        },
        {
            "chamber_id": "CH-CASS-01",
            "slot_id": "SLOT-3",
            "standard": "CASS",
            "nacl_pct": 5.0,
            "temp_c": 50.0,
            "humidity_pct": 98.5,
            "bay_zone": "BAY_C",
            "nozzle_channel": "MANIFOLD_C1",
            "avail_start": 1765000000,
            "avail_end": 1765040000,
            "status": "OPEN",
        },
        {
            "chamber_id": "CH-NSS-03",
            "slot_id": "SLOT-CLOSED",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.0,
            "humidity_pct": 95.0,
            "bay_zone": "BAY_A",
            "nozzle_channel": "MANIFOLD_N3",
            "avail_start": 1765000000,
            "avail_end": 1765040000,
            "status": "CLOSED",
        },
    ]


class TestCorrosionSlotBitmap(unittest.TestCase):
    """Verify bitset posting intersections, bucket boundaries, and config_hash isolation."""

    def test_bucket_classification_boundaries(self) -> None:
        self.assertEqual(nacl_bucket(3.5), "NACL_LOW")
        self.assertEqual(nacl_bucket(5.0), "NACL_STD_5")
        self.assertEqual(nacl_bucket(10.0), "NACL_HIGH")
        self.assertEqual(temp_bucket(25.0), "TEMP_COOL")
        self.assertEqual(temp_bucket(35.0), "TEMP_35C")
        self.assertEqual(temp_bucket(50.0), "TEMP_50C_PLUS")
        self.assertEqual(humidity_bucket(85.0), "RH_MODERATE")
        self.assertEqual(humidity_bucket(96.0), "RH_SATURATED")
        self.assertEqual(humidity_bucket(98.5), "RH_DENSE_FOG")

    def test_bitwise_intersection_excludes_closed_slots(self) -> None:
        svc = CorrosionSlotBitmapService()
        stats = svc.build_segment(epoch_id=1, config_hash="hash-v1", raw_slots=_sample_slots())
        self.assertEqual(stats.slot_count, 4)

        nss_hits = svc.query_slots(BitmapQueryFilter(standard="NSS"))
        self.assertEqual([h.chamber_id for h in nss_hits], ["CH-NSS-01", "CH-NSS-02"])

    def test_multi_predicate_bitmap_intersection(self) -> None:
        svc = CorrosionSlotBitmapService()
        svc.build_segment(epoch_id=2, config_hash="hash-v2", raw_slots=_sample_slots())
        hits = svc.query_slots(
            BitmapQueryFilter(
                standard="NSS",
                nacl_band="NACL_STD_5",
                temp_band="TEMP_35C",
                humidity_band="RH_DENSE_FOG",
                bay_zone="BAY_B",
            )
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].chamber_id, "CH-NSS-02")

    def test_stale_config_hash_query_is_rejected(self) -> None:
        svc = CorrosionSlotBitmapService()
        svc.build_segment(epoch_id=3, config_hash="hash-v3", raw_slots=_sample_slots())
        with self.assertRaises(StaleBitmapViewError) as ctx:
            svc.query_slots(BitmapQueryFilter(standard="CASS", expected_config_hash="hash-v1"))
        self.assertEqual(ctx.exception.requested_hash, "hash-v1")
        self.assertEqual(ctx.exception.active_hash, "hash-v3")

    def test_cache_hits_and_invalidation_on_rebuild(self) -> None:
        svc = CorrosionSlotBitmapService()
        svc.build_segment(epoch_id=1, config_hash="hash-a", raw_slots=_sample_slots())
        filt = BitmapQueryFilter(standard="CASS")
        first = svc.query_slots(filt)
        second = svc.query_slots(filt)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(svc.cache_diagnostics()["cache_hits"], 1)

        stats = svc.build_segment(epoch_id=2, config_hash="hash-b", raw_slots=_sample_slots()[:1])
        self.assertEqual(stats.invalidated_entries, 1)
        self.assertEqual(svc.query_slots(BitmapQueryFilter(standard="CASS")), [])

    def test_explicit_invalidate_cache_clears_stale_segment(self) -> None:
        svc = CorrosionSlotBitmapService()
        svc.build_segment(epoch_id=1, config_hash="hash-old", raw_slots=_sample_slots())
        svc.query_slots(BitmapQueryFilter(standard="NSS"))
        evicted = svc.invalidate_cache(new_config_hash="hash-new")
        self.assertEqual(evicted, 1)
        self.assertEqual(svc.query_slots(BitmapQueryFilter(standard="NSS")), [])

    def test_nozzle_channel_filter_selects_exact_manifold(self) -> None:
        svc = CorrosionSlotBitmapService()
        svc.build_segment(epoch_id=1, config_hash="hash-ch", raw_slots=_sample_slots())
        hits = svc.query_slots(BitmapQueryFilter(nozzle_channel="MANIFOLD_C1"))
        self.assertEqual([h.chamber_id for h in hits], ["CH-CASS-01"])
