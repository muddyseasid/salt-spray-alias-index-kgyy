"""Nozzle fault tombstone management and half-open interval algebra."""

from __future__ import annotations

import time
from typing import Any

from .contracts import (
    HalfOpenWindow,
    NozzleFaultTombstone,
    RevocationAudit,
)


def merge_half_open_windows(windows: list[HalfOpenWindow]) -> list[HalfOpenWindow]:
    """Coalesce overlapping or adjacent [start, end) intervals without gaps or duplicates."""
    if not windows:
        return []
    ordered = sorted(windows, key=lambda w: (w.start_ts, w.end_ts))
    merged: list[HalfOpenWindow] = [ordered[0]]
    for current in ordered[1:]:
        tail = merged[-1]
        if current.start_ts <= tail.end_ts:
            merged[-1] = HalfOpenWindow(tail.start_ts, max(tail.end_ts, current.end_ts))
        else:
            merged.append(current)
    return merged


def subtract_half_open_windows(
    available: HalfOpenWindow,
    blocked_list: list[HalfOpenWindow],
) -> list[HalfOpenWindow]:
    """Subtract blocked [start, end) fault windows from an available scheduling slot."""
    merged_blocks = merge_half_open_windows(blocked_list)
    cursor = available.start_ts
    remaining: list[HalfOpenWindow] = []
    for blk in merged_blocks:
        if blk.end_ts <= cursor:
            continue
        if blk.start_ts >= available.end_ts:
            break
        if blk.start_ts > cursor:
            remaining.append(HalfOpenWindow(cursor, min(blk.start_ts, available.end_ts)))
        cursor = max(cursor, blk.end_ts)
        if cursor >= available.end_ts:
            break
    if cursor < available.end_ts:
        remaining.append(HalfOpenWindow(cursor, available.end_ts))
    return remaining


class NozzleFaultRevokerService:
    """Maintains active nozzle fault tombstones and evaluates half-open schedule blocks."""

    def __init__(self, initial_tombstones: list[dict[str, Any]] | None = None) -> None:
        self._tombstones: dict[str, NozzleFaultTombstone] = {}
        if initial_tombstones:
            self.load_tombstones(initial_tombstones)

    def load_tombstones(self, items: list[dict[str, Any]] | list[NozzleFaultTombstone]) -> None:
        """Replace internal tombstone registry from persisted snapshot state."""
        self._tombstones.clear()
        for item in items:
            tomb = item if isinstance(item, NozzleFaultTombstone) else NozzleFaultTombstone.from_dict(item)
            if tomb.active:
                self._tombstones[tomb.revoke_id] = tomb

    def register_revocation(
        self,
        payload: dict[str, Any],
        epoch_id: int,
        canonical_chamber_id: str | None = None,
    ) -> NozzleFaultTombstone:
        """Validate and register a new nozzle fault tombstone."""
        enriched = dict(payload)
        if canonical_chamber_id:
            enriched["chamber_id"] = canonical_chamber_id
        if not enriched.get("created_ts"):
            enriched["created_ts"] = int(time.time())
        tomb = NozzleFaultTombstone.from_dict(enriched, default_epoch=epoch_id)
        self._tombstones[tomb.revoke_id] = tomb
        return tomb

    def deactivate_by_epoch(self, epoch_id: int) -> list[str]:
        """Remove tombstones introduced in or after a rolled-back epoch."""
        removed: list[str] = []
        for rev_id, tomb in list(self._tombstones.items()):
            if tomb.epoch_id >= epoch_id:
                del self._tombstones[rev_id]
                removed.append(rev_id)
        return sorted(removed)

    def deactivate_revoke(self, revoke_id: str) -> bool:
        """Clear a single tombstone by revoke_id once nozzle repair is verified."""
        return self._tombstones.pop(revoke_id, None) is not None

    def list_tombstones(self, chamber_id: str | None = None) -> list[NozzleFaultTombstone]:
        """Return active tombstones, optionally scoped to one canonical chamber."""
        items = list(self._tombstones.values())
        if chamber_id is not None:
            norm = chamber_id.strip().upper()
            items = [t for t in items if t.chamber_id == norm]
        return sorted(items, key=lambda t: (t.chamber_id, t.start_ts, t.end_ts, t.revoke_id))

    def export_dicts(self) -> list[dict[str, Any]]:
        """Export active tombstones as ordered dictionaries for WAL snapshots."""
        return [t.to_dict() for t in self.list_tombstones()]

    def inspect_window(self, chamber_id: str, req_start: int, req_end: int) -> RevocationAudit:
        """Check whether [req_start, req_end) overlaps any active fault window for a chamber."""
        norm_ch = chamber_id.strip().upper()
        req_win = HalfOpenWindow(int(req_start), int(req_end))
        ch_tombs = self.list_tombstones(norm_ch)
        blocking: list[str] = []
        overlapping_windows: list[HalfOpenWindow] = []
        for tomb in ch_tombs:
            inter = req_win.intersection(tomb.window)
            if inter is not None:
                blocking.append(tomb.revoke_id)
                overlapping_windows.append(inter)
        merged_overlap = merge_half_open_windows(overlapping_windows)
        revoked_sec = sum(w.duration_sec for w in merged_overlap)
        remaining = subtract_half_open_windows(req_win, [t.window for t in ch_tombs])
        return RevocationAudit(
            chamber_id=norm_ch,
            requested_window=req_win,
            blocked=bool(blocking),
            blocking_revokes=tuple(blocking),
            remaining_windows=tuple(remaining),
            revoked_duration_sec=revoked_sec,
        )

    def total_revoked_seconds(self, chamber_id: str) -> int:
        """Compute exact union duration across all active tombstones for one chamber."""
        windows = [t.window for t in self.list_tombstones(chamber_id)]
        return sum(w.duration_sec for w in merge_half_open_windows(windows))
