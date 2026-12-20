"""CLI subcommands for standalone monitoring, saved searches, notifications, and digests."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from career_scout.monitor import MonitoringWorker
from career_scout.notifications import NotificationEngine
from career_scout.sqlite_store import SqliteStore, get_sqlite_store
from career_scout.store import resolve_cache_root


def _get_store() -> SqliteStore:
    return get_sqlite_store(resolve_cache_root())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="career-scout-mcp",
        description="Local-first job discovery MCP server and monitoring CLI.",
    )
    sub = parser.add_subparsers(dest="command")

    # monitor
    mon = sub.add_parser(
        "monitor", help="Run or inspect the background monitoring worker"
    )
    mon_sub = mon.add_subparsers(dest="monitor_cmd", required=True)
    mon_sub.add_parser("run-once", help="Run all due saved searches once and exit")
    mon_start = mon_sub.add_parser("start", help="Run continuous monitoring worker")
    mon_start.add_argument(
        "--interval", type=float, default=60.0, help="Poll interval seconds"
    )
    mon_start.add_argument(
        "--concurrency", type=int, default=2, help="Max concurrent searches"
    )
    mon_sub.add_parser("status", help="Show saved searches and recent monitoring runs")

    # searches
    srch = sub.add_parser("searches", help="Manage persistent saved searches")
    srch_sub = srch.add_subparsers(dest="searches_cmd", required=True)
    srch_sub.add_parser("list", help="List saved searches")
    srch_add = srch_sub.add_parser("add", help="Create or update a saved search")
    srch_add.add_argument("--name", required=True)
    srch_add.add_argument("--query", required=True)
    srch_add.add_argument("--location", default=None)
    srch_add.add_argument("--profile", default="default")
    srch_add.add_argument("--interval", type=int, default=360, help="Minutes (>= 15)")
    srch_add.add_argument("--min-score", type=float, default=0.0)
    for act in ("pause", "resume", "delete"):
        p = srch_sub.add_parser(act, help=f"{act.title()} a saved search")
        p.add_argument("name")

    # notifications
    notif = sub.add_parser(
        "notifications", help="Inspect and manage local notifications"
    )
    notif_sub = notif.add_subparsers(dest="notif_cmd", required=True)
    n_list = notif_sub.add_parser("list", help="List notifications")
    n_list.add_argument(
        "--status",
        default=None,
        choices=["unread", "read", "acknowledged", "dismissed"],
    )
    n_list.add_argument("--limit", type=int, default=20)
    for act in ("read", "ack", "dismiss"):
        p = notif_sub.add_parser(act, help=f"Mark notification {act}")
        p.add_argument("notification_id")

    # digest
    dig = sub.add_parser("digest", help="Generate a daily or weekly digest")
    dig.add_argument("--period", default="daily", choices=["daily", "weekly"])

    # intelligence
    intel = sub.add_parser(
        "intelligence",
        help="Local market, career, company, and historical intelligence",
    )
    intel_sub = intel.add_subparsers(dest="intel_cmd", required=True)
    for cname in ("market", "career", "companies"):
        p = intel_sub.add_parser(
            cname, help=f"Run {cname} intelligence over local cache"
        )
        p.add_argument("--role", default=None)
        p.add_argument("--location", default=None)
        p.add_argument("--country", default=None)
        if cname == "career":
            p.add_argument("--profile", default="default")
        if cname == "market":
            p.add_argument("--export", default=None)
            p.add_argument("--format", default="markdown", choices=["markdown", "csv"])
    snap_p = intel_sub.add_parser(
        "snapshot", help="Create an idempotent historical snapshot"
    )
    snap_p.add_argument("--period", default="daily", choices=["daily", "weekly"])
    tr_p = intel_sub.add_parser("trends", help="Analyze historical snapshot trends")
    tr_p.add_argument("--period", default="daily", choices=["daily", "weekly"])

    semantic = sub.add_parser(
        "semantic", help="Manage and query local semantic retrieval"
    )
    semantic_sub = semantic.add_subparsers(dest="semantic_cmd", required=True)
    for action in ("prepare", "status", "index-status", "remove"):
        semantic_sub.add_parser(action)
    for action in ("build", "refresh"):
        command = semantic_sub.add_parser(action)
        command.add_argument("--max-batches", type=int, default=100)
    for action in ("search", "similar"):
        command = semantic_sub.add_parser(action)
        command.add_argument("query" if action == "search" else "job_url")
        command.add_argument(
            "--mode", choices=["lexical", "semantic", "hybrid"], default="hybrid"
        )
        command.add_argument("--limit", type=int, default=20)
        command.add_argument("--location")
        command.add_argument("--remote-only", action="store_true")
        command.add_argument(
            "--employment-type",
            choices=["internship", "full-time", "part-time", "contract"],
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    if args.command == "semantic":
        result = _semantic_cli(args)
        print(json.dumps(result, indent=2))
        return 0 if result["success"] else 1

    store = _get_store()
    result: Any = {}
    if args.command == "monitor":
        if args.monitor_cmd == "run-once":
            worker = MonitoringWorker(store)
            result = asyncio.run(worker.run_due_once())
        elif args.monitor_cmd == "start":
            worker = MonitoringWorker(
                store,
                poll_interval_seconds=args.interval,
                max_concurrency=args.concurrency,
            )
            asyncio.run(worker.run_forever())
            result = {"status": "stopped"}
        elif args.monitor_cmd == "status":
            result = {
                "saved_searches": store.list_saved_searches(),
                "recent_runs": store.list_monitoring_runs(limit=20),
            }
    elif args.command == "searches":
        if args.searches_cmd == "list":
            result = {"saved_searches": store.list_saved_searches()}
        elif args.searches_cmd == "add":
            result = store.upsert_saved_search(
                name=args.name,
                query=args.query,
                location=args.location,
                profile_name=args.profile,
                interval_minutes=args.interval,
                min_score=args.min_score,
            )
        elif args.searches_cmd == "pause":
            result = {"updated": store.set_saved_search_state(args.name, paused=True)}
        elif args.searches_cmd == "resume":
            result = {"updated": store.set_saved_search_state(args.name, paused=False)}
        elif args.searches_cmd == "delete":
            result = {"deleted": store.delete_saved_search(args.name)}
    elif args.command == "notifications":
        if args.notif_cmd == "list":
            result = {
                "notifications": store.list_notifications(
                    status=args.status, limit=args.limit
                )
            }
        else:
            status_map = {"read": "read", "ack": "acknowledged", "dismiss": "dismissed"}
            result = {
                "updated": store.update_notification_status(
                    args.notification_id, status_map[args.notif_cmd]
                )
            }
    elif args.command == "digest":
        engine = NotificationEngine(store)
        result = engine.generate_digest(period=args.period, emit_to_inbox=True)
    elif args.command == "intelligence":
        from career_scout.market_intelligence import (
            CohortSpec,
            analyze_career_insights,
            analyze_company_hiring,
            analyze_historical_trends,
            analyze_skill_demand,
            create_market_snapshot,
            export_intelligence_report,
        )
        from career_scout.models import ResumeProfile

        if args.intel_cmd in ("market", "career", "companies"):
            spec = CohortSpec(
                role=args.role, location=args.location, country=args.country
            )
            records = store.iter_jobs_for_analytics(
                include_skills=args.intel_cmd != "companies"
            )
            if args.intel_cmd == "market":
                result = analyze_skill_demand(records, cohort=spec)
                if args.export:
                    from pathlib import Path

                    out_p = export_intelligence_report(
                        result,
                        output_path=Path(args.export),
                        fmt=args.format,
                        allowed_root=resolve_cache_root(),
                    )
                    result["exported_to"] = str(out_p)
            elif args.intel_cmd == "companies":
                result = analyze_company_hiring(records, cohort=spec)
            else:
                loaded = store.load_profile(args.profile) or store.load_latest_profile()
                if loaded is None:
                    result = {"success": False, "error": "No resume profile found."}
                else:
                    result = analyze_career_insights(
                        ResumeProfile.model_validate(loaded[0]), records, cohort=spec
                    )
        elif args.intel_cmd == "snapshot":
            result = create_market_snapshot(store, period_type=args.period)
        elif args.intel_cmd == "trends":
            result = analyze_historical_trends(store, period_type=args.period)

    print(json.dumps(result, indent=2, default=str))
    return 0


def _semantic_cli(args: argparse.Namespace) -> dict:
    from pydantic import ValidationError

    from career_scout.semantic_backend import (
        SemanticConfig,
        SemanticError,
        prepare_model,
    )
    from career_scout.semantic_search import SearchConstraints, run_semantic_action

    root = resolve_cache_root()
    action = args.semantic_cmd
    try:
        if action == "prepare":
            return {
                "success": True,
                **asyncio.run(prepare_model(SemanticConfig.from_environment(root))),
            }
        if action in ("search", "similar"):
            return run_semantic_action(
                root,
                action,
                query=getattr(args, "query", ""),
                similar_to=getattr(args, "job_url", None),
                mode=args.mode,
                limit=args.limit,
                constraints=SearchConstraints(
                    location=args.location,
                    remote_only=args.remote_only,
                    employment_type=args.employment_type,
                ),
            )
        return run_semantic_action(
            root, action, max_batches=getattr(args, "max_batches", 100)
        )
    except SemanticError as exc:
        return {"success": False, "error": exc.as_dict()}
    except ValidationError:
        return {
            "success": False,
            "error": {
                "code": "invalid_filter",
                "message": "Invalid search constraints.",
            },
        }


if __name__ == "__main__":
    sys.exit(main())
