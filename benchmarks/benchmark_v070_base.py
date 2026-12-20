"""Run each workload in a fresh process against synthetic SQLite data."""

import argparse
import asyncio
import cProfile
import json
import os
import resource
import sys
from pathlib import Path
from time import perf_counter

from career_scout.market_intelligence import (
    analyze_career_insights,
    analyze_company_hiring,
    analyze_skill_demand,
)
from career_scout.models import JobPosting, ResumeProfile, now_utc
from career_scout.sqlite_store import SqliteStore


def job(number):
    return JobPosting(
        url=f"https://example.org/jobs/{number}",
        source="benchmark",
        title=f"Python Backend Engineer {number}",
        company=f"Example {number % 250}",
        description="Required: Python, PostgreSQL, REST APIs and Docker. "
        "Preferred: Kubernetes and AWS. Develop and maintain reliable services. " * 6,
        locations=["Bengaluru, India"],
        employment_types=["full-time"],
    )


def run(args):
    if args.workload == "startup":
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def startup():
            started = perf_counter()
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "career_scout"],
                env={
                    key: os.environ[key]
                    for key in (
                        "PYTHONPATH",
                        "XDG_CACHE_HOME",
                        "CAREER_SCOUT_DISABLE_BROWSER",
                    )
                    if key in os.environ
                },
            )
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                return perf_counter() - started

        return asyncio.run(startup())
    store = SqliteStore(args.db)
    if args.workload == "ingest":
        now = now_utc()
        for start in range(0, args.jobs, args.batch):
            store.save_jobs(
                [
                    (str(i), job(i))
                    for i in range(start, min(start + args.batch, args.jobs))
                ],
                cached_at=now,
            )
    elif args.workload == "monitor":
        from career_scout.monitor import MonitoringWorker

        async def fetcher(_search):
            return [job(i) for i in range(20)], False

        search = store.upsert_saved_search(
            name="benchmark", query="Python", profile_name="test"
        )
        worker = MonitoringWorker(store, fetcher=fetcher)
        outcomes = asyncio.run(worker.run_search_once(search))
        if outcomes["status"] != "completed":
            raise RuntimeError(outcomes["status"])
    elif args.workload == "fts":
        store.search_jobs_fts("python", limit=20)
    else:
        method = {
            "skill": analyze_skill_demand,
            "career": analyze_career_insights,
            "company": analyze_company_hiring,
        }[args.workload]
        iterator = getattr(store, "iter_jobs_for_analytics", None)
        records = (
            iterator(include_skills=args.workload != "company")
            if iterator
            else store.list_jobs_for_analytics()
        )
        if args.workload == "career":
            method(ResumeProfile(skills=["Python"], locations=["India"]), records)
        else:
            method(records)
    store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "workload",
        choices=["ingest", "fts", "skill", "career", "company", "monitor", "startup"],
    )
    parser.add_argument("db", type=Path)
    parser.add_argument("--jobs", type=int, default=1000)
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args()
    start = perf_counter()
    if args.profile:
        with cProfile.Profile() as profile:
            measured = run(args)
        profile.dump_stats(args.profile)
    else:
        measured = run(args)
    print(
        json.dumps(
            {
                "workload": args.workload,
                "jobs": args.jobs,
                "seconds": measured if measured is not None else perf_counter() - start,
                "rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                "db_bytes": args.db.stat().st_size if args.db.exists() else 0,
            }
        )
    )
