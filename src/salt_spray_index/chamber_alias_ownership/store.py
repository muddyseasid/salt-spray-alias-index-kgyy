"""SQLite persistence for generation-scoped alias ownership snapshots.

The coordinator normally recovers ownership from the WAL epoch payload
(``chamber_epochs.payload_json``); this small repository gives the standalone
registry the same restart guarantee when constructed with a ``db_path`` and
keeps every published generation snapshot so rollback can restore older
ownership even after a process restart.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .contracts import AliasOwnershipRecord


class AliasOwnershipStoreError(RuntimeError):
    """Raised when the alias ownership repository cannot be read or written."""


class SqliteAliasOwnershipRepository:
    """Append-only generation snapshots plus a single active-head pointer."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._mem_conn: sqlite3.Connection | None = None
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            # A shared in-memory connection keeps the database alive across
            # method calls (each fresh sqlite3.connect(":memory:") would
            # otherwise yield an independent empty database).
            self._mem_conn = sqlite3.connect(":memory:", timeout=15.0, isolation_level=None)
            self._mem_conn.row_factory = sqlite3.Row
            self._mem_conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _close(self, conn: sqlite3.Connection) -> None:
        """Close a per-call file connection; keep the shared ``:memory:`` connection alive."""
        if self._mem_conn is None and conn is not self._mem_conn:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS alias_ownership_snapshots (
                    generation INTEGER NOT NULL,
                    alias TEXT NOT NULL,
                    owner_chamber_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    published_ts INTEGER NOT NULL,
                    PRIMARY KEY (generation, alias)
                );
                CREATE TABLE IF NOT EXISTS alias_ownership_head (
                    head_id INTEGER PRIMARY KEY CHECK (head_id = 1),
                    active_generation INTEGER NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )
        finally:
            self._close(conn)

    def save_generation(
        self,
        generation: int,
        records: list[AliasOwnershipRecord],
        published_ts: int | None = None,
    ) -> None:
        """Atomically replace one generation snapshot and advance the head."""
        now_ts = int(published_ts if published_ts is not None else time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM alias_ownership_snapshots WHERE generation = ?",
                (int(generation),),
            )
            for rec in records:
                payload = json.dumps(rec.to_dict(), sort_keys=True, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO alias_ownership_snapshots(
                        generation, alias, owner_chamber_id, status, source, record_json, published_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(generation),
                        rec.alias,
                        rec.owner_chamber_id,
                        rec.status,
                        rec.source,
                        payload,
                        now_ts,
                    ),
                )
            conn.execute(
                """
                INSERT INTO alias_ownership_head(head_id, active_generation, updated_ts)
                VALUES (1, ?, ?)
                ON CONFLICT(head_id) DO UPDATE SET
                    active_generation = excluded.active_generation,
                    updated_ts = excluded.updated_ts
                """,
                (int(generation), now_ts),
            )
            conn.execute("COMMIT")
        except Exception as exc:  # pragma: no cover - defensive rollback
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise AliasOwnershipStoreError(f"ALIAS_OWNERSHIP_PERSIST_FAILED: {exc}") from exc
        finally:
            self._close(conn)

    def get_active_generation(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT active_generation FROM alias_ownership_head WHERE head_id = 1"
            ).fetchone()
            return int(row["active_generation"]) if row is not None else 0
        finally:
            self._close(conn)

    def load_generation(self, generation: int) -> list[AliasOwnershipRecord]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT record_json FROM alias_ownership_snapshots
                WHERE generation = ? ORDER BY alias ASC
                """,
                (int(generation),),
            ).fetchall()
            return [AliasOwnershipRecord.from_dict(json.loads(r["record_json"])) for r in rows]
        finally:
            self._close(conn)

    def load_all_generations(self) -> dict[int, list[AliasOwnershipRecord]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT generation, record_json FROM alias_ownership_snapshots ORDER BY generation ASC, alias ASC"
            ).fetchall()
            snapshots: dict[int, list[AliasOwnershipRecord]] = {}
            for row in rows:
                gen = int(row["generation"])
                snapshots.setdefault(gen, []).append(
                    AliasOwnershipRecord.from_dict(json.loads(row["record_json"]))
                )
            return snapshots
        finally:
            self._close(conn)

    def load_active(self) -> tuple[int, list[AliasOwnershipRecord]]:
        """Return ``(active_generation, records)`` for restart recovery."""
        active = self.get_active_generation()
        if active <= 0:
            return 0, []
        return active, self.load_generation(active)

    @staticmethod
    def records_from_dicts(raw_records: list[dict[str, Any]]) -> list[AliasOwnershipRecord]:
        return [AliasOwnershipRecord.from_dict(item) for item in raw_records]
