"""Unit tests for nozzle_fault_revoker half-open [start, end) intervals."""

from __future__ import annotations

import unittest

from salt_spray_index.nozzle_fault_revoker.contracts import (
    HalfOpenWindow,
    NozzleFaultError,
)
from salt_spray_index.nozzle_fault_revoker.service import (
    NozzleFaultRevokerService,
    merge_half_open_windows,
    subtract_half_open_windows,
)


class TestNozzleFaultRevoker(unittest.TestCase):
    """Verify strict half-open window boundaries, merging, subtraction, and rollback."""

    def test_half_open_boundary_no_overlap_or_gap(self) -> None:
        w1 = HalfOpenWindow(1000, 2000)
        w2 = HalfOpenWindow(2000, 3000)
        self.assertFalse(w1.overlaps(w2))
        self.assertIsNone(w1.intersection(w2))
        self.assertTrue(w1.contains_ts(1000))
        self.assertFalse(w1.contains_ts(2000))
        self.assertTrue(w2.contains_ts(2000))

        merged = merge_half_open_windows([w2, w1])
        self.assertEqual(merged, [HalfOpenWindow(1000, 3000)])
        self.assertEqual(merged[0].duration_sec, w1.duration_sec + w2.duration_sec)

    def test_rejects_empty_or_inverted_half_open_window(self) -> None:
        with self.assertRaises(NozzleFaultError):
            HalfOpenWindow(2000, 2000)
        with self.assertRaises(NozzleFaultError):
            HalfOpenWindow(3000, 2000)

    def test_subtract_fault_windows_preserves_exact_remaining_slices(self) -> None:
        avail = HalfOpenWindow(1000, 5000)
        blocks = [HalfOpenWindow(1500, 2500), HalfOpenWindow(2500, 3500), HalfOpenWindow(4500, 6000)]
        remaining = subtract_half_open_windows(avail, blocks)
        self.assertEqual(remaining, [HalfOpenWindow(1000, 1500), HalfOpenWindow(3500, 4500)])
        total_rem = sum(w.duration_sec for w in remaining)
        self.assertEqual(total_rem, 1500)

    def test_inspect_window_boundary_adjacent_request_not_blocked(self) -> None:
        svc = NozzleFaultRevokerService()
        svc.register_revocation(
            {
                "revoke_id": "REV-1",
                "chamber_id": "CH-NSS-02",
                "fault_code": "CLOGGED_NOZZLE",
                "start_ts": 1765003600,
                "end_ts": 1765007200,
            },
            epoch_id=2,
        )
        adjacent_before = svc.inspect_window("CH-NSS-02", 1765000000, 1765003600)
        adjacent_after = svc.inspect_window("CH-NSS-02", 1765007200, 1765010800)
        overlapping = svc.inspect_window("CH-NSS-02", 1765007199, 1765010800)

        self.assertFalse(adjacent_before.blocked)
        self.assertFalse(adjacent_after.blocked)
        self.assertTrue(overlapping.blocked)
        self.assertEqual(overlapping.revoked_duration_sec, 1)
        self.assertEqual(overlapping.blocking_revokes, ("REV-1",))

    def test_overlapping_tombstones_do_not_double_count_duration(self) -> None:
        svc = NozzleFaultRevokerService()
        svc.register_revocation(
            {
                "revoke_id": "REV-A",
                "chamber_id": "CH-CASS-01",
                "fault_code": "PRESSURE_DROP",
                "start_ts": 1000,
                "end_ts": 3000,
            },
            epoch_id=2,
        )
        svc.register_revocation(
            {
                "revoke_id": "REV-B",
                "chamber_id": "CH-CASS-01",
                "fault_code": "HEATER_FAULT",
                "start_ts": 2000,
                "end_ts": 4500,
            },
            epoch_id=2,
        )
        self.assertEqual(svc.total_revoked_seconds("CH-CASS-01"), 3500)
        audit = svc.inspect_window("CH-CASS-01", 1500, 4000)
        self.assertEqual(audit.revoked_duration_sec, 2500)
        self.assertEqual(audit.blocking_revokes, ("REV-A", "REV-B"))

    def test_deactivate_by_epoch_removes_rolled_back_revocations(self) -> None:
        svc = NozzleFaultRevokerService()
        svc.register_revocation(
            {
                "revoke_id": "REV-E1",
                "chamber_id": "CH-NSS-01",
                "fault_code": "CLOGGED_NOZZLE",
                "start_ts": 1000,
                "end_ts": 2000,
            },
            epoch_id=1,
        )
        svc.register_revocation(
            {
                "revoke_id": "REV-E3",
                "chamber_id": "CH-NSS-01",
                "fault_code": "FALLOUT_DRIFT",
                "start_ts": 3000,
                "end_ts": 4000,
            },
            epoch_id=3,
        )
        removed = svc.deactivate_by_epoch(3)
        self.assertEqual(removed, ["REV-E3"])
        self.assertEqual([t.revoke_id for t in svc.list_tombstones("CH-NSS-01")], ["REV-E1"])

    def test_rejects_unknown_fault_code(self) -> None:
        svc = NozzleFaultRevokerService()
        with self.assertRaises(NozzleFaultError):
            svc.register_revocation(
                {
                    "revoke_id": "REV-BAD",
                    "chamber_id": "CH-NSS-01",
                    "fault_code": "UNKNOWN_CODE",
                    "start_ts": 1000,
                    "end_ts": 2000,
                },
                epoch_id=1,
            )
