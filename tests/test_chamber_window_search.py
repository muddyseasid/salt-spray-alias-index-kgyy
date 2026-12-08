"""Unit tests for chamber_window_search RRF fusion and revocation window filtering."""

from __future__ import annotations

import unittest

from salt_spray_index.chamber_window_search.contracts import (
    ChamberSearchError,
    ChamberSearchQuery,
    ChannelScoreEntry,
    RRFConfig,
)
from salt_spray_index.chamber_window_search.service import ChamberWindowSearchService
from salt_spray_index.corrosion_slot_bitmap.contracts import ChamberSlotRecord
from salt_spray_index.corrosion_slot_bitmap.service import CorrosionSlotBitmapService
from salt_spray_index.nozzle_fault_revoker.service import NozzleFaultRevokerService
from salt_spray_index.spray_fit_calibrator.service import SprayFitCalibratorService


def _build_search_stack() -> tuple[
    CorrosionSlotBitmapService,
    NozzleFaultRevokerService,
    ChamberWindowSearchService,
]:
    bitmap = CorrosionSlotBitmapService()
    revoker = NozzleFaultRevokerService()
    calibrator = SprayFitCalibratorService()
    search = ChamberWindowSearchService(bitmap, revoker, calibrator)
    slots = [
        {
            "chamber_id": "CH-NSS-01",
            "slot_id": "SLOT-1",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.0,
            "humidity_pct": 97.0,
            "bay_zone": "BAY_A",
            "nozzle_channel": "M1",
            "avail_start": 1000,
            "avail_end": 10000,
            "fallout_series": [1.5, 1.5, 1.5],
            "pressure_series": [98.0, 98.0, 98.0],
            "temp_series": [35.0, 35.0, 35.0],
        },
        {
            "chamber_id": "CH-NSS-02",
            "slot_id": "SLOT-2",
            "standard": "NSS",
            "nacl_pct": 5.1,
            "temp_c": 35.3,
            "humidity_pct": 95.0,
            "bay_zone": "BAY_B",
            "nozzle_channel": "M2",
            "avail_start": 1000,
            "avail_end": 10000,
            "fallout_series": [1.45, 1.48, 1.46],
            "pressure_series": [97.0, 97.4, 97.2],
            "temp_series": [35.3, 35.2, 35.4],
        },
        {
            "chamber_id": "CH-NSS-03",
            "slot_id": "SLOT-3",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.1,
            "humidity_pct": 88.0,
            "bay_zone": "BAY_A",
            "nozzle_channel": "M3",
            "avail_start": 1000,
            "avail_end": 10000,
            "fallout_series": [1.5, 1.5, 1.5],
            "pressure_series": [98.0, 98.0, 98.0],
            "temp_series": [35.0, 35.0, 35.0],
        },
    ]
    bitmap.build_segment(epoch_id=1, config_hash="cfg-1", raw_slots=slots)
    return bitmap, revoker, search


class TestChamberWindowSearch(unittest.TestCase):
    """Verify RRF scale invariance, half-open revocation filtering, and caching."""

    def test_rrf_ranking_invariant_to_channel_scaling(self) -> None:
        _, _, search = _build_search_stack()
        query = ChamberSearchQuery(standard="NSS", req_start=2000, req_end=4000, top_k=5)
        base = search.search(query, rrf_override=RRFConfig(k=60))
        scaled_std = search.search(query, rrf_override=RRFConfig(k=60, standard_channel_scale=5000.0))
        scaled_uni = search.search(query, rrf_override=RRFConfig(k=60, uniformity_channel_scale=0.001))

        base_order = [(h.chamber_id, round(h.rrf_score, 10)) for h in base.hits]
        self.assertEqual([(h.chamber_id, round(h.rrf_score, 10)) for h in scaled_std.hits], base_order)
        self.assertEqual([(h.chamber_id, round(h.rrf_score, 10)) for h in scaled_uni.hits], base_order)

    def test_direct_rrf_fusion_ignores_heterogeneous_magnitude_gap(self) -> None:
        _, _, search = _build_search_stack()
        slot_a = ChamberSlotRecord.from_dict(
            {
                "chamber_id": "CH-A",
                "slot_id": "S1",
                "standard": "NSS",
                "nacl_pct": 5.0,
                "temp_c": 35.0,
                "humidity_pct": 95.0,
                "avail_start": 1000,
                "avail_end": 5000,
            }
        )
        slot_b = ChamberSlotRecord.from_dict(
            {
                "chamber_id": "CH-B",
                "slot_id": "S1",
                "standard": "NSS",
                "nacl_pct": 5.0,
                "temp_c": 35.0,
                "humidity_pct": 95.0,
                "avail_start": 1000,
                "avail_end": 5000,
            }
        )
        lookup = {("CH-A", "S1"): slot_a, ("CH-B", "S1"): slot_b}
        std_scores = [ChannelScoreEntry("CH-A", "S1", 10.0), ChannelScoreEntry("CH-B", "S1", 20.0)]
        uni_scores = [ChannelScoreEntry("CH-A", "S1", 0.9), ChannelScoreEntry("CH-B", "S1", 0.1)]

        fused_1 = search.fuse_heterogeneous_channels(std_scores, uni_scores, lookup, RRFConfig(k=60))
        fused_2 = search.fuse_heterogeneous_channels(
            std_scores,
            uni_scores,
            lookup,
            RRFConfig(k=60, standard_channel_scale=1e6, uniformity_channel_scale=1e-4),
        )
        self.assertEqual([h.chamber_id for h in fused_1], [h.chamber_id for h in fused_2])
        self.assertEqual([h.rrf_score for h in fused_1], [h.rrf_score for h in fused_2])

    def test_revoked_half_open_window_filters_chamber(self) -> None:
        _, revoker, search = _build_search_stack()
        revoker.register_revocation(
            {
                "revoke_id": "REV-101",
                "chamber_id": "CH-NSS-01",
                "fault_code": "CLOGGED_NOZZLE",
                "start_ts": 3000,
                "end_ts": 5000,
            },
            epoch_id=1,
        )
        overlapping_res = search.search(ChamberSearchQuery(standard="NSS", req_start=2500, req_end=3500))
        self.assertEqual([h.chamber_id for h in overlapping_res.hits], ["CH-NSS-02"])
        revoked_ex = [ex for ex in overlapping_res.excluded if ex.chamber_id == "CH-NSS-01"]
        self.assertEqual(len(revoked_ex), 1)
        self.assertEqual(revoked_ex[0].reason_code, "REVOKED_NOZZLE_WINDOW")

        # Half-open boundary [5000, 6000) is NOT blocked by [3000, 5000)
        boundary_res = search.search(ChamberSearchQuery(standard="NSS", req_start=5000, req_end=6000))
        self.assertIn("CH-NSS-01", [h.chamber_id for h in boundary_res.hits])

    def test_low_humidity_and_outside_slot_exclusions(self) -> None:
        _, _, search = _build_search_stack()
        res = search.search(
            ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000, min_humidity_pct=92.0)
        )
        ex_map = {ex.chamber_id: ex.reason_code for ex in res.excluded}
        self.assertEqual(ex_map.get("CH-NSS-03"), "HUMIDITY_BELOW_MIN")

        out_res = search.search(ChamberSearchQuery(standard="NSS", req_start=500, req_end=3000, min_humidity_pct=85.0))
        self.assertEqual(len(out_res.hits), 0)
        self.assertTrue(all(ex.reason_code == "OUTSIDE_AVAILABLE_SLOT" for ex in out_res.excluded))

    def test_search_cache_hit_and_invalidation(self) -> None:
        _, _, search = _build_search_stack()
        q = ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000)
        first = search.search(q)
        second = search.search(q)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        evicted = search.invalidate_cache("cfg-2")
        self.assertEqual(evicted, 1)
        third = search.search(q)
        self.assertFalse(third.cache_hit)

    def test_invalid_search_query_raises_error(self) -> None:
        with self.assertRaises(ChamberSearchError):
            ChamberSearchQuery(standard="NSS", req_start=5000, req_end=5000)
        with self.assertRaises(ChamberSearchError):
            ChamberSearchQuery(standard="INVALID", req_start=1000, req_end=2000)

    def test_preferred_bay_boosts_standard_channel_rank(self) -> None:
        _, _, search = _build_search_stack()
        res = search.search(
            ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000, preferred_bay="BAY_B")
        )
        by_id = {h.chamber_id: h for h in res.hits}
        self.assertEqual(by_id["CH-NSS-02"].standard_env_rank, 1)
