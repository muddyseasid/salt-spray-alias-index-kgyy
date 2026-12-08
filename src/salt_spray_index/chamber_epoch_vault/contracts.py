"""Contracts for epoch transitions, rollback requests, and cache invalidation receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class EpochVaultError(ValueError):
    """Raised when an epoch transition request has invalid parameters."""


@dataclass(frozen=True)
class EpochPublishRequest:
    """Optimistic-lock request to publish a new materialized chamber index epoch."""

    expected_epoch: int
    reason: str = "incremental-publish"

    def __post_init__(self) -> None:
        if int(self.expected_epoch) <= 0:
            raise EpochVaultError("INVALID_EXPECTED_EPOCH: expected_epoch must be > 0")
        if not str(self.reason).strip():
            raise EpochVaultError("EMPTY_REASON: reason must be non-empty")


@dataclass(frozen=True)
class EpochRollbackRequest:
    """Optimistic-lock request to roll back active chamber state to a prior epoch."""

    expected_epoch: int
    target_epoch: int
    reason: str = "nozzle-fault-rollback"

    def __post_init__(self) -> None:
        if int(self.expected_epoch) <= 0:
            raise EpochVaultError("INVALID_EXPECTED_EPOCH: expected_epoch must be > 0")
        if int(self.target_epoch) <= 0 or int(self.target_epoch) >= int(self.expected_epoch):
            raise EpochVaultError(
                f"INVALID_TARGET_EPOCH: target_epoch ({self.target_epoch}) must be in [1, {self.expected_epoch - 1}]"
            )
        if not str(self.reason).strip():
            raise EpochVaultError("EMPTY_REASON: reason must be non-empty")


@dataclass(frozen=True)
class CacheInvalidationReceipt:
    """Confirmation that all three downstream caches evicted stale config_hash entries."""

    old_config_hash: str
    new_config_hash: str
    bitmap_evicted: int
    search_evicted: int
    ledger_evicted: int
    invalidated_modules: tuple[str, ...] = (
        "corrosion_slot_bitmap",
        "chamber_window_search",
        "salt_publish_ledger",
    )

    def to_dict(self) -> dict[str, Any]:
        """Serialize invalidation receipt into a JSON-friendly dictionary."""
        return {
            "old_config_hash": self.old_config_hash,
            "new_config_hash": self.new_config_hash,
            "bitmap_evicted": self.bitmap_evicted,
            "search_evicted": self.search_evicted,
            "ledger_evicted": self.ledger_evicted,
            "invalidated_modules": list(self.invalidated_modules),
        }


@dataclass(frozen=True)
class EpochTransitionResult:
    """Result emitted after an atomic WAL commit and downstream cache invalidation."""

    action: str
    previous_epoch: int
    new_epoch: int
    config_hash: str
    restored_from_epoch: int | None
    slot_count: int
    tombstone_count: int
    invalidation: CacheInvalidationReceipt

    def to_dict(self) -> dict[str, Any]:
        """Serialize transition result."""
        return {
            "action": self.action,
            "previous_epoch": self.previous_epoch,
            "new_epoch": self.new_epoch,
            "config_hash": self.config_hash,
            "restored_from_epoch": self.restored_from_epoch,
            "slot_count": self.slot_count,
            "tombstone_count": self.tombstone_count,
            "invalidation": self.invalidation.to_dict(),
        }


@dataclass
class EpochStateView:
    """Current snapshot summary and downstream cache health across modules."""

    current_epoch: int
    config_hash: str
    updated_ts: int
    slot_count: int
    active_tombstones: int
    epoch_history: list[dict[str, Any]] = field(default_factory=list)
    downstream_caches: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize epoch state view."""
        return {
            "current_epoch": self.current_epoch,
            "config_hash": self.config_hash,
            "updated_ts": self.updated_ts,
            "slot_count": self.slot_count,
            "active_tombstones": self.active_tombstones,
            "epoch_history": self.epoch_history,
            "downstream_caches": self.downstream_caches,
        }
