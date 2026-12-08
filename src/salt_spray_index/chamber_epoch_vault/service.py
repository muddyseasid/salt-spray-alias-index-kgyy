"""Optimistic-lock epoch vault coordinating SQLite WAL switches and cache invalidation."""

from __future__ import annotations

from typing import Any

from ..chamber_wal_store import ChamberWalStore
from ..chamber_window_search.service import ChamberWindowSearchService
from ..corrosion_slot_bitmap.service import CorrosionSlotBitmapService
from ..nozzle_fault_revoker.service import NozzleFaultRevokerService
from ..salt_publish_ledger.service import SaltPublishLedgerService
from .contracts import (
    CacheInvalidationReceipt,
    EpochPublishRequest,
    EpochRollbackRequest,
    EpochStateView,
    EpochTransitionResult,
)


class ChamberEpochVaultService:
    """Executes BEGIN IMMEDIATE epoch transitions and cascades cache invalidations."""

    def __init__(
        self,
        wal_store: ChamberWalStore,
        bitmap_service: CorrosionSlotBitmapService,
        search_service: ChamberWindowSearchService,
        ledger_service: SaltPublishLedgerService,
        revoker_service: NozzleFaultRevokerService,
        policy: dict[str, Any],
    ) -> None:
        self._wal = wal_store
        self._bitmap = bitmap_service
        self._search = search_service
        self._ledger = ledger_service
        self._revoker = revoker_service
        self._policy = dict(policy)

    def _broadcast_invalidation(self, old_hash: str, new_hash: str) -> CacheInvalidationReceipt:
        """Invalidate all three downstream caches when config_hash advances or rolls back."""
        bitmap_evicted = self._bitmap.invalidate_cache(new_hash)
        search_evicted = self._search.invalidate_cache(new_hash)
        ledger_evicted = self._ledger.invalidate_cache(new_hash)
        return CacheInvalidationReceipt(
            old_config_hash=old_hash,
            new_config_hash=new_hash,
            bitmap_evicted=bitmap_evicted,
            search_evicted=search_evicted,
            ledger_evicted=ledger_evicted,
        )

    def sync_active_views(self) -> dict[str, Any]:
        """Materialize the active SQLite epoch snapshot into in-memory bitmap and revoker."""
        head = self._wal.get_active_head()
        epoch_id = int(head["current_epoch"])
        cfg_hash = str(head["config_hash"])
        if epoch_id <= 0:
            return {"epoch_id": 0, "config_hash": "", "slot_count": 0, "tombstone_count": 0}
        snapshot = self._wal.get_epoch_snapshot(epoch_id)
        slots = list(snapshot.payload.get("slots", []))
        tombstones = list(snapshot.payload.get("tombstones", []))
        self._revoker.load_tombstones(tombstones)
        self._bitmap.build_segment(epoch_id, cfg_hash, slots)
        self._search.invalidate_cache(cfg_hash)
        self._ledger.invalidate_cache(cfg_hash)
        return {
            "epoch_id": epoch_id,
            "config_hash": cfg_hash,
            "slot_count": len(slots),
            "tombstone_count": len(tombstones),
        }

    def publish_epoch(
        self,
        request: EpochPublishRequest,
        slots: list[dict[str, Any]],
        tombstones: list[dict[str, Any]],
        alias_map: dict[str, str],
        watermark_ts: int,
        alias_ownership: list[dict[str, Any]] | None = None,
    ) -> EpochTransitionResult:
        """Commit a new chamber index epoch with optimistic lock and cache invalidation."""
        head_before = self._wal.get_active_head()
        old_hash = str(head_before.get("config_hash", ""))
        commit_res = self._wal.commit_publish(
            expected_epoch=request.expected_epoch,
            policy=self._policy,
            slots=slots,
            tombstones=tombstones,
            alias_map=alias_map,
            watermark_ts=watermark_ts,
            reason=request.reason,
            alias_ownership=alias_ownership,
        )
        new_epoch = int(commit_res["new_epoch"])
        new_hash = str(commit_res["config_hash"])
        invalidation = self._broadcast_invalidation(old_hash, new_hash)
        self._revoker.load_tombstones(tombstones)
        self._bitmap.build_segment(new_epoch, new_hash, slots)
        return EpochTransitionResult(
            action="PUBLISH_EPOCH",
            previous_epoch=int(commit_res["previous_epoch"]),
            new_epoch=new_epoch,
            config_hash=new_hash,
            restored_from_epoch=None,
            slot_count=len(slots),
            tombstone_count=len(tombstones),
            invalidation=invalidation,
        )

    def rollback_epoch(self, request: EpochRollbackRequest) -> EpochTransitionResult:
        """Atomically roll back chamber slots and tombstones to target_epoch."""
        head_before = self._wal.get_active_head()
        old_hash = str(head_before.get("config_hash", ""))
        commit_res = self._wal.commit_rollback(
            expected_epoch=request.expected_epoch,
            target_epoch=request.target_epoch,
            policy=self._policy,
            reason=request.reason,
        )
        new_epoch = int(commit_res["new_epoch"])
        new_hash = str(commit_res["config_hash"])
        restored_payload = dict(commit_res["restored_payload"])
        restored_slots = list(restored_payload.get("slots", []))
        restored_tombstones = list(restored_payload.get("tombstones", []))

        invalidation = self._broadcast_invalidation(old_hash, new_hash)
        self._revoker.load_tombstones(restored_tombstones)
        self._bitmap.build_segment(new_epoch, new_hash, restored_slots)
        return EpochTransitionResult(
            action="ROLLBACK_EPOCH",
            previous_epoch=int(commit_res["previous_epoch"]),
            new_epoch=new_epoch,
            config_hash=new_hash,
            restored_from_epoch=int(commit_res["restored_from_epoch"]),
            slot_count=len(restored_slots),
            tombstone_count=len(restored_tombstones),
            invalidation=invalidation,
        )

    def get_state(self) -> EpochStateView:
        """Return active epoch metadata, history, and downstream cache diagnostics."""
        head = self._wal.get_active_head()
        epoch_id = int(head["current_epoch"])
        cfg_hash = str(head["config_hash"])
        slot_count = 0
        tombstone_count = 0
        if epoch_id > 0:
            snap = self._wal.get_epoch_snapshot(epoch_id)
            slot_count = len(snap.payload.get("slots", []))
            tombstone_count = len(snap.payload.get("tombstones", []))
        return EpochStateView(
            current_epoch=epoch_id,
            config_hash=cfg_hash,
            updated_ts=int(head["updated_ts"]),
            slot_count=slot_count,
            active_tombstones=tombstone_count,
            epoch_history=self._wal.list_epochs(),
            downstream_caches={
                "corrosion_slot_bitmap": self._bitmap.cache_diagnostics(),
                "chamber_window_search": self._search.cache_diagnostics(),
                "salt_publish_ledger": self._ledger.cache_diagnostics(),
            },
        )
