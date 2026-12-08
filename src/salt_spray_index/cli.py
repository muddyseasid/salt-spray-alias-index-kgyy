"""Command-line interface for salt spray chamber incremental indexing and rollback."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .chamber_wal_store import EpochNotFoundError, StaleEpochError
from .spray_coordinator import SprayIndexCoordinator


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser with demo, degraded, publish, revoke, and search commands."""
    parser = argparse.ArgumentParser(
        prog="salt_spray_index.cli",
        description="Salt spray corrosion chamber scheduling index CLI",
    )
    parser.add_argument("--db", help="Optional SQLite WAL database file path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full sample_data end-to-end indexing and rollback demo")
    sub.add_parser("degraded", help="Run dirty-input and edge-case degradation suite")

    pub_p = sub.add_parser("publish", help="Publish current staged snapshot as a new epoch")
    pub_p.add_argument("--expected-epoch", type=int, required=True, help="Optimistic lock epoch")
    pub_p.add_argument("--reason", default="cli-publish", help="Audit reason")

    rev_p = sub.add_parser("revoke", help="Register a nozzle fault half-open [start, end) revocation")
    rev_p.add_argument("--revoke-id", default="REV-CLI-001", help="Unique revocation ID")
    rev_p.add_argument("--chamber", required=True, help="Chamber ID or alias")
    rev_p.add_argument("--fault", default="CLOGGED_NOZZLE", help="Fault code")
    rev_p.add_argument("--start", type=int, required=True, help="Inclusive start timestamp")
    rev_p.add_argument("--end", type=int, required=True, help="Exclusive end timestamp")
    rev_p.add_argument("--expected-epoch", type=int, help="Optimistic lock epoch")
    rev_p.add_argument("--notes", default="", help="Optional maintenance note")

    sch_p = sub.add_parser("search", help="Search available chambers across RRF channels")
    sch_p.add_argument("--standard", default="NSS", help="NSS, AASS, or CASS")
    sch_p.add_argument("--start", type=int, default=1765004000, help="Requested window start")
    sch_p.add_argument("--end", type=int, default=1765006000, help="Requested window end")
    sch_p.add_argument("--top-k", type=int, default=5, help="Maximum ranked hits")
    sch_p.add_argument("--preferred-bay", default="", help="Preferred bay zone")

    rb_p = sub.add_parser("rollback", help="Roll back active state to a historical epoch")
    rb_p.add_argument("--expected-epoch", type=int, required=True, help="Current active epoch")
    rb_p.add_argument("--target-epoch", type=int, required=True, help="Historical target epoch")
    rb_p.add_argument("--reason", default="cli-rollback", help="Rollback reason")

    rk_p = sub.add_parser(
        "ranking",
        aliases=["slot-ranking", "rank-sheet", "ranking-sheet"],
        help="Generate the generation-marked slot ranking sheet",
    )
    rk_p.add_argument("--standard", default="", help="Optional NSS/AASS/CASS filter")
    rk_p.add_argument("--start", type=int, default=None, help="Query window start (inclusive)")
    rk_p.add_argument("--end", type=int, default=None, help="Query window end (exclusive)")
    rk_p.add_argument("--top-k", type=int, default=None, help="Maximum ranked rows")
    rk_p.add_argument("--order-by", default="avail_start", choices=["avail_start", "chamber_slot", "fit_score"], help="Ranking order")
    rk_p.add_argument("--collision-policy", default="safe_hold", choices=["safe_hold", "adjudicate"], help="Alias collision policy")
    rk_p.add_argument("--events-file", default="", help="Optional JSON file with incremental events/rules/slots")

    sub.add_parser(
        "alias-ownership",
        aliases=["alias-state", "ownership"],
        help="Print current generation alias ownership and collisions",
    )
    sub.add_parser("state", help="Print active epoch state and downstream cache diagnostics")
    sub.add_parser("ledger", help="Verify and print SHA-256 audit ledger chain")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CLI command and emit JSON output to stdout/stderr."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    # Normalize subcommand aliases to the canonical dispatch names.
    args.command = {
        "slot-ranking": "ranking",
        "rank-sheet": "ranking",
        "ranking-sheet": "ranking",
        "alias-state": "alias-ownership",
        "ownership": "alias-ownership",
    }.get(args.command, args.command)

    try:
        if args.command == "demo":
            result = SprayIndexCoordinator.run_demo()
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "degraded":
            result = SprayIndexCoordinator.run_degraded_demo()
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0

        coord = SprayIndexCoordinator(db_path=args.db)
        if args.command == "publish":
            res = coord.publish_epoch(expected_epoch=args.expected_epoch, reason=args.reason)
        elif args.command == "revoke":
            payload: dict[str, object] = {
                "revoke_id": args.revoke_id,
                "chamber_id": args.chamber,
                "fault_code": args.fault,
                "start_ts": args.start,
                "end_ts": args.end,
                "notes": args.notes,
            }
            if args.expected_epoch is not None:
                payload["expected_epoch"] = args.expected_epoch
            res = coord.revoke_nozzle(payload)
        elif args.command == "search":
            res = coord.search_chambers(
                {
                    "standard": args.standard,
                    "start_ts": args.start,
                    "end_ts": args.end,
                    "top_k": args.top_k,
                    "preferred_bay": args.preferred_bay or None,
                }
            )
        elif args.command == "rollback":
            res = coord.rollback_epoch(
                expected_epoch=args.expected_epoch,
                target_epoch=args.target_epoch,
                reason=args.reason,
            )
        elif args.command == "ranking":
            payload: dict[str, object] = {
                "order_by": args.order_by,
                "collision_policy": args.collision_policy,
            }
            if args.standard:
                payload["standard"] = args.standard
            if args.start is not None:
                payload["start_ts"] = args.start
            if args.end is not None:
                payload["end_ts"] = args.end
            if args.top_k is not None:
                payload["top_k"] = args.top_k
            if args.events_file:
                file_payload = json.loads(Path(args.events_file).read_text(encoding="utf-8"))
                if isinstance(file_payload, dict):
                    for key in ("events", "alias_rules", "rules", "slots", "watermark_ts", "late_window_sec"):
                        if key in file_payload:
                            payload[key] = file_payload[key]
            res = coord.build_slot_ranking(payload)
        elif args.command == "alias-ownership":
            res = coord.get_alias_ownership_state()
        elif args.command == "state":
            res = coord.get_epoch_state()
        elif args.command == "ledger":
            res = coord.get_ledger_chain()
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except (StaleEpochError, EpochNotFoundError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
