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

    # resume versions and evidence
    resume = sub.add_parser("resume", help="Manage local resume versions and evidence")
    resume_sub = resume.add_subparsers(dest="resume_cmd", required=True)
    r_import = resume_sub.add_parser("import", help="Import a resume document")
    r_import.add_argument("path")
    r_import.add_argument("--name", default=None)
    r_import.add_argument("--activate", action="store_true")
    r_import.add_argument("--replace", action="store_true")
    resume_sub.add_parser("list", help="List resume versions")
    r_inspect = resume_sub.add_parser("inspect", help="Inspect extracted evidence")
    r_inspect.add_argument("--id", type=int, default=None)
    r_inspect.add_argument("--kind", default=None)
    r_select = resume_sub.add_parser("select", help="Select the active version")
    r_select.add_argument("id", type=int)
    r_compare = resume_sub.add_parser("compare", help="Compare two versions")
    r_compare.add_argument("first", type=int)
    r_compare.add_argument("second", type=int)
    r_remove = resume_sub.add_parser("remove", help="Remove a version and its evidence")
    r_remove.add_argument("id", type=int)
    r_remove.add_argument("--yes", action="store_true")
    r_confirm = resume_sub.add_parser("confirm", help="Confirm evidence as correct")
    r_confirm.add_argument("--id", type=int, default=None)
    r_confirm.add_argument("evidence_ids", nargs="+")
    r_correct = resume_sub.add_parser("correct", help="Correct one evidence value")
    r_correct.add_argument("evidence_id")
    r_correct.add_argument("--value", required=True)
    r_correct.add_argument("--id", type=int, default=None)
    resume_sub.add_parser("preparations", help="List retained preparation history")
    r_rmprep = resume_sub.add_parser(
        "remove-preparation", help="Remove one preparation record"
    )
    r_rmprep.add_argument("id", type=int)
    r_rmprep.add_argument("--yes", action="store_true")

    # application intelligence
    apply_p = sub.add_parser(
        "apply", help="Application fit, diagnostics, tailoring and preparation"
    )
    apply_sub = apply_p.add_subparsers(dest="apply_cmd", required=True)
    for cname in (
        "fit",
        "diagnose",
        "tailor",
        "cover-letter",
        "interview",
        "bundle",
    ):
        command = apply_sub.add_parser(cname)
        command.add_argument("--job-url", default=None)
        command.add_argument("--job-file", default=None)
        command.add_argument("--resume-id", type=int, default=None)
        command.add_argument("--semantic", action="store_true")
        if cname in ("cover-letter", "bundle"):
            command.add_argument("--motivation", default=None)
            command.add_argument("--name", default=None)
        if cname in ("tailor", "cover-letter", "bundle"):
            command.add_argument("--output", default=None, required=(cname == "bundle"))
            command.add_argument("--overwrite", action="store_true")
    outcomes = apply_sub.add_parser("outcomes")
    outcomes.add_argument("--days", type=int, default=None)

    db_parser = sub.add_parser("db", help="Database backup and restore")
    db_sub = db_parser.add_subparsers(dest="db_cmd", required=True)
    db_backup = db_sub.add_parser("backup", help="Create a consistent SQLite backup")
    db_backup.add_argument("destination", help="Backup file path")
    db_restore = db_sub.add_parser(
        "restore", help="Restore a backup to a new database path"
    )
    db_restore.add_argument("backup_path", help="Source backup file path")
    db_restore.add_argument("destination", help="Target new database path")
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

    if args.command == "resume":
        result = _resume_cli(args)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("success") else 1

    if args.command == "apply":
        result = _apply_cli(args)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("success") else 1

    if args.command == "db":
        from career_scout.sqlite_store import restore_database

        if args.db_cmd == "backup":
            store = _get_store()
            out = store.backup_database(args.destination)
            print(json.dumps({"success": True, "backup_path": str(out)}, indent=2))
            return 0
        out = restore_database(args.backup_path, args.destination)
        print(json.dumps({"success": True, "restored_path": str(out)}, indent=2))
        return 0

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
                include_skills=args.intel_cmd != "companies",
                validate_jobs=False,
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


def _job_inputs(args: argparse.Namespace) -> dict[str, Any]:
    from pathlib import Path

    if getattr(args, "job_file", None):
        path = Path(args.job_file).expanduser()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:50_000]
        except OSError as exc:
            return {"job_description": None, "_error": f"{type(exc).__name__}: {exc}"}
        return {"job_description": text}
    if getattr(args, "job_url", None):
        return {"job_url": args.job_url}
    return {}


def _resume_cli(args: argparse.Namespace) -> dict[str, Any]:
    from career_scout.appintel import service
    from career_scout.appintel.service import AppIntelError

    try:
        if args.resume_cmd == "import":
            return service.import_resume(
                args.path,
                display_name=args.name,
                activate=args.activate,
                replace=args.replace,
            )
        if args.resume_cmd == "list":
            return service.list_resumes()
        if args.resume_cmd == "inspect":
            return service.inspect_resume(args.id, kind=args.kind)
        if args.resume_cmd == "select":
            return service.select_resume(args.id)
        if args.resume_cmd == "compare":
            return service.compare_resumes(args.first, args.second)
        if args.resume_cmd == "remove":
            return service.remove_resume(args.id, confirm=args.yes)
        if args.resume_cmd == "confirm":
            return service.confirm_evidence(args.evidence_ids, resume_id=args.id)
        if args.resume_cmd == "preparations":
            return service.list_preparations()
        if args.resume_cmd == "remove-preparation":
            return service.remove_preparation(args.id, confirm=args.yes)
        return service.correct_evidence(args.evidence_id, args.value, resume_id=args.id)
    except AppIntelError as exc:
        return {"success": False, "error": exc.to_dict()}


def _apply_cli(args: argparse.Namespace) -> dict[str, Any]:
    from career_scout.appintel import service
    from career_scout.appintel.service import AppIntelError

    inputs = _job_inputs(args)
    error = inputs.pop("_error", None)
    if error:
        return {"success": False, "error": {"code": "READ_ERROR", "message": error}}
    common: dict[str, Any] = {
        "resume_id": getattr(args, "resume_id", None),
        "include_semantic": getattr(args, "semantic", False),
        **inputs,
    }
    try:
        if args.apply_cmd == "fit":
            return service.analyze_fit(**common)
        if args.apply_cmd == "diagnose":
            return service.diagnose_and_plan(**common)
        if args.apply_cmd == "interview":
            return service.prepare_interview(**common)
        if args.apply_cmd == "outcomes":
            return service.analyze_outcomes(period_days=args.days)
        if args.apply_cmd == "tailor" and not args.output:
            return service.diagnose_and_plan(**common)
        if args.apply_cmd in ("tailor", "cover-letter", "bundle"):
            return service.prepare_documents(
                **common,
                motivation=getattr(args, "motivation", None),
                candidate_name=getattr(args, "name", None),
                output_dir=args.output,
                overwrite=args.overwrite,
            )
        return {
            "success": False,
            "error": {"code": "UNKNOWN", "message": "No command."},
        }
    except AppIntelError as exc:
        return {"success": False, "error": exc.to_dict()}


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
