"""v1.0.0 Batch 3 database integrity, schema guard, backup, and restore tests."""

from __future__ import annotations

import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from career_scout import cli
from career_scout.models import JobPosting, now_utc
from career_scout.sqlite_store import (
    SQLITE_SCHEMA_VERSION,
    SqliteStore,
    restore_database,
)


def _sample_job(idx: int) -> JobPosting:
    return JobPosting(
        source="remotive",
        title=f"Python Engineer {idx}",
        company=f"Acme {idx}",
        url=f"https://example.com/jobs/{idx}",
        description="Python SQLite distributed systems",
    )


def test_rejects_newer_schema_version_and_corrupt_db(tmp_path: Path) -> None:
    newer_db = tmp_path / "newer.db"
    conn = sqlite3.connect(str(newer_db))
    conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="Unsupported database schema version"):
        SqliteStore(newer_db, import_legacy=False)

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"this is not a valid sqlite database header")
    with pytest.raises(sqlite3.DatabaseError):
        SqliteStore(corrupt_db, import_legacy=False)


def test_backup_while_writing_and_restore_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "career_scout.db"
    store = SqliteStore(db_path, import_legacy=False)
    for idx in range(25):
        store.save_job(f"remotive|{idx}", _sample_job(idx), cached_at=now_utc())

    errors: list[Exception] = []

    def writer() -> None:
        try:
            for idx in range(25, 75):
                store.save_job(f"remotive|{idx}", _sample_job(idx), cached_at=now_utc())
        except (sqlite3.Error, RuntimeError, ValueError) as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    backup_path = store.backup_database(tmp_path / "backups" / "snapshot.db")
    thread.join(timeout=10)
    assert not errors
    assert backup_path.is_file()
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600

    # Refuses to overwrite an existing destination
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"keep-me")
    with pytest.raises(FileExistsError):
        restore_database(backup_path, existing)
    assert existing.read_bytes() == b"keep-me"

    # Restores to a fresh path with integrity & FTS5 check
    restored_path = restore_database(backup_path, tmp_path / "restored" / "new.db")
    assert stat.S_IMODE(restored_path.stat().st_mode) == 0o600
    restored_store = SqliteStore(restored_path, import_legacy=False)
    try:
        assert (
            restored_store._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        )
        assert restored_store._conn.execute("PRAGMA foreign_key_check").fetchall() == []
        count = restored_store._conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
        assert count >= 25
        hits = restored_store.search_jobs_fts("SQLite", limit=10)
        assert len(hits) >= 1
    finally:
        restored_store.close()
        store.close()


def test_cli_db_backup_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    store = SqliteStore(
        tmp_path / "xdg" / "career-scout" / "career_scout.db", import_legacy=False
    )
    store.save_job("remotive|1", _sample_job(1), cached_at=now_utc())
    store.close()

    backup_file = tmp_path / "cli-backup.db"
    assert cli.main(["db", "backup", str(backup_file)]) == 0
    assert backup_file.is_file()

    restored_file = tmp_path / "cli-restored.db"
    assert cli.main(["db", "restore", str(backup_file), str(restored_file)]) == 0
    assert restored_file.is_file()
    capsys.readouterr()
