"""End-to-end integration tests for coordinator, HTTP API server, and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from salt_spray_index.cli import main as cli_main
from salt_spray_index.server import create_http_server
from salt_spray_index.spray_coordinator import SprayIndexCoordinator


def _http_request(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEnd(unittest.TestCase):
    """Verify full workflow across coordinator, HTTP API routes, error codes, and CLI."""

    def test_demo_and_degraded_workflows_complete_cleanly(self) -> None:
        demo_out = SprayIndexCoordinator.run_demo()
        self.assertEqual(demo_out["mode"], "demo")
        self.assertEqual(demo_out["publish"]["new_epoch"], 2)
        self.assertEqual(demo_out["rollback"]["restored_from_epoch"], 2)
        self.assertTrue(demo_out["ledger_export"]["chain_valid"])

        before_ids = {h["chamber_id"] for h in demo_out["search_before_revoke"]["hits"]}
        after_ids = {h["chamber_id"] for h in demo_out["search_after_revoke"]["hits"]}
        self.assertIn("CH-NSS-02", before_ids)
        self.assertNotIn("CH-NSS-02", after_ids)

        deg_out = SprayIndexCoordinator.run_degraded_demo()
        self.assertEqual(deg_out["mode"], "degraded")
        self.assertIn("STALE_EPOCH_CONFLICT", deg_out["stale_epoch_rejection"])
        self.assertEqual(deg_out["eval_edge_buckets"]["empty_hit_pool_count"], 1)
        self.assertEqual(deg_out["eval_edge_buckets"]["empty_relevant_count"], 1)
        self.assertEqual(deg_out["eval_edge_buckets"]["all_negative_bucket_count"], 1)

    def test_http_api_lifecycle_and_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "http_e2e.sqlite")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                code, health = _http_request(f"{base}/healthz")
                self.assertEqual(code, 200)
                self.assertEqual(health["status"], "ok")

                code, routes = _http_request(f"{base}/routes")
                self.assertEqual(code, 200)
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/spray/ingest", paths)
                self.assertIn("/api/spray/publish", paths)
                self.assertIn("/api/spray/revoke", paths)
                self.assertIn("/api/spray/rollback", paths)
                self.assertIn("/api/spray/search", paths)
                self.assertIn("/api/epoch/state", paths)
                self.assertIn("/api/eval/metrics", paths)
                self.assertIn("/api/ledger/chain", paths)

                # Ingest + publish
                code, ingest_res = _http_request(
                    f"{base}/api/spray/ingest",
                    method="POST",
                    payload={
                        "watermark_ts": 1765003600,
                        "events": [
                            {
                                "event_id": "http-e1",
                                "seq_no": 1,
                                "event_ts": 1765003500,
                                "op": "UPSERT_SLOT",
                                "chamber_id": "CAB-01-NSS",
                                "slot_id": "SLOT-MORNING",
                                "standard": "NSS",
                                "avail_start": 1765000000,
                                "avail_end": 1765043200,
                            }
                        ],
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(ingest_res["accepted_count"], 1)

                code, pub_res = _http_request(
                    f"{base}/api/spray/publish",
                    method="POST",
                    payload={"expected_epoch": 1, "reason": "http-pub"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(pub_res["new_epoch"], 2)

                # Stale publish returns 409 conflict
                code, stale_res = _http_request(
                    f"{base}/api/spray/publish",
                    method="POST",
                    payload={"expected_epoch": 1, "reason": "stale"},
                )
                self.assertEqual(code, 409)
                self.assertEqual(stale_res["code"], "STALE_EPOCH_CONFLICT")

                # Revoke CH-NSS-01 via alias
                code, rev_res = _http_request(
                    f"{base}/api/spray/revoke",
                    method="POST",
                    payload={
                        "revoke_id": "REV-HTTP-1",
                        "chamber_id": "NSS_BAY_A_01",
                        "fault_code": "CLOGGED_NOZZLE",
                        "start_ts": 1765004000,
                        "end_ts": 1765008000,
                        "expected_epoch": 2,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(rev_res["tombstone"]["chamber_id"], "CH-NSS-01")
                self.assertEqual(rev_res["transition"]["new_epoch"], 3)

                # Search excludes CH-NSS-01 inside [4000, 6000)
                code, search_res = _http_request(
                    f"{base}/api/spray/search",
                    method="POST",
                    payload={"standard": "NSS", "start_ts": 1765004000, "end_ts": 1765006000},
                )
                self.assertEqual(code, 200)
                self.assertNotIn("CH-NSS-01", [h["chamber_id"] for h in search_res["hits"]])

                # Rollback to epoch 2 restores CH-NSS-01
                code, rb_res = _http_request(
                    f"{base}/api/spray/rollback",
                    method="POST",
                    payload={"expected_epoch": 3, "target_epoch": 2, "reason": "http-rb"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(rb_res["new_epoch"], 4)

                code, state_res = _http_request(f"{base}/api/epoch/state")
                self.assertEqual(code, 200)
                self.assertEqual(state_res["current_epoch"], 4)

                code, ledger_res = _http_request(f"{base}/api/ledger/chain")
                self.assertEqual(code, 200)
                self.assertTrue(ledger_res["verification"]["valid"])

                code, eval_res = _http_request(
                    f"{base}/api/eval/metrics",
                    method="POST",
                    payload={
                        "k": 3,
                        "queries": [
                            {"query_id": "Q1", "predicted_ids": ["CH-NSS-01"], "relevant_ids": ["CH-NSS-01"]}
                        ],
                    },
                )
                self.assertEqual(code, 200)
                self.assertAlmostEqual(eval_res["macro_recall_at_k"], 1.0, places=6)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_http_api_returns_400_json_on_invalid_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "http_bad.sqlite")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # Malformed JSON body
                req = urllib.request.Request(
                    f"{base}/api/spray/search",
                    data=b"{not-valid-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                err_body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertEqual(err_body["code"], "INVALID_JSON")

                # Inverted revocation window [end <= start]
                code, bad_rev = _http_request(
                    f"{base}/api/spray/revoke",
                    method="POST",
                    payload={
                        "revoke_id": "REV-BAD",
                        "chamber_id": "CH-NSS-01",
                        "fault_code": "CLOGGED_NOZZLE",
                        "start_ts": 5000,
                        "end_ts": 4000,
                    },
                )
                self.assertEqual(code, 400)
                self.assertEqual(bad_rev["code"], "BAD_REQUEST")

                # Missing expected_epoch on publish
                code, bad_pub = _http_request(
                    f"{base}/api/spray/publish",
                    method="POST",
                    payload={"reason": "missing-epoch"},
                )
                self.assertEqual(code, 400)
                self.assertEqual(bad_pub["code"], "BAD_REQUEST")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_cli_subcommands_execute_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = str(Path(tmp) / "cli_e2e.sqlite")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli_main(["demo"]), 0)
                self.assertEqual(cli_main(["degraded"]), 0)
                self.assertEqual(cli_main(["--db", db_file, "publish", "--expected-epoch", "1", "--reason", "cli"]), 0)
                self.assertEqual(
                    cli_main(
                        [
                            "--db",
                            db_file,
                            "revoke",
                            "--chamber",
                            "CAB-02-NSS",
                            "--start",
                            "1765003600",
                            "--end",
                            "1765007200",
                        ]
                    ),
                    0,
                )
                self.assertEqual(cli_main(["--db", db_file, "search", "--standard", "NSS"]), 0)
            self.assertIn("CH-NSS-01", buf.getvalue())
