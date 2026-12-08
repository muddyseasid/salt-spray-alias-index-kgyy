"""Generation-scoped alias ownership registry, collision arbitration, and slot ranking sheet.

The engine is intentionally collision-safe: a colloquial name claimed by two
distinct chambers is never unioned into one equivalence class (that would
silently schedule one chamber's slots under the other).  Instead the arbiter
emits a deterministic verdict and the sheet builder decides per slot whether
its chamber identity is unambiguous enough to enter the ranking.

Persistence is dual-mode:

* in-memory snapshots + explicit ``restore_records``/``rollback_to`` for the
  coordinator, which stores ownership inside the SQLite WAL epoch payload;
* an optional :class:`SqliteAliasOwnershipRepository` for standalone services
  that need restart recovery with ``ChamberAliasOwnershipService(db_path=...)``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any

from ..fog_delta_stream.contracts import representative_rank
from .contracts import (
    ADMISSION_EXCLUDED_CLOSED,
    ADMISSION_EXCLUDED_IDENTITY,
    ADMISSION_EXCLUDED_STANDARD,
    ADMISSION_EXCLUDED_WINDOW,
    ADMISSION_HELD_COLLISION,
    ADMISSION_LISTED,
    COLLISION_CONTESTED,
    COLLISION_RESOLVED_EVIDENCE,
    COLLISION_RESOLVED_INCUMBENT,
    COLLISION_RESOLVED_RULE,
    ORDER_AVAIL_START,
    ORDER_CHAMBER_SLOT,
    ORDER_FIT_SCORE,
    OWNERSHIP_PUBLISHED,
    POLICY_ADJUDICATE,
    POLICY_SAFE_HOLD,
    REASON_CLOSED_SLOT,
    REASON_COLLISION_CONTESTED,
    REASON_IDENTITY_CONFLICT,
    REASON_OUTSIDE_WINDOW,
    REASON_SCHEMA_ERROR,
    REASON_STANDARD_MISMATCH,
    SOURCE_ARBITRATION,
    SOURCE_DECLARED_RULE,
    SOURCE_SEED_RULE,
    SOURCE_SELF_DECLARED,
    SOURCE_STREAM_CLAIM,
    AliasClaim,
    AliasOwnershipError,
    AliasOwnershipRecord,
    CollisionClaimant,
    CollisionDecision,
    OwnershipRejection,
    RankingRow,
    SlotRankingSheet,
    VALID_COLLISION_POLICIES,
    VALID_ORDER_BY,
    generation_label,
    normalize_alias_token,
)
from .store import SqliteAliasOwnershipRepository


@dataclass(frozen=True)
class OwnershipIngestResult:
    """Outcome of window-gated claim extraction from source delta events."""

    accepted_events: list[dict[str, Any]]
    quarantined: list[OwnershipRejection]
    claim_count: int
    accepted_event_count: int
    late_within_window_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_event_count": self.accepted_event_count,
            "claim_count": self.claim_count,
            "late_within_window_count": self.late_within_window_count,
            "quarantined": [q.to_dict() for q in self.quarantined],
        }


@dataclass(frozen=True)
class PublishOwnershipResult:
    """Confirmation that a generation ownership snapshot was frozen."""

    generation: int
    record_count: int
    collision_count: int
    contested_count: int
    persisted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": int(self.generation),
            "record_count": int(self.record_count),
            "collision_count": int(self.collision_count),
            "contested_count": int(self.contested_count),
            "persisted": bool(self.persisted),
        }


@dataclass(frozen=True)
class RollbackOwnershipResult:
    """Result of restoring an older generation's alias ownership."""

    target_generation: int
    active_generation: int
    restored_alias_count: int
    invalidated_aliases: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_generation": int(self.target_generation),
            "active_generation": int(self.active_generation),
            "restored_alias_count": int(self.restored_alias_count),
            "invalidated_aliases": list(self.invalidated_aliases),
        }


def _source_tier(source: str) -> int:
    """Authority tier used by the deterministic collision evidence ranking."""
    if source in (SOURCE_DECLARED_RULE, SOURCE_SEED_RULE):
        return 3
    return 1


def _safe_float(raw: Any, default: float) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _safe_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def reduce_event_slots(accepted_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce window-accepted events into slot records with collision-safe keys.

    Unlike ``FogDeltaStreamService`` this never unions distinct chamber tokens
    through a shared alias, so a contested colloquial name stays its own key
    and is gated later by the ranking builder.  Reduction order is
    ``(event_ts, seq_no, event_id)`` for input-order invariance.
    """

    ordered = sorted(
        accepted_events,
        key=lambda e: (
            _safe_int(e.get("event_ts")),
            _safe_int(e.get("seq_no")),
            str(e.get("event_id", "")),
        ),
    )
    slots: dict[tuple[str, str], dict[str, Any]] = {}
    for evt in ordered:
        chamber = normalize_alias_token(str(evt.get("chamber_id", "")))
        slot_id = str(evt.get("slot_id", "SLOT-DEFAULT")).strip().upper() or "SLOT-DEFAULT"
        key = (chamber, slot_id)
        op = str(evt.get("op", "UPSERT_SLOT")).strip().upper()
        if op == "CLOSE_SLOT":
            slots.pop(key, None)
            continue
        prev = slots.get(key, {})
        avail_start = _safe_int(evt.get("avail_start"), _safe_int(evt.get("event_ts")))
        avail_end = _safe_int(evt.get("avail_end"), avail_start + 3600)
        aliases = []
        for raw_alias in evt.get("aliases") or []:
            try:
                norm = normalize_alias_token(raw_alias)
            except AliasOwnershipError:
                continue
            if norm and norm not in aliases:
                aliases.append(norm)
        slots[key] = {
            "chamber_id": chamber,
            "slot_id": slot_id,
            "aliases": aliases,
            "standard": str(evt.get("standard", "NSS")).strip().upper() or "NSS",
            "nacl_pct": _safe_float(evt.get("nacl_pct"), 5.0),
            "temp_c": _safe_float(evt.get("temp_c"), 35.0),
            "humidity_pct": _safe_float(evt.get("humidity_pct"), 96.0),
            "bay_zone": str(evt.get("bay_zone", "BAY_A")).strip().upper() or "BAY_A",
            "nozzle_channel": str(evt.get("nozzle_channel", "MANIFOLD_0")).strip().upper()
            or "MANIFOLD_0",
            "avail_start": avail_start,
            "avail_end": avail_end,
            "fit_score": _safe_float(evt.get("fit_score", 0.5), 0.5),
            "status": "OPEN",
            "source": str(evt.get("source") or evt.get("source_id") or ""),
            "last_event_ts": _safe_int(evt.get("event_ts")),
            "last_seq_no": _safe_int(evt.get("seq_no")),
        }
    return list(slots.values())


class AliasCollisionArbiter:
    """Deterministic collision verdict builder (stateless helpers)."""

    @staticmethod
    def claimant_evidence(chamber_id: str, claims: list[AliasClaim]) -> CollisionClaimant:
        sources = tuple(sorted({c.source for c in claims if c.source}))
        event_ids = tuple(sorted({c.event_id for c in claims if c.event_id}))
        earliest_ts = min((c.event_ts for c in claims), default=0)
        earliest_seq = min(
            (c.seq_no for c in claims if c.event_ts == earliest_ts),
            default=0,
        )
        return CollisionClaimant(
            chamber_id=chamber_id,
            sources=sources,
            claim_count=len(claims),
            distinct_source_count=len(sources),
            earliest_event_ts=earliest_ts,
            earliest_seq_no=earliest_seq,
            event_ids=event_ids,
            priority_rank=representative_rank(chamber_id),
        )

    @staticmethod
    def candidate_key(claimant: CollisionClaimant, tier: int) -> tuple[Any, ...]:
        """Ascending sort key; the first candidate is the deterministic preferred owner."""
        return (
            -int(tier),
            -int(claimant.distinct_source_count),
            -int(claimant.claim_count),
            int(claimant.earliest_event_ts),
            int(claimant.earliest_seq_no),
            claimant.priority_rank,
        )

    @classmethod
    def rank_claimants(
        cls,
        groups: dict[str, list[AliasClaim]],
        incumbent: AliasOwnershipRecord | None = None,
    ) -> list[CollisionClaimant]:
        evidence: list[CollisionClaimant] = []
        for chamber_id, claims in groups.items():
            evidence.append(cls.claimant_evidence(chamber_id, claims))
        if incumbent is not None and not any(c.chamber_id == incumbent.owner_chamber_id for c in evidence):
            evidence.append(
                CollisionClaimant(
                    chamber_id=incumbent.owner_chamber_id,
                    sources=(incumbent.source,),
                    claim_count=max(1, int(incumbent.evidence_count)),
                    distinct_source_count=1,
                    earliest_event_ts=int(incumbent.updated_ts),
                    earliest_seq_no=0,
                    event_ids=(),
                    priority_rank=representative_rank(incumbent.owner_chamber_id),
                )
            )
        tiers = {
            c.chamber_id: max((_source_tier(cl.source) for cl in groups.get(c.chamber_id, [])), default=1)
            for c in evidence
        }
        if incumbent is not None:
            tiers[incumbent.owner_chamber_id] = 4
        return sorted(evidence, key=lambda c: cls.candidate_key(c, tiers.get(c.chamber_id, 1)))


class AliasOwnershipRegistry:
    """Owns generation-scoped alias maps, source claims, and collision verdicts."""

    def __init__(
        self,
        db_path: str | None = None,
        late_window_sec: int = 900,
        collision_policy: str = POLICY_SAFE_HOLD,
    ) -> None:
        if int(late_window_sec) < 0:
            raise AliasOwnershipError("INVALID_LATE_WINDOW: late_window_sec must be >= 0")
        if collision_policy not in VALID_COLLISION_POLICIES:
            raise AliasOwnershipError(
                f"INVALID_COLLISION_POLICY: {collision_policy!r} not in {sorted(VALID_COLLISION_POLICIES)}"
            )
        self.late_window_sec = int(late_window_sec)
        self.collision_policy = collision_policy
        self._repo = SqliteAliasOwnershipRepository(db_path) if db_path else None
        self._active_generation = 0
        self._ownership: dict[str, AliasOwnershipRecord] = {}
        self._snapshots: dict[int, dict[str, AliasOwnershipRecord]] = {}
        self._claims: list[AliasClaim] = []
        self._decisions: dict[str, CollisionDecision] = {}
        self.last_quarantine: list[OwnershipRejection] = []
        self.quarantine_log: list[OwnershipRejection] = []
        if self._repo is not None:
            self._recover_from_store()

    # ------------------------------------------------------------------
    # Persistence / restart recovery
    # ------------------------------------------------------------------

    def _recover_from_store(self) -> None:
        assert self._repo is not None
        all_snapshots = self._repo.load_all_generations()
        for gen, records in all_snapshots.items():
            self._snapshots[int(gen)] = {r.alias: r for r in records}
        active_gen, active_records = self._repo.load_active()
        if active_gen > 0:
            self._active_generation = int(active_gen)
            self._ownership = dict(self._snapshots.get(int(active_gen), {}))

    def restore_records(
        self,
        records: list[AliasOwnershipRecord | dict[str, Any]],
        generation: int,
    ) -> int:
        """Restore published ownership (e.g. from a WAL epoch payload after restart/rollback)."""
        parsed = [
            rec if isinstance(rec, AliasOwnershipRecord) else AliasOwnershipRecord.from_dict(rec)
            for rec in records
        ]
        gen = int(generation)
        self._ownership = {rec.alias: rec for rec in parsed}
        self._snapshots[gen] = dict(self._ownership)
        self._active_generation = gen
        self._claims = []
        self._decisions = {}
        return len(parsed)

    def snapshot_records(self) -> list[AliasOwnershipRecord]:
        """Return the active ownership records sorted by alias."""
        return [self._ownership[a] for a in sorted(self._ownership)]

    def snapshot_dicts(self) -> list[dict[str, Any]]:
        return [rec.to_dict() for rec in self.snapshot_records()]

    def load_snapshot_dict(self, payload: dict[str, Any], generation: int) -> int:
        """Load ownership from a JSON-friendly snapshot envelope."""
        raw_records = payload.get("alias_ownership") or payload.get("ownership") or []
        if not raw_records and isinstance(payload.get("alias_map"), dict):
            raw_records = [
                {
                    "alias": alias,
                    "owner_chamber_id": owner,
                    "generation": int(generation),
                    "status": OWNERSHIP_PUBLISHED,
                    "source": SOURCE_SEED_RULE,
                }
                for alias, owner in sorted(payload["alias_map"].items())
            ]
        return self.restore_records(list(raw_records), generation=generation)

    # ------------------------------------------------------------------
    # Claim ingestion (window gated)
    # ------------------------------------------------------------------

    def declare_rules(self, rules: list[dict[str, Any]] | list[Any]) -> int:
        """Declare authoritative alias rules (``canonical_id`` + ``aliases``)."""
        added = 0
        for rule in rules or []:
            if hasattr(rule, "canonical_id"):
                canonical = normalize_alias_token(rule.canonical_id)
                aliases = list(getattr(rule, "aliases", ()) or ())
            else:
                canonical = normalize_alias_token(rule.get("canonical_id", ""))
                aliases = rule.get("aliases", []) or []
            names = [canonical]
            for raw_alias in aliases:
                try:
                    norm = normalize_alias_token(raw_alias)
                except AliasOwnershipError:
                    continue
                if norm and norm not in names:
                    names.append(norm)
            for name in names:
                self._claims.append(
                    AliasClaim(
                        alias=name,
                        chamber_id=canonical,
                        source=SOURCE_DECLARED_RULE,
                        event_id=f"rule:{canonical}:{name}",
                    )
                )
                added += 1
        return added

    def register_claim(
        self,
        alias: str,
        chamber_id: str,
        *,
        source: str = SOURCE_STREAM_CLAIM,
        event_id: str = "",
        event_ts: int = 0,
        seq_no: int = 0,
    ) -> AliasClaim:
        """Register a single alias claim programmatically."""
        claim = AliasClaim(
            alias=normalize_alias_token(alias),
            chamber_id=normalize_alias_token(chamber_id),
            source=str(source or SOURCE_STREAM_CLAIM),
            event_id=event_id,
            event_ts=int(event_ts or 0),
            seq_no=int(seq_no or 0),
        )
        self._claims.append(claim)
        return claim

    def bind_alias(
        self,
        alias: str,
        owner_chamber_id: str,
        *,
        generation: int | None = None,
        source: str = SOURCE_DECLARED_RULE,
        updated_ts: int | None = None,
    ) -> AliasOwnershipRecord:
        """Directly bind an alias to a chamber in the authoritative generation map.

        This is the primitive used by seed/bootstrap loaders and explicit
        ownership configuration; normal stream intake goes through
        :meth:`ingest_event_dicts` + :meth:`arbitrate` + :meth:`commit_publish`.
        """
        gen = int(generation if generation is not None else (self._active_generation or 1))
        rec = AliasOwnershipRecord(
            alias=normalize_alias_token(alias),
            owner_chamber_id=normalize_alias_token(owner_chamber_id),
            generation=gen,
            status=OWNERSHIP_PUBLISHED,
            source=source,
            introduced_generation=gen,
            updated_ts=int(updated_ts if updated_ts is not None else time.time()),
        )
        self._ownership[rec.alias] = rec
        self._snapshots.setdefault(gen, {})[rec.alias] = rec
        self._active_generation = gen
        return rec

    def add_alias_rules(self, rules: list[dict[str, Any]] | list[Any]) -> int:
        """Alias for :meth:`declare_rules`."""
        return self.declare_rules(rules)

    def ingest(
        self,
        events: list[dict[str, Any]] | None,
        watermark_ts: int = 0,
        late_window_sec: int | None = None,
    ) -> OwnershipIngestResult:
        """Convenience wrapper around :meth:`ingest_event_dicts`."""
        return self.ingest_event_dicts(
            events,
            watermark_ts=watermark_ts,
            late_window_sec=late_window_sec,
        )

    def ingest_event_dicts(
        self,
        events: list[dict[str, Any]] | None,
        watermark_ts: int,
        late_window_sec: int | None = None,
        default_source: str = SOURCE_STREAM_CLAIM,
    ) -> OwnershipIngestResult:
        """Extract alias claims from source delta events.

        Events older than ``watermark_ts - late_window_sec`` are quarantined
        BEFORE any ownership mutation, so beyond-window late arrivals can
        neither change ownership nor feed slot resurrection.
        """
        window = self.late_window_sec if late_window_sec is None else int(late_window_sec)
        if window < 0:
            raise AliasOwnershipError("INVALID_LATE_WINDOW: late_window_sec must be >= 0")
        floor_ts = int(watermark_ts) - window
        accepted: list[dict[str, Any]] = []
        quarantined: list[OwnershipRejection] = []
        new_claims = 0
        late_within_window = 0

        for idx, raw in enumerate(events or []):
            if not isinstance(raw, dict):
                quarantined.append(
                    OwnershipRejection(
                        event_id=f"idx-{idx}",
                        chamber_id="UNKNOWN",
                        event_ts=0,
                        reason_code=REASON_SCHEMA_ERROR,
                        detail="event item must be an object",
                    )
                )
                continue
            event_id = str(raw.get("event_id", "") or f"idx-{idx}")
            try:
                event_ts = int(raw.get("event_ts", 0) or 0)
                seq_no = int(raw.get("seq_no", 0) or 0)
                chamber = normalize_alias_token(raw.get("chamber_id", ""))
            except (TypeError, ValueError, AliasOwnershipError) as exc:
                quarantined.append(
                    OwnershipRejection(
                        event_id=event_id,
                        chamber_id=str(raw.get("chamber_id", "UNKNOWN")),
                        event_ts=_safe_int(raw.get("event_ts"), 0),
                        reason_code=REASON_SCHEMA_ERROR,
                        detail=str(exc),
                    )
                )
                continue

            if event_ts < floor_ts:
                quarantined.append(
                    OwnershipRejection(
                        event_id=event_id,
                        chamber_id=chamber,
                        event_ts=event_ts,
                        reason_code="LATE_EVENT_BEYOND_WINDOW",
                        detail=f"event_ts {event_ts} < floor {floor_ts} (watermark {watermark_ts}, window {window})",
                    )
                )
                continue

            if event_ts < int(watermark_ts):
                late_within_window += 1

            source = str(
                raw.get("source")
                or raw.get("source_id")
                or raw.get("origin")
                or default_source
            )
            names: list[str] = []
            for raw_name in [chamber, *(raw.get("aliases") or [])]:
                try:
                    name = normalize_alias_token(raw_name)
                except AliasOwnershipError:
                    continue
                if name and name not in names:
                    names.append(name)
            for name in names:
                self._claims.append(
                    AliasClaim(
                        alias=name,
                        chamber_id=chamber,
                        source=source,
                        event_id=event_id,
                        event_ts=event_ts,
                        seq_no=seq_no,
                    )
                )
                new_claims += 1
            accepted.append(raw)

        self.last_quarantine = quarantined
        self.quarantine_log.extend(quarantined)
        return OwnershipIngestResult(
            accepted_events=accepted,
            quarantined=quarantined,
            claim_count=new_claims,
            accepted_event_count=len(accepted),
            late_within_window_count=late_within_window,
        )

    # ------------------------------------------------------------------
    # Collision arbitration
    # ------------------------------------------------------------------

    def _declared_rule_map(self) -> dict[str, str]:
        """Unambiguous alias -> canonical map from declared/seed rule claims.

        Aliases declared for two different chambers are excluded so that the
        collision arbiter sees the conflict instead of silently picking a winner.
        """
        owners: dict[str, set[str]] = {}
        for claim in self._claims:
            if claim.source in (SOURCE_DECLARED_RULE, SOURCE_SEED_RULE):
                owners.setdefault(claim.alias, set()).add(claim.chamber_id)
        return {alias: next(iter(owner_set)) for alias, owner_set in owners.items() if len(owner_set) == 1}

    def _canonical_claimant(self, token: str, rule_map: dict[str, str] | None = None) -> str:
        rec = self._ownership.get(token)
        if rec is not None and rec.owner_chamber_id != token:
            return rec.owner_chamber_id
        if rule_map is None:
            rule_map = self._declared_rule_map()
        if token in rule_map:
            return rule_map[token]
        return token

    def _grouped_claims(self) -> dict[str, dict[str, list[AliasClaim]]]:
        rule_map = self._declared_rule_map()
        groups: dict[str, dict[str, list[AliasClaim]]] = {}
        for claim in self._claims:
            canonical = self._canonical_claimant(claim.chamber_id, rule_map)
            groups.setdefault(claim.alias, {}).setdefault(canonical, []).append(claim)
        return groups

    def arbitrate(self, policy: str | None = None) -> dict[str, CollisionDecision]:
        """Adjudicate every alias claimed by two or more distinct chambers."""
        chosen_policy = policy or self.collision_policy
        if chosen_policy not in VALID_COLLISION_POLICIES:
            raise AliasOwnershipError(f"INVALID_COLLISION_POLICY: {chosen_policy!r}")
        groups = self._grouped_claims()
        decisions: dict[str, CollisionDecision] = {}

        for alias in sorted(groups):
            chamber_groups = groups[alias]
            incumbent = self._ownership.get(alias)
            incumbent_owner = incumbent.owner_chamber_id if incumbent is not None else None
            claimants = set(chamber_groups)
            if incumbent_owner is not None:
                claimants.add(incumbent_owner)
                challengers = [c for c in claimants if c != incumbent_owner]
                if not challengers:
                    continue
                ranked = AliasCollisionArbiter.rank_claimants(chamber_groups, incumbent)
                decisions[alias] = CollisionDecision(
                    alias=alias,
                    status=COLLISION_RESOLVED_INCUMBENT,
                    winner_chamber_id=incumbent_owner,
                    preferred_chamber_id=ranked[0].chamber_id if ranked else incumbent_owner,
                    incumbent_chamber_id=incumbent_owner,
                    reason_code="PUBLISHED_OWNERSHIP_INCUMBENT",
                    reason=(
                        f"alias {alias!r} is published to {incumbent_owner!r} in the current "
                        f"generation; {len(challengers)} challenger claim(s) rejected"
                    ),
                    claimants=tuple(ranked),
                    arbitration_basis="published_generation_ownership",
                )
                continue

            if len(chamber_groups) < 2:
                continue

            ranked = AliasCollisionArbiter.rank_claimants(chamber_groups)
            preferred = ranked[0].chamber_id
            top = ranked[0]
            has_authoritative_rule = any(
                _source_tier(cl.source) >= 3
                for claims in chamber_groups.values()
                for cl in claims
            )
            if chosen_policy == POLICY_SAFE_HOLD:
                decisions[alias] = CollisionDecision(
                    alias=alias,
                    status=COLLISION_CONTESTED,
                    winner_chamber_id=None,
                    preferred_chamber_id=preferred,
                    incumbent_chamber_id=None,
                    reason_code=REASON_COLLISION_CONTESTED,
                    reason=(
                        f"alias {alias!r} claimed by {len(ranked)} chambers "
                        f"({', '.join(c.chamber_id for c in ranked)}); identity frozen until "
                        f"authoritative adjudication; deterministic preferred owner is {preferred!r}"
                    ),
                    claimants=tuple(ranked),
                    arbitration_basis=(
                        "safe_hold:deterministic_evidence_priority_preferred=" + preferred
                    ),
                )
            else:
                status = (
                    COLLISION_RESOLVED_RULE
                    if any(
                        c.chamber_id == preferred
                        and any(_source_tier(cl.source) >= 3 for cl in chamber_groups[c.chamber_id])
                        for c in ranked
                    )
                    else COLLISION_RESOLVED_EVIDENCE
                )
                decisions[alias] = CollisionDecision(
                    alias=alias,
                    status=status,
                    winner_chamber_id=preferred,
                    preferred_chamber_id=preferred,
                    incumbent_chamber_id=None,
                    reason_code="COLLISION_ADJUDICATED_BY_EVIDENCE",
                    reason=(
                        f"alias {alias!r} claimed by {len(ranked)} chambers; adjudicated to "
                        f"{preferred!r} by source authority, corroboration, event order, and "
                        f"canonical priority {top.priority_rank!r}"
                    ),
                    claimants=tuple(ranked),
                    arbitration_basis="evidence_then_representative_priority",
                )

        self._decisions = decisions
        return decisions

    @property
    def decisions(self) -> dict[str, CollisionDecision]:
        return dict(self._decisions)

    def collision_list(self) -> list[CollisionDecision]:
        return [self._decisions[a] for a in sorted(self._decisions)]

    # ------------------------------------------------------------------
    # Generation snapshots / publish / rollback / restart
    # ------------------------------------------------------------------

    def propose_records(
        self,
        generation: int,
        now_ts: int | None = None,
    ) -> list[AliasOwnershipRecord]:
        """Build the would-be published records for ``generation`` (no mutation)."""
        now = int(now_ts if now_ts is not None else time.time())
        gen = int(generation)
        groups = self._grouped_claims()
        records_map: dict[str, AliasOwnershipRecord] = {}
        for alias, rec in self._ownership.items():
            records_map[alias] = replace(
                rec,
                generation=gen,
                updated_ts=rec.updated_ts or now,
            )

        for alias in sorted(groups):
            chamber_groups = groups[alias]
            decision = self._decisions.get(alias)
            if decision is not None:
                if decision.status == COLLISION_CONTESTED or not decision.winner_chamber_id:
                    # Frozen alias: never written into authoritative ownership.
                    records_map.pop(alias, None)
                    continue
                winner = decision.winner_chamber_id
                existing = records_map.get(alias)
                if existing is not None and existing.owner_chamber_id == winner:
                    continue
                source = SOURCE_ARBITRATION
                if decision.status == COLLISION_RESOLVED_RULE:
                    source = SOURCE_DECLARED_RULE
                elif decision.status == COLLISION_RESOLVED_INCUMBENT and existing is not None:
                    source = existing.source
                evidence = sum(len(v) for k, v in chamber_groups.items() if k == winner) or 1
                records_map[alias] = AliasOwnershipRecord(
                    alias=alias,
                    owner_chamber_id=winner,
                    generation=gen,
                    status=OWNERSHIP_PUBLISHED,
                    source=source,
                    introduced_generation=gen,
                    evidence_count=evidence,
                    updated_ts=now,
                    detail={"collision_status": decision.status},
                )
                continue

            owner = next(iter(chamber_groups))
            claims = chamber_groups[owner]
            existing = records_map.get(alias)
            if existing is not None and existing.owner_chamber_id == owner:
                continue
            source = (
                SOURCE_DECLARED_RULE
                if any(c.source in (SOURCE_DECLARED_RULE, SOURCE_SEED_RULE) for c in claims)
                else SOURCE_STREAM_CLAIM
            )
            records_map[alias] = AliasOwnershipRecord(
                alias=alias,
                owner_chamber_id=owner,
                generation=gen,
                status=OWNERSHIP_PUBLISHED,
                source=source,
                introduced_generation=gen,
                evidence_count=len(claims),
                updated_ts=now,
            )
        return [records_map[a] for a in sorted(records_map)]

    def commit_publish(
        self,
        generation: int,
        records: list[AliasOwnershipRecord] | None = None,
    ) -> PublishOwnershipResult:
        """Freeze the arbitrated ownership as the active generation snapshot."""
        gen = int(generation)
        if records is None:
            records = self.propose_records(gen)
        recs = list(records)
        self._ownership = {rec.alias: rec for rec in recs}
        self._snapshots[gen] = dict(self._ownership)
        self._active_generation = gen
        self._claims = []
        persisted = False
        if self._repo is not None:
            self._repo.save_generation(gen, recs)
            persisted = True
        decisions = self._decisions
        return PublishOwnershipResult(
            generation=gen,
            record_count=len(recs),
            collision_count=len(decisions),
            contested_count=sum(1 for d in decisions.values() if d.status == COLLISION_CONTESTED),
            persisted=persisted,
        )

    def publish_generation(
        self,
        generation: int | None = None,
        *,
        rules: list[dict[str, Any]] | None = None,
        events: list[dict[str, Any]] | None = None,
        watermark_ts: int = 0,
        policy: str | None = None,
        now_ts: int | None = None,
    ) -> PublishOwnershipResult:
        """One-call pipeline: declare rules, ingest events, arbitrate, and publish."""
        if rules:
            self.declare_rules(rules)
        if events is not None:
            self.ingest_event_dicts(events, watermark_ts)
        self.arbitrate(policy)
        gen = int(generation if generation is not None else max(self._active_generation + 1, 1))
        records = self.propose_records(gen, now_ts=now_ts)
        return self.commit_publish(gen, records)

    def rollback_to(
        self,
        target_generation: int,
        new_generation: int | None = None,
    ) -> RollbackOwnershipResult:
        """Restore the target generation ownership; newer-only aliases become invalid now."""
        target = int(target_generation)
        if target not in self._snapshots and self._repo is not None:
            self._snapshots[target] = {
                r.alias: r for r in self._repo.load_generation(target)
            }
        if target not in self._snapshots:
            raise AliasOwnershipError(f"OWNERSHIP_GENERATION_NOT_FOUND: {target}")
        target_records = dict(self._snapshots[target])
        before_aliases = set(self._ownership)
        invalidated = tuple(sorted(before_aliases - set(target_records)))
        active_gen = int(new_generation) if new_generation is not None else target
        restored = [replace(rec, generation=active_gen) for rec in target_records.values()]
        self._ownership = {rec.alias: rec for rec in restored}
        self._snapshots[active_gen] = dict(self._ownership)
        self._active_generation = active_gen
        self._claims = []
        self._decisions = {}
        self.last_quarantine = []
        if self._repo is not None and new_generation is not None:
            self._repo.save_generation(active_gen, restored)
        return RollbackOwnershipResult(
            target_generation=target,
            active_generation=active_gen,
            restored_alias_count=len(restored),
            invalidated_aliases=invalidated,
        )

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    @property
    def active_generation(self) -> int:
        return int(self._active_generation)

    @property
    def pending_claim_count(self) -> int:
        return len(self._claims)

    def owner_of(self, alias: str) -> str | None:
        """Return the current owner chamber for an alias.

        Published generation ownership is authoritative (and survives restart
        / rollback).  When the registry only holds freshly ingested,
        not-yet-published claims, the deterministic adjudication/proposal map
        is consulted so callers can resolve names immediately after intake.
        Contested (frozen) aliases resolve to ``None``.
        """
        norm = normalize_alias_token(alias)
        rec = self._ownership.get(norm)
        if rec is not None and rec.status == OWNERSHIP_PUBLISHED:
            return rec.owner_chamber_id
        proposed = {r.alias: r for r in self.propose_records(self._active_generation or 1)}
        proposed_rec = proposed.get(norm)
        if proposed_rec is not None and proposed_rec.status == OWNERSHIP_PUBLISHED:
            return proposed_rec.owner_chamber_id
        return None

    def is_known_alias(self, alias: str) -> bool:
        return normalize_alias_token(alias) in self._ownership

    def state_dict(self) -> dict[str, Any]:
        return {
            "active_generation": self._active_generation,
            "generation_label": generation_label(self._active_generation),
            "collision_policy": self.collision_policy,
            "ownership_count": len(self._ownership),
            "snapshot_generations": sorted(self._snapshots),
            "pending_claim_count": len(self._claims),
            "collision_count": len(self._decisions),
            "contested_alias_count": sum(
                1 for d in self._decisions.values() if d.status == COLLISION_CONTESTED
            ),
            "persistence": "sqlite" if self._repo is not None else "memory+wal-payload",
            "ownership": self.snapshot_dicts(),
            "collisions": [d.to_dict() for d in self.collision_list()],
        }


class SlotRankingSheetBuilder:
    """Builds the deterministic, generation-marked slot ranking sheet."""

    def __init__(self, registry: AliasOwnershipRegistry, collision_policy: str | None = None) -> None:
        self.registry = registry
        self.collision_policy = collision_policy or registry.collision_policy

    # ------------------------------------------------------------------
    # Per-slot identity admission
    # ------------------------------------------------------------------

    def _resolve_slot(
        self,
        slot: dict[str, Any],
        ownership: dict[str, AliasOwnershipRecord],
        decisions: dict[str, CollisionDecision],
    ) -> tuple[str, str | None, str | None, str, tuple[str, ...], tuple[str, ...], str | None]:
        """Return ``(admission, owner, match_alias, source, reason_codes, colliding_aliases, preferred)``."""
        raw_chamber = slot.get("chamber_id") or slot.get("canonical_id") or ""
        try:
            primary = normalize_alias_token(raw_chamber) if str(raw_chamber).strip() else ""
        except AliasOwnershipError:
            primary = ""
        raw_aliases = slot.get("aliases")
        if raw_aliases is None:
            raw_aliases = slot.get("alias") or []
        if isinstance(raw_aliases, str):
            raw_aliases = [raw_aliases]

        tokens: list[str] = []
        for raw_name in [primary, *(raw_aliases or [])]:
            if raw_name is None or not str(raw_name).strip():
                continue
            try:
                name = normalize_alias_token(raw_name)
            except AliasOwnershipError:
                continue
            if name and name not in tokens:
                tokens.append(name)
        if not tokens:
            return (
                ADMISSION_EXCLUDED_IDENTITY,
                None,
                None,
                "",
                (REASON_IDENTITY_CONFLICT,),
                (),
                None,
            )

        if str(slot.get("status", "OPEN")).strip().upper() == "CLOSED":
            return (
                ADMISSION_EXCLUDED_CLOSED,
                None,
                None,
                "",
                (REASON_CLOSED_SLOT,),
                (),
                None,
            )

        token_owners: list[tuple[str, AliasOwnershipRecord]] = []
        contested: list[str] = []
        preferred: str | None = None
        for token in tokens:
            rec = ownership.get(token)
            decision = decisions.get(token)
            if decision is not None and decision.status == COLLISION_CONTESTED:
                contested.append(token)
                preferred = preferred or decision.preferred_chamber_id
            if rec is not None:
                token_owners.append((token, rec))

        owners = {rec.owner_chamber_id for _, rec in token_owners}
        if len(owners) > 1:
            return (
                ADMISSION_EXCLUDED_IDENTITY,
                None,
                None,
                "",
                (REASON_IDENTITY_CONFLICT,),
                tuple(sorted(set(contested) | {t for t, _ in token_owners})),
                preferred,
            )
        if contested and not token_owners:
            return (
                ADMISSION_HELD_COLLISION,
                None,
                None,
                "",
                (REASON_COLLISION_CONTESTED,),
                tuple(contested),
                preferred,
            )
        if token_owners:
            owner = next(iter(owners))
            match_token, match_rec = next(
                (t, r) for t, r in token_owners if r.owner_chamber_id == owner
            )
            return (
                ADMISSION_LISTED,
                owner,
                match_token,
                match_rec.source,
                (),
                tuple(contested),
                preferred,
            )
        # No published/adjudicated knowledge: the self-reported token is the
        # only identity handle.  No collision was observed, so admit it.
        return (
            ADMISSION_LISTED,
            primary or tokens[0],
            None,
            SOURCE_SELF_DECLARED,
            (),
            tuple(contested),
            preferred,
        )

    @staticmethod
    def _passes_filters(
        slot: dict[str, Any],
        standard: str | None,
        start_ts: int | None,
        end_ts: int | None,
    ) -> str | None:
        if standard is not None:
            wanted = str(standard).strip().upper()
            actual = str(slot.get("standard", "NSS")).strip().upper() or "NSS"
            if wanted and actual != wanted:
                return ADMISSION_EXCLUDED_STANDARD
        avail_start = _safe_int(slot.get("avail_start"), _safe_int(slot.get("event_ts"), 0))
        avail_end = _safe_int(slot.get("avail_end"), avail_start + 3600)
        if start_ts is not None and avail_end <= int(start_ts):
            return ADMISSION_EXCLUDED_WINDOW
        if end_ts is not None and avail_start >= int(end_ts):
            return ADMISSION_EXCLUDED_WINDOW
        return None

    def build(
        self,
        slots: list[dict[str, Any]],
        *,
        generation: int | None = None,
        watermark_ts: int = 0,
        generated_ts: int | None = None,
        order_by: str = "avail_start",
        standard: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        top_k: int | None = None,
        collision_policy: str | None = None,
        quarantine: list[OwnershipRejection] | None = None,
        auto_arbitrate: bool = True,
    ) -> SlotRankingSheet:
        if order_by not in VALID_ORDER_BY:
            raise AliasOwnershipError(
                f"INVALID_ORDER_BY: {order_by!r} not in {sorted(VALID_ORDER_BY)}"
            )
        gen = int(generation) if generation is not None else int(self.registry.active_generation or 1)
        now_ts = int(generated_ts if generated_ts is not None else time.time())
        policy = collision_policy or self.collision_policy

        if auto_arbitrate and self.registry.pending_claim_count > 0:
            self.registry.arbitrate(policy)
        decisions = self.registry.decisions
        ownership_records = self.registry.propose_records(gen)
        ownership = {rec.alias: rec for rec in ownership_records}

        listed_candidates: list[RankingRow] = []
        held_slots: list[dict[str, Any]] = []

        for slot in slots or []:
            if not isinstance(slot, dict):
                held_slots.append(
                    {
                        "chamber_id": "UNKNOWN",
                        "slot_id": f"idx-{len(held_slots)}",
                        "slot_key": f"UNKNOWN#{len(held_slots)}",
                        "generation": gen,
                        "admission": ADMISSION_EXCLUDED_IDENTITY,
                        "reason_codes": [REASON_SCHEMA_ERROR],
                        "colliding_aliases": [],
                    }
                )
                continue

            slot_id = str(slot.get("slot_id", "SLOT-DEFAULT")).strip().upper() or "SLOT-DEFAULT"
            raw_chamber = str(slot.get("chamber_id") or slot.get("canonical_id") or "").strip()
            filter_reject = self._passes_filters(slot, standard, start_ts, end_ts)
            admission, owner, match_alias, source, reasons, colliding, preferred = (
                self._resolve_slot(slot, ownership, decisions)
            )
            if filter_reject is not None and admission == ADMISSION_LISTED:
                admission = filter_reject
                reasons = (
                    REASON_STANDARD_MISMATCH
                    if filter_reject == ADMISSION_EXCLUDED_STANDARD
                    else REASON_OUTSIDE_WINDOW
                )

            avail_start = _safe_int(slot.get("avail_start"), _safe_int(slot.get("event_ts"), 0))
            avail_end = _safe_int(slot.get("avail_end"), avail_start + 3600)
            slot_key = f"{owner or normalize_alias_token(raw_chamber or 'UNKNOWN')}#{slot_id}"

            if admission == ADMISSION_LISTED and filter_reject is None:
                listed_candidates.append(
                    RankingRow(
                        rank=0,
                        generation=gen,
                        generation_label=generation_label(gen),
                        chamber_id=str(owner or normalize_alias_token(raw_chamber or "UNKNOWN")),
                        slot_id=slot_id,
                        slot_key=slot_key,
                        standard=str(slot.get("standard", "NSS")).strip().upper() or "NSS",
                        nacl_pct=_safe_float(slot.get("nacl_pct"), 5.0),
                        temp_c=_safe_float(slot.get("temp_c"), 35.0),
                        humidity_pct=_safe_float(slot.get("humidity_pct"), 96.0),
                        bay_zone=str(slot.get("bay_zone", "BAY_A")).strip().upper() or "BAY_A",
                        nozzle_channel=str(slot.get("nozzle_channel", "MANIFOLD_0")).strip().upper()
                        or "MANIFOLD_0",
                        avail_start=avail_start,
                        avail_end=avail_end,
                        fit_score=_safe_float(slot.get("fit_score", slot.get("score", 0.5)), 0.5),
                        alias_match=match_alias,
                        ownership_source=source,
                        admission=ADMISSION_LISTED,
                        reason_codes=(),
                        source=str(slot.get("source") or ""),
                    )
                )
            else:
                held_slots.append(
                    {
                        "chamber_id": raw_chamber or None,
                        "resolved_chamber_id": owner,
                        "slot_id": slot_id,
                        "slot_key": slot_key,
                        "generation": gen,
                        "generation_label": generation_label(gen),
                        "standard": str(slot.get("standard", "NSS")).strip().upper() or "NSS",
                        "avail_start": avail_start,
                        "avail_end": avail_end,
                        "admission": admission,
                        "reason_codes": list(reasons),
                        "colliding_aliases": list(colliding),
                        "preferred_chamber_id": preferred,
                        "source": str(slot.get("source") or ""),
                    }
                )

        if order_by == "avail_start":
            listed_candidates.sort(key=lambda r: (r.avail_start, r.chamber_id, r.slot_id))
            ordering = ORDER_AVAIL_START
        elif order_by == "chamber_slot":
            listed_candidates.sort(key=lambda r: (r.chamber_id, r.slot_id))
            ordering = ORDER_CHAMBER_SLOT
        else:
            listed_candidates.sort(
                key=lambda r: (-r.fit_score, r.avail_start, r.chamber_id, r.slot_id)
            )
            ordering = ORDER_FIT_SCORE

        truncated = 0
        if top_k is not None and int(top_k) >= 0 and len(listed_candidates) > int(top_k):
            truncated = len(listed_candidates) - int(top_k)
            listed_candidates = listed_candidates[: int(top_k)]
        rows = [replace(row, rank=idx + 1) for idx, row in enumerate(listed_candidates)]

        quar = quarantine if quarantine is not None else getattr(self.registry, "last_quarantine", [])
        sheet = SlotRankingSheet(
            generation=gen,
            watermark_ts=int(watermark_ts),
            generated_ts=now_ts,
            ordering=ordering,
            rows=rows,
            held_slots=held_slots,
            collisions=self.registry.collision_list(),
            ownership=ownership,
            quarantine=list(quar),
            collision_policy=policy,
            truncated_count=truncated,
        )
        return sheet


class ChamberAliasOwnershipService(AliasOwnershipRegistry):
    """Facade combining the ownership registry and the ranking sheet builder."""

    def __init__(
        self,
        db_path: str | None = None,
        late_window_sec: int = 900,
        collision_policy: str = POLICY_SAFE_HOLD,
    ) -> None:
        super().__init__(
            db_path=db_path,
            late_window_sec=late_window_sec,
            collision_policy=collision_policy,
        )
        self.sheet_builder = SlotRankingSheetBuilder(self, collision_policy=collision_policy)

    def build_ranking(
        self,
        slots: list[dict[str, Any]],
        *,
        generation: int | None = None,
        watermark_ts: int = 0,
        generated_ts: int | None = None,
        order_by: str = "avail_start",
        standard: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        top_k: int | None = None,
        collision_policy: str | None = None,
        auto_arbitrate: bool = True,
    ) -> SlotRankingSheet:
        """Build the generation-marked slot ranking sheet from current ownership state."""
        return self.sheet_builder.build(
            slots,
            generation=generation,
            watermark_ts=watermark_ts,
            generated_ts=generated_ts,
            order_by=order_by,
            standard=standard,
            start_ts=start_ts,
            end_ts=end_ts,
            top_k=top_k,
            collision_policy=collision_policy,
            auto_arbitrate=auto_arbitrate,
        )

    def rank_slots(self, slots: list[dict[str, Any]], **kwargs: Any) -> SlotRankingSheet:
        """Ergonomic alias for :meth:`build_ranking`."""
        return self.build_ranking(slots, **kwargs)

    def build_sheet(self, slots: list[dict[str, Any]], **kwargs: Any) -> SlotRankingSheet:
        """Ergonomic alias for :meth:`build_ranking`."""
        return self.build_ranking(slots, **kwargs)

    def ranking_sheet(self, slots: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        """Build and serialize the ranking sheet in one call."""
        return self.build_ranking(slots, **kwargs).to_dict()

    def generate_sheet(self, *args: Any, **kwargs: Any) -> SlotRankingSheet:
        """Alias for :meth:`generate_ranking`."""
        return self.generate_ranking(*args, **kwargs)

    def generate_ranking(
        self,
        events: list[dict[str, Any]] | None = None,
        slots: list[dict[str, Any]] | None = None,
        *,
        rules: list[dict[str, Any]] | None = None,
        watermark_ts: int = 0,
        late_window_sec: int | None = None,
        generation: int | None = None,
        order_by: str = "avail_start",
        standard: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        top_k: int | None = None,
        collision_policy: str | None = None,
        generated_ts: int | None = None,
    ) -> SlotRankingSheet:
        """All-in-one pipeline: rules + window-gated events -> arbitration -> sheet.

        When ``slots`` is omitted the accepted events are reduced into slot
        records with collision-safe keys; beyond-window events never reach the
        reduction and therefore cannot revive closed/old slots.
        """
        if rules:
            self.declare_rules(rules)
        ingest_result = self.ingest_event_dicts(
            events or [],
            watermark_ts=watermark_ts,
            late_window_sec=late_window_sec,
        )
        sheet_slots = slots
        if sheet_slots is None:
            sheet_slots = reduce_event_slots(ingest_result.accepted_events)
        self.arbitrate(collision_policy)
        gen = int(generation if generation is not None else max(self.active_generation or 1, 1))
        return self.sheet_builder.build(
            sheet_slots,
            generation=gen,
            watermark_ts=watermark_ts,
            generated_ts=generated_ts,
            order_by=order_by,
            standard=standard,
            start_ts=start_ts,
            end_ts=end_ts,
            top_k=top_k,
            collision_policy=collision_policy,
            quarantine=ingest_result.quarantined,
            auto_arbitrate=False,
        )


def build_slot_ranking_sheet(
    slots: list[dict[str, Any]],
    *,
    claims: list[AliasClaim] | None = None,
    rules: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
    watermark_ts: int = 0,
    late_window_sec: int = 900,
    generation: int = 1,
    collision_policy: str = POLICY_SAFE_HOLD,
    order_by: str = "avail_start",
    **build_kwargs: Any,
) -> SlotRankingSheet:
    """Functional one-shot entry point for building a ranking sheet."""
    service = ChamberAliasOwnershipService(
        late_window_sec=late_window_sec,
        collision_policy=collision_policy,
    )
    if rules:
        service.declare_rules(rules)
    for claim in claims or []:
        service._claims.append(claim if isinstance(claim, AliasClaim) else AliasClaim.from_dict(claim))  # noqa: SLF001
    if events is not None:
        service.ingest_event_dicts(events, watermark_ts=watermark_ts)
    service.arbitrate(collision_policy)
    return service.build_ranking(
        slots,
        generation=generation,
        watermark_ts=watermark_ts,
        order_by=order_by,
        collision_policy=collision_policy,
        auto_arbitrate=False,
        **build_kwargs,
    )


# Naming-convention alias for the functional one-shot entry point.
generate_slot_ranking_sheet = build_slot_ranking_sheet
