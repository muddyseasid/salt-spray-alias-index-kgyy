"""Hash-chain verification, config_hash cache binding, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from ..chamber_wal_store import ChamberWalStore
from .contracts import (
    ChainVerificationResult,
    LedgerExportReceipt,
    LedgerRecord,
    StaleLedgerCacheError,
)


class SaltPublishLedgerService:
    """Verifies SHA-256 ledger chains, caches config-bound views, and exports atomically."""

    def __init__(self, wal_store: ChamberWalStore) -> None:
        self._wal = wal_store
        self._bound_config_hash: str = ""
        self._cached_chain: list[LedgerRecord] | None = None
        self._cached_verification: ChainVerificationResult | None = None
        self._invalidation_count: int = 0
        self._cache_hits: int = 0

    @property
    def bound_config_hash(self) -> str:
        """Return the active config_hash bound to the ledger read cache."""
        return self._bound_config_hash

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Invalidate cached ledger records and update active config_hash."""
        evicted = 1 if self._cached_chain is not None else 0
        self._cached_chain = None
        self._cached_verification = None
        self._invalidation_count += 1
        if new_config_hash is not None:
            self._bound_config_hash = str(new_config_hash)
        return evicted

    def cache_diagnostics(self) -> dict[str, Any]:
        """Return ledger cache diagnostics for epoch health inspection."""
        return {
            "bound_config_hash": self._bound_config_hash,
            "cache_populated": self._cached_chain is not None,
            "cache_hits": self._cache_hits,
            "invalidation_count": self._invalidation_count,
        }

    def read_chain(self, expected_config_hash: str | None = None) -> list[LedgerRecord]:
        """Read the ordered SHA-256 audit chain, using config_hash-bound cache when valid."""
        head = self._wal.get_active_head()
        active_hash = str(head.get("config_hash", ""))
        if expected_config_hash and expected_config_hash != active_hash:
            raise StaleLedgerCacheError(expected_config_hash, active_hash)
        if self._bound_config_hash and self._bound_config_hash != active_hash:
            self.invalidate_cache(active_hash)
        if self._cached_chain is not None and self._bound_config_hash == active_hash:
            self._cache_hits += 1
            return list(self._cached_chain)

        rows = self._wal.read_ledger_entries()
        records = [LedgerRecord.from_dict(r) for r in rows]
        self._bound_config_hash = active_hash
        self._cached_chain = records
        self._cached_verification = self.verify_chain(records)
        return list(records)

    @staticmethod
    def verify_chain(records: list[LedgerRecord] | list[dict[str, Any]]) -> ChainVerificationResult:
        """Recompute and check every SHA-256 link in the audit chain."""
        parsed = [r if isinstance(r, LedgerRecord) else LedgerRecord.from_dict(r) for r in records]
        if not parsed:
            return ChainVerificationResult(
                valid=True,
                entry_count=0,
                head_hash=ChamberWalStore.GENESIS_HASH,
                broken_seq=None,
                reason="EMPTY_CHAIN",
            )

        expected_prev = ChamberWalStore.GENESIS_HASH
        for idx, rec in enumerate(parsed, 1):
            if rec.seq != idx:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(parsed),
                    head_hash=parsed[-1].entry_hash,
                    broken_seq=rec.seq,
                    reason=f"SEQUENCE_GAP_AT_{rec.seq}_EXPECTED_{idx}",
                )
            if rec.prev_hash != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(parsed),
                    head_hash=parsed[-1].entry_hash,
                    broken_seq=rec.seq,
                    reason=f"PREV_HASH_MISMATCH_AT_SEQ_{rec.seq}",
                )
            detail_json = json.dumps(rec.detail, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            calc_payload_hash = hashlib.sha256(detail_json.encode("utf-8")).hexdigest()
            if calc_payload_hash != rec.payload_hash:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(parsed),
                    head_hash=parsed[-1].entry_hash,
                    broken_seq=rec.seq,
                    reason=f"PAYLOAD_TAMPERED_AT_SEQ_{rec.seq}",
                )
            raw_chain = (
                f"{rec.prev_hash}|{rec.seq}|{rec.epoch_id}|{rec.action}|"
                f"{rec.config_hash}|{rec.payload_hash}|{rec.created_ts}"
            )
            calc_entry_hash = hashlib.sha256(raw_chain.encode("utf-8")).hexdigest()
            if calc_entry_hash != rec.entry_hash:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(parsed),
                    head_hash=parsed[-1].entry_hash,
                    broken_seq=rec.seq,
                    reason=f"ENTRY_HASH_MISMATCH_AT_SEQ_{rec.seq}",
                )
            expected_prev = rec.entry_hash

        return ChainVerificationResult(
            valid=True,
            entry_count=len(parsed),
            head_hash=parsed[-1].entry_hash,
            broken_seq=None,
            reason="VERIFIED",
        )

    def get_verified_snapshot(self, expected_config_hash: str | None = None) -> dict[str, Any]:
        """Return both ordered ledger entries and hash-chain verification proof."""
        records = self.read_chain(expected_config_hash=expected_config_hash)
        verification = self.verify_chain(records)
        return {
            "config_hash": self._bound_config_hash,
            "verification": verification.to_dict(),
            "entries": [r.to_dict() for r in records],
            "cache": self.cache_diagnostics(),
        }

    def export_atomic_json(self, output_path: str | Path) -> LedgerExportReceipt:
        """Persist verified ledger snapshot to disk via temp file + fsync + os.replace."""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        snapshot = self.get_verified_snapshot()
        raw_bytes = (
            json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_tmp_", suffix=".json", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        verification = snapshot["verification"]
        return LedgerExportReceipt(
            output_path=str(target),
            bytes_written=len(raw_bytes),
            entry_count=int(verification["entry_count"]),
            head_hash=str(verification["head_hash"]),
            config_hash=str(snapshot["config_hash"]),
            chain_valid=bool(verification["valid"]),
        )
