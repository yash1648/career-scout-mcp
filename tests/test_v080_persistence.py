"""v0.8.0 SQLite v10 persistence, migration, rollback and retention."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout.models import JobPosting
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore


def _document(store: SqliteStore, digest: str, name: str, *, activate: bool = False):
    return store.save_resume_document(
        content_sha256=digest,
        display_name=name,
        document_format="md",
        text=f"resume {name}",
        text_sha256=digest,
        text_chars=11,
        warnings=[],
        metadata={},
        evidence=[
            {
                "evidence_id": f"ev-{name}",
                "kind": "skill",
                "value": "Python",
                "status": "explicit",
                "source": {"section": "skills", "line_start": 1, "line_end": 1},
                "excerpt": "Python",
                "metadata": {},
            }
        ],
        activate=activate,
    )


def test_duplicate_digest_is_not_overwritten(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "scout.db", import_legacy=False)
    try:
        first, created = _document(store, "a" * 64, "one")
        assert created is True
        second, created_again = _document(store, "a" * 64, "renamed")
        assert created_again is False
        assert second["id"] == first["id"]
        assert second["display_name"] == "one"
        assert len(store.list_resume_documents()) == 1
    finally:
        store.close()


def test_active_version_is_unique_and_versions_are_isolated(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "scout.db", import_legacy=False)
    try:
        one, _ = _document(store, "b" * 64, "one", activate=True)
        two, _ = _document(store, "c" * 64, "two")
        assert store.set_active_resume_document(two["id"]) is True
        active = store.get_active_resume_document()
        assert active["id"] == two["id"]
        assert len(store.list_resume_evidence(one["id"])) == 1
        assert len(store.list_resume_evidence(two["id"])) == 1
        assert store.delete_resume_document(one["id"]) is True
        assert store.list_resume_evidence(one["id"]) == []
        assert len(store.list_resume_evidence(two["id"])) == 1
    finally:
        store.close()


def test_preparation_history_survives_resume_deletion(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "scout.db", import_legacy=False)
    try:
        document, _ = _document(store, "d" * 64, "one", activate=True)
        store.save_application_preparation(
            job_url="https://jobs.example/1",
            document_id=document["id"],
            kind="bundle",
            payload={"files": ["README.md"]},
        )
        store.delete_resume_document(document["id"])
        history = store.list_application_preparations()
        assert len(history) == 1
        assert history[0]["document_id"] is None
        assert history[0]["payload"]["files"] == ["README.md"]
    finally:
        store.close()


def test_v9_to_v10_migration_preserves_existing_data(tmp_path: Path) -> None:
    db = tmp_path / "scout.db"
    store = SqliteStore(db, import_legacy=False)
    store.save_job(
        "job-1",
        JobPosting(
            source="remotive",
            title="Engineer",
            url="https://jobs.example/1",
            description="Python",
        ),
        cached_at=datetime.now(UTC),
    )
    store.close()

    with sqlite3.connect(db) as conn:
        conn.executescript(
            "DROP TABLE resume_evidence;"
            "DROP TABLE application_preparations;"
            "DROP TABLE resume_documents;"
            "DROP TABLE resume_events;"
            "PRAGMA user_version = 9;"
        )
    upgraded = SqliteStore(db, import_legacy=False)
    try:
        assert upgraded.schema_version() == SQLITE_SCHEMA_VERSION == 10
        tables = {
            row[0]
            for row in upgraded._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "resume_documents",
            "resume_evidence",
            "application_preparations",
            "resume_events",
        } <= tables
        assert upgraded.load_job("job-1") is not None
    finally:
        upgraded.close()


def test_failed_v10_migration_rolls_back(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "scout.db"
    store = SqliteStore(db, import_legacy=False)
    store.close()
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "DROP TABLE resume_evidence;"
            "DROP TABLE application_preparations;"
            "DROP TABLE resume_documents;"
            "DROP TABLE resume_events;"
            "PRAGMA user_version = 9;"
        )

    def boom(self) -> None:
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr(SqliteStore, "_migrate_v9_to_v10_locked", boom)
    with pytest.raises(RuntimeError):
        SqliteStore(db, import_legacy=False)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "resume_documents" not in tables
