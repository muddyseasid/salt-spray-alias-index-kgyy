"""Unit tests for fog_delta_stream alias equivalence merging and late-event reduction."""

from __future__ import annotations

import random
import unittest

from salt_spray_index.fog_delta_stream.contracts import (
    FogDeltaError,
    FogDeltaEvent,
    LateEventPolicy,
)
from salt_spray_index.fog_delta_stream.service import FogDeltaStreamService


class TestFogDeltaStream(unittest.TestCase):
    """Verify multi-alias equivalence merging, out-of-order reduction, and watermark rules."""

    def test_alias_equivalence_merging_is_order_invariant(self) -> None:
        base_events = [
            {
                "event_id": "e1",
                "seq_no": 10,
                "event_ts": 1765001000,
                "op": "UPSERT_SLOT",
                "chamber_id": "CAB-01-NSS",
                "aliases": ["NSS_BAY_A_01"],
                "slot_id": "SLOT-1",
                "standard": "NSS",
                "temp_c": 35.0,
                "avail_start": 1765000000,
                "avail_end": 1765020000,
            },
            {
                "event_id": "e2",
                "seq_no": 11,
                "event_ts": 1765001500,
                "op": "UPDATE_UNIFORMITY",
                "chamber_id": "CH-NSS-01",
                "aliases": ["LAB1-NSS-01"],
                "slot_id": "SLOT-1",
                "standard": "NSS",
                "temp_c": 35.1,
                "avail_start": 1765000000,
                "avail_end": 1765020000,
                "fallout_series": [1.5, 1.51, 1.49],
            },
            {
                "event_id": "e3",
                "seq_no": 12,
                "event_ts": 1765001800,
                "op": "ALIAS_MERGE",
                "chamber_id": "LAB1-NSS-01",
                "aliases": ["NSS_BAY_A_01", "CH-NSS-01"],
                "slot_id": "SLOT-1",
                "standard": "NSS",
                "avail_start": 1765000000,
                "avail_end": 1765020000,
            },
        ]
        policy = LateEventPolicy(watermark_ts=1765002000, late_window_sec=1200)

        rng = random.Random(42)
        baseline_groups = None
        baseline_slots = None
        for _ in range(6):
            shuffled = list(base_events)
            rng.shuffle(shuffled)
            svc = FogDeltaStreamService()
            batch = svc.ingest_batch(shuffled, policy)
            groups = [(g.canonical_id, g.members) for g in batch.equivalence_groups]
            if baseline_groups is None:
                baseline_groups = groups
                baseline_slots = batch.merged_slots
            else:
                self.assertEqual(groups, baseline_groups)
                self.assertEqual(batch.merged_slots, baseline_slots)

        self.assertIsNotNone(baseline_slots)
        self.assertIn(("CH-NSS-01", "SLOT-1"), baseline_slots)
        self.assertEqual(baseline_slots[("CH-NSS-01", "SLOT-1")]["temp_c"], 35.1)

    def test_late_arrival_within_window_accepted_and_flagged(self) -> None:
        svc = FogDeltaStreamService()
        policy = LateEventPolicy(watermark_ts=1765005000, late_window_sec=900)
        batch = svc.ingest_batch(
            [
                {
                    "event_id": "late-ok",
                    "seq_no": 5,
                    "event_ts": 1765004200,
                    "op": "UPSERT_SLOT",
                    "chamber_id": "CH-AASS-02",
                    "slot_id": "SLOT-DAY",
                    "standard": "AASS",
                    "avail_start": 1765004000,
                    "avail_end": 1765020000,
                }
            ],
            policy,
        )
        self.assertEqual(batch.accepted_count, 1)
        self.assertEqual(batch.late_accepted_count, 1)
        self.assertEqual(len(batch.quarantined), 0)
        self.assertTrue(batch.merged_slots[("CH-AASS-02", "SLOT-DAY")]["late_arrival"])

    def test_expired_event_beyond_watermark_is_quarantined(self) -> None:
        svc = FogDeltaStreamService()
        policy = LateEventPolicy(watermark_ts=1765005000, late_window_sec=600)
        batch = svc.ingest_batch(
            [
                {
                    "event_id": "too-old",
                    "seq_no": 1,
                    "event_ts": 1765003999,
                    "op": "UPSERT_SLOT",
                    "chamber_id": "CH-NSS-09",
                    "slot_id": "SLOT-1",
                    "standard": "NSS",
                    "avail_start": 1765003000,
                    "avail_end": 1765010000,
                }
            ],
            policy,
        )
        self.assertEqual(batch.accepted_count, 0)
        self.assertEqual(len(batch.quarantined), 1)
        self.assertEqual(batch.quarantined[0].reason_code, "EXPIRED_WATERMARK_DROP")

    def test_out_of_order_tie_breaking_uses_seq_no(self) -> None:
        svc = FogDeltaStreamService()
        policy = LateEventPolicy(watermark_ts=1765002000, late_window_sec=900)
        batch = svc.ingest_batch(
            [
                {
                    "event_id": "evt-b",
                    "seq_no": 20,
                    "event_ts": 1765002000,
                    "op": "UPSERT_SLOT",
                    "chamber_id": "CH-CASS-01",
                    "slot_id": "SLOT-1",
                    "standard": "CASS",
                    "temp_c": 50.5,
                    "avail_start": 1765000000,
                    "avail_end": 1765020000,
                },
                {
                    "event_id": "evt-a",
                    "seq_no": 10,
                    "event_ts": 1765002000,
                    "op": "UPSERT_SLOT",
                    "chamber_id": "CH-CASS-01",
                    "slot_id": "SLOT-1",
                    "standard": "CASS",
                    "temp_c": 50.0,
                    "avail_start": 1765000000,
                    "avail_end": 1765020000,
                },
            ],
            policy,
        )
        self.assertEqual(batch.merged_slots[("CH-CASS-01", "SLOT-1")]["temp_c"], 50.5)

    def test_close_slot_removes_active_slot(self) -> None:
        svc = FogDeltaStreamService([{"canonical_id": "CH-NSS-01", "aliases": ["CAB-01-NSS"]}])
        policy = LateEventPolicy(watermark_ts=1765002000, late_window_sec=900)
        existing = [
            {
                "chamber_id": "CAB-01-NSS",
                "slot_id": "SLOT-A",
                "standard": "NSS",
                "nacl_pct": 5.0,
                "temp_c": 35.0,
                "humidity_pct": 96.0,
                "avail_start": 1765000000,
                "avail_end": 1765010000,
            }
        ]
        batch = svc.ingest_batch(
            [
                {
                    "event_id": "close-1",
                    "seq_no": 30,
                    "event_ts": 1765002100,
                    "op": "CLOSE_SLOT",
                    "chamber_id": "CH-NSS-01",
                    "slot_id": "SLOT-A",
                    "standard": "NSS",
                }
            ],
            policy,
            existing_slots=existing,
        )
        self.assertNotIn(("CH-NSS-01", "SLOT-A"), batch.merged_slots)
        self.assertIn(("CH-NSS-01", "SLOT-A"), batch.closed_keys)

    def test_invalid_schema_quarantined_and_direct_parse_raises(self) -> None:
        with self.assertRaises(FogDeltaError):
            FogDeltaEvent.from_dict(
                {
                    "event_id": "bad",
                    "seq_no": 1,
                    "event_ts": 1765001000,
                    "op": "UPSERT_SLOT",
                    "chamber_id": "CH-NSS-01",
                    "standard": "INVALID_STD",
                }
            )
        svc = FogDeltaStreamService()
        batch = svc.ingest_batch(
            [{"event_id": "bad-nacl", "seq_no": 1, "event_ts": 1765001000, "chamber_id": "X", "nacl_pct": 99.0}],
            LateEventPolicy(watermark_ts=1765001000),
        )
        self.assertEqual(len(batch.quarantined), 1)
        self.assertEqual(batch.quarantined[0].reason_code, "SCHEMA_VALIDATION_ERROR")

    def test_alias_rules_persist_across_calls(self) -> None:
        svc = FogDeltaStreamService([{"canonical_id": "CH-CASS-02", "aliases": ["CASS_BAY_C_02"]}])
        self.assertEqual(svc.resolve_chamber_id("cass_bay_c_02"), "CH-CASS-02")
        svc.register_alias_rules([{"canonical_id": "CH-CASS-02", "aliases": ["HOT-CASS-02"]}])
        self.assertEqual(svc.resolve_chamber_id("HOT-CASS-02"), "CH-CASS-02")
