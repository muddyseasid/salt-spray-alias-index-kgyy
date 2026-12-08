"""Top-level coordinator wiring all eight salt spray indexing and rollback modules."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .chamber_epoch_vault.contracts import EpochPublishRequest, EpochRollbackRequest
from .chamber_epoch_vault.service import ChamberEpochVaultService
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
        }
        if payload.get("auto_publish"):
            expected_epoch = int(payload.get("expected_epoch") or self.wal.get_active_head()["current_epoch"])
            reason = str(payload.get("reason", "ingest-auto-publish"))
            result["publish"] = self.publish_epoch(expected_epoch=expected_epoch, reason=reason)
        return result

    def publish_epoch(self, expected_epoch: int, reason: str = "manual-publish") -> dict[str, Any]:
        """Publish staged chamber slots and active tombstones under optimistic epoch lock."""
        req = EpochPublishRequest(expected_epoch=int(expected_epoch), reason=reason)
        _, alias_map = self.delta_stream._dsu.export_groups()  # noqa: SLF001
        res = self.epoch_vault.publish_epoch(
            request=req,
            slots=self._staged_slots,
            tombstones=self.revoker.export_dicts(),
            alias_map=alias_map,
            watermark_ts=self._watermark_ts,
        )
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
            )
        except Exception:
            self.revoker.load_tombstones(previous_tombs)
            raise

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
