"""Regressions for candidate recall, migration atomicity, and observation state."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_batch6_batch7_discovery_lifecycle import _create_v3_db

from career_scout.models import JobPosting
from career_scout.skills import filter_jobs_by_query_structured
from career_scout.sqlite_store import SqliteStore

NOW = datetime(2026, 12, 20, tzinfo=UTC)


def test_internship_synonyms_and_local_pagination(tmp_path: Path) -> None:
    titles = [
        "Software Developer Intern",
        "Engineering Internship",
        "SDE Intern",
        "Software Development Intern",
        "Software Engineer, Internship",
        "International Software Engineer",
        "Software Engineer",
    ]
    jobs = [
        JobPosting(
            source="fixture",
            url=f"https://example.org/jobs/{i}",
            title=title,
            description="Build Python services. We also run an internship program.",
        )
        for i, title in enumerate(titles)
    ]
    query = "Software Engineering Intern +Python -sales"
    assert filter_jobs_by_query_structured(jobs, query) == jobs[:5]
    store = SqliteStore(tmp_path / "jobs.db")
    try:
        store.save_jobs([(str(i), job) for i, job in enumerate(jobs)], cached_at=NOW)
        all_hits = store.search_jobs_fts(query)
        assert {j["title"] for j in all_hits} == set(titles[:5])
        assert store.search_jobs_fts(query, limit=2, offset=2) == all_hits[2:4]
        assert store.search_jobs_fts(query, limit=2, offset=500) == []
        assert len(store.search_jobs_fts("-sales", max_scan=3)) == 3
        assert store.search_jobs_fts('"internship program" +Python', limit=1)
        assert store.get_job_lifecycle("0")["times_seen"] == 1
        assert store.get_job_lifecycle("0")["last_seen_at"] == NOW.isoformat()
    finally:
        store.close()


def test_migration_failure_rolls_back_then_reopens(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "migration.db"
    _create_v3_db(db)
    with sqlite3.connect(db) as conn:
        now = NOW.isoformat()
        conn.execute(
            "INSERT INTO profiles VALUES (?, ?, ?, ?, ?)", ("p", now, "{}", "test", 1)
        )
        conn.execute(
            "INSERT INTO applications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "a",
                "https://example.org/jobs/1",
                "fixture",
                "applied",
                "",
                "Engineer",
                "Example",
                now,
                now,
                "{}",
                None,
                None,
                "test",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO application_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                1,
                "a",
                "https://example.org/jobs/1",
                "applied",
                "",
                now,
                None,
                None,
                "test",
            ),
        )
    migrate = SqliteStore._migrate_v3_to_v4_locked

    def fail(store):
        migrate(store)
        raise RuntimeError("injected migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SqliteStore, "_migrate_v3_to_v4_locked", fail)
        with pytest.raises(RuntimeError, match="injected"):
            SqliteStore(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)
        assert "closed_at" not in {
            row[1] for row in conn.execute("PRAGMA table_info(jobs)")
        }
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE name = 'ats_registry'"
            ).fetchone()
            is None
        )
    for _ in range(2):
        store = SqliteStore(db)
        assert store.schema_version() == 10
        assert store.load_job("k1") and store.load_profile("p")
        assert store.load_seen_urls() == {"https://example.com/j1"}
        store.close()
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT key, status FROM applications").fetchone() == (
                "a",
                "applied",
            )
            assert conn.execute(
                "SELECT id, application_key FROM application_events"
            ).fetchone() == (1, "a")


def test_reopened_listing_preserves_history_without_counting_reads(
    tmp_path: Path,
) -> None:
    store = SqliteStore(tmp_path / "jobs.db")
    job = JobPosting(
        source="fixture",
        url="https://example.org/job/1",
        title="Developer",
        company="Example",
    )
    try:
        store.save_job("one", job, cached_at=NOW)
        for hours, status in enumerate(
            ("blocked", "confirmed_closed", "unreachable", "confirmed_live")
        ):
            store.record_job_verification(
                "one", status=status, checked_at=NOW + timedelta(hours=hours)
            )
            state = store.get_job_lifecycle("one")
            assert bool(state["closed_at"]) == (hours in (1, 2))
        store.record_job_verification("one", status="confirmed_closed", checked_at=NOW)
        assert store.get_job_lifecycle("one")["closed_at"] is None
        assert [event["change_type"] for event in store.list_job_changes("one")] == [
            "closed",
            "reopened",
        ]
        store.save_job(
            "other",
            job.model_copy(update={"url": "https://example.org/job/2"}),
            cached_at=NOW,
        )
        assert not store.get_job_lifecycle("other")["possible_repost"]
        assert store.load_job("one") and store.search_jobs_fts("developer")
        state = store.get_job_lifecycle("one")
        assert state["times_seen"] == 1 and state["last_seen_at"] == NOW.isoformat()
    finally:
        store.close()
