"""v1.0.0 Batch 8 scheduler concurrency, failure-injection, and accelerated soak tests."""

from __future__ import annotations

import asyncio
import os
import resource
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from career_scout.models import JobPosting, ResumeProfile, now_utc
from career_scout.monitor import MonitoringWorker
from career_scout.sqlite_store import SqliteStore


def _make_job(idx: int, *, title: str | None = None) -> JobPosting:
    return JobPosting(
        source="remotive",
        title=title or f"Python Backend Engineer {idx}",
        company=f"Company {idx}",
        location="Remote",
        url=f"https://example.com/jobs/{idx}",
        description="Python FastAPI PostgreSQL Docker microservices",
        remote=True,
        posted_at=now_utc(),
    )


@pytest.mark.asyncio
async def test_concurrent_workers_and_failure_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "monitor.db"
    store1 = SqliteStore(db_path, import_legacy=False)
    store2 = SqliteStore(db_path, import_legacy=False)
    try:
        prof = ResumeProfile(skills=["python", "fastapi", "postgresql"])
        store1.save_profile("default", prof, cached_at=now_utc())
        search = store1.upsert_saved_search(
            name="python-remote",
            query="python backend",
            location="remote",
            profile_name="default",
            interval_minutes=60,
        )
        t0 = now_utc()

        # Baseline run succeeds
        async def ok_fetch(_s: dict[str, Any]) -> tuple[list[JobPosting], bool]:
            return [_make_job(1)], False

        w1 = MonitoringWorker(store1, fetcher=ok_fetch, worker_id="w1")
        r1 = await w1.run_search_once(search, current_time=t0)
        assert r1["status"] == "completed"

        # Two workers race on cycle 2 with a new job
        async def slow_fetch(_s: dict[str, Any]) -> tuple[list[JobPosting], bool]:
            await asyncio.sleep(0.05)
            return [_make_job(1), _make_job(2)], False

        w1_race = MonitoringWorker(store1, fetcher=slow_fetch, worker_id="w1")
        w2_race = MonitoringWorker(store2, fetcher=slow_fetch, worker_id="w2")
        res_a, res_b = await asyncio.gather(
            w1_race.run_search_once(search, current_time=t0 + timedelta(minutes=61)),
            w2_race.run_search_once(search, current_time=t0 + timedelta(minutes=61)),
        )
        statuses = {res_a["status"], res_b["status"]}
        assert statuses == {"completed", "skipped_leased"}

        outbox = store1.list_notifications(limit=50)
        dedup_keys = [row["dedup_key"] for row in outbox]
        assert len(dedup_keys) == len(set(dedup_keys))

        # Injected fetcher failure releases lease and next cycle recovers
        async def fail_fetch(_s: dict[str, Any]) -> tuple[list[JobPosting], bool]:
            raise RuntimeError("injected source outage")

        w_fail = MonitoringWorker(store1, fetcher=fail_fetch, worker_id="w-fail")
        r_fail = await w_fail.run_search_once(
            search, current_time=t0 + timedelta(minutes=122)
        )
        assert r_fail["status"] == "failed"

        w_rec = MonitoringWorker(store2, fetcher=ok_fetch, worker_id="w-rec")
        r_rec = await w_rec.run_search_once(
            search, current_time=t0 + timedelta(minutes=183)
        )
        assert r_rec["status"] == "completed"
    finally:
        store1.close()
        store2.close()


@pytest.mark.asyncio
async def test_accelerated_90_minute_worker_soak(tmp_path: Path) -> None:
    db_path = tmp_path / "soak.db"
    store = SqliteStore(db_path, import_legacy=False)
    try:
        prof = ResumeProfile(
            skills=["python", "fastapi", "postgresql", "docker"],
            years_experience=3.0,
            locations=["Remote"],
            target_roles=["Python Backend Engineer"],
        )
        store.save_profile("default", prof, cached_at=now_utc())
        for idx in range(3):
            store.upsert_saved_search(
                name=f"soak-{idx}",
                query="python",
                location="remote",
                profile_name="default",
                interval_minutes=15,
                min_score=10,
                include_review_required=True,
                notify_on_review=True,
            )

        cycle = 0

        async def soak_fetch(_s: dict[str, Any]) -> tuple[list[JobPosting], bool]:
            jobs = [_make_job(1), _make_job(2)]
            if cycle >= 2:
                jobs.append(_make_job(3))
            if cycle >= 5:
                jobs.append(_make_job(4, title="Staff Python FastAPI Engineer 4"))
            return jobs, False

        worker = MonitoringWorker(store, fetcher=soak_fetch, worker_id="soak-worker")
        start_dt: datetime = now_utc()
        fd_start = (
            len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
        )

        # 8 simulated 16-minute intervals = 128 simulated minutes
        for step in range(8):
            cycle = step
            sim_now = start_dt + timedelta(minutes=(step + 1) * 16)
            await worker.run_due_once(current_time=sim_now)

        fd_end = (
            len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
        )
        rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        outbox = store.list_notifications(limit=200)
        dedup_keys = [row["dedup_key"] for row in outbox]
        assert len(dedup_keys) == len(set(dedup_keys))
        assert len(outbox) >= 3  # new jobs detected after baseline suppression
        assert rss_mib < 300.0
        if fd_start and fd_end:
            assert (fd_end - fd_start) < 20
        assert db_path.stat().st_size < 5 * 1024 * 1024
    finally:
        store.close()
