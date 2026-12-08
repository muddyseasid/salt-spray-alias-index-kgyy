"""Pure standard-library ThreadingHTTPServer API for salt_spray_index."""

from __future__ import annotations

import argparse
import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .chamber_epoch_vault.contracts import EpochVaultError
from .chamber_alias_ownership.contracts import AliasOwnershipError
from .chamber_wal_store import EpochNotFoundError, StaleEpochError
from .chamber_window_search.contracts import ChamberSearchError
from .corrosion_slot_bitmap.contracts import BitmapCacheError
from .fog_delta_stream.contracts import FogDeltaError
from .nozzle_fault_revoker.contracts import NozzleFaultError
from .salt_publish_ledger.contracts import LedgerCacheError
from .spray_coordinator import SprayIndexCoordinator
from .spray_fit_calibrator.contracts import CalibratorError
from .spray_search_eval.contracts import SprayEvalError

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL epoch health check"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "GET", "path": "/api/epoch/state", "summary": "Active epoch metadata and downstream cache status"},
    {"method": "GET", "path": "/api/ledger/chain", "summary": "Verified SHA-256 hash-chain audit ledger"},
    {"method": "POST", "path": "/api/spray/ingest", "summary": "Ingest incremental chamber slot delta events"},
    {"method": "POST", "path": "/api/spray/publish", "summary": "Publish new chamber index epoch with optimistic lock"},
    {"method": "POST", "path": "/api/spray/revoke", "summary": "Register half-open nozzle fault revocation tombstone"},
    {"method": "POST", "path": "/api/spray/rollback", "summary": "Roll back active chamber snapshot to historical epoch"},
    {"method": "POST", "path": "/api/spray/search", "summary": "Multi-channel RRF chamber search with fault filtering"},
    {"method": "POST", "path": "/api/spray/ranking", "summary": "Generation-marked slot ranking sheet with alias collision admission"},
    {"method": "GET", "path": "/api/spray/ranking", "summary": "Generation-marked slot ranking sheet (query filters)"},
    {"method": "GET", "path": "/api/alias/ownership", "summary": "Current generation alias ownership and collision verdicts"},
    {"method": "POST", "path": "/api/alias/ranking", "summary": "Alias-owned slot ranking sheet (route alias)"},
    {"method": "POST", "path": "/api/spray/alias-ranking", "summary": "Slot ranking sheet (route alias)"},
    {"method": "GET", "path": "/api/spray/alias-ownership", "summary": "Alias ownership state (route alias)"},
    {"method": "POST", "path": "/api/eval/metrics", "summary": "Offline retrieval evaluation metrics"},
)

RANKING_PATHS = frozenset({"/api/spray/ranking", "/api/alias/ranking", "/api/spray/alias-ranking"})
OWNERSHIP_PATHS = frozenset({"/api/alias/ownership", "/api/spray/alias-ownership"})


class SprayApiApplication:
    """Thread-safe HTTP request dispatcher wrapping SprayIndexCoordinator."""

    def __init__(self, coordinator: SprayIndexCoordinator) -> None:
        self.coordinator = coordinator
        self._lock = threading.RLock()

    def handle_get(self, path: str) -> tuple[int, dict[str, Any]]:
        """Dispatch GET routes and return (status_code, json_payload)."""
        parsed = urlparse(path)
        clean_path = parsed.path
        query = parse_qs(parsed.query)

        def _query_int(name: str) -> int | None:
            raw = query.get(name, [None])[0]
            try:
                return int(raw) if raw is not None and str(raw).strip() else None
            except (TypeError, ValueError):
                return None

        with self._lock:
            if clean_path == "/healthz":
                state = self.coordinator.get_epoch_state()
                return HTTPStatus.OK, {
                    "status": "ok",
                    "service": "salt_spray_index",
                    "current_epoch": state["current_epoch"],
                    "config_hash": state["config_hash"],
                }
            if clean_path == "/routes":
                state = self.coordinator.get_epoch_state()
                return HTTPStatus.OK, {
                    "service": "salt_spray_index",
                    "current_epoch": state["current_epoch"],
                    "routes": list(REGISTERED_ROUTES),
                }
            if clean_path == "/api/epoch/state":
                return HTTPStatus.OK, self.coordinator.get_epoch_state()
            if clean_path == "/api/ledger/chain":
                return HTTPStatus.OK, self.coordinator.get_ledger_chain()
            if clean_path in OWNERSHIP_PATHS:
                return HTTPStatus.OK, self.coordinator.get_alias_ownership_state()
            if clean_path in RANKING_PATHS or clean_path == "/api/spray/ranking":
                payload: dict[str, Any] = {}
                for key in ("standard", "order_by", "collision_policy"):
                    value = query.get(key, [None])[0]
                    if value:
                        payload[key] = value
                for key in ("start_ts", "end_ts", "top_k", "generation"):
                    value = _query_int(key)
                    if value is not None:
                        payload[key] = value
                return HTTPStatus.OK, self.coordinator.build_slot_ranking(payload)
        return HTTPStatus.NOT_FOUND, {"error": f"ROUTE_NOT_FOUND: GET {clean_path}"}

    def handle_post(self, path: str, body_bytes: bytes) -> tuple[int, dict[str, Any]]:
        """Parse JSON body, dispatch POST route, and map domain errors to 400/404/409."""
        clean_path = urlparse(path).path
        known_posts = {
            "/api/spray/ingest",
            "/api/spray/publish",
            "/api/spray/revoke",
            "/api/spray/rollback",
            "/api/spray/search",
            *RANKING_PATHS,
            "/api/eval/metrics",
        }
        if clean_path not in known_posts:
            return HTTPStatus.NOT_FOUND, {"error": f"ROUTE_NOT_FOUND: POST {clean_path}"}

        try:
            raw_text = body_bytes.decode("utf-8") if body_bytes else ""
            if not raw_text.strip():
                return HTTPStatus.BAD_REQUEST, {"error": "EMPTY_REQUEST_BODY", "code": "INVALID_JSON"}
            payload = json.loads(raw_text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": f"INVALID_JSON: {exc}", "code": "INVALID_JSON"}

        if not isinstance(payload, dict):
            return HTTPStatus.BAD_REQUEST, {"error": "JSON_OBJECT_REQUIRED", "code": "INVALID_PAYLOAD"}

        try:
            with self._lock:
                if clean_path == "/api/spray/ingest":
                    return HTTPStatus.OK, self.coordinator.ingest_events(payload)
                if clean_path == "/api/spray/publish":
                    if "expected_epoch" not in payload:
                        raise ValueError("MISSING_EXPECTED_EPOCH: expected_epoch is required")
                    expected = int(payload["expected_epoch"])
                    reason = str(payload.get("reason", "api-publish"))
                    return HTTPStatus.OK, self.coordinator.publish_epoch(expected_epoch=expected, reason=reason)
                if clean_path == "/api/spray/revoke":
                    return HTTPStatus.OK, self.coordinator.revoke_nozzle(payload)
                if clean_path == "/api/spray/rollback":
                    if "expected_epoch" not in payload or "target_epoch" not in payload:
                        raise ValueError("MISSING_ROLLBACK_EPOCHS: expected_epoch and target_epoch are required")
                    expected = int(payload["expected_epoch"])
                    target = int(payload["target_epoch"])
                    reason = str(payload.get("reason", "api-rollback"))
                    return HTTPStatus.OK, self.coordinator.rollback_epoch(
                        expected_epoch=expected,
                        target_epoch=target,
                        reason=reason,
                    )
                if clean_path == "/api/spray/search":
                    return HTTPStatus.OK, self.coordinator.search_chambers(payload)
                if clean_path in RANKING_PATHS:
                    return HTTPStatus.OK, self.coordinator.build_slot_ranking(payload)
                if clean_path == "/api/eval/metrics":
                    return HTTPStatus.OK, self.coordinator.evaluate_queries(payload)
        except StaleEpochError as exc:
            return HTTPStatus.CONFLICT, {
                "error": str(exc),
                "code": "STALE_EPOCH_CONFLICT",
                "expected_epoch": exc.expected_epoch,
                "current_epoch": exc.current_epoch,
            }
        except EpochNotFoundError as exc:
            return HTTPStatus.NOT_FOUND, {"error": str(exc), "code": "EPOCH_NOT_FOUND"}
        except (
            FogDeltaError,
            BitmapCacheError,
            NozzleFaultError,
            ChamberSearchError,
            CalibratorError,
            EpochVaultError,
            LedgerCacheError,
            SprayEvalError,
            AliasOwnershipError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": "BAD_REQUEST"}

        return HTTPStatus.NOT_FOUND, {"error": f"ROUTE_NOT_FOUND: POST {clean_path}"}


def make_handler_class(app: SprayApiApplication) -> type[BaseHTTPRequestHandler]:
    """Bind a SprayApiApplication instance to a BaseHTTPRequestHandler subclass."""

    class SprayRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status, payload = app.handle_get(self.path)
            self._send_json(status, payload)

        def do_POST(self) -> None:
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_CONTENT_LENGTH", "code": "BAD_REQUEST"})
                return
            if content_len < 0 or content_len > 4 * 1024 * 1024:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "CONTENT_LENGTH_OUT_OF_RANGE", "code": "BAD_REQUEST"})
                return
            body = self.rfile.read(content_len) if content_len > 0 else b""
            status, payload = app.handle_post(self.path, body)
            self._send_json(status, payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return SprayRequestHandler


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | None = None,
) -> tuple[ThreadingHTTPServer, SprayApiApplication]:
    """Instantiate coordinator, handler, and ThreadingHTTPServer."""
    coord = SprayIndexCoordinator(db_path=db_path)
    app = SprayApiApplication(coord)
    server = ThreadingHTTPServer((host, int(port)), make_handler_class(app))
    return server, app


def main() -> int:
    """Launch the HTTP API server from CLI arguments or environment variables."""
    parser = argparse.ArgumentParser(description="Salt spray index HTTP server")
    parser.add_argument("--host", default=os.environ.get("SPRAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SPRAY_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("SPRAY_DB_PATH"))
    args = parser.parse_args()

    server, _ = create_http_server(host=args.host, port=args.port, db_path=args.db)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
