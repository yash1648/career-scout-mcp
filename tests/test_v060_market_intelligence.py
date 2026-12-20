"""Deterministic correctness, statistical, migration, and security tests for v0.6.0."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from career_scout import cli, server
from career_scout.market_intelligence import (
    analyze_career_insights,
    analyze_company_hiring,
    analyze_geo_and_role_distribution,
    analyze_historical_trends,
    analyze_skill_demand,
    create_market_snapshot,
    export_intelligence_report,
    normalize_company_identity,
)
from career_scout.models import JobPosting, ResumeProfile
from career_scout.salary import aggregate_salary_insights
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore


def _create_v6_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 6;
        CREATE TABLE jobs (key TEXT PRIMARY KEY, source TEXT NOT NULL, canonical_url TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, locations_text TEXT NOT NULL, tags_text TEXT NOT NULL, description TEXT NOT NULL, posted_at TEXT, cached_at TEXT NOT NULL, payload_json TEXT NOT NULL, first_seen_at TEXT, last_seen_at TEXT, last_verified_at TEXT, verify_status TEXT, closed_at TEXT, content_hash TEXT, times_seen INTEGER NOT NULL DEFAULT 1, possible_repost INTEGER NOT NULL DEFAULT 0);
        CREATE VIRTUAL TABLE jobs_fts USING fts5(key UNINDEXED, title, company, locations_text, tags_text, description);
        CREATE TABLE profiles (profile_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT 'default', is_default INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
        CREATE TABLE applications (key TEXT PRIMARY KEY, job_url TEXT NOT NULL, canonical_url TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, status TEXT NOT NULL, notes TEXT, follow_up_at TEXT, next_action TEXT, profile_name TEXT, applied_at TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE application_events (id INTEGER PRIMARY KEY AUTOINCREMENT, application_key TEXT NOT NULL, status TEXT NOT NULL, notes TEXT, follow_up_at TEXT, next_action TEXT, profile_name TEXT, changed_at TEXT NOT NULL);
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE job_changes (id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL, canonical_url TEXT NOT NULL, change_type TEXT NOT NULL, summary TEXT NOT NULL, detected_at TEXT NOT NULL);
        CREATE TABLE ats_registry (id INTEGER PRIMARY KEY AUTOINCREMENT, company_name TEXT NOT NULL, company_website TEXT, provider TEXT NOT NULL, board_token TEXT NOT NULL, board_url TEXT NOT NULL, discovery_provenance TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, health_status TEXT NOT NULL DEFAULT 'unknown', last_success_at TEXT, last_failure_at TEXT, last_error TEXT, refresh_interval_hours INTEGER NOT NULL DEFAULT 24, categories_json TEXT NOT NULL DEFAULT '[]', india_jobs_count INTEGER NOT NULL DEFAULT 0, intern_jobs_count INTEGER NOT NULL DEFAULT 0, last_verified_at TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, last_fetched_at TEXT, etag TEXT, last_modified TEXT, content_hash TEXT, suspended INTEGER NOT NULL DEFAULT 0, suspended_reason TEXT, backoff_until TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(provider, board_token));
        CREATE TABLE source_sync_state (source_key TEXT PRIMARY KEY, last_fetched_at TEXT, last_success_at TEXT, last_status TEXT NOT NULL DEFAULT 'unknown', etag TEXT, last_modified TEXT, content_hash TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, backoff_until TEXT, postings_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        CREATE TABLE saved_searches (search_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, profile_name TEXT NOT NULL DEFAULT 'default', query TEXT NOT NULL, skills_json TEXT NOT NULL DEFAULT '[]', location TEXT, seniority TEXT, employment_type TEXT, explicit_sources_json TEXT, min_score REAL NOT NULL DEFAULT 0.0, include_review_required INTEGER NOT NULL DEFAULT 0, interval_minutes INTEGER NOT NULL DEFAULT 360, enabled INTEGER NOT NULL DEFAULT 1, paused INTEGER NOT NULL DEFAULT 0, notify_on_new INTEGER NOT NULL DEFAULT 1, notify_on_review INTEGER NOT NULL DEFAULT 0, notify_on_change INTEGER NOT NULL DEFAULT 0, initial_digest INTEGER NOT NULL DEFAULT 0, baseline_completed INTEGER NOT NULL DEFAULT 0, last_run_at TEXT, next_run_at TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, backoff_until TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE monitoring_runs (run_id TEXT PRIMARY KEY, search_id TEXT NOT NULL, worker_id TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, jobs_fetched INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0, changed_count INTEGER NOT NULL DEFAULT 0, closed_count INTEGER NOT NULL DEFAULT 0, newly_eligible_count INTEGER NOT NULL DEFAULT 0, error TEXT);
        CREATE TABLE scheduler_leases (search_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE search_observations (search_id TEXT NOT NULL, canonical_url TEXT NOT NULL, job_key TEXT, content_hash TEXT, eligibility TEXT NOT NULL DEFAULT 'unknown', score REAL NOT NULL DEFAULT 0.0, verify_status TEXT, first_observed_at TEXT NOT NULL, last_observed_at TEXT NOT NULL, PRIMARY KEY (search_id, canonical_url));
        CREATE TABLE notification_outbox (notification_id TEXT PRIMARY KEY, dedup_key TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL, destination TEXT NOT NULL DEFAULT 'local', search_id TEXT, title TEXT NOT NULL, body TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'unread', delivery_status TEXT NOT NULL DEFAULT 'delivered', attempt_count INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, delivered_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE notification_attempts (id INTEGER PRIMARY KEY AUTOINCREMENT, notification_id TEXT NOT NULL, destination TEXT NOT NULL, status TEXT NOT NULL, error TEXT, attempted_at TEXT NOT NULL);
        CREATE TABLE notification_preferences (pref_key TEXT PRIMARY KEY, desktop_enabled INTEGER NOT NULL DEFAULT 0, quiet_hours_start TEXT, quiet_hours_end TEXT, timezone_name TEXT NOT NULL DEFAULT 'UTC', digest_frequency TEXT NOT NULL DEFAULT 'daily', last_digest_at TEXT, updated_at TEXT NOT NULL);
        INSERT INTO seen_urls VALUES ('https://example.test/v6', '2026-12-19T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()


def test_sqlite_v6_to_v7_migration_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "v6.db"
    _create_v6_db(db_path)

    orig = SqliteStore._migrate_v6_to_v7_locked

    def _boom(self):
        orig(self)
        raise RuntimeError("v7_tx_fail")

    with monkeypatch.context() as mp:
        mp.setattr(SqliteStore, "_migrate_v6_to_v7_locked", _boom)
        with pytest.raises(RuntimeError, match="v7_tx_fail"):
            SqliteStore(db_path)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (6,)

    store = SqliteStore(db_path)
    try:
        assert store.schema_version() == SQLITE_SCHEMA_VERSION == 10
        assert "https://example.test/v6" in store.load_seen_urls()
    finally:
        store.close()


def test_skill_demand_ambiguity_dedup_and_missing_descriptions() -> None:
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    jobs = [
        JobPosting(
            source="hasjob",
            title="Python Backend Engineer",
            company="Acme",
            url="https://hasjob.co/acme/1",
            locations=["Bengaluru, India"],
            tags=["python", "py", "postgresql"],
            description="Required: Python, PostgreSQL, C++. Nice to have: Docker.",
            posted_at=t0,
        ),
        # Duplicate URL from another source: must be collapsed
        JobPosting(
            source="remotive",
            title="Python Backend Engineer",
            company="Acme",
            url="https://hasjob.co/acme/1",
            locations=["Bengaluru, India"],
            description="Required: Python, PostgreSQL, C++.",
            posted_at=t0,
        ),
        JobPosting(
            source="hirist",
            title="JavaScript Developer",
            company="Beta",
            url="https://hirist.tech/beta/2",
            locations=["Pune, India"],
            description="Good goals to go to market with JavaScript and CSS.",
            posted_at=t0,
        ),
        # Missing description
        JobPosting(
            source="freshersworld",
            title="Software Intern",
            company="Gamma",
            url="https://freshersworld.com/gamma/3",
            locations=["Hyderabad, India"],
            description=None,
            posted_at=t0,
        ),
    ]
    res = analyze_skill_demand(jobs)
    assert res["cohort"]["total_unique_jobs"] == 3
    assert res["cohort"]["duplicates_collapsed"] == 1
    assert res["cohort"]["analyzable_descriptions"] == 2
    assert res["cohort"]["missing_descriptions"] == 1

    counts = {item["skill"]: item["count"] for item in res["top_skills"]}
    assert counts["python"] == 1
    assert counts["postgresql"] == 1
    assert counts["c++"] == 1
    assert counts["javascript"] == 1
    assert "java" not in counts
    assert "go" not in counts
    assert "c" not in counts


def test_salary_intelligence_periods_quartiles_and_low_sample() -> None:
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    jobs = [
        JobPosting(
            source="hasjob",
            title="SDE 1",
            company="A",
            url="https://ex.test/1",
            salary_text="10-14 LPA",
            posted_at=t0,
        ),
        JobPosting(
            source="hasjob",
            title="SDE 2",
            company="B",
            url="https://ex.test/2",
            salary_text="15-21 LPA",
            posted_at=t0,
        ),
        JobPosting(
            source="hasjob",
            title="SDE 3",
            company="C",
            url="https://ex.test/3",
            salary_text="20-24 LPA",
            posted_at=t0,
        ),
        JobPosting(
            source="hasjob",
            title="SDE 4",
            company="D",
            url="https://ex.test/4",
            salary_text="30 LPA",
            posted_at=t0,
        ),
        JobPosting(
            source="hasjob",
            title="Intern",
            company="E",
            url="https://ex.test/5",
            employment_types=["Internship"],
            salary_text="₹25000 / month",
            posted_at=t0,
        ),
        JobPosting(
            source="remotive",
            title="US Contract",
            company="F",
            url="https://ex.test/6",
            salary_text="$60 - $80 / hr",
            posted_at=t0,
        ),
        JobPosting(
            source="hasjob",
            title="No Salary",
            company="G",
            url="https://ex.test/7",
            posted_at=t0,
        ),
    ]
    sal = aggregate_salary_insights(jobs)
    assert sal["jobs_analyzed"] == 7
    assert sal["disclosed_count"] == 6
    assert sal["undisclosed_count"] == 1

    inr_annual = next(
        b for b in sal["buckets"] if b["currency"] == "INR" and b["period"] == "annual"
    )
    assert inr_annual["n"] == 4
    assert inr_annual["low_sample_size"] is False
    assert (
        inr_annual["q1"] is not None
        and inr_annual["q3"] is not None
        and inr_annual["iqr"] is not None
    )

    inr_monthly = next(
        b for b in sal["buckets"] if b["currency"] == "INR" and b["period"] == "monthly"
    )
    assert inr_monthly["n"] == 1
    assert inr_monthly["low_sample_size"] is True
    assert inr_monthly["median"] is None

    comp_types = {b["compensation_type"] for b in sal["buckets_by_compensation_type"]}
    assert comp_types == {"full_time_base", "internship_stipend", "contract_rate"}


def test_career_insights_company_identity_geo_and_snapshots(tmp_path: Path) -> None:
    assert normalize_company_identity("Acme Technologies Pvt. Ltd.") == "acme"
    assert normalize_company_identity("Acme Bio") == "acme bio"

    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(days=1)
    store = SqliteStore(tmp_path / "intel.db")
    try:
        j1 = JobPosting(
            source="hasjob",
            title="Python Backend Intern",
            company="Acme Pvt. Ltd.",
            url="https://hasjob.co/acme/1",
            locations=["Bengaluru, India"],
            employment_types=["Internship"],
            description="Python, FastAPI, PostgreSQL, Docker.",
            posted_at=t0,
        )
        j2 = JobPosting(
            source="remotive",
            title="Remote US Engineer",
            company="USCorp",
            url="https://remotive.com/us/2",
            locations=["USA Only"],
            is_remote=True,
            description="Python, Kubernetes.",
            posted_at=t0,
        )
        store.save_job("k1", j1, cached_at=t0)
        store.save_job("k2", j2, cached_at=t0)

        prof = ResumeProfile(
            raw_text="Python",
            skills=["python"],
            years_experience=0.0,
            seniority_band="intern",
            locations=["Bengaluru, India"],
            preferred_locations=["Bengaluru, India"],
        )
        records = store.list_jobs_for_analytics()
        insights = analyze_career_insights(prof, records)
        assert "python" in insights["matched_skills"]
        assert "not a probability" in insights["readiness_disclaimer"].lower()
        assert len(insights["what_if_simulations"]) >= 1

        comp = analyze_company_hiring(records)
        assert comp["companies_observed"] == 2

        geo = analyze_geo_and_role_distribution(records, profile=prof)
        assert geo["by_country"]["India"] == 1
        assert geo["by_country"]["United States"] == 1
        assert geo["candidate_eligibility"]["incompatible"] == 1

        # Idempotent snapshot 1 (day 1)
        s1a = create_market_snapshot(store, period_type="daily", current_time=t0)
        s1b = create_market_snapshot(store, period_type="daily", current_time=t0)
        assert s1a["snapshot_id"] == s1b["snapshot_id"]
        assert len(store.list_market_snapshots()) == 1

        # Day 2 with additional source -> source coverage shift qualification
        j3 = JobPosting(
            source="python_org_rss",
            title="Python Developer",
            company="PyCo",
            url="https://www.python.org/jobs/123/",
            locations=["Remote, India"],
            is_remote=True,
            description="Python Django.",
            posted_at=t1,
        )
        store.save_job("k3", j3, cached_at=t1)
        create_market_snapshot(store, period_type="daily", current_time=t1)
        trends = analyze_historical_trends(store, period_type="daily")
        assert trends["snapshots_compared"] == ["2026-12-19", "2026-12-20"]
    finally:
        store.close()


def test_report_export_csv_injection_and_path_traversal(tmp_path: Path) -> None:
    report = {
        "top_skills": [
            {"skill": "=cmd|' /C calc'!A0", "count": 5},
            {"skill": "\t+SUM(A1:A2)", "count": 3},
            {"skill": '\uff1dHYPERLINK("http://evil")', "count": 2},
        ]
    }
    csv_out = export_intelligence_report(
        report, output_path=tmp_path / "intel.csv", fmt="csv", allowed_root=tmp_path
    )
    txt = csv_out.read_text(encoding="utf-8")
    assert "'=cmd" in txt or "'\t+SUM" in txt or "'\uff1d" in txt

    with pytest.raises(ValueError, match="escapes allowed directory"):
        export_intelligence_report(
            report,
            output_path=tmp_path / ".." / "escape.csv",
            fmt="csv",
            allowed_root=tmp_path,
        )


async def test_mcp_market_tools_and_cli_intelligence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    tools = {t.name: t for t in await server.mcp.list_tools()}
    assert len(tools) == 33
    for ro in (
        "get_market_intelligence",
        "get_career_insights",
        "get_company_intelligence",
    ):
        assert tools[ro].annotations.read_only_hint is True
        assert tools[ro].annotations.open_world_hint is False
        assert "ctx" not in tools[ro].input_schema.get("properties", {})
    assert tools["manage_market_snapshots"].annotations.read_only_hint is False

    monkeypatch.setenv("CAREER_SCOUT_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("CAREER_SCOUT_DB_PATH", str(tmp_path / "cli_intel.db"))
    assert cli.main(["intelligence", "market"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "top_skills" in out


def test_skill_feature_cache_equivalence_invalidation_and_backfill(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    store = SqliteStore(tmp_path / "feat.db")
    try:
        jobs = [
            JobPosting(
                source="hasjob",
                title="Python Backend Engineer",
                company="Acme",
                url=f"https://hasjob.co/acme/{i}",
                locations=["Bengaluru, India"],
                description="Required: Python, PostgreSQL.\nPreferred:\nDocker, Kubernetes."
                if i % 2 == 0
                else "Required: Go, SQL.",
                posted_at=t0,
            )
            for i in range(4)
        ]
        for i, j in enumerate(jobs):
            store.save_job(f"k_{i}", j, cached_at=t0)

        # Warm SQLite path vs cold in-memory JobPosting path must match identically
        records = store.list_jobs_for_analytics()
        warm = analyze_skill_demand(records)
        cold = analyze_skill_demand(jobs)
        assert warm["top_skills"] == cold["top_skills"]
        assert warm["co_occurrence"] == cold["co_occurrence"]

        # Stale feature_version or digest must be ignored and recomputed accurately
        store._conn.execute(
            "UPDATE job_skill_features SET feature_version = 'stale_v0', all_skills_json = '[\"cobol\"]'"
        )
        stale_records = store.list_jobs_for_analytics()
        recomputed = analyze_skill_demand(stale_records)
        assert recomputed["top_skills"] == cold["top_skills"]

        # Resumable bounded backfill (batch_size=2, max_batches=1 -> updates 2, then remaining 2)
        b1 = store.backfill_skill_features(batch_size=2, max_batches=1)
        assert b1 == {"batches": 1, "updated": 2}
        b2 = store.backfill_skill_features(batch_size=2, max_batches=10)
        assert b2 == {"batches": 1, "updated": 2}
        b3 = store.backfill_skill_features(batch_size=2, max_batches=10)
        assert b3 == {"batches": 0, "updated": 0}
    finally:
        store.close()
