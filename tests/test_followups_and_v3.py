"""Offline tests for follow-up scheduling, stale reminders, and SQLite v3 migration."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from career_scout import server
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore
from career_scout.store import (
    ApplicationEntry,
    ApplicationStatus,
    close_store_connections,
    list_application_events,
    list_applications,
)


def _create_legacy_db(db_path: Path, *, version: int) -> None:
    conn = sqlite3.connect(str(db_path))
    prof_extra = (
        ", name TEXT NOT NULL DEFAULT 'default', is_default INTEGER NOT NULL DEFAULT 0"
        if version >= 2
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE jobs (
            key TEXT PRIMARY KEY, source TEXT NOT NULL, canonical_url TEXT NOT NULL,
            title TEXT NOT NULL, company TEXT NOT NULL, locations_text TEXT NOT NULL,
            tags_text TEXT NOT NULL, description TEXT NOT NULL, posted_at TEXT,
            cached_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE profiles (
            key TEXT PRIMARY KEY, cached_at TEXT NOT NULL, payload_json TEXT NOT NULL{prof_extra}
        );
        CREATE TABLE applications (
            key TEXT PRIMARY KEY, canonical_url TEXT NOT NULL, source TEXT NOT NULL,
            status TEXT NOT NULL, notes TEXT NOT NULL, title TEXT NOT NULL,
            company TEXT NOT NULL, updated_at TEXT NOT NULL, cached_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE application_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_key TEXT NOT NULL REFERENCES applications(key) ON DELETE CASCADE,
            canonical_url TEXT NOT NULL, status TEXT NOT NULL, notes TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        PRAGMA user_version = {version};
        """
    )
    conn.execute(
        """
        INSERT INTO applications(key, canonical_url, source, status, notes, title, company, updated_at, cached_at, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "k1",
            "https://jobs.example/legacy/1",
            "remotive",
            "applied",
            "old note",
            "Backend",
            "Acme",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            json.dumps(
                {
                    "canonical_url": "https://jobs.example/legacy/1",
                    "source": "remotive",
                    "status": "applied",
                    "notes": "old note",
                    "title": "Backend",
                    "company": "Acme",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('legacy_json_migrated_at', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("start_version", [1, 2])
def test_v1_and_v2_migrate_cleanly_to_v3(tmp_path: Path, start_version: int) -> None:
    db_path = tmp_path / "career_scout.db"
    _create_legacy_db(db_path, version=start_version)

    store = SqliteStore(db_path, legacy_root=tmp_path)
    assert store.schema_version() == SQLITE_SCHEMA_VERSION
    apps = store.list_applications()
    assert len(apps) == 1
    assert apps[0][0]["canonical_url"] == "https://jobs.example/legacy/1"
    cols = {
        r["name"]
        for r in store._conn.execute("PRAGMA table_info(applications)").fetchall()
    }
    assert {"follow_up_at", "next_action", "profile_name", "applied_at"} <= cols
    store.close()


@pytest.mark.asyncio
async def test_track_application_followup_validation_applied_at_and_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    try:
        # Invalid follow_up_at rejected with zero write
        bad = await server.track_application(
            canonical_url="https://jobs.example/1",
            title="Python Dev",
            status="applied",
            follow_up_at="not-a-date",
        )
        assert bad["success"] is False
        assert "Invalid follow_up_at" in bad["error"]
        assert list_applications(root=tmp_path) == []

        # First transition to applied auto-stamps applied_at
        monkeypatch.setattr(server, "now_utc", lambda: t0)
        r1 = await server.track_application(
            canonical_url="https://jobs.example/1",
            title="Python Dev",
            status="applied",
            follow_up_at="2026-12-20",
            next_action="Ping recruiter",
            profile_name="backend",
        )
        assert r1["success"] is True
        assert r1["entry"]["applied_at"] == "2026-12-10T12:00:00Z"
        assert r1["entry"]["follow_up_at"] == "2026-12-20T00:00:00Z"

        # Identical repeat -> idempotent (still 1 event)
        r_dup = await server.track_application(
            canonical_url="https://jobs.example/1",
            title="Python Dev",
            status="applied",
            follow_up_at="2026-12-20",
            next_action="Ping recruiter",
            profile_name="backend",
        )
        assert r_dup["success"] is True
        assert (
            len(list_application_events("https://jobs.example/1", root=tmp_path)) == 1
        )

        # next_action-only update -> appends event and preserves applied_at
        monkeypatch.setattr(server, "now_utc", lambda: t1)
        r2 = await server.track_application(
            canonical_url="https://jobs.example/1",
            title="Python Dev",
            status="interview",
            next_action="Prep system design",
            profile_name="backend",
        )
        assert r2["entry"]["applied_at"] == "2026-12-10T12:00:00Z"
        assert (
            len(list_application_events("https://jobs.example/1", root=tmp_path)) == 2
        )

        # Rollback interview -> saved is allowed with non-blocking warning
        monkeypatch.setattr(server, "now_utc", lambda: t2)
        r3 = await server.track_application(
            canonical_url="https://jobs.example/1",
            title="Python Dev",
            status="saved",
        )
        assert r3["success"] is True
        assert "transition_warning" in r3
        assert r3["entry"]["applied_at"] == "2026-12-10T12:00:00Z"
    finally:
        close_store_connections()


@pytest.mark.asyncio
async def test_compute_follow_ups_and_tool_annotations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    entries = [
        ApplicationEntry(
            canonical_url="https://jobs.example/overdue",
            source="remotive",
            title="Overdue Role",
            status=ApplicationStatus.APPLIED,
            updated_at=now - timedelta(days=2),
            follow_up_at=now - timedelta(hours=1),
        ),
        ApplicationEntry(
            canonical_url="https://jobs.example/soon",
            source="remotive",
            title="Due Soon Role",
            status=ApplicationStatus.INTERVIEW,
            updated_at=now - timedelta(days=1),
            follow_up_at=now + timedelta(days=3),
        ),
        ApplicationEntry(
            canonical_url="https://jobs.example/stale",
            source="remotive",
            title="Stale Role",
            status=ApplicationStatus.APPLIED,
            updated_at=now - timedelta(days=10),
        ),
        ApplicationEntry(
            canonical_url="https://jobs.example/rejected",
            source="remotive",
            title="Terminal Role",
            status=ApplicationStatus.REJECTED,
            updated_at=now - timedelta(days=20),
            follow_up_at=now - timedelta(days=5),
        ),
    ]
    res = server._compute_follow_ups(
        entries, now=now, due_within_days=7, stale_after_days=7
    )
    assert res["counts"] == {"overdue": 1, "due_soon": 1, "stale_active": 1}
    assert res["overdue"][0]["title"] == "Overdue Role"
    assert res["due_soon"][0]["title"] == "Due Soon Role"
    assert res["stale_active"][0]["title"] == "Stale Role"

    tools = {t.name: t for t in await server.mcp.list_tools()}
    ann = tools["get_follow_ups"].annotations
    assert (
        ann.read_only_hint,
        ann.idempotent_hint,
        ann.destructive_hint,
        ann.open_world_hint,
    ) == (
        True,
        True,
        False,
        False,
    )
    assert "ctx" not in (
        (tools["get_follow_ups"].input_schema or {}).get("properties") or {}
    )
