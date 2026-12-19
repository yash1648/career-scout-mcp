"""Offline tests for SQLite WAL+FTS5 store, permissions, and JSON migration."""

from __future__ import annotations

import asyncio
import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout.models import JobPosting, ResumeProfile
from career_scout.sqlite_store import (
    SQLITE_SCHEMA_VERSION,
    SqliteStore,
    close_all_stores,
    get_sqlite_store,
)
from career_scout.store import (
    ApplicationEntry,
    ApplicationStatus,
    _application_key,
    _job_key,
    close_store_connections,
    delete_job,
    list_application_events,
    load_job,
    load_profile,
    load_seen_urls,
    save_application,
    save_job,
    save_seen_urls,
    search_jobs_fts,
)


def _sample_job(idx: int = 1, title: str = "Python Backend Engineer") -> JobPosting:
    return JobPosting(
        source="remotive",
        title=title,
        company="Example Labs",
        url=f"https://jobs.example/job/{idx}",
        description="Build FastAPI services with PostgreSQL and Docker.",
        locations=["Remote", "India"],
        skill_hints=["Python", "FastAPI"],
        posted_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_sqlite_schema_wal_permissions_and_db_path_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_db = tmp_path / "custom" / "scout.db"
    monkeypatch.setenv("CAREER_SCOUT_DB_PATH", str(custom_db))
    try:
        job = _sample_job(1)
        written = save_job(job, root=tmp_path)
        assert written == custom_db.resolve()
        assert custom_db.exists()

        store = get_sqlite_store(tmp_path)
        assert store.schema_version() == SQLITE_SCHEMA_VERSION
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

        # Restrictive permissions: 0700 dir, 0600 db/wal/shm
        assert stat.S_IMODE(custom_db.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(custom_db.stat().st_mode) == 0o600
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{custom_db}{suffix}")
            if sidecar.exists():
                assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    finally:
        close_store_connections()


def test_fts5_search_and_trigger_sync(tmp_path: Path) -> None:
    try:
        j1 = _sample_job(1, title="Senior Python FastAPI Developer")
        j2 = _sample_job(2, title="Frontend React Designer").model_copy(
            update={"description": "Build React UIs.", "skill_hints": ["React"]}
        )
        save_job(j1, root=tmp_path)
        save_job(j2, root=tmp_path)

        hits = search_jobs_fts("FastAPI", root=tmp_path)
        assert [j.canonical_url for j in hits] == [j1.canonical_url]

        assert delete_job(j1.source, j1.url, root=tmp_path) is True
        assert search_jobs_fts("FastAPI", root=tmp_path) == []
    finally:
        close_store_connections()


@pytest.mark.asyncio
async def test_concurrent_wal_reads_and_writes(tmp_path: Path) -> None:
    try:

        async def worker(i: int) -> None:
            job = _sample_job(i, title=f"Engineer {i}")
            await asyncio.to_thread(save_job, job, root=tmp_path)
            loaded = await asyncio.to_thread(
                load_job, job.source, job.url, root=tmp_path
            )
            assert loaded.is_hit

        await asyncio.gather(*(worker(i) for i in range(12)))
    finally:
        close_store_connections()


def test_idempotent_legacy_json_migration_preserves_files(tmp_path: Path) -> None:
    # Seed legacy JSON files + one corrupt file + seen_urls.json
    (tmp_path / "jobs").mkdir()
    (tmp_path / "profiles").mkdir()
    (tmp_path / "applications").mkdir()

    job = _sample_job(10, title="Migrated Java Developer")
    job_path = tmp_path / "jobs" / f"{_job_key(job.source, job.url)}.json"
    job_payload = json.dumps(
        {
            "schema_version": 1,
            "kind": "job",
            "cached_at": "2026-01-01T00:00:00+00:00",
            "payload": job.model_dump(mode="json"),
        }
    )
    job_path.write_text(job_payload, encoding="utf-8")

    corrupt_path = tmp_path / "jobs" / f"{'0' * 64}.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")

    sha = "a" * 64
    profile = ResumeProfile(
        skills=["Python"],
        core_skills=["Python"],
        years_experience=3.0,
        content_sha256=sha,
    )
    prof_path = tmp_path / "profiles" / f"{sha}.json"
    prof_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "profile",
                "cached_at": "2026-01-01T00:00:00+00:00",
                "payload": profile.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    app_url = "https://jobs.example/job/10"
    app_path = tmp_path / "applications" / f"{_application_key(app_url)}.json"
    app_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "application",
                "cached_at": "2026-01-01T00:00:00+00:00",
                "payload": {
                    "canonical_url": app_url,
                    "source": "remotive",
                    "status": "applied",
                    "notes": "sent",
                    "title": "Migrated Java Developer",
                    "company": "Example Labs",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                },
            }
        ),
        encoding="utf-8",
    )

    seen_path = tmp_path / "seen_urls.json"
    seen_path.write_text(json.dumps([app_url]), encoding="utf-8")

    try:
        db_path = tmp_path / "career_scout.db"
        s1 = SqliteStore(db_path, legacy_root=tmp_path)
        assert s1.meta_value("legacy_json_corrupt_count") == "1"
        assert s1.meta_value("legacy_json_migrated_at") is not None
        s1.close()

        # Re-open: migration is idempotent (no duplicate events/rows)
        s2 = SqliteStore(db_path, legacy_root=tmp_path)
        assert len(s2.iter_jobs()) == 1
        assert len(s2.list_application_events(_application_key(app_url))) == 1
        s2.close()

        # Legacy files remain untouched
        assert job_path.read_text(encoding="utf-8") == job_payload
        assert corrupt_path.exists()
        assert prof_path.exists()
        assert app_path.exists()
        assert seen_path.exists()

        assert load_job(job.source, job.url, root=tmp_path).value == job
        assert load_profile(sha, root=tmp_path).value == profile
        assert app_url in load_seen_urls(root=tmp_path)
        save_seen_urls({"https://jobs.example/job/99"}, root=tmp_path)
        assert "https://jobs.example/job/99" in load_seen_urls(root=tmp_path)
    finally:
        close_all_stores()


def test_application_events_idempotent_vs_transition(tmp_path: Path) -> None:
    try:
        url = "https://jobs.example/job/42"
        e1 = ApplicationEntry(
            canonical_url=url,
            source="remotive",
            title="Backend",
            company="Acme",
            status=ApplicationStatus.SAVED,
            notes="shortlist",
        )
        save_application(e1, root=tmp_path)
        # Identical repeat -> idempotent (still 1 event)
        save_application(e1, root=tmp_path)
        events = list_application_events(url, root=tmp_path)
        assert len(events) == 1

        # Genuine state transition -> appends second event
        e2 = e1.model_copy(
            update={"status": ApplicationStatus.APPLIED, "notes": "submitted"}
        )
        save_application(e2, root=tmp_path)
        events = list_application_events(url, root=tmp_path)
        assert [ev["status"] for ev in events] == ["saved", "applied"]
    finally:
        close_store_connections()
