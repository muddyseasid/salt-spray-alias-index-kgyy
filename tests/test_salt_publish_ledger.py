"""Unit tests for salt_publish_ledger SHA-256 hash chain, cache binding, and atomic export."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from salt_spray_index.chamber_wal_store import ChamberWalStore
from salt_spray_index.salt_publish_ledger.contracts import StaleLedgerCacheError
from salt_spray_index.salt_publish_ledger.service import SaltPublishLedgerService


def _bootstrap_wal(tmp_dir: str) -> tuple[Path, ChamberWalStore]:
    db_path = Path(tmp_dir) / "ledger.sqlite"
    wal = ChamberWalStore(db_path)
    policy = {"policy_version": "2026.12"}
    slots = [
        {
            "chamber_id": "CH-NSS-01",
            "slot_id": "SLOT-1",
            "standard": "NSS",
            "nacl_pct": 5.0,
            "temp_c": 35.0,
            "humidity_pct": 96.0,
            "avail_start": 1000,
            "avail_end": 5000,
        }
    ]
    wal.bootstrap_if_empty(policy, slots, {}, 1765000000)
    wal.commit_publish(
        expected_epoch=1,
        policy=policy,
        slots=slots,
        tombstones=[],
        alias_map={},
        watermark_ts=1765000500,
        reason="second-publish",
    )
    return db_path, wal


class TestSaltPublishLedger(unittest.TestCase):
    """Verify hash-chain integrity, tampering detection, config_hash cache, and atomic export."""

    def test_valid_hash_chain_verifies_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, wal = _bootstrap_wal(tmp)
            ledger = SaltPublishLedgerService(wal)
            snap = ledger.get_verified_snapshot()
            self.assertTrue(snap["verification"]["valid"])
            self.assertEqual(snap["verification"]["entry_count"], 2)

    def test_tampered_detail_detected_with_broken_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path, wal = _bootstrap_wal(tmp)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE salt_ledger_entries SET detail_json = '{\"reason\":\"tampered\"}' WHERE seq = 2"
            )
            conn.commit()
            conn.close()

            ledger = SaltPublishLedgerService(wal)
            verification = ledger.verify_chain(ledger.read_chain())
            self.assertFalse(verification.valid)
            self.assertEqual(verification.broken_seq, 2)
            self.assertIn("PAYLOAD_TAMPERED", verification.reason)

    def test_tampered_prev_hash_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, wal = _bootstrap_wal(tmp)
            ledger = SaltPublishLedgerService(wal)
            entries = [r.to_dict() for r in ledger.read_chain()]
            entries[1]["prev_hash"] = "f" * 64
            verification = ledger.verify_chain(entries)
            self.assertFalse(verification.valid)
            self.assertEqual(verification.broken_seq, 2)
            self.assertIn("PREV_HASH_MISMATCH", verification.reason)

    def test_config_hash_bound_cache_hits_and_rejects_stale_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, wal = _bootstrap_wal(tmp)
            ledger = SaltPublishLedgerService(wal)
            ledger.read_chain()
            ledger.read_chain()
            self.assertEqual(ledger.cache_diagnostics()["cache_hits"], 1)

            with self.assertRaises(StaleLedgerCacheError):
                ledger.read_chain(expected_config_hash="outdated-config-hash")

    def test_invalidate_cache_resets_bound_config_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, wal = _bootstrap_wal(tmp)
            ledger = SaltPublishLedgerService(wal)
            ledger.read_chain()
            evicted = ledger.invalidate_cache("new-hash-999")
            self.assertEqual(evicted, 1)
            self.assertEqual(ledger.bound_config_hash, "new-hash-999")
            self.assertFalse(ledger.cache_diagnostics()["cache_populated"])

    def test_atomic_json_export_fsync_replace_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, wal = _bootstrap_wal(tmp)
            ledger = SaltPublishLedgerService(wal)
            export_path = Path(tmp) / "exports" / "audit_ledger.json"
            receipt = ledger.export_atomic_json(export_path)

            self.assertTrue(export_path.is_file())
            self.assertTrue(receipt.chain_valid)
            self.assertEqual(receipt.entry_count, 2)
            self.assertGreater(receipt.bytes_written, 100)
            leftover_tmps = list(export_path.parent.glob(".ledger_tmp_*"))
            self.assertEqual(leftover_tmps, [])

            loaded = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertTrue(loaded["verification"]["valid"])
            self.assertEqual(len(loaded["entries"]), 2)

    def test_empty_chain_verification_is_valid(self) -> None:
        res = SaltPublishLedgerService.verify_chain([])
        self.assertTrue(res.valid)
        self.assertEqual(res.entry_count, 0)
        self.assertEqual(res.reason, "EMPTY_CHAIN")
