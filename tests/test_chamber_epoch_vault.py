"""Unit tests for chamber_epoch_vault optimistic WAL switching, rollback, and cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from salt_spray_index.chamber_epoch_vault.contracts import (
    EpochPublishRequest,
    EpochRollbackRequest,
    EpochVaultError,
)
from salt_spray_index.chamber_epoch_vault.service import ChamberEpochVaultService
from salt_spray_index.chamber_wal_store import ChamberWalStore, EpochNotFoundError, StaleEpochError
from salt_spray_index.chamber_window_search.contracts import ChamberSearchQuery
from salt_spray_index.chamber_window_search.service import ChamberWindowSearchService
from salt_spray_index.corrosion_slot_bitmap.contracts import BitmapQueryFilter
from salt_spray_index.corrosion_slot_bitmap.service import CorrosionSlotBitmapService
from salt_spray_index.nozzle_fault_revoker.service import NozzleFaultRevokerService
from salt_spray_index.salt_publish_ledger.service import SaltPublishLedgerService
from salt_spray_index.spray_fit_calibrator.service import SprayFitCalibratorService


def _seed_slots() -> list[dict[str, object]]:
    return [
        {
            "chamber_id": "CH-NSS-01",
            "slot_id": "SLOT-1",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.0,
            "humidity_pct": 96.0,
            "bay_zone": "BAY_A",
            "nozzle_channel": "M1",
            "avail_start": 1000,
            "avail_end": 10000,
            "status": "OPEN",
        },
        {
            "chamber_id": "CH-NSS-02",
            "slot_id": "SLOT-2",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.2,
            "humidity_pct": 95.5,
            "bay_zone": "BAY_A",
            "nozzle_channel": "M2",
            "avail_start": 1000,
            "avail_end": 10000,
            "status": "OPEN",
        },
    ]


class TestChamberEpochVault(unittest.TestCase):
    """Verify BEGIN IMMEDIATE optimistic lock, rollback, and three-cache invalidation."""

    def _make_vault(self, tmp_dir: str) -> tuple[
        ChamberWalStore,
        CorrosionSlotBitmapService,
        NozzleFaultRevokerService,
        ChamberWindowSearchService,
        SaltPublishLedgerService,
        ChamberEpochVaultService,
    ]:
        wal = ChamberWalStore(Path(tmp_dir) / "vault.sqlite")
        policy = {"policy_version": "2026.12", "rrf_k": 60}
        wal.bootstrap_if_empty(policy, _seed_slots(), {"CH-NSS-01": "CH-NSS-01"}, 1765000000)
        bitmap = CorrosionSlotBitmapService()
        revoker = NozzleFaultRevokerService()
        calibrator = SprayFitCalibratorService()
        search = ChamberWindowSearchService(bitmap, revoker, calibrator)
        ledger = SaltPublishLedgerService(wal)
        vault = ChamberEpochVaultService(wal, bitmap, search, ledger, revoker, policy)
        vault.sync_active_views()
        return wal, bitmap, revoker, search, ledger, vault

    def test_stale_epoch_commit_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, vault = self._make_vault(tmp)
            res = vault.publish_epoch(
                EpochPublishRequest(expected_epoch=1, reason="valid-publish"),
                slots=_seed_slots(),
                tombstones=[],
                alias_map={},
                watermark_ts=1765001000,
            )
            self.assertEqual(res.new_epoch, 2)
            with self.assertRaises(StaleEpochError) as ctx:
                vault.publish_epoch(
                    EpochPublishRequest(expected_epoch=1, reason="stale-writer"),
                    slots=_seed_slots(),
                    tombstones=[],
                    alias_map={},
                    watermark_ts=1765002000,
                )
            self.assertEqual(ctx.exception.expected_epoch, 1)
            self.assertEqual(ctx.exception.current_epoch, 2)

    def test_epoch_switch_invalidates_all_downstream_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, bitmap, _, search, ledger, vault = self._make_vault(tmp)

            # Warm all three downstream caches
            bitmap.query_slots(BitmapQueryFilter(standard="NSS"))
            search.search(ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000))
            ledger.read_chain()

            self.assertEqual(bitmap.cache_diagnostics()["cached_queries"], 1)
            self.assertEqual(search.cache_diagnostics()["cached_searches"], 1)
            self.assertTrue(ledger.cache_diagnostics()["cache_populated"])

            tomb = [
                {
                    "revoke_id": "REV-200",
                    "chamber_id": "CH-NSS-02",
                    "fault_code": "CLOGGED_NOZZLE",
                    "start_ts": 2000,
                    "end_ts": 4000,
                    "epoch_id": 2,
                    "active": True,
                }
            ]
            res = vault.publish_epoch(
                EpochPublishRequest(expected_epoch=1, reason="revoke-switch"),
                slots=_seed_slots(),
                tombstones=tomb,
                alias_map={},
                watermark_ts=1765001500,
            )
            self.assertEqual(res.invalidation.bitmap_evicted, 1)
            self.assertEqual(res.invalidation.search_evicted, 1)
            self.assertEqual(res.invalidation.ledger_evicted, 1)
            self.assertEqual(
                res.invalidation.invalidated_modules,
                ("corrosion_slot_bitmap", "chamber_window_search", "salt_publish_ledger"),
            )
            self.assertEqual(bitmap.active_config_hash, res.config_hash)
            self.assertEqual(ledger.bound_config_hash, res.config_hash)
            self.assertEqual(search.cache_diagnostics()["cached_searches"], 0)

            after_search = search.search(ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000))
            self.assertFalse(after_search.cache_hit)
            self.assertEqual([h.chamber_id for h in after_search.hits], ["CH-NSS-01"])

    def test_rollback_restores_slots_and_tombstones_monotonically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, revoker, search, _, vault = self._make_vault(tmp)
            tomb = [
                {
                    "revoke_id": "REV-BAD",
                    "chamber_id": "CH-NSS-01",
                    "fault_code": "FALLOUT_DRIFT",
                    "start_ts": 2000,
                    "end_ts": 5000,
                    "epoch_id": 2,
                    "active": True,
                }
            ]
            pub = vault.publish_epoch(
                EpochPublishRequest(expected_epoch=1, reason="add-fault"),
                slots=_seed_slots()[:1],
                tombstones=tomb,
                alias_map={},
                watermark_ts=1765001000,
            )
            self.assertEqual(pub.new_epoch, 2)
            self.assertEqual(len(revoker.list_tombstones()), 1)

            rb = vault.rollback_epoch(
                EpochRollbackRequest(expected_epoch=2, target_epoch=1, reason="false-alarm")
            )
            self.assertEqual(rb.new_epoch, 3)
            self.assertEqual(rb.restored_from_epoch, 1)
            self.assertEqual(rb.tombstone_count, 0)
            self.assertEqual(len(revoker.list_tombstones()), 0)

            hits = search.search(ChamberSearchQuery(standard="NSS", req_start=2000, req_end=3000))
            self.assertEqual(len(hits.hits), 2)

    def test_stale_rollback_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, vault = self._make_vault(tmp)
            vault.publish_epoch(
                EpochPublishRequest(expected_epoch=1, reason="v2"),
                slots=_seed_slots(),
                tombstones=[],
                alias_map={},
                watermark_ts=1765001000,
            )
            with self.assertRaises(StaleEpochError):
                vault.rollback_epoch(EpochRollbackRequest(expected_epoch=3, target_epoch=1, reason="bad"))

    def test_invalid_rollback_request_bounds(self) -> None:
        with self.assertRaises(EpochVaultError):
            EpochRollbackRequest(expected_epoch=2, target_epoch=2, reason="self")
        with self.assertRaises(EpochVaultError):
            EpochRollbackRequest(expected_epoch=0, target_epoch=1, reason="zero")

    def test_missing_target_epoch_raises_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wal, _, _, _, _, _ = self._make_vault(tmp)
            with self.assertRaises(EpochNotFoundError):
                wal.get_epoch_snapshot(999)

    def test_state_view_exposes_history_and_downstream_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, vault = self._make_vault(tmp)
            state = vault.get_state()
            self.assertEqual(state.current_epoch, 1)
            self.assertEqual(state.slot_count, 2)
            self.assertIn("corrosion_slot_bitmap", state.downstream_caches)
            self.assertIn("chamber_window_search", state.downstream_caches)
            self.assertIn("salt_publish_ledger", state.downstream_caches)
