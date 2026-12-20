"""Offline regression tests for Batch 2: SQLite v5 migration, sync state, and ATS registry."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from career_scout.registry import (
    load_curated_registry_entries,
    sync_curated_registry_to_store,
)
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore


def _create_v4_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 4;
        CREATE TABLE jobs (
            key TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            locations_text TEXT NOT NULL,
            tags_text TEXT NOT NULL,
            description TEXT NOT NULL,
            posted_at TEXT,
            cached_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            first_seen_at TEXT,
            last_seen_at TEXT,
            last_verified_at TEXT,
            verify_status TEXT,
            closed_at TEXT,
            observation_count INTEGER NOT NULL DEFAULT 1
        );
        CREATE VIRTUAL TABLE jobs_fts USING fts5(key UNINDEXED, title, company, locations_text, tags_text, description);
        CREATE TABLE profiles (
            profile_id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT 'default',
            is_default INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE applications (
            key TEXT PRIMARY KEY,
            job_url TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            status TEXT NOT NULL,
            notes TEXT,
            follow_up_at TEXT,
            next_action TEXT,
            profile_name TEXT,
            applied_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE application_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_key TEXT NOT NULL,
            status TEXT NOT NULL,
            notes TEXT,
            follow_up_at TEXT,
            next_action TEXT,
            profile_name TEXT,
            changed_at TEXT NOT NULL
        );
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE job_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_key TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            change_type TEXT NOT NULL,
            summary TEXT NOT NULL,
            detected_at TEXT NOT NULL
        );
        CREATE TABLE ats_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_name TEXT NOT NULL,
            company_website TEXT,
            provider TEXT NOT NULL,
            board_token TEXT NOT NULL,
            board_url TEXT NOT NULL,
            discovery_provenance TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            health_status TEXT NOT NULL DEFAULT 'unknown',
            last_success_at TEXT,
            last_failure_at TEXT,
            last_error TEXT,
            refresh_interval_hours INTEGER NOT NULL DEFAULT 24,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(provider, board_token)
        );
        INSERT INTO ats_registry(company_name, provider, board_token, board_url, discovery_provenance, enabled, created_at, updated_at)
        VALUES ('ExistingCo', 'greenhouse', 'existingco', 'https://boards-api.greenhouse.io/v1/boards/existingco/jobs?content=true', 'career_link', 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO seen_urls(canonical_url, first_seen_at) VALUES ('https://example.test/job/1', '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()


def test_sqlite_v4_to_v5_migration_preserves_data_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "career.db"
    _create_v4_db(db_path)

    store = SqliteStore(db_path)
    try:
        rows = store.list_ats_registry()
        assert len(rows) == 1
        assert rows[0]["company_name"] == "ExistingCo"
        assert rows[0]["enabled"] is True
        assert rows[0]["suspended"] is False
        assert rows[0]["categories"] == []
        assert "https://example.test/job/1" in store.load_seen_urls()
        ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SQLITE_SCHEMA_VERSION
    finally:
        store.close()

    # Re-open idempotently
    store2 = SqliteStore(db_path)
    try:
        assert len(store2.list_ats_registry()) == 1
    finally:
        store2.close()


def test_ats_registry_health_backoff_suspension_and_empty_distinction(
    tmp_path: Path,
) -> None:
    store = SqliteStore(tmp_path / "career.db")
    try:
        store.upsert_ats_registry_board(
            company_name="Acme",
            company_website="https://acme.test/careers",
            provider="greenhouse",
            board_token="acme",
            board_url="https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true",
            discovery_provenance="career_link",
            enabled=True,
            categories=["india_product"],
        )
        # Validated empty board stays enabled & not suspended
        r_empty = store.record_ats_board_result(
            "greenhouse",
            "acme",
            status="empty",
            india_jobs_count=0,
            intern_jobs_count=0,
        )
        assert r_empty["health_status"] == "empty"
        assert r_empty["enabled"] is True
        assert r_empty["suspended"] is False

        # Transient failures (429 / timeout) use backoff, never permanent suspension
        for _ in range(4):
            r_429 = store.record_ats_board_result(
                "greenhouse",
                "acme",
                status="rate_limited",
                error="HTTP 429",
                persistent_invalid=False,
            )
        assert r_429["consecutive_failures"] == 4
        assert r_429["backoff_until"] is not None
        assert r_429["suspended"] is False
        assert r_429["enabled"] is True

        # Recovery resets failure count
        r_ok = store.record_ats_board_result(
            "greenhouse",
            "acme",
            status="ok",
            india_jobs_count=5,
            intern_jobs_count=2,
            etag='"abc"',
        )
        assert r_ok["consecutive_failures"] == 0
        assert r_ok["backoff_until"] is None
        assert r_ok["etag"] == '"abc"'
        assert r_ok["india_jobs_count"] == 5
        assert r_ok["intern_jobs_count"] == 2

        # Persistent invalid (e.g. 404) suspends after 3 failures while leaving `enabled` untouched
        for i in range(3):
            r_inv = store.record_ats_board_result(
                "greenhouse",
                "acme",
                status="unavailable",
                error="HTTP 404",
                persistent_invalid=True,
            )
            assert r_inv["suspended"] is (i == 2)
        assert r_inv["enabled"] is True
        assert (
            len(store.list_ats_registry(enabled_only=True, exclude_suspended=True)) == 0
        )
    finally:
        store.close()


def test_source_sync_state_and_curated_registry_seeding(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "career.db")
    try:
        s1 = store.upsert_source_sync_state(
            "hasjob", status="ok", etag='"v1"', postings_count=12
        )
        assert s1["last_status"] == "ok"
        assert s1["etag"] == '"v1"'
        assert store.get_source_sync_state("hasjob")["postings_count"] == 12

        s_err = store.upsert_source_sync_state("hasjob", status="rate_limited")
        assert s_err["consecutive_failures"] == 1
        assert s_err["backoff_until"] is not None

        entries = load_curated_registry_entries()
        # Curated entries (whether 0 or >0 in test env) must seed idempotently without auto-enabling
        inserted = sync_curated_registry_to_store(store, enable_seeded=False)
        assert inserted == len(entries)
        assert sync_curated_registry_to_store(store, enable_seeded=False) == 0
        for row in store.list_ats_registry():
            assert row["enabled"] is False
    finally:
        store.close()
