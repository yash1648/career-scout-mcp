"""Offline reliability, security, concurrency, and CLI/MCP tests for v0.5.0."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from career_scout import cli, server
from career_scout.models import JobPosting, ResumeProfile
from career_scout.monitor import MonitoringWorker
from career_scout.notifications import NotificationEngine, is_quiet_hours
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore


def _create_v5_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 5;
        CREATE TABLE jobs (
            key TEXT PRIMARY KEY, source TEXT NOT NULL, canonical_url TEXT NOT NULL,
            title TEXT NOT NULL, company TEXT NOT NULL, locations_text TEXT NOT NULL,
            tags_text TEXT NOT NULL, description TEXT NOT NULL, posted_at TEXT,
            cached_at TEXT NOT NULL, payload_json TEXT NOT NULL,
            first_seen_at TEXT, last_seen_at TEXT, last_verified_at TEXT,
            verify_status TEXT, closed_at TEXT, content_hash TEXT,
            times_seen INTEGER NOT NULL DEFAULT 1, possible_repost INTEGER NOT NULL DEFAULT 0
        );
        CREATE VIRTUAL TABLE jobs_fts USING fts5(key UNINDEXED, title, company, locations_text, tags_text, description);
        CREATE TABLE profiles (profile_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT 'default', is_default INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
        CREATE TABLE applications (key TEXT PRIMARY KEY, job_url TEXT NOT NULL, canonical_url TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, status TEXT NOT NULL, notes TEXT, follow_up_at TEXT, next_action TEXT, profile_name TEXT, applied_at TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE application_events (id INTEGER PRIMARY KEY AUTOINCREMENT, application_key TEXT NOT NULL, status TEXT NOT NULL, notes TEXT, follow_up_at TEXT, next_action TEXT, profile_name TEXT, changed_at TEXT NOT NULL);
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE job_changes (id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL, canonical_url TEXT NOT NULL, change_type TEXT NOT NULL, summary TEXT NOT NULL, detected_at TEXT NOT NULL);
        CREATE TABLE ats_registry (id INTEGER PRIMARY KEY AUTOINCREMENT, company_name TEXT NOT NULL, company_website TEXT, provider TEXT NOT NULL, board_token TEXT NOT NULL, board_url TEXT NOT NULL, discovery_provenance TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, health_status TEXT NOT NULL DEFAULT 'unknown', last_success_at TEXT, last_failure_at TEXT, last_error TEXT, refresh_interval_hours INTEGER NOT NULL DEFAULT 24, categories_json TEXT NOT NULL DEFAULT '[]', india_jobs_count INTEGER NOT NULL DEFAULT 0, intern_jobs_count INTEGER NOT NULL DEFAULT 0, last_verified_at TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, last_fetched_at TEXT, etag TEXT, last_modified TEXT, content_hash TEXT, suspended INTEGER NOT NULL DEFAULT 0, suspended_reason TEXT, backoff_until TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(provider, board_token));
        CREATE TABLE source_sync_state (source_key TEXT PRIMARY KEY, last_fetched_at TEXT, last_success_at TEXT, last_status TEXT NOT NULL DEFAULT 'unknown', etag TEXT, last_modified TEXT, content_hash TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, backoff_until TEXT, postings_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        INSERT INTO seen_urls VALUES ('https://example.test/1', '2026-12-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()


def test_sqlite_v5_to_v6_migration_rollback_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "v5.db"
    _create_v5_db(db_path)

    orig_mig = SqliteStore._migrate_v5_to_v6_locked

    def _boom(self):
        orig_mig(self)
        raise RuntimeError("tx_fail")

    with monkeypatch.context() as mp:
        mp.setattr(SqliteStore, "_migrate_v5_to_v6_locked", _boom)
        with pytest.raises(RuntimeError, match="tx_fail"):
            SqliteStore(db_path)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (5,)
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE name='saved_searches'"
            ).fetchone()
            is None
        )

    store = SqliteStore(db_path)
    try:
        assert store.schema_version() == SQLITE_SCHEMA_VERSION == 10
        assert "https://example.test/1" in store.load_seen_urls()
        with pytest.raises(ValueError, match="at least 15"):
            store.upsert_saved_search(
                name="too-fast", query="python", interval_minutes=5
            )
        with pytest.raises(ValueError, match="min_score"):
            store.upsert_saved_search(name="bad-score", query="python", min_score=150.0)
    finally:
        store.close()


def test_lease_exclusivity_and_expired_lease_recovery(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "leases.db")
    try:
        s = store.upsert_saved_search(name="py-india", query="python", location="India")
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
        assert (
            store.acquire_search_lease(
                s["search_id"], "w1", ttl_seconds=60, current_time=t0
            )
            is True
        )
        # Concurrent worker w2 cannot steal active lease
        assert (
            store.acquire_search_lease(
                s["search_id"],
                "w2",
                ttl_seconds=60,
                current_time=t0 + timedelta(seconds=30),
            )
            is False
        )
        # After expiry, w2 recovers the lease
        assert (
            store.acquire_search_lease(
                s["search_id"],
                "w2",
                ttl_seconds=60,
                current_time=t0 + timedelta(seconds=61),
            )
            is True
        )
        store.release_search_lease(s["search_id"], "w2")
        assert (
            store.acquire_search_lease(
                s["search_id"],
                "w3",
                ttl_seconds=60,
                current_time=t0 + timedelta(seconds=62),
            )
            is True
        )
    finally:
        store.close()


async def test_monitoring_baseline_changes_partial_and_disabled(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "mon.db")
    try:
        t0 = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
        prof = ResumeProfile(
            raw_text="Python FastAPI intern",
            skills=["python", "fastapi"],
            years_experience=0.0,
            seniority_band="intern",
            locations=["Bengaluru, India", "India"],
            preferred_locations=["Bengaluru, India"],
        )
        store.save_profile(
            "default", prof, cached_at=t0, name="default", set_default=True
        )

        active = store.upsert_saved_search(
            name="india-intern",
            query="python intern",
            location="Bengaluru, India",
            include_review_required=True,
            notify_on_new=True,
            notify_on_review=True,
            notify_on_change=True,
            initial_digest=False,
            interval_minutes=60,
            current_time=t0,
        )
        disabled = store.upsert_saved_search(
            name="disabled-search",
            query="java",
            enabled=False,
            current_time=t0,
        )
        paused = store.upsert_saved_search(
            name="paused-search",
            query="go",
            paused=True,
            current_time=t0,
        )
        assert disabled["enabled"] is False
        assert paused["paused"] is True

        j1 = JobPosting(
            source="hasjob",
            title="Python Intern",
            company="Acme",
            url="https://hasjob.co/acme/1",
            locations=["Bengaluru, India"],
            employment_types=["Internship"],
            description="Build FastAPI services.",
            posted_at=t0,
        )
        j2_new = JobPosting(
            source="hasjob",
            title="Backend Python Intern",
            company="Beta",
            url="https://hasjob.co/beta/2",
            locations=["Bengaluru, India"],
            employment_types=["Internship"],
            description="Build Python APIs.",
            posted_at=t0,
        )
        j3_review = JobPosting(
            source="remotive",
            title="Python Intern",
            company="MysteryCo",
            url="https://remotive.com/m/3",
            locations=[],
            employment_types=["Internship"],
            description="Python FastAPI intern.",
            posted_at=t0,
        )

        phase = 1
        fetched_searches: list[str] = []

        async def fake_fetcher(search: dict) -> tuple[list[JobPosting], bool]:
            fetched_searches.append(search["name"])
            if phase == 1:
                return [j1], False
            if phase == 2:
                # Material update to j1 + new eligible j2 + review-required j3
                j1_mod = j1.model_copy(
                    update={"description": "Build FastAPI + SQLite services."}
                )
                return [j1_mod, j2_new, j3_review], False
            # Partial outage: missing j1/j2 must NOT mark closures
            return [], True

        worker = MonitoringWorker(store, fetcher=fake_fetcher, max_concurrency=2)

        # Phase 1: baseline run suppresses alerts (initial_digest=False), skips disabled/paused
        r1 = await worker.run_due_once(current_time=t0)
        assert fetched_searches == ["india-intern"]
        assert r1["runs"][0]["status"] == "completed"
        assert len(store.list_notifications()) == 0

        # Phase 2 (+61 min): detects new_job, review_job, and job_changed
        phase = 2
        t1 = t0 + timedelta(minutes=61)
        r2 = await worker.run_due_once(current_time=t1)
        assert r2["runs"][0]["new_count"] == 1
        notifs = store.list_notifications()
        ev_types = {n["event_type"] for n in notifs}
        assert {"new_job", "review_job", "job_changed"}.issubset(ev_types)
        review_n = next(n for n in notifs if n["event_type"] == "review_job")
        assert "[Review Eligibility]" in review_n["title"]

        # Re-running at same snapshot produces zero duplicate notifications
        store.update_saved_search_schedule(
            active["search_id"],
            success=True,
            interval_minutes=15,
            current_time=t1 - timedelta(minutes=20),
        )
        before_cnt = len(store.list_notifications())
        await worker.run_search_once(
            store.get_saved_search("india-intern"),
            current_time=t1 + timedelta(seconds=5),
        )
        assert len(store.list_notifications()) == before_cnt

        # Phase 3: partial failure does not mark closures
        phase = 3
        t2 = t1 + timedelta(minutes=61)
        r3 = await worker.run_due_once(current_time=t2)
        assert r3["runs"][0]["status"] == "partial"
        row = store._conn.execute(
            "SELECT closed_at FROM jobs WHERE canonical_url = ?", (j1.canonical_url,)
        ).fetchone()
        assert row["closed_at"] is None
    finally:
        store.close()


def test_quiet_hours_dst_desktop_fallback_and_digest(tmp_path: Path) -> None:
    # Overnight quiet hours in Asia/Kolkata (UTC+5:30): 22:00-07:00 IST
    # 17:00 UTC == 22:30 IST -> inside quiet hours
    assert (
        is_quiet_hours(
            current_time=datetime(2026, 12, 20, 17, 0, tzinfo=UTC),
            quiet_start="22:00",
            quiet_end="07:00",
            timezone_name="Asia/Kolkata",
        )
        is True
    )
    # DST transition check in America/New_York (EDT UTC-4 in July vs EST UTC-5 in Dec)
    assert (
        is_quiet_hours(
            current_time=datetime(2026, 7, 15, 2, 30, tzinfo=UTC),  # 22:30 EDT
            quiet_start="22:00",
            quiet_end="07:00",
            timezone_name="America/New_York",
        )
        is True
    )

    store = SqliteStore(tmp_path / "notif.db")
    try:
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        store.update_notification_preferences(
            desktop_enabled=True,
            quiet_hours_start="22:00",
            quiet_hours_end="07:00",
            timezone_name="UTC",
        )
        engine = NotificationEngine(store)
        calls: list[tuple[str, str]] = []

        def fake_sender(title: str, body: str):
            calls.append((title, body))
            return False, "notify-send_unavailable"

        _r, created = engine.emit_event(
            dedup_key="test:1",
            event_type="new_job",
            title="New Python Role",
            body="Acme India",
            current_time=t0,
            desktop_sender=fake_sender,
        )
        assert created is True
        assert len(calls) == 1
        # Duplicate dedup_key is ignored
        _r2, created2 = engine.emit_event(
            dedup_key="test:1",
            event_type="new_job",
            title="New Python Role",
            body="Acme India",
            current_time=t0,
            desktop_sender=fake_sender,
        )
        assert created2 is False

        dig = engine.generate_digest(
            period="daily", current_time=t0, emit_to_inbox=True
        )
        assert dig["new_jobs_count"] == 1
        assert dig["total_events"] == 1
    finally:
        store.close()


async def test_worker_cancellation_and_cli_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("CAREER_SCOUT_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("CAREER_SCOUT_DB_PATH", str(tmp_path / "cli.db"))

    assert (
        cli.main(
            ["searches", "add", "--name", "s1", "--query", "python", "--interval", "30"]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["name"] == "s1"

    assert cli.main(["searches", "pause", "s1"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] is True

    assert cli.main(["monitor", "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert len(st["saved_searches"]) == 1

    # Cancellation marks run cancelled and releases lease
    store = SqliteStore(tmp_path / "cancel.db")
    try:
        s = store.upsert_saved_search(name="slow", query="python")

        async def slow_fetcher(_s):
            await asyncio.sleep(5)
            return [], False

        worker = MonitoringWorker(store, fetcher=slow_fetcher)
        task = asyncio.create_task(worker.run_search_once(s))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        runs = store.list_monitoring_runs(search_id=s["search_id"])
        assert runs[0]["status"] == "cancelled"
        assert store.acquire_search_lease(s["search_id"], "other") is True
    finally:
        store.close()


async def test_mcp_tool_count_and_schemas_v050() -> None:
    tools = await server.mcp.list_tools()
    assert len(tools) == 33
    names = {t.name for t in tools}
    assert {
        "manage_saved_searches",
        "manage_notifications",
        "run_monitoring_check",
    }.issubset(names)
    for t in tools:
        assert "ctx" not in t.input_schema.get("properties", {})


async def test_stale_worker_aborts_commit_on_lease_loss_and_concurrent_workers(
    tmp_path: Path,
) -> None:
    store = SqliteStore(tmp_path / "stale.db")
    try:
        prof = ResumeProfile(
            raw_text="Python Backend",
            skills=["python"],
            years_experience=2.0,
            seniority_band="mid",
            locations=["India"],
            preferred_locations=["India"],
        )
        store.save_profile(
            "default",
            prof,
            cached_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
            name="default",
            set_default=True,
        )
        s = store.upsert_saved_search(
            name="stale-test",
            query="python",
            initial_digest=True,
        )
        assert store.acquire_search_lease(s["search_id"], "w1", ttl_seconds=1) is True
        assert store.renew_search_lease(s["search_id"], "w1", ttl_seconds=5) is True
        assert store.renew_search_lease(s["search_id"], "w2", ttl_seconds=5) is False
        store.release_search_lease(s["search_id"], "w1")

        # Simulate w1 acquiring lease, losing it during slow fetch, and w2 taking over
        job = JobPosting(
            source="hasjob",
            title="Python Backend",
            company="Acme",
            url="https://hasjob.co/acme/99",
            locations=["India"],
            description="Python.",
            posted_at=datetime(2026, 12, 20, 10, 0, tzinfo=UTC),
        )

        async def slow_stale_fetcher(_search):
            # Force lease expiry by overwriting with w2 while w1 is fetching
            store._conn.execute(
                "UPDATE scheduler_leases SET worker_id = 'w2', expires_at = '2099-01-01T00:00:00+00:00' WHERE search_id = ?",
                (s["search_id"],),
            )
            return [job], False

        w1 = MonitoringWorker(store, fetcher=slow_stale_fetcher, worker_id="w1")
        res = await w1.run_search_once(s)
        assert res["status"] == "stale_lease_lost"
        assert store.get_search_observations(s["search_id"]) == {}
        assert store.list_notifications() == []

        # Clear lease and test two concurrent workers racing on run_due_once
        store._conn.execute("DELETE FROM scheduler_leases")
        fetched_by: list[str] = []

        async def fast_fetcher(_search):
            fetched_by.append("fetched")
            await asyncio.sleep(0.05)
            return [job], False

        wa = MonitoringWorker(store, fetcher=fast_fetcher, worker_id="wa")
        wb = MonitoringWorker(store, fetcher=fast_fetcher, worker_id="wb")
        ra, rb = await asyncio.gather(wa.run_due_once(), wb.run_due_once())
        statuses = [ra["runs"][0]["status"], rb["runs"][0]["status"]]
        assert sorted(statuses) == ["completed", "skipped_leased"]
        assert len(fetched_by) == 1
        assert len(store.list_notifications()) == 1
    finally:
        store.close()


def test_desktop_notification_retry_cap(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "retry.db")
    try:
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        store.update_notification_preferences(desktop_enabled=True)
        engine = NotificationEngine(store)
        attempts = 0

        def always_fail(_title: str, _body: str):
            nonlocal attempts
            attempts += 1
            return False, "dbus_unavailable"

        engine.emit_event(
            dedup_key="retry:1",
            event_type="new_job",
            title="Role",
            body="Desc",
            current_time=t0,
            desktop_sender=always_fail,
        )
        # Emit already made 1 initial attempt + 1 desktop attempt = attempt_count 2 (1 initial + 1 desktop).
        # Retry until MAX_DELIVERY_ATTEMPTS (3) is reached, then stop retrying.
        for i in range(1, 5):
            engine.retry_pending_desktop_deliveries(
                current_time=t0 + timedelta(minutes=20 * i),
                desktop_sender=always_fail,
            )
        assert attempts <= 3
    finally:
        store.close()
