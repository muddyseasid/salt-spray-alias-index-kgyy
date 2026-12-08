"""Order-invariant alias equivalence merging and late-event reduction engine."""

from __future__ import annotations

from typing import Any

from .contracts import (
    ChamberAliasRule,
    ChamberEquivalenceGroup,
    FogDeltaError,
    FogDeltaEvent,
    LateEventPolicy,
    NormalizedDeltaBatch,
    QuarantinedEvent,
    normalize_chamber_token,
    representative_rank,
)


class ChamberDisjointSet:
    """Disjoint-set equivalence structure with deterministic canonical representative rules."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def register(self, token: str) -> str:
        """Ensure a normalized chamber token exists in the universe."""
        norm = normalize_chamber_token(token)
        if norm not in self._parent:
            self._parent[norm] = norm
        return norm

    def find(self, token: str) -> str:
        """Find the deterministic canonical representative for a chamber token."""
        cur = self.register(token)
        trail: list[str] = []
        while self._parent[cur] != cur:
            trail.append(cur)
            cur = self._parent[cur]
        for node in trail:
            self._parent[node] = cur
        return cur

    def union(self, token_a: str, token_b: str) -> str:
        """Merge two chamber aliases, keeping the higher-priority representative."""
        root_a = self.find(token_a)
        root_b = self.find(token_b)
        if root_a == root_b:
            return root_a
        if representative_rank(root_a) <= representative_rank(root_b):
            winner, loser = root_a, root_b
        else:
            winner, loser = root_b, root_a
        self._parent[loser] = winner
        return winner

    def export_groups(self) -> tuple[list[ChamberEquivalenceGroup], dict[str, str]]:
        """Return sorted equivalence groups and a flat alias -> canonical_id mapping."""
        buckets: dict[str, list[str]] = {}
        alias_map: dict[str, str] = {}
        for token in sorted(self._parent):
            rep = self.find(token)
            buckets.setdefault(rep, []).append(token)
            alias_map[token] = rep
        groups = [
            ChamberEquivalenceGroup(canonical_id=rep, members=tuple(sorted(members)))
            for rep, members in sorted(buckets.items())
        ]
        return groups, alias_map


class FogDeltaStreamService:
    """Processes out-of-order chamber slot events and merges multi-alias identities."""

    def __init__(self, initial_rules: list[dict[str, Any]] | None = None) -> None:
        self._dsu = ChamberDisjointSet()
        if initial_rules:
            self.register_alias_rules(initial_rules)

    def register_alias_rules(self, rules: list[dict[str, Any]] | list[ChamberAliasRule]) -> dict[str, str]:
        """Register static or incremental chamber alias equivalence rules."""
        for item in rules:
            rule = item if isinstance(item, ChamberAliasRule) else ChamberAliasRule.from_dict(item)
            self._dsu.register(rule.canonical_id)
            for alias in rule.aliases:
                self._dsu.union(rule.canonical_id, alias)
        _, alias_map = self._dsu.export_groups()
        return alias_map

    def resolve_chamber_id(self, raw_chamber_id: str) -> str:
        """Resolve any alias or raw token to its canonical chamber identifier."""
        return self._dsu.find(raw_chamber_id)

    def ingest_batch(
        self,
        raw_events: list[dict[str, Any]],
        policy: LateEventPolicy,
        alias_rules: list[dict[str, Any]] | None = None,
        existing_slots: list[dict[str, Any]] | None = None,
    ) -> NormalizedDeltaBatch:
        """Parse, merge aliases, filter expired late arrivals, and reduce to canonical slots."""
        if alias_rules:
            self.register_alias_rules(alias_rules)

        parsed_events: list[FogDeltaEvent] = []
        quarantined: list[QuarantinedEvent] = []
        floor_ts = policy.watermark_ts - policy.late_window_sec
        max_seen_ts = policy.watermark_ts

        for idx, raw in enumerate(raw_events):
            try:
                evt = FogDeltaEvent.from_dict(raw)
            except (FogDeltaError, KeyError, TypeError, ValueError) as exc:
                raw_id = str(raw.get("event_id", f"idx-{idx}")) if isinstance(raw, dict) else f"idx-{idx}"
                raw_ch = str(raw.get("chamber_id", "UNKNOWN")) if isinstance(raw, dict) else "UNKNOWN"
                raw_ts = int(raw.get("event_ts", 0)) if isinstance(raw, dict) and str(raw.get("event_ts", "")).isdigit() else 0
                quarantined.append(
                    QuarantinedEvent(
                        event_id=raw_id,
                        chamber_id=raw_ch,
                        event_ts=raw_ts,
                        reason_code="SCHEMA_VALIDATION_ERROR",
                        detail=str(exc),
                    )
                )
                continue

            self._dsu.register(evt.chamber_id)
            for alias in evt.aliases:
                self._dsu.union(evt.chamber_id, alias)

            if evt.event_ts < floor_ts:
                quarantined.append(
                    QuarantinedEvent(
                        event_id=evt.event_id,
                        chamber_id=evt.chamber_id,
                        event_ts=evt.event_ts,
                        reason_code="EXPIRED_WATERMARK_DROP",
                        detail=f"event_ts {evt.event_ts} < floor {floor_ts}",
                    )
                )
                continue

            is_late = evt.event_ts < policy.watermark_ts
            if evt.event_ts > max_seen_ts:
                max_seen_ts = evt.event_ts
            parsed_events.append(
                FogDeltaEvent(
                    event_id=evt.event_id,
                    seq_no=evt.seq_no,
                    event_ts=evt.event_ts,
                    op=evt.op,
                    chamber_id=evt.chamber_id,
                    slot_id=evt.slot_id,
                    standard=evt.standard,
                    nacl_pct=evt.nacl_pct,
                    temp_c=evt.temp_c,
                    humidity_pct=evt.humidity_pct,
                    bay_zone=evt.bay_zone,
                    nozzle_channel=evt.nozzle_channel,
                    avail_start=evt.avail_start,
                    avail_end=evt.avail_end,
                    aliases=evt.aliases,
                    fallout_series=evt.fallout_series,
                    pressure_series=evt.pressure_series,
                    temp_series=evt.temp_series,
                    late_arrival=is_late,
                )
            )

        # Re-normalize existing slots after full equivalence graph is established
        merged_slots: dict[tuple[str, str], dict[str, Any]] = {}
        if existing_slots:
            ordered_existing = sorted(
                existing_slots,
                key=lambda s: (
                    int(s.get("last_event_ts", 0)),
                    int(s.get("last_seq_no", 0)),
                    self.resolve_chamber_id(str(s["chamber_id"])),
                    str(s["slot_id"]),
                ),
            )
            for slot in ordered_existing:
                canon_id = self.resolve_chamber_id(str(slot["chamber_id"]))
                slot_id = str(slot["slot_id"]).strip().upper()
                copy_slot = dict(slot)
                copy_slot["chamber_id"] = canon_id
                copy_slot["slot_id"] = slot_id
                merged_slots[(canon_id, slot_id)] = copy_slot

        # Deterministic reduction order guarantees permutation invariance over out-of-order streams
        ordered_events = sorted(
            parsed_events,
            key=lambda e: (e.event_ts, e.seq_no, e.event_id),
        )
        closed_keys: set[tuple[str, str]] = set()
        late_count = 0

        for evt in ordered_events:
            if evt.late_arrival:
                late_count += 1
            if evt.op == "ALIAS_MERGE":
                continue
            canon_id = self.resolve_chamber_id(evt.chamber_id)
            key = (canon_id, evt.slot_id)
            if evt.op == "CLOSE_SLOT":
                merged_slots.pop(key, None)
                closed_keys.add(key)
                continue
            closed_keys.discard(key)
            prev = merged_slots.get(key, {})
            merged_slots[key] = {
                "chamber_id": canon_id,
                "slot_id": evt.slot_id,
                "standard": evt.standard,
                "nacl_pct": evt.nacl_pct,
                "temp_c": evt.temp_c,
                "humidity_pct": evt.humidity_pct,
                "bay_zone": evt.bay_zone,
                "nozzle_channel": evt.nozzle_channel,
                "avail_start": evt.avail_start,
                "avail_end": evt.avail_end,
                "fallout_series": list(evt.fallout_series) if evt.fallout_series else list(prev.get("fallout_series", [1.5])),
                "pressure_series": list(evt.pressure_series) if evt.pressure_series else list(prev.get("pressure_series", [98.0])),
                "temp_series": list(evt.temp_series) if evt.temp_series else list(prev.get("temp_series", [evt.temp_c])),
                "status": "OPEN",
                "last_event_ts": evt.event_ts,
                "last_seq_no": evt.seq_no,
                "late_arrival": evt.late_arrival,
            }

        groups, alias_map = self._dsu.export_groups()
        return NormalizedDeltaBatch(
            watermark_ts=max_seen_ts,
            accepted_count=len(parsed_events),
            late_accepted_count=late_count,
            quarantined=quarantined,
            equivalence_groups=groups,
            alias_map=alias_map,
            merged_slots=merged_slots,
            closed_keys=closed_keys,
        )
