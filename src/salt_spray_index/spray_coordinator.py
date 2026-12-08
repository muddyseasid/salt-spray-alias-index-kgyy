"""Top-level coordinator wiring all eight salt spray indexing and rollback modules."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .chamber_epoch_vault.contracts import EpochPublishRequest, EpochRollbackRequest
from .chamber_epoch_vault.service import ChamberEpochVaultService
from .chamber_alias_ownership.service import ChamberAliasOwnershipService
from .chamber_wal_store import ChamberWalStore
from .chamber_window_search.contracts import ChamberSearchQuery, RRFConfig
from .chamber_window_search.service import ChamberWindowSearchService
from .corrosion_slot_bitmap.service import CorrosionSlotBitmapService
from .fog_delta_stream.contracts import LateEventPolicy
from .fog_delta_stream.service import FogDeltaStreamService
from .nozzle_fault_revoker.service import NozzleFaultRevokerService
from .salt_publish_ledger.service import SaltPublishLedgerService
from .spray_fit_calibrator.contracts import SpraySensorSeries
from .spray_fit_calibrator.service import SprayFitCalibratorService
from .spray_search_eval.service import SpraySearchEvalService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class SprayIndexCoordinator:
    """Orchestrates incremental ingestion, epoch publishing, revocation, search, and eval."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        resolved_db = Path(
            db_path
            or os.environ.get("SPRAY_DB_PATH")
            or (Path(tempfile.gettempdir()) / "salt_spray_index" / "chamber_epoch.sqlite")
        )
        resolved_policy = Path(
            policy_path
            or os.environ.get("SPRAY_POLICY_PATH")
            or (root / "configs" / "spray_index_policy.json")
        )
        resolved_seed = Path(
            seed_path
            or os.environ.get("SPRAY_BAY_SEED_PATH")
            or (root / "configs" / "chamber_bay_seed.json")
        )
        if not resolved_policy.is_absolute():
            resolved_policy = root / resolved_policy
        if not resolved_seed.is_absolute():
            resolved_seed = root / resolved_seed

        self.project_root = root
        self.policy: dict[str, Any] = json.loads(resolved_policy.read_text(encoding="utf-8"))
        self.seed_data: dict[str, Any] = json.loads(resolved_seed.read_text(encoding="utf-8"))

        self.wal = ChamberWalStore(resolved_db)
        self.delta_stream = FogDeltaStreamService(self.seed_data.get("alias_rules", []))
        self.alias_ownership = ChamberAliasOwnershipService(
            late_window_sec=int(self.policy.get("late_window_sec", 900)),
            collision_policy=str(self.policy.get("alias_collision_policy", "safe_hold")),
        )
        self._last_ingest_raw: list[dict[str, Any]] = []
        self._last_ingest_watermark = int(self.seed_data.get("initial_watermark_ts", 1765000000))
        self._last_ingest_window = int(self.policy.get("late_window_sec", 900))
        self.bitmap = CorrosionSlotBitmapService()
        self.revoker = NozzleFaultRevokerService()
        self.calibrator = SprayFitCalibratorService(
            target_fallout=float(self.policy.get("target_fallout_ml_per_80cm2_hr", 1.5)),
            fallout_tolerance=float(self.policy.get("fallout_tolerance_ml", 0.5)),
            eps=float(self.policy.get("welford_eps", 1e-9)),
        )
        weights = self.policy.get("rrf_weights", {})
        self.search_engine = ChamberWindowSearchService(
            bitmap_service=self.bitmap,
            revoker_service=self.revoker,
            calibrator_service=self.calibrator,
            rrf_config=RRFConfig(
                k=int(self.policy.get("rrf_k", 60)),
                standard_env_weight=float(weights.get("standard_env", 1.0)),
                spray_uniformity_weight=float(weights.get("spray_uniformity", 1.0)),
            ),
        )
        self.ledger = SaltPublishLedgerService(self.wal)
        self.epoch_vault = ChamberEpochVaultService(
            wal_store=self.wal,
            bitmap_service=self.bitmap,
            search_service=self.search_engine,
            ledger_service=self.ledger,
            revoker_service=self.revoker,
            policy=self.policy,
        )
        self.evaluator = SpraySearchEvalService()

        seed_slots = self._calibrate_slot_dicts(self.seed_data.get("chambers", []))
        _, alias_map = self.delta_stream._dsu.export_groups()  # noqa: SLF001
        init_wm = int(self.seed_data.get("initial_watermark_ts", 1765000000))
        self.wal.bootstrap_if_empty(self.policy, seed_slots, alias_map, init_wm)
        self.epoch_vault.sync_active_views()
        self._load_staged_from_active_epoch()

    def _calibrate_slot_dicts(self, raw_slots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        calibrated: list[dict[str, Any]] = []
        for item in raw_slots:
            copy_item = dict(item)
            canon = self.delta_stream.resolve_chamber_id(str(copy_item["chamber_id"]))
            copy_item["chamber_id"] = canon
            copy_item["slot_id"] = str(copy_item.get("slot_id", "SLOT-DEFAULT")).strip().upper()
            series = SpraySensorSeries.from_dict(copy_item)
            cal = self.calibrator.score_single(series)
            copy_item["fit_score"] = round(cal.fit_score, 8)
            copy_item["status"] = str(copy_item.get("status", "OPEN")).strip().upper()
            calibrated.append(copy_item)
        calibrated.sort(key=lambda s: (str(s["chamber_id"]), str(s["slot_id"])))
        return calibrated

    def _load_staged_from_active_epoch(self) -> None:
        head = self.wal.get_active_head()
        epoch_id = int(head["current_epoch"])
        if epoch_id <= 0:
            self._staged_slots: list[dict[str, Any]] = []
            self._watermark_ts = int(self.seed_data.get("initial_watermark_ts", 1765000000))
            return
        snap = self.wal.get_epoch_snapshot(epoch_id)
        self._staged_slots = list(snap.payload.get("slots", []))
        self._watermark_ts = int(snap.payload.get("watermark_ts", 1765000000))
        # Restart / rollback recovery: published aliases restore their original
        # generation ownership from the atomic epoch payload.
        self.alias_ownership.load_snapshot_dict(snap.payload, generation=epoch_id)

    def ingest_events(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ingest incremental slot delta events and stage merged state for publishing."""
        if not isinstance(payload, dict):
            raise ValueError("INVALID_INGEST_PAYLOAD: expected JSON object")
        raw_events = payload.get("events")
        if not isinstance(raw_events, list):
            raise ValueError("MISSING_EVENTS_LIST: 'events' must be a list")

        watermark_ts = int(payload.get("watermark_ts", self._watermark_ts))
        late_window_sec = int(payload.get("late_window_sec", self.policy.get("late_window_sec", 900)))
        alias_rules = payload.get("alias_rules") or []

        batch = self.delta_stream.ingest_batch(
            raw_events=raw_events,
            policy=LateEventPolicy(watermark_ts=watermark_ts, late_window_sec=late_window_sec),
            alias_rules=alias_rules,
            existing_slots=self._staged_slots,
        )
        self._watermark_ts = batch.watermark_ts
        self._staged_slots = self._calibrate_slot_dicts(list(batch.merged_slots.values()))
        self._last_ingest_raw = list(raw_events)
        self._last_ingest_watermark = watermark_ts
        self._last_ingest_window = late_window_sec

        # Generation-scoped alias ownership: window-gated claims + collision
        # arbitration.  Beyond-window events are rejected before any claim is
        # registered (mirrors the delta stream watermark floor).
        collision_policy = str(
            payload.get("collision_policy")
            or self.policy.get("alias_collision_policy", "safe_hold")
        )
        self.alias_ownership.collision_policy = collision_policy
        self.alias_ownership.declare_rules(alias_rules)
        ownership_ingest = self.alias_ownership.ingest_event_dicts(
            raw_events,
            watermark_ts=watermark_ts,
            late_window_sec=late_window_sec,
        )
        decisions = self.alias_ownership.arbitrate(collision_policy)

        result: dict[str, Any] = {
            "watermark_ts": batch.watermark_ts,
            "accepted_count": batch.accepted_count,
            "late_accepted_count": batch.late_accepted_count,
            "quarantined_count": len(batch.quarantined),
            "quarantined": [
                {
                    "event_id": q.event_id,
                    "chamber_id": q.chamber_id,
                    "event_ts": q.event_ts,
                    "reason_code": q.reason_code,
                    "detail": q.detail,
                }
                for q in batch.quarantined
            ],
            "equivalence_groups": [
                {"canonical_id": g.canonical_id, "members": list(g.members)}
                for g in batch.equivalence_groups
            ],
            "staged_slot_count": len(self._staged_slots),
            "alias_ownership": {
                "active_generation": self.alias_ownership.active_generation,
                "collision_policy": collision_policy,
                "claim_accepted_count": ownership_ingest.claim_count,
                "ownership_count": len(self.alias_ownership.snapshot_records()),
                "collision_count": len(decisions),
                "contested_alias_count": sum(
                    1 for d in decisions.values() if d.status == "CONTESTED"
                ),
                "collisions": [d.to_dict() for d in self.alias_ownership.collision_list()],
                "ownership": self.alias_ownership.snapshot_dicts(),
                "ownership_quarantined": [
                    q.to_dict() for q in ownership_ingest.quarantined
                ],
            },
        }
        if payload.get("auto_publish"):
            expected_epoch = int(payload.get("expected_epoch") or self.wal.get_active_head()["current_epoch"])
            reason = str(payload.get("reason", "ingest-auto-publish"))
            result["publish"] = self.publish_epoch(expected_epoch=expected_epoch, reason=reason)
        return result

    def _prepare_ownership_records(self, new_epoch: int) -> list[dict[str, Any]]:
        """Arbitrate pending claims and tag the ownership snapshot for ``new_epoch``."""
        if self.alias_ownership.pending_claim_count > 0:
            policy = str(self.policy.get("alias_collision_policy", "safe_hold"))
            self.alias_ownership.arbitrate(policy)
        records = self.alias_ownership.propose_records(int(new_epoch))
        return [rec.to_dict() for rec in records]

    def _commit_ownership_after_epoch(self, new_epoch: int, records: list[dict[str, Any]]) -> None:
        """Freeze ownership in the in-memory registry only after the WAL commit succeeds."""
        from .chamber_alias_ownership.contracts import AliasOwnershipRecord

        parsed = [AliasOwnershipRecord.from_dict(item) for item in records]
        self.alias_ownership.commit_publish(int(new_epoch), parsed)

    def publish_epoch(self, expected_epoch: int, reason: str = "manual-publish") -> dict[str, Any]:
        """Publish staged chamber slots and active tombstones under optimistic epoch lock."""
        req = EpochPublishRequest(expected_epoch=int(expected_epoch), reason=reason)
        head = self.wal.get_active_head()
        new_epoch = int(head["current_epoch"]) + 1
        _, alias_map = self.delta_stream._dsu.export_groups()  # noqa: SLF001
        ownership_records = self._prepare_ownership_records(new_epoch)
        res = self.epoch_vault.publish_epoch(
            request=req,
            slots=self._staged_slots,
            tombstones=self.revoker.export_dicts(),
            alias_map=alias_map,
            watermark_ts=self._watermark_ts,
            alias_ownership=ownership_records,
        )
        self._commit_ownership_after_epoch(res.new_epoch, ownership_records)
        return res.to_dict()

    def revoke_nozzle(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Register a nozzle fault half-open tombstone and commit a new epoch atomically."""
        if not isinstance(payload, dict):
            raise ValueError("INVALID_REVOKE_PAYLOAD: expected JSON object")
        head = self.wal.get_active_head()
        current_epoch = int(head["current_epoch"])
        expected_epoch = int(payload.get("expected_epoch", current_epoch))
        raw_chamber = str(payload.get("chamber_id", "")).strip()
        canonical_chamber = self.delta_stream.resolve_chamber_id(raw_chamber)

        # Validate tombstone first; rollback in-memory registry if WAL rejects stale epoch
        previous_tombs = self.revoker.export_dicts()
        tomb = self.revoker.register_revocation(
            payload,
            epoch_id=current_epoch + 1,
            canonical_chamber_id=canonical_chamber,
        )
        ownership_records = self._prepare_ownership_records(current_epoch + 1)
        try:
            _, alias_map = self.delta_stream._dsu.export_groups()  # noqa: SLF001
            transition = self.epoch_vault.publish_epoch(
                request=EpochPublishRequest(
                    expected_epoch=expected_epoch,
                    reason=f"nozzle-revoke:{tomb.revoke_id}",
                ),
                slots=self._staged_slots,
                tombstones=self.revoker.export_dicts(),
                alias_map=alias_map,
                watermark_ts=self._watermark_ts,
                alias_ownership=ownership_records,
            )
        except Exception:
            self.revoker.load_tombstones(previous_tombs)
            raise
        self._commit_ownership_after_epoch(transition.new_epoch, ownership_records)

        return {
            "tombstone": tomb.to_dict(),
            "transition": transition.to_dict(),
        }

    def rollback_epoch(self, expected_epoch: int, target_epoch: int, reason: str = "nozzle-fault-rollback") -> dict[str, Any]:
        """Roll back chamber slots and fault tombstones to a historical epoch."""
        req = EpochRollbackRequest(
            expected_epoch=int(expected_epoch),
            target_epoch=int(target_epoch),
            reason=reason,
        )
        transition = self.epoch_vault.rollback_epoch(req)
        self._load_staged_from_active_epoch()
        return transition.to_dict()

    def search_chambers(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Search available salt spray chambers with RRF fusion and fault filtering."""
        query = ChamberSearchQuery.from_dict(payload)
        rrf_override = None
        if "standard_scale" in payload or "uniformity_scale" in payload:
            rrf_override = RRFConfig(
                k=int(self.policy.get("rrf_k", 60)),
                standard_env_weight=float(self.policy.get("rrf_weights", {}).get("standard_env", 1.0)),
                spray_uniformity_weight=float(self.policy.get("rrf_weights", {}).get("spray_uniformity", 1.0)),
                standard_channel_scale=float(payload.get("standard_scale", 1.0)),
                uniformity_channel_scale=float(payload.get("uniformity_scale", 1.0)),
            )
        return self.search_engine.search(query, rrf_override=rrf_override).to_dict()

    def evaluate_queries(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate offline chamber search rankings with empty-bucket safeguards."""
        if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
            raise ValueError("INVALID_EVAL_PAYLOAD: 'queries' list is required")
        k = int(payload.get("k", 3))
        return self.evaluator.evaluate_suite(payload["queries"], k=k).to_dict()

    def get_epoch_state(self) -> dict[str, Any]:
        """Return current active epoch, history, and downstream cache state."""
        return self.epoch_vault.get_state().to_dict()

    def get_alias_ownership_state(self) -> dict[str, Any]:
        """Return current generation alias ownership, collision verdicts, and recovery state."""
        return self.alias_ownership.state_dict()

    def build_slot_ranking(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build the generation-marked slot ranking sheet with collision admission decisions.

        The sheet is resolved against the current (or explicitly requested)
        generation's published alias ownership.  A self-contained request may
        carry ``events``/``alias_rules``/``slots``; otherwise the coordinator
        uses the last ingested claims and the staged slot snapshot.
        """
        payload = payload or {}
        if not isinstance(payload, dict):
            raise ValueError("INVALID_RANKING_PAYLOAD: expected JSON object")

        rules = payload.get("alias_rules") or payload.get("rules") or []
        events = payload.get("events")
        watermark_ts = int(payload.get("watermark_ts", self._last_ingest_watermark or self._watermark_ts))
        late_window_sec = int(
            payload.get("late_window_sec", self._last_ingest_window or self.policy.get("late_window_sec", 900))
        )
        collision_policy = str(
            payload.get("collision_policy")
            or self.policy.get("alias_collision_policy", "safe_hold")
        )
        self.alias_ownership.collision_policy = collision_policy

        ingest_summary: dict[str, Any] | None = None
        if rules:
            self.alias_ownership.declare_rules(rules)
        if isinstance(events, list):
            ingest_result = self.alias_ownership.ingest_event_dicts(
                events,
                watermark_ts=watermark_ts,
                late_window_sec=late_window_sec,
            )
            ingest_summary = ingest_result.to_dict()
            if self.alias_ownership.pending_claim_count > 0:
                self.alias_ownership.arbitrate(collision_policy)

        raw_slots = payload.get("slots")
        if isinstance(raw_slots, list) and raw_slots:
            sheet_slots = raw_slots
        else:
            sheet_slots = list(self._staged_slots)

        head_epoch = int(self.wal.get_active_head().get("current_epoch", 0))
        generation = payload.get("generation") or payload.get("epoch_id") or head_epoch
        if not generation:
            generation = self.alias_ownership.active_generation or 1

        order_by = str(payload.get("order_by") or payload.get("sort_by") or self.policy.get("ranking_order_by", "avail_start"))
        top_k = payload.get("top_k")
        sheet = self.alias_ownership.build_ranking(
            sheet_slots,
            generation=int(generation),
            watermark_ts=watermark_ts,
            order_by=order_by,
            standard=payload.get("standard") or None,
            start_ts=payload.get("start_ts") if payload.get("start_ts") is not None else payload.get("req_start"),
            end_ts=payload.get("end_ts") if payload.get("end_ts") is not None else payload.get("req_end"),
            top_k=int(top_k) if top_k is not None else None,
            collision_policy=collision_policy,
        )
        result = sheet.to_dict()
        if ingest_summary is not None:
            result["ingest"] = ingest_summary
        result["coordinator_epoch"] = head_epoch
        return result

    def rank_slots(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Alias for :meth:`build_slot_ranking`."""
        return self.build_slot_ranking(payload)

    def get_slot_ranking(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Alias for :meth:`build_slot_ranking`."""
        return self.build_slot_ranking(payload)

    def generate_slot_ranking(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Alias for :meth:`build_slot_ranking`."""
        return self.build_slot_ranking(payload)

    def slot_ranking_sheet(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Alias for :meth:`build_slot_ranking`."""
        return self.build_slot_ranking(payload)

    def get_ledger_chain(self) -> dict[str, Any]:
        """Return verified SHA-256 ledger entries."""
        return self.ledger.get_verified_snapshot()

    def export_ledger(self, output_path: str | Path) -> dict[str, Any]:
        """Export verified ledger JSON atomically to disk."""
        return self.ledger.export_atomic_json(output_path).to_dict()

    @classmethod
    def run_demo(cls) -> dict[str, Any]:
        """Run an isolated end-to-end demo over sample_data and return structured evidence."""
        with tempfile.TemporaryDirectory(prefix="salt_spray_demo_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            coord = cls(db_path=tmp_path / "demo_epoch.sqlite")
            sample_dir = coord.project_root / "sample_data"
            delta_payload = json.loads((sample_dir / "spray_delta_events.json").read_text(encoding="utf-8"))
            revoke_payload = json.loads((sample_dir / "nozzle_fault_revokes.json").read_text(encoding="utf-8"))
            eval_payload = json.loads((sample_dir / "spray_eval_queries.json").read_text(encoding="utf-8"))

            ingest_res = coord.ingest_events(delta_payload)
            pub_res = coord.publish_epoch(expected_epoch=1, reason="demo-delta-publish")
            search_before = coord.search_chambers(
                {"standard": "NSS", "start_ts": 1765004000, "end_ts": 1765006000, "top_k": 5}
            )
            first_revoke = revoke_payload["revocations"][0]
            first_revoke["expected_epoch"] = pub_res["new_epoch"]
            revoke_res = coord.revoke_nozzle(first_revoke)
            search_after_revoke = coord.search_chambers(
                {"standard": "NSS", "start_ts": 1765004000, "end_ts": 1765006000, "top_k": 5}
            )
            rollback_res = coord.rollback_epoch(
                expected_epoch=revoke_res["transition"]["new_epoch"],
                target_epoch=pub_res["new_epoch"],
                reason="demo-nozzle-cleared-rollback",
            )
            export_res = coord.export_ledger(tmp_path / "ledger_export.json")
            eval_res = coord.evaluate_queries(eval_payload)
            return {
                "mode": "demo",
                "ingest": ingest_res,
                "publish": pub_res,
                "search_before_revoke": search_before,
                "revoke": revoke_res,
                "search_after_revoke": search_after_revoke,
                "rollback": rollback_res,
                "ledger_export": export_res,
                "evaluation": eval_res,
            }

    @classmethod
    def run_degraded_demo(cls) -> dict[str, Any]:
        """Exercise late drops, stale epoch rejection, zero-variance Welford, and empty evals."""
        with tempfile.TemporaryDirectory(prefix="salt_spray_degraded_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            coord = cls(db_path=tmp_path / "degraded_epoch.sqlite")

            # 1. Expired watermark drop + valid late arrival within window
            ingest_res = coord.ingest_events(
                {
                    "watermark_ts": 1765005000,
                    "late_window_sec": 600,
                    "events": [
                        {
                            "event_id": "evt-expired",
                            "seq_no": 1,
                            "event_ts": 1765003000,
                            "op": "UPSERT_SLOT",
                            "chamber_id": "CAB-01-NSS",
                            "slot_id": "SLOT-MORNING",
                            "standard": "NSS",
                            "avail_start": 1765003000,
                            "avail_end": 1765010000,
                        },
                        {
                            "event_id": "evt-const-series",
                            "seq_no": 2,
                            "event_ts": 1765004600,
                            "op": "UPDATE_UNIFORMITY",
                            "chamber_id": "NSS_BAY_A_01",
                            "slot_id": "SLOT-MORNING",
                            "standard": "NSS",
                            "avail_start": 1765000000,
                            "avail_end": 1765043200,
                            "fallout_series": [1.5, 1.5, 1.5, 1.5],
                            "pressure_series": [98.0, 98.0, 98.0],
                            "temp_series": [35.0, 35.0, 35.0],
                        },
                    ],
                }
            )
            pub_res = coord.publish_epoch(expected_epoch=1, reason="degraded-const-publish")

            # 2. Stale epoch conflict check
            stale_error = ""
            try:
                coord.publish_epoch(expected_epoch=1, reason="stale-writer")
            except Exception as exc:
                stale_error = str(exc)

            # 3. High-offset Welford calibration & empty/negative eval buckets
            cal_high_offset = coord.calibrator.score_single(
                SpraySensorSeries(
                    chamber_id="CH-OFFSET-TEST",
                    slot_id="SLOT-1",
                    fallout_series=(1.5, 1.5, 1.5),
                    pressure_series=(1000000.0001, 1000000.0002, 1000000.0001),
                    temp_series=(35.0, 35.0, 35.0),
                )
            ).to_dict()
            eval_res = coord.evaluate_queries(
                {
                    "k": 3,
                    "queries": [
                        {"query_id": "Q-EMPTY-HITS", "predicted_ids": [], "relevant_ids": ["CH-NSS-01"]},
                        {"query_id": "Q-EMPTY-RELS", "predicted_ids": ["CH-NSS-01"], "relevant_ids": []},
                        {"query_id": "Q-ALL-NEG", "predicted_ids": ["CH-CASS-02"], "relevant_ids": ["CH-NSS-01"]},
                    ],
                }
            )
            return {
                "mode": "degraded",
                "ingest": ingest_res,
                "publish": pub_res,
                "stale_epoch_rejection": stale_error,
                "high_offset_zero_var_calibration": cal_high_offset,
                "eval_edge_buckets": eval_res,
            }
