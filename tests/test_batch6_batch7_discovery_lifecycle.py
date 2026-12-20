"""Batch 6 & 7 regression tests for ATS discovery, ats_registry, and SQLite v4 lifecycle."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from career_scout.models import JobPosting
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore


def _create_v3_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 3;
        CREATE TABLE jobs (
            key TEXT PRIMARY KEY, source TEXT NOT NULL, canonical_url TEXT NOT NULL,
            title TEXT NOT NULL, company TEXT NOT NULL, locations_text TEXT NOT NULL,
            tags_text TEXT NOT NULL, description TEXT NOT NULL, posted_at TEXT,
            cached_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE jobs_fts USING fts5(key UNINDEXED, title, company, locations_text, tags_text, description, content='jobs', content_rowid='rowid');
        CREATE TABLE profiles (key TEXT PRIMARY KEY, cached_at TEXT NOT NULL, payload_json TEXT NOT NULL, name TEXT NOT NULL DEFAULT 'default', is_default INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE applications (key TEXT PRIMARY KEY, canonical_url TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL, notes TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, updated_at TEXT NOT NULL, cached_at TEXT NOT NULL, payload_json TEXT NOT NULL, follow_up_at TEXT, next_action TEXT, profile_name TEXT, applied_at TEXT);
        CREATE TABLE application_events (id INTEGER PRIMARY KEY AUTOINCREMENT, application_key TEXT NOT NULL, canonical_url TEXT NOT NULL, status TEXT NOT NULL, notes TEXT NOT NULL, created_at TEXT NOT NULL, follow_up_at TEXT, next_action TEXT, profile_name TEXT);
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO jobs VALUES ('k1', 'remotive', 'https://example.com/j1', 'Backend Engineer', 'Acme', 'Remote', 'python', 'Python role', '2026-12-10T00:00:00+00:00', '2026-12-11T00:00:00+00:00', '{"source":"remotive","title":"Backend Engineer","company":"Acme","url":"https://example.com/j1","locations":["Remote"]}');
        INSERT INTO seen_urls VALUES ('https://example.com/j1', '2026-12-11T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()


def test_sqlite_v3_to_v4_migration_and_lifecycle_tracking(tmp_path: Path) -> None:
    db_path = tmp_path / "v3.db"
    _create_v3_db(db_path)

    store = SqliteStore(db_path)
    assert store.schema_version() == SQLITE_SCHEMA_VERSION == 4
    # Existing v3 job & seen_urls preserved
    assert store.load_job("k1") is not None
    assert "https://example.com/j1" in store.load_seen_urls()

    t1 = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    t2 = t1 + timedelta(hours=6)
    j = JobPosting(
        source="greenhouse:acme",
        title="Platform Engineer",
        company="Acme",
        url="https://boards.greenhouse.io/acme/jobs/100",
        description="Initial description",
    )
    store.save_job("k2", j, cached_at=t1)
    # Upsert with material description & salary change
    j_updated = j.model_copy(
        update={
            "description": "Updated description with salary",
            "salary_min": 120000,
            "salary_currency": "USD",
        }
    )
    store.save_job("k2", j_updated, cached_at=t2)

    lc = store.get_job_lifecycle("k2")
    assert lc is not None
    assert lc["times_seen"] == 2
    assert lc["first_seen_at"] == t1.isoformat()
    assert lc["last_seen_at"] == t2.isoformat()
    assert lc["closed_at"] is None
    changes = store.list_job_changes("k2")
    change_types = {c["change_type"] for c in changes}
    assert "description_changed" in change_types
    assert "salary_changed" in change_types

    # Confirmed closure & repost detection
    store.record_job_verification(
        "k2", status="confirmed_closed", checked_at=t2
    )
    lc2 = store.get_job_lifecycle("k2")
    assert lc2 is not None and lc2["closed_at"] == t2.isoformat()

    j_repost = JobPosting(
        source="greenhouse:acme",
        title="Platform Engineer",
        company="Acme",
        url="https://boards.greenhouse.io/acme/jobs/101",
        description="Reposted role",
    )
    store.save_job("k3", j_repost, cached_at=t2 + timedelta(days=1))
    lc3 = store.get_job_lifecycle("k3")
    assert lc3 is not None and lc3["possible_repost"] == 1
    store.close()


@pytest.mark.asyncio
async def test_ats_discovery_from_career_page_respects_robots_and_defaults_disabled(
    tmp_path: Path,
) -> None:
    from career_scout.ats_discovery import discover_ats_boards

    store = SqliteStore(tmp_path / "disc.db")

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nDisallow: /jobs\n")
        if u.endswith("/careers"):
            html = """
            <html><body>
              <a href="https://boards.greenhouse.io/acme">View Openings</a>
              <iframe src="https://jobs.ashbyhq.com/acme-ai"></iframe>
              <script type="application/ld+json">
                {"@context":"https://schema.org","@type":"JobPosting","title":"Eng","url":"https://jobs.lever.co/acme-corp/1234"}
              </script>
            </body></html>
            """
            return httpx.Response(200, text=html)
        if u.endswith("/jobs"):
            raise AssertionError(
                "/jobs was disallowed by robots.txt and must not be fetched"
            )
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await discover_ats_boards(
            "https://acme.example.com", store=store, client=client
        )

    assert {(b["provider"], b["board_token"]) for b in found} == {
        ("greenhouse", "acme"),
        ("ashby", "acme-ai"),
        ("lever", "acme-corp"),
    }
    # Discovered boards must default to enabled=False (no unvalidated auto-enrollment)
    reg = store.list_ats_registry()
    assert len(reg) == 3
    assert all(not r["enabled"] for r in reg)

    # Enabling one board exposes it via enabled_only query
    store.set_ats_board_enabled("greenhouse", "acme", enabled=True)
    enabled = store.list_ats_registry(enabled_only=True)
    assert [(e["provider"], e["board_token"]) for e in enabled] == [
        ("greenhouse", "acme")
    ]
    store.close()
