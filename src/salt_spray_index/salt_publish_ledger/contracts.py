"""Data contracts for SHA-256 hash-chain audit records and atomic exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class LedgerCacheError(Exception):
    """Base exception for ledger cache or export operations."""


class StaleLedgerCacheError(LedgerCacheError):
    """Raised when a ledger summary read uses an outdated config_hash."""

    def __init__(self, expected_hash: str, active_hash: str) -> None:
        super().__init__(
            f"STALE_LEDGER_CONFIG_HASH: expected {expected_hash!r}, active {active_hash!r}"
        )
        self.expected_hash = expected_hash
        self.active_hash = active_hash


@dataclass(frozen=True)
class LedgerRecord:
    """Single immutable SHA-256 chained audit entry."""

    seq: int
    epoch_id: int
    action: str
    config_hash: str
    payload_hash: str
    prev_hash: str
    entry_hash: str
    created_ts: int
    detail: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LedgerRecord":
        """Construct a LedgerRecord from a WAL store row dictionary."""
        return cls(
            seq=int(raw["seq"]),
            epoch_id=int(raw["epoch_id"]),
            action=str(raw["action"]),
            config_hash=str(raw["config_hash"]),
            payload_hash=str(raw["payload_hash"]),
            prev_hash=str(raw["prev_hash"]),
            entry_hash=str(raw["entry_hash"]),
            created_ts=int(raw["created_ts"]),
            detail=dict(raw.get("detail", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger entry into a JSON-friendly dictionary."""
        return {
            "seq": self.seq,
            "epoch_id": self.epoch_id,
            "action": self.action,
            "config_hash": self.config_hash,
            "payload_hash": self.payload_hash,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_ts": self.created_ts,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """Integrity audit result across all chained SHA-256 ledger entries."""

    valid: bool
    entry_count: int
    head_hash: str
    broken_seq: int | None = None
    reason: str = "OK"

    def to_dict(self) -> dict[str, Any]:
        """Serialize chain verification report."""
        return {
            "valid": self.valid,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LedgerExportReceipt:
    """Receipt emitted after fsync + os.replace atomic JSON export."""

    output_path: str
    bytes_written: int
    entry_count: int
    head_hash: str
    config_hash: str
    chain_valid: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize export receipt."""
        return {
            "output_path": self.output_path,
            "bytes_written": self.bytes_written,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "config_hash": self.config_hash,
            "chain_valid": self.chain_valid,
        }
