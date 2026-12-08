"""SQLite WAL persistence engine with BEGIN IMMEDIATE optimistic epoch locking."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class WalStoreError(Exception):
    """Base exception for WAL store failures."""


class StaleEpochError(WalStoreError):
    """Raised when an optimistic write supplies an outdated expected_epoch."""

    def __init__(self, expected_epoch: int, current_epoch: int) -> None:
        super().__init__(
            f"STALE_EPOCH_CONFLICT: expected epoch {expected_epoch}, active epoch is {current_epoch}"
        )
        self.expected_epoch = expected_epoch
        self.current_epoch = current_epoch


class EpochNotFoundError(WalStoreError):
    """Raised when a requested historical epoch does not exist."""


def compute_payload_hash(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for JSON-serializable state."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_alias_ownership_records(
    alias_map: dict[str, str],
    epoch_id: int,
    source: str = "seed_rule",
) -> list[dict[str, Any]]:
    """Derive generation-scoped alias ownership records from a flat alias map.

    The flat ``alias_map`` produced by ``fog_delta_stream`` contains every
    normalized token (including canonical self-mappings); it is the recovery
    bridge for epochs published before the dedicated alias-ownership subsystem.
    """
    return [
        {
            "alias": str(alias),
            "owner_chamber_id": str(owner),
            "generation": int(epoch_id),
            "status": "PUBLISHED",
            "source": source,
            "introduced_generation": int(epoch_id),
            "evidence_count": 1,
            "updated_ts": 0,
            "detail": {"derived_from": "alias_map"},
        }
        for alias, owner in sorted(alias_map.items())
    ]


def compute_config_hash(
    policy: dict[str, Any],
    slots: list[dict[str, Any]],
    tombstones: list[dict[str, Any]],
    epoch_id: int,
) -> str:
    """Compute a deterministic config_hash binding policy, slots, tombstones, and epoch."""
    ordered_slots = sorted(
        slots,
        key=lambda item: (str(item.get("chamber_id", "")), str(item.get("slot_id", ""))),
    )
    ordered_tombstones = sorted(
        tombstones,
        key=lambda item: (
            str(item.get("chamber_id", "")),
            int(item.get("start_ts", 0)),
            int(item.get("end_ts", 0)),
            str(item.get("revoke_id", "")),
        ),
    )
    envelope = {
        "epoch_id": int(epoch_id),
        "policy": policy,
        "slots": ordered_slots,
        "tombstones": ordered_tombstones,
    }
    return compute_payload_hash(envelope)[:24]


@dataclass(frozen=True)
class EpochSnapshotRow:
    """Persisted epoch metadata and materialized chamber state."""

    epoch_id: int
    config_hash: str
    status: str
    parent_epoch: int | None
    payload: dict[str, Any]
    created_ts: int
    reason: str


class ChamberWalStore:
    """SQLite WAL store enforcing monotonic epoch switches and hash-chain ledger writes."""

    GENESIS_HASH = "0" * 64

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chamber_epochs (
                    epoch_id INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    parent_epoch INTEGER,
                    payload_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chamber_active_head (
                    head_id INTEGER PRIMARY KEY CHECK (head_id = 1),
                    current_epoch INTEGER NOT NULL,
                    current_config_hash TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chamber_slots (
                    epoch_id INTEGER NOT NULL,
                    chamber_id TEXT NOT NULL,
                    slot_id TEXT NOT NULL,
                    standard TEXT NOT NULL,
                    nacl_pct REAL NOT NULL,
                    temp_c REAL NOT NULL,
                    humidity_pct REAL NOT NULL,
                    bay_zone TEXT NOT NULL,
                    nozzle_channel TEXT NOT NULL,
                    avail_start INTEGER NOT NULL,
                    avail_end INTEGER NOT NULL,
                    fit_score REAL NOT NULL,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    PRIMARY KEY (epoch_id, chamber_id, slot_id)
                );
                CREATE TABLE IF NOT EXISTS nozzle_tombstones (
                    revoke_id TEXT PRIMARY KEY,
                    chamber_id TEXT NOT NULL,
                    fault_code TEXT NOT NULL,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    epoch_id INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_ts INTEGER NOT NULL,
                    notes TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS salt_ledger_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    epoch_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    detail_json TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def bootstrap_if_empty(
        self,
        policy: dict[str, Any],
        seed_slots: list[dict[str, Any]],
        alias_map: dict[str, str],
        watermark_ts: int,
        alias_ownership: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Seed epoch 1 atomically if the active head is uninitialized."""
        now_ts = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT current_epoch, current_config_hash FROM chamber_active_head WHERE head_id = 1"
            ).fetchone()
            if row is not None:
                epoch_id = int(row["current_epoch"])
                cfg_hash = str(row["current_config_hash"])
                conn.execute("COMMIT")
                return {"epoch_id": epoch_id, "config_hash": cfg_hash, "seeded": False}

            epoch_id = 1
            cfg_hash = compute_config_hash(policy, seed_slots, [], epoch_id)
            ownership_records = (
                alias_ownership
                if alias_ownership is not None
                else derive_alias_ownership_records(alias_map, epoch_id)
            )
            payload = {
                "slots": seed_slots,
                "tombstones": [],
                "alias_map": alias_map,
                "alias_ownership": ownership_records,
                "watermark_ts": int(watermark_ts),
                "policy_version": policy.get("policy_version", "1.0"),
            }
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO chamber_epochs(epoch_id, config_hash, status, parent_epoch, payload_json, created_ts, reason)
                VALUES (?, ?, 'ACTIVE', NULL, ?, ?, 'initial-seed')
                """,
                (epoch_id, cfg_hash, payload_json, now_ts),
            )
            conn.execute(
                """
                INSERT INTO chamber_active_head(head_id, current_epoch, current_config_hash, updated_ts)
                VALUES (1, ?, ?, ?)
                """,
                (epoch_id, cfg_hash, now_ts),
            )
            self._insert_slots(conn, epoch_id, seed_slots)
            self._append_ledger_tx(
                conn,
                epoch_id=epoch_id,
                action="BOOTSTRAP_SEED",
                config_hash=cfg_hash,
                detail={"slot_count": len(seed_slots), "reason": "initial-seed"},
                created_ts=now_ts,
            )
            conn.execute("COMMIT")
            return {"epoch_id": epoch_id, "config_hash": cfg_hash, "seeded": True}
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _insert_slots(self, conn: sqlite3.Connection, epoch_id: int, slots: list[dict[str, Any]]) -> None:
        for slot in slots:
            conn.execute(
                """
                INSERT OR REPLACE INTO chamber_slots(
                    epoch_id, chamber_id, slot_id, standard, nacl_pct, temp_c, humidity_pct,
                    bay_zone, nozzle_channel, avail_start, avail_end, fit_score, status, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    epoch_id,
                    str(slot["chamber_id"]),
                    str(slot["slot_id"]),
                    str(slot["standard"]),
                    float(slot["nacl_pct"]),
                    float(slot["temp_c"]),
                    float(slot["humidity_pct"]),
                    str(slot.get("bay_zone", "BAY_A")),
                    str(slot.get("nozzle_channel", "MANIFOLD_0")),
                    int(slot["avail_start"]),
                    int(slot["avail_end"]),
                    float(slot.get("fit_score", 0.5)),
                    str(slot.get("status", "OPEN")),
                    json.dumps(slot, sort_keys=True, ensure_ascii=False),
                ),
            )

    def _append_ledger_tx(
        self,
        conn: sqlite3.Connection,
        epoch_id: int,
        action: str,
        config_hash: str,
        detail: dict[str, Any],
        created_ts: int,
    ) -> dict[str, Any]:
        last = conn.execute(
            "SELECT seq, entry_hash FROM salt_ledger_entries ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = str(last["entry_hash"]) if last is not None else self.GENESIS_HASH
        next_seq = int(last["seq"]) + 1 if last is not None else 1
        detail_json = json.dumps(detail, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        payload_hash = hashlib.sha256(detail_json.encode("utf-8")).hexdigest()
        raw_chain = f"{prev_hash}|{next_seq}|{epoch_id}|{action}|{config_hash}|{payload_hash}|{created_ts}"
        entry_hash = hashlib.sha256(raw_chain.encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO salt_ledger_entries(
                epoch_id, action, config_hash, payload_hash, prev_hash, entry_hash, created_ts, detail_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (epoch_id, action, config_hash, payload_hash, prev_hash, entry_hash, created_ts, detail_json),
        )
        return {
            "seq": next_seq,
            "epoch_id": epoch_id,
            "action": action,
            "config_hash": config_hash,
            "payload_hash": payload_hash,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
            "created_ts": created_ts,
        }

    def get_active_head(self) -> dict[str, Any]:
        """Return the current active epoch and config_hash."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT current_epoch, current_config_hash, updated_ts FROM chamber_active_head WHERE head_id = 1"
            ).fetchone()
            if row is None:
                return {"current_epoch": 0, "config_hash": "", "updated_ts": 0}
            return {
                "current_epoch": int(row["current_epoch"]),
                "config_hash": str(row["current_config_hash"]),
                "updated_ts": int(row["updated_ts"]),
            }
        finally:
            conn.close()

    def get_epoch_snapshot(self, epoch_id: int) -> EpochSnapshotRow:
        """Load a persisted epoch snapshot by ID."""
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT epoch_id, config_hash, status, parent_epoch, payload_json, created_ts, reason
                FROM chamber_epochs WHERE epoch_id = ?
                """,
                (int(epoch_id),),
            ).fetchone()
            if row is None:
                raise EpochNotFoundError(f"EPOCH_NOT_FOUND: {epoch_id}")
            return EpochSnapshotRow(
                epoch_id=int(row["epoch_id"]),
                config_hash=str(row["config_hash"]),
                status=str(row["status"]),
                parent_epoch=int(row["parent_epoch"]) if row["parent_epoch"] is not None else None,
                payload=json.loads(row["payload_json"]),
                created_ts=int(row["created_ts"]),
                reason=str(row["reason"]),
            )
        finally:
            conn.close()

    def list_active_tombstones(self) -> list[dict[str, Any]]:
        """List all currently active nozzle fault tombstones."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT revoke_id, chamber_id, fault_code, start_ts, end_ts, epoch_id, active, created_ts, notes
                FROM nozzle_tombstones WHERE active = 1
                ORDER BY chamber_id ASC, start_ts ASC, revoke_id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def commit_publish(
        self,
        expected_epoch: int,
        policy: dict[str, Any],
        slots: list[dict[str, Any]],
        tombstones: list[dict[str, Any]],
        alias_map: dict[str, str],
        watermark_ts: int,
        reason: str,
        alias_ownership: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically publish a new epoch under BEGIN IMMEDIATE optimistic lock."""
        now_ts = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            head = conn.execute(
                "SELECT current_epoch, current_config_hash FROM chamber_active_head WHERE head_id = 1"
            ).fetchone()
            current_epoch = int(head["current_epoch"]) if head is not None else 0
            if int(expected_epoch) != current_epoch:
                raise StaleEpochError(int(expected_epoch), current_epoch)

            new_epoch = current_epoch + 1
            new_cfg_hash = compute_config_hash(policy, slots, tombstones, new_epoch)
            ownership_records = (
                alias_ownership
                if alias_ownership is not None
                else derive_alias_ownership_records(alias_map, new_epoch)
            )
            payload = {
                "slots": slots,
                "tombstones": tombstones,
                "alias_map": alias_map,
                "alias_ownership": ownership_records,
                "watermark_ts": int(watermark_ts),
                "policy_version": policy.get("policy_version", "1.0"),
            }
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                "UPDATE chamber_epochs SET status = 'SUPERSEDED' WHERE epoch_id = ?",
                (current_epoch,),
            )
            conn.execute(
                """
                INSERT INTO chamber_epochs(epoch_id, config_hash, status, parent_epoch, payload_json, created_ts, reason)
                VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (new_epoch, new_cfg_hash, current_epoch, payload_json, now_ts, reason),
            )
            conn.execute(
                """
                UPDATE chamber_active_head
                SET current_epoch = ?, current_config_hash = ?, updated_ts = ?
                WHERE head_id = 1
                """,
                (new_epoch, new_cfg_hash, now_ts),
            )
            self._insert_slots(conn, new_epoch, slots)
            conn.execute("UPDATE nozzle_tombstones SET active = 0")
            for tomb in tombstones:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO nozzle_tombstones(
                        revoke_id, chamber_id, fault_code, start_ts, end_ts, epoch_id, active, created_ts, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        str(tomb["revoke_id"]),
                        str(tomb["chamber_id"]),
                        str(tomb["fault_code"]),
                        int(tomb["start_ts"]),
                        int(tomb["end_ts"]),
                        int(tomb.get("epoch_id", new_epoch)),
                        int(tomb.get("created_ts", now_ts)),
                        str(tomb.get("notes", "")),
                    ),
                )
            ledger_entry = self._append_ledger_tx(
                conn,
                epoch_id=new_epoch,
                action="PUBLISH_EPOCH",
                config_hash=new_cfg_hash,
                detail={
                    "previous_epoch": current_epoch,
                    "slot_count": len(slots),
                    "tombstone_count": len(tombstones),
                    "reason": reason,
                },
                created_ts=now_ts,
            )
            conn.execute("COMMIT")
            return {
                "previous_epoch": current_epoch,
                "new_epoch": new_epoch,
                "config_hash": new_cfg_hash,
                "ledger_entry": ledger_entry,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def commit_rollback(
        self,
        expected_epoch: int,
        target_epoch: int,
        policy: dict[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        """Atomically restore state from target_epoch while advancing monotonic epoch_id."""
        now_ts = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            head = conn.execute(
                "SELECT current_epoch FROM chamber_active_head WHERE head_id = 1"
            ).fetchone()
            current_epoch = int(head["current_epoch"]) if head is not None else 0
            if int(expected_epoch) != current_epoch:
                raise StaleEpochError(int(expected_epoch), current_epoch)

            target_row = conn.execute(
                "SELECT epoch_id, payload_json FROM chamber_epochs WHERE epoch_id = ?",
                (int(target_epoch),),
            ).fetchone()
            if target_row is None:
                raise EpochNotFoundError(f"EPOCH_NOT_FOUND: {target_epoch}")

            restored_payload = json.loads(target_row["payload_json"])
            restored_slots = list(restored_payload.get("slots", []))
            restored_tombstones = list(restored_payload.get("tombstones", []))
            new_epoch = current_epoch + 1
            new_cfg_hash = compute_config_hash(policy, restored_slots, restored_tombstones, new_epoch)
            payload_json = json.dumps(restored_payload, sort_keys=True, ensure_ascii=False)

            conn.execute(
                "UPDATE chamber_epochs SET status = 'ROLLED_BACK' WHERE epoch_id = ?",
                (current_epoch,),
            )
            conn.execute(
                """
                INSERT INTO chamber_epochs(epoch_id, config_hash, status, parent_epoch, payload_json, created_ts, reason)
                VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (new_epoch, new_cfg_hash, int(target_epoch), payload_json, now_ts, reason),
            )
            conn.execute(
                """
                UPDATE chamber_active_head
                SET current_epoch = ?, current_config_hash = ?, updated_ts = ?
                WHERE head_id = 1
                """,
                (new_epoch, new_cfg_hash, now_ts),
            )
            self._insert_slots(conn, new_epoch, restored_slots)
            conn.execute("UPDATE nozzle_tombstones SET active = 0")
            for tomb in restored_tombstones:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO nozzle_tombstones(
                        revoke_id, chamber_id, fault_code, start_ts, end_ts, epoch_id, active, created_ts, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        str(tomb["revoke_id"]),
                        str(tomb["chamber_id"]),
                        str(tomb["fault_code"]),
                        int(tomb["start_ts"]),
                        int(tomb["end_ts"]),
                        int(tomb.get("epoch_id", new_epoch)),
                        int(tomb.get("created_ts", now_ts)),
                        str(tomb.get("notes", "")),
                    ),
                )
            ledger_entry = self._append_ledger_tx(
                conn,
                epoch_id=new_epoch,
                action="ROLLBACK_EPOCH",
                config_hash=new_cfg_hash,
                detail={
                    "previous_epoch": current_epoch,
                    "restored_from_epoch": int(target_epoch),
                    "slot_count": len(restored_slots),
                    "tombstone_count": len(restored_tombstones),
                    "reason": reason,
                },
                created_ts=now_ts,
            )
            conn.execute("COMMIT")
            return {
                "previous_epoch": current_epoch,
                "restored_from_epoch": int(target_epoch),
                "new_epoch": new_epoch,
                "config_hash": new_cfg_hash,
                "restored_payload": restored_payload,
                "ledger_entry": ledger_entry,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def read_ledger_entries(self) -> list[dict[str, Any]]:
        """Read all ordered entries from the SHA-256 audit ledger."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT seq, epoch_id, action, config_hash, payload_hash, prev_hash, entry_hash, created_ts, detail_json
                FROM salt_ledger_entries ORDER BY seq ASC
                """
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["detail"] = json.loads(item.pop("detail_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def list_epochs(self) -> list[dict[str, Any]]:
        """List summary metadata for all recorded epochs."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT epoch_id, config_hash, status, parent_epoch, created_ts, reason
                FROM chamber_epochs ORDER BY epoch_id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
