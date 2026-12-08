"""Tests for generation-scoped alias ownership, collision arbitration, and slot ranking sheets.

Covers the task contract:
* multi-source increments -> generation-marked slot ranking sheet;
* same colloquial alias claimed by two chambers -> deterministic admission gate;
* published aliases restored to their original owner after process restart;
* rollback immediately invalidates aliases introduced by the revoked generation;
* beyond-window late events cannot change ownership or revive old slots.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from salt_spray_index.chamber_alias_ownership import (
    ADMISSION_HELD_COLLISION,
    COLLISION_CONTESTED,
    COLLISION_RESOLVED_EVIDENCE,
    COLLISION_RESOLVED_INCUMBENT,
    POLICY_ADJUDICATE,
    ChamberAliasOwnershipService,
    SlotRankingSheetBuilder,
    AliasOwnershipRegistry,
    SlotRankingSheet,
    build_slot_ranking_sheet,
    generate_slot_ranking_sheet,
)
from salt_spray_index.chamber_alias_ownership.contracts import (
    AliasOwnershipRecord,
    normalize_alias_token,
)
from salt_spray_index.cli import main as cli_main
from salt_spray_index.server import create_http_server
from salt_spray_index.spray_coordinator import SprayIndexCoordinator

WM = 1765005000
WINDOW = 900


def _slot(chamber: str, slot_id: str, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "chamber_id": chamber,
        "slot_id": slot_id,
        "standard": "NSS",
        "nacl_pct": 5.0,
        "temp_c": 35.0,
        "humidity_pct": 96.0,
        "bay_zone": "BAY_A",
        "nozzle_channel": "MANIFOLD_0",
        "avail_start": WM,
        "avail_end": WM + 3600,
        "fit_score": 0.8,
        "status": "OPEN",
    }
    base.update(overrides)
    return base


def _collision_events() -> list[dict[str, object]]:
    """Two chambers each report the same colloquial name from different sources."""
    return [
        {
            "event_id": "src-a-1",
            "seq_no": 11,
            "event_ts": WM - 200,
            "source": "source-A",
            "op": "UPSERT_SLOT",
            "chamber_id": "CH-NSS-01",
            "aliases": ["老盐雾一号"],
            "slot_id": "SLOT-A",
            "standard": "NSS",
            "avail_start": WM,
            "avail_end": WM + 3600,
        },
        {
            "event_id": "src-b-1",
            "seq_no": 7,
            "event_ts": WM - 100,
            "source": "source-B",
            "op": "UPSERT_SLOT",
            "chamber_id": "CH-NSS-02",
            "aliases": ["老盐雾一号"],
            "slot_id": "SLOT-B",
            "standard": "NSS",
            "avail_start": WM,
            "avail_end": WM + 3600,
        },
    ]


class TestNormalization(unittest.TestCase):
    def test_colloquial_tokens_normalized_consistently(self) -> None:
        self.assertEqual(normalize_alias_token("  cab-01-nss "), "CAB-01-NSS")
        self.assertEqual(normalize_alias_token("老 盐雾 一号"), "老_盐雾_一号")
        with self.assertRaises(ValueError):
            normalize_alias_token("   ")


class TestCollisionAdmission(unittest.TestCase):
    def test_safe_hold_lists_unambiguous_slots_and_holds_alias_only_slot(self) -> None:
        service = ChamberAliasOwnershipService()
        service.ingest_event_dicts(_collision_events(), watermark_ts=WM, late_window_sec=WINDOW)
        decisions = service.arbitrate()

        self.assertIn("老盐雾一号", decisions)
        decision = decisions["老盐雾一号"]
        self.assertEqual(decision.status, COLLISION_CONTESTED)
        self.assertIsNone(decision.winner_chamber_id)
        # Deterministic preferred owner via canonical prefix priority.
        self.assertEqual(decision.preferred_chamber_id, "CH-NSS-01")
        self.assertEqual([c.chamber_id for c in decision.claimants], ["CH-NSS-01", "CH-NSS-02"])

        sheet = service.build_ranking(
            [
                _slot("CH-NSS-01", "SLOT-A"),
                _slot("CH-NSS-02", "SLOT-B"),
                _slot("老盐雾一号", "SLOT-AMBIG"),
                # A slot that carries the contested name AND a unique canonical pin
                # remains safely attributable and therefore still enters the sheet.
                _slot("CH-NSS-01", "SLOT-RESCUED", aliases=["老盐雾一号"]),
            ],
            generation=2,
            watermark_ts=WM,
            generated_ts=1234,
        ).to_dict()

        self.assertEqual(sheet["generation"], 2)
        self.assertEqual(sheet["generation_label"], "GEN-2")
        self.assertEqual(sheet["listed_count"], 3)
        listed = {(r["chamber_id"], r["slot_id"]) for r in sheet["rows"]}
        self.assertIn(("CH-NSS-01", "SLOT-A"), listed)
        self.assertIn(("CH-NSS-02", "SLOT-B"), listed)
        self.assertIn(("CH-NSS-01", "SLOT-RESCUED"), listed)
        held = {h["slot_id"]: h for h in sheet["held_slots"]}
        self.assertIn("SLOT-AMBIG", held)
        self.assertEqual(held["SLOT-AMBIG"]["admission"], ADMISSION_HELD_COLLISION)
        self.assertIn("ALIAS_COLLISION_CONTESTED", held["SLOT-AMBIG"]["reason_codes"])
        self.assertEqual(held["SLOT-AMBIG"]["colliding_aliases"], ["老盐雾一号"])
        self.assertEqual(held["SLOT-AMBIG"]["preferred_chamber_id"], "CH-NSS-01")
        # Ranks are contiguous and generation-marked.
        self.assertEqual([r["rank"] for r in sheet["rows"]], [1, 2, 3])
        self.assertTrue(all(r["generation_label"] == "GEN-2" for r in sheet["rows"]))

    def test_adjudicate_policy_assigns_winner_and_lists_alias_slots(self) -> None:
        service = ChamberAliasOwnershipService(collision_policy=POLICY_ADJUDICATE)
        sheet = service.generate_ranking(
            _collision_events(),
            slots=[_slot("老盐雾一号", "SLOT-ONLY")],
            watermark_ts=WM,
            late_window_sec=WINDOW,
            generation=5,
            collision_policy=POLICY_ADJUDICATE,
            generated_ts=1,
        )
        self.assertEqual(sheet.collisions[0].status, COLLISION_RESOLVED_EVIDENCE)
        self.assertEqual(sheet.collisions[0].winner_chamber_id, "CH-NSS-01")
        self.assertEqual(sheet.listed_count, 1)
        self.assertEqual(sheet.rows[0].chamber_id, "CH-NSS-01")
        self.assertEqual(sheet.rows[0].slot_id, "SLOT-ONLY")
        self.assertEqual(sheet.rows[0].generation, 5)

    def test_published_incumbent_keeps_original_ownership_against_challenger(self) -> None:
        registry = AliasOwnershipRegistry()
        registry.restore_records(
            [
                AliasOwnershipRecord(
                    alias="老A舱",
                    owner_chamber_id="CH-NSS-01",
                    generation=1,
                    source="seed_rule",
                )
            ],
            generation=1,
        )
        registry.register_claim("老A舱", "CH-NSS-02", source="source-B", event_id="x", event_ts=WM)
        decisions = registry.arbitrate()
        self.assertEqual(decisions["老A舱"].status, COLLISION_RESOLVED_INCUMBENT)
        self.assertEqual(decisions["老A舱"].winner_chamber_id, "CH-NSS-01")
        self.assertEqual(registry.owner_of("老A舱"), "CH-NSS-01")

        builder = SlotRankingSheetBuilder(registry)
        sheet = builder.build(
            [_slot("老A舱", "SLOT-KEEP")],
            generation=1,
            watermark_ts=WM,
            auto_arbitrate=False,
        )
        self.assertEqual(sheet.listed_count, 1)
        self.assertEqual(sheet.rows[0].chamber_id, "CH-NSS-01")

    def test_conflicting_declared_rules_are_collisions(self) -> None:
        service = ChamberAliasOwnershipService()
        service.declare_rules(
            [
                {"canonical_id": "CH-NSS-01", "aliases": ["共享俗称"]},
                {"canonical_id": "CH-NSS-02", "aliases": ["共享俗称"]},
            ]
        )
        decisions = service.arbitrate()
        self.assertIn("共享俗称", decisions)
        self.assertEqual(decisions["共享俗称"].status, COLLISION_CONTESTED)

    def test_declared_rule_plus_event_alias_is_corroboration_not_collision(self) -> None:
        # Mirrors the sample delta flow: a rule introduces NSS_BAY_A_03 -> CH-NSS-03
        # and an event reports chamber_id=NSS_BAY_A_03 with the same alias.
        service = ChamberAliasOwnershipService()
        service.declare_rules(
            [{"canonical_id": "CH-NSS-03", "aliases": ["NSS_BAY_A_03", "CAB-06-NSS"]}]
        )
        service.ingest_event_dicts(
            [
                {
                    "event_id": "evt-001",
                    "seq_no": 101,
                    "event_ts": WM - 200,
                    "chamber_id": "NSS_BAY_A_03",
                    "aliases": ["CAB-06-NSS"],
                    "slot_id": "SLOT-DAY",
                    "standard": "NSS",
                },
                {
                    "event_id": "evt-005",
                    "seq_no": 95,
                    "event_ts": WM - 300,
                    "chamber_id": "LAB2-NSS-03",
                    "slot_id": "SLOT-DAY",
                    "standard": "NSS",
                },
            ],
            watermark_ts=WM,
            late_window_sec=WINDOW,
        )
        # The third rule alias LAB2-NSS-03 is also the second event's chamber token.
        service.declare_rules(
            [{"canonical_id": "CH-NSS-03", "aliases": ["LAB2-NSS-03"]}]
        )
        decisions = service.arbitrate()
        self.assertEqual(decisions, {})
        sheet = service.build_ranking(
            [_slot("NSS_BAY_A_03", "SLOT-DAY"), _slot("CAB-06-NSS", "SLOT-DAY-2")],
            generation=2,
            watermark_ts=WM,
        )
        self.assertEqual(sheet.listed_count, 2)
        self.assertTrue(all(r.chamber_id == "CH-NSS-03" for r in sheet.rows))
        self.assertEqual(service.owner_of("CAB-06-NSS"), "CH-NSS-03")

    def test_sheet_is_permutation_invariant(self) -> None:
        slots = [
            _slot("CH-NSS-01", "S1", avail_start=WM + 100),
            _slot("CH-NSS-02", "S2", avail_start=WM),
            _slot("老盐雾一号", "S3"),
        ]
        sheet_a = ChamberAliasOwnershipService().generate_ranking(
            list(reversed(_collision_events())), slots=slots, watermark_ts=WM, generation=1
        )
        sheet_b = ChamberAliasOwnershipService().generate_ranking(
            _collision_events(), slots=list(reversed(slots)), watermark_ts=WM, generation=1
        )
        self.assertEqual(
            [(r.chamber_id, r.slot_id) for r in sheet_a.rows],
            [(r.chamber_id, r.slot_id) for r in sheet_b.rows],
        )
        self.assertEqual(
            [h["slot_id"] for h in sheet_a.held_slots],
            [h["slot_id"] for h in sheet_b.held_slots],
        )


class TestRankingOrderingAndFilters(unittest.TestCase):
    def test_ordering_filters_topk_and_fit_score(self) -> None:
        service = ChamberAliasOwnershipService()
        slots = [
            _slot("CH-NSS-02", "DAY", avail_start=WM + 1000, fit_score=0.9),
            _slot("CH-NSS-01", "MORNING", avail_start=WM, fit_score=0.5),
            _slot("CH-NSS-01", "NIGHT", avail_start=WM + 2000, fit_score=0.99),
            _slot("CH-AASS-01", "A", standard="AASS", avail_start=WM, fit_score=0.7),
        ]
        sheet = service.build_ranking(slots, generation=1, order_by="avail_start").to_dict()
        self.assertEqual([(r["chamber_id"], r["slot_id"]) for r in sheet["rows"]], [
            ("CH-AASS-01", "A"),
            ("CH-NSS-01", "MORNING"),
            ("CH-NSS-02", "DAY"),
            ("CH-NSS-01", "NIGHT"),
        ])

        fit_sheet = service.build_ranking(slots, generation=1, order_by="fit_score")
        self.assertEqual(fit_sheet.rows[0].slot_id, "NIGHT")

        top2 = service.build_ranking(slots, generation=1, top_k=2).to_dict()
        self.assertEqual([r["slot_id"] for r in top2["rows"]], ["A", "MORNING"])
        self.assertEqual(top2["stats"]["truncated_by_top_k"], 2)

        nss = service.build_ranking(slots, generation=1, standard="NSS").to_dict()
        self.assertEqual({r["standard"] for r in nss["rows"]}, {"NSS"})
        self.assertEqual(len(nss["rows"]), 3)

        # Half-open [avail_start, avail_end) overlap filtering with controlled windows.
        window_slots = [
            _slot("CH-NSS-01", "EARLY", avail_start=WM, avail_end=WM + 900),
            _slot("CH-NSS-02", "MID", avail_start=WM + 900, avail_end=WM + 1400),
            _slot("CH-NSS-01", "LATE", avail_start=WM + 2000, avail_end=WM + 2400),
        ]
        gap_window = service.build_ranking(
            window_slots, generation=1, start_ts=WM + 1500, end_ts=WM + 1900
        ).to_dict()
        self.assertEqual(gap_window["rows"], [])
        self.assertEqual(len(gap_window["held_slots"]), 3)
        overlap_window = service.build_ranking(
            window_slots, generation=1, start_ts=WM + 1300, end_ts=WM + 2100
        ).to_dict()
        self.assertEqual(
            [r["slot_id"] for r in overlap_window["rows"]], ["MID", "LATE"]
        )

    def test_closed_slot_excluded(self) -> None:
        sheet = ChamberAliasOwnershipService().build_ranking(
            [_slot("CH-NSS-01", "CLOSED-ONE", status="CLOSED")], generation=1
        ).to_dict()
        self.assertEqual(sheet["listed_count"], 0)
        self.assertEqual(sheet["held_slots"][0]["admission"], "EXCLUDED_CLOSED_SLOT")


class TestLateWindowGate(unittest.TestCase):
    def test_beyond_window_event_changes_nothing_and_does_not_revive_slot(self) -> None:
        service = ChamberAliasOwnershipService()
        ancient = [
            {
                "event_id": "ancient-upsert",
                "seq_no": 1,
                "event_ts": WM - 5000,  # floor = WM - 900 -> expired
                "chamber_id": "CH-NSS-09",
                "aliases": ["迟到俗称"],
                "slot_id": "OLD-SLOT",
                "standard": "NSS",
                "avail_start": 1,
                "avail_end": 2,
            }
        ]
        result = service.ingest_event_dicts(ancient, watermark_ts=WM, late_window_sec=WINDOW)
        self.assertEqual(result.accepted_event_count, 0)
        self.assertEqual(result.claim_count, 0)
        self.assertEqual(result.quarantined[0].reason_code, "LATE_EVENT_BEYOND_WINDOW")
        self.assertIsNone(service.owner_of("迟到俗称"))

        # All-in-one pipeline: the expired event's slot must not be reduced back in.
        sheet = service.generate_ranking(
            ancient,
            watermark_ts=WM,
            late_window_sec=WINDOW,
            generation=3,
            generated_ts=1,
        ).to_dict()
        self.assertEqual(sheet["rows"], [])
        self.assertEqual(sheet["ownership"], {})
        self.assertEqual(sheet["quarantined"][0]["event_id"], "ancient-upsert")

    def test_within_window_late_event_is_accepted(self) -> None:
        service = ChamberAliasOwnershipService()
        late_but_within = [
            {
                "event_id": "late-ok",
                "seq_no": 1,
                "event_ts": WM - 800,  # >= WM-900 floor
                "chamber_id": "CH-NSS-01",
                "aliases": ["晚到俗称"],
                "slot_id": "LATE",
                "standard": "NSS",
                "avail_start": WM - 800,
                "avail_end": WM + 3600,
            }
        ]
        result = service.ingest_event_dicts(late_but_within, watermark_ts=WM, late_window_sec=WINDOW)
        self.assertEqual(result.accepted_event_count, 1)
        self.assertEqual(result.late_within_window_count, 1)
        sheet = service.generate_ranking(
            late_but_within, watermark_ts=WM, late_window_sec=WINDOW, generation=1
        )
        self.assertEqual(len(sheet.rows), 1)
        self.assertEqual(sheet.rows[0].chamber_id, "CH-NSS-01")
        self.assertEqual(service.owner_of("晚到俗称"), "CH-NSS-01")


class TestPersistenceRestartAndRollback(unittest.TestCase):
    def test_published_ownership_restored_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "alias_owner.sqlite")
            first = ChamberAliasOwnershipService(db_path=db)
            first.declare_rules(
                [
                    {"canonical_id": "CH-NSS-01", "aliases": ["CAB-01-NSS", "老A舱"]},
                    {"canonical_id": "CH-NSS-02", "aliases": ["CAB-02-NSS"]},
                ]
            )
            pub = first.commit_publish(1)
            self.assertEqual(pub.record_count, 5)
            self.assertEqual(first.owner_of("老A舱"), "CH-NSS-01")

            # Simulate service interruption + restart: brand new registry on same DB.
            restarted = ChamberAliasOwnershipService(db_path=db)
            self.assertEqual(restarted.active_generation, 1)
            self.assertEqual(restarted.owner_of("老A舱"), "CH-NSS-01")
            self.assertEqual(restarted.owner_of("CAB-02-NSS"), "CH-NSS-02")
            sheet = restarted.build_ranking(
                [_slot("老A舱", "S1"), _slot("CAB-02-NSS", "S2")], generation=1
            )
            # Same avail_start -> deterministic chamber_id tie-break.
            self.assertEqual([r.chamber_id for r in sheet.rows], ["CH-NSS-01", "CH-NSS-02"])

    def test_rollback_invalidates_aliases_added_by_revoked_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "alias_rollback.sqlite")
            registry = ChamberAliasOwnershipService(db_path=db)
            registry.declare_rules([{"canonical_id": "CH-NSS-01", "aliases": ["GEN1-ALIAS"]}])
            registry.commit_publish(1)

            registry.declare_rules([{"canonical_id": "CH-NSS-02", "aliases": ["GEN2-NEW-ALIAS"]}])
            registry.commit_publish(2)
            self.assertEqual(registry.owner_of("GEN2-NEW-ALIAS"), "CH-NSS-02")

            rb = registry.rollback_to(1, new_generation=3)
            self.assertEqual(rb.target_generation, 1)
            self.assertEqual(rb.active_generation, 3)
            self.assertIn("GEN2-NEW-ALIAS", rb.invalidated_aliases)
            self.assertIsNone(registry.owner_of("GEN2-NEW-ALIAS"))
            self.assertEqual(registry.owner_of("GEN1-ALIAS"), "CH-NSS-01")

            # Recovery after another restart still sees the rolled-back ownership.
            restarted = ChamberAliasOwnershipService(db_path=db)
            self.assertEqual(restarted.active_generation, 3)
            self.assertIsNone(restarted.owner_of("GEN2-NEW-ALIAS"))
            self.assertEqual(restarted.owner_of("GEN1-ALIAS"), "CH-NSS-01")

    def test_rollback_without_new_generation_restores_target_map(self) -> None:
        registry = AliasOwnershipRegistry()
        registry.restore_records(
            [AliasOwnershipRecord("A1", "CH-1", generation=1)], generation=1
        )
        registry._snapshots[2] = {  # noqa: SLF001
            "A2": AliasOwnershipRecord("A2", "CH-2", generation=2)
        }
        registry.restore_records(
            [AliasOwnershipRecord("A2", "CH-2", generation=2)], generation=2
        )
        rb = registry.rollback_to(1)
        self.assertEqual(rb.active_generation, 1)
        self.assertIsNone(registry.owner_of("A2"))
        self.assertEqual(registry.owner_of("A1"), "CH-1")


class TestCoordinatorEndToEnd(unittest.TestCase):
    def _http_get(self, url: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_coordinator_collision_ranking_and_restart_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "coord_alias.sqlite")

            # ---- Generation 1 bootstrap already carries seed alias ownership ----
            coord = SprayIndexCoordinator(db_path=db_path)
            state = coord.get_alias_ownership_state()
            self.assertEqual(state["active_generation"], 1)
            self.assertEqual(coord.alias_ownership.owner_of("CAB-01-NSS"), "CH-NSS-01")

            # Self-contained collision ranking request against current generation.
            ranking = coord.build_slot_ranking(
                {
                    "watermark_ts": WM,
                    "late_window_sec": WINDOW,
                    "events": _collision_events(),
                    "slots": [
                        _slot("CH-NSS-01", "SLOT-A"),
                        _slot("CH-NSS-02", "SLOT-B"),
                        _slot("老盐雾一号", "SLOT-AMBIG"),
                    ],
                }
            )
            self.assertEqual(ranking["generation"], 1)  # active published epoch
            self.assertEqual(ranking["listed_count"], 2)
            self.assertEqual([r["slot_id"] for r in ranking["rows"]], ["SLOT-A", "SLOT-B"])
            self.assertEqual(ranking["held_slots"][0]["slot_id"], "SLOT-AMBIG")
            self.assertEqual(ranking["collisions"][0]["alias"], "老盐雾一号")

            # ---- Ingest + publish a new generation with a brand-new alias ----
            ingest = coord.ingest_events(
                {
                    "watermark_ts": WM,
                    "late_window_sec": WINDOW,
                    "alias_rules": [
                        {"canonical_id": "CH-NSS-03", "aliases": ["NSS_BAY_A_03", "CAB-06-NSS"]}
                    ],
                    "events": [
                        {
                            "event_id": "new-gen-evt",
                            "seq_no": 1,
                            "event_ts": WM - 300,
                            "chamber_id": "NSS_BAY_A_03",
                            "slot_id": "SLOT-DAY",
                            "standard": "NSS",
                            "avail_start": WM,
                            "avail_end": WM + 3600,
                        }
                    ],
                }
            )
            self.assertEqual(ingest["accepted_count"], 1)
            pub = coord.publish_epoch(expected_epoch=1, reason="alias-gen2")
            self.assertEqual(pub["new_epoch"], 2)
            self.assertEqual(coord.alias_ownership.owner_of("CAB-06-NSS"), "CH-NSS-03")

            # ---- Service interruption + restart: ownership restored from WAL ----
            restarted = SprayIndexCoordinator(db_path=db_path)
            self.assertEqual(restarted.get_alias_ownership_state()["active_generation"], 2)
            self.assertEqual(restarted.alias_ownership.owner_of("CAB-06-NSS"), "CH-NSS-03")
            self.assertEqual(restarted.alias_ownership.owner_of("CAB-01-NSS"), "CH-NSS-01")
            sheet = restarted.build_slot_ranking({})
            self.assertEqual(sheet["generation"], 2)
            self.assertTrue(any(r["chamber_id"] == "CH-NSS-03" for r in sheet["rows"]))

            # ---- Roll back to epoch 1: gen-2 alias immediately invalid ----
            rb = restarted.rollback_epoch(expected_epoch=2, target_epoch=1, reason="revoke-gen2")
            self.assertEqual(rb["new_epoch"], 3)
            self.assertIsNone(restarted.alias_ownership.owner_of("CAB-06-NSS"))
            self.assertEqual(restarted.alias_ownership.owner_of("CAB-01-NSS"), "CH-NSS-01")
            rolled_sheet = restarted.build_slot_ranking({})
            self.assertEqual(rolled_sheet["generation"], 3)
            self.assertFalse(any(r["chamber_id"] == "CH-NSS-03" for r in rolled_sheet["rows"]))

    def test_beyond_window_event_via_coordinator_cannot_change_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            coord = SprayIndexCoordinator(db_path=str(Path(tmp) / "late.sqlite"))
            ranking = coord.build_slot_ranking(
                {
                    "watermark_ts": WM,
                    "late_window_sec": WINDOW,
                    "events": [
                        {
                            "event_id": "too-late",
                            "seq_no": 1,
                            "event_ts": WM - 10_000,
                            "chamber_id": "CH-NSS-99",
                            "aliases": ["过期俗称"],
                            "slot_id": "GHOST",
                            "standard": "NSS",
                            "avail_start": 1,
                            "avail_end": 2,
                        }
                    ],
                    "slots": [_slot("CH-NSS-01", "KEEP")],
                }
            )
            self.assertEqual(ranking["listed_count"], 1)
            self.assertEqual(ranking["rows"][0]["slot_id"], "KEEP")
            self.assertTrue(
                any(q["reason_code"] == "LATE_EVENT_BEYOND_WINDOW" for q in ranking["quarantined"])
            )
            self.assertNotIn("过期俗称", ranking["ownership"])

    def test_http_ranking_and_ownership_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "http_alias.sqlite")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                code, routes = self._http_get(f"{base}/routes")
                self.assertEqual(code, 200)
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/spray/ranking", paths)
                self.assertIn("/api/alias/ownership", paths)

                code, ownership = self._http_get(f"{base}/api/alias/ownership")
                self.assertEqual(code, 200)
                self.assertEqual(ownership["active_generation"], 1)
                self.assertEqual(ownership["ownership_count"], len(ownership["ownership"]))

                payload = {
                    "watermark_ts": WM,
                    "late_window_sec": WINDOW,
                    "events": _collision_events(),
                    "slots": [
                        _slot("CH-NSS-01", "SLOT-A"),
                        _slot("CH-NSS-02", "SLOT-B"),
                        _slot("老盐雾一号", "SLOT-AMBIG"),
                    ],
                }
                req = urllib.request.Request(
                    f"{base}/api/spray/ranking",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    ranking = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ranking["listed_count"], 2)
                self.assertEqual(ranking["held_slots"][0]["slot_id"], "SLOT-AMBIG")

                code, get_sheet = self._http_get(f"{base}/api/spray/ranking?standard=NSS&top_k=3")
                self.assertEqual(code, 200)
                self.assertIn("rows", get_sheet)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_cli_ranking_and_alias_ownership_commands(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            db_file = str(Path(tmp) / "cli_alias.sqlite")
            events_file = Path(tmp) / "ranking_case.json"
            events_file.write_text(
                json.dumps(
                    {
                        "watermark_ts": WM,
                        "late_window_sec": WINDOW,
                        "events": _collision_events(),
                        "slots": [
                            _slot("CH-NSS-01", "SLOT-A"),
                            _slot("CH-NSS-02", "SLOT-B"),
                            _slot("老盐雾一号", "SLOT-AMBIG"),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--db",
                        db_file,
                        "ranking",
                        "--events-file",
                        str(events_file),
                        "--collision-policy",
                        "safe_hold",
                    ]
                )
            self.assertEqual(rc, 0)
            output = buf.getvalue()
            self.assertIn("GEN-1", output)
            self.assertIn("SLOT-AMBIG", output)
            self.assertIn("ALIAS_COLLISION_CONTESTED", output)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["--db", db_file, "alias-ownership"])
            self.assertEqual(rc2, 0)
            self.assertIn("active_generation", buf2.getvalue())


class TestFunctionalEntryPoint(unittest.TestCase):
    def test_build_and_alias_helpers(self) -> None:
        slots = [
            _slot("CH-NSS-01", "A"),
            _slot("CH-NSS-02", "B"),
            _slot("共享俗称", "X"),
        ]
        sheet = build_slot_ranking_sheet(
            slots,
            events=[
                {"event_id": "a", "seq_no": 1, "event_ts": WM - 200, "chamber_id": "CH-NSS-01",
                 "aliases": ["共享俗称"], "slot_id": "A"},
                {"event_id": "b", "seq_no": 2, "event_ts": WM - 100, "chamber_id": "CH-NSS-02",
                 "aliases": ["共享俗称"], "slot_id": "B"},
            ],
            watermark_ts=WM,
            generation=7,
        )
        self.assertEqual(sheet.generation, 7)
        self.assertEqual(sheet.listed_count, 2)
        self.assertEqual(sheet.held_slots[0]["slot_id"], "X")
        self.assertIs(generate_slot_ranking_sheet, build_slot_ranking_sheet)


if __name__ == "__main__":
    unittest.main()
