"""SQLite (WAL + FTS5) persistence backend with zero-data-loss JSON migration."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from career_scout.models import (
    JobPosting,
    ResumeProfile,
    canonicalize_url,
    now_utc,
    to_utc,
)

logger = logging.getLogger(__name__)

SQLITE_SCHEMA_VERSION = 5

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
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
    content_hash TEXT,
    times_seen INTEGER NOT NULL DEFAULT 1,
    possible_repost INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_jobs_canonical_url ON jobs(canonical_url);
CREATE INDEX IF NOT EXISTS idx_jobs_posted_at ON jobs(posted_at);

CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
    key UNINDEXED,
    title,
    company,
    locations_text,
    tags_text,
    description,
    content='jobs',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS jobs_ai AFTER INSERT ON jobs BEGIN
    INSERT INTO jobs_fts(rowid, key, title, company, locations_text, tags_text, description)
    VALUES (new.rowid, new.key, new.title, new.company, new.locations_text, new.tags_text, new.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_ad AFTER DELETE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, key, title, company, locations_text, tags_text, description)
    VALUES ('delete', old.rowid, old.key, old.title, old.company, old.locations_text, old.tags_text, old.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_au AFTER UPDATE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, key, title, company, locations_text, tags_text, description)
    VALUES ('delete', old.rowid, old.key, old.title, old.company, old.locations_text, old.tags_text, old.description);
    INSERT INTO jobs_fts(rowid, key, title, company, locations_text, tags_text, description)
    VALUES (new.rowid, new.key, new.title, new.company, new.locations_text, new.tags_text, new.description);
END;

CREATE TABLE IF NOT EXISTS profiles (
    key TEXT PRIMARY KEY,
    cached_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT 'default',
    is_default INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_profiles_name ON profiles(name);

CREATE TABLE IF NOT EXISTS applications (
    key TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    notes TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    cached_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    follow_up_at TEXT,
    next_action TEXT,
    profile_name TEXT,
    applied_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status);
CREATE INDEX IF NOT EXISTS idx_applications_updated_at ON applications(updated_at);
CREATE INDEX IF NOT EXISTS idx_applications_follow_up_at ON applications(follow_up_at);

CREATE TABLE IF NOT EXISTS application_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_key TEXT NOT NULL REFERENCES applications(key) ON DELETE CASCADE,
    canonical_url TEXT NOT NULL,
    status TEXT NOT NULL,
    notes TEXT NOT NULL,
    created_at TEXT NOT NULL,
    follow_up_at TEXT,
    next_action TEXT,
    profile_name TEXT
);

CREATE INDEX IF NOT EXISTS idx_app_events_key ON application_events(application_key);

CREATE TABLE IF NOT EXISTS seen_urls (
    canonical_url TEXT PRIMARY KEY,
    first_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL REFERENCES jobs(key) ON DELETE CASCADE,
    canonical_url TEXT NOT NULL,
    change_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    detected_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_changes_key ON job_changes(job_key);

CREATE TABLE IF NOT EXISTS ats_registry (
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
    categories_json TEXT NOT NULL DEFAULT '[]',
    india_jobs_count INTEGER NOT NULL DEFAULT 0,
    intern_jobs_count INTEGER NOT NULL DEFAULT 0,
    last_verified_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_fetched_at TEXT,
    etag TEXT,
    last_modified TEXT,
    content_hash TEXT,
    suspended INTEGER NOT NULL DEFAULT 0,
    suspended_reason TEXT,
    backoff_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, board_token)
);

CREATE INDEX IF NOT EXISTS idx_ats_registry_enabled ON ats_registry(enabled);
CREATE INDEX IF NOT EXISTS idx_ats_registry_active ON ats_registry(enabled, suspended);

CREATE TABLE IF NOT EXISTS source_sync_state (
    source_key TEXT PRIMARY KEY,
    last_fetched_at TEXT,
    last_success_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'unknown',
    etag TEXT,
    last_modified TEXT,
    content_hash TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    backoff_until TEXT,
    postings_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


def resolve_db_path(cache_root: Path) -> Path:
    """Resolve SQLite database path (honours ``CAREER_SCOUT_DB_PATH`` if set)."""
    env_db = os.environ.get("CAREER_SCOUT_DB_PATH", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    return cache_root / "career_scout.db"


def _restrict_permissions(db_path: Path) -> None:
    """Enforce 0700 on parent directory and 0600 on db, -wal, and -shm files."""
    with suppress(OSError):
        os.chmod(db_path.parent, 0o700)
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            with suppress(OSError):
                os.chmod(target, 0o600)


class SqliteStore:
    """Thread-safe SQLite (WAL + FTS5) store with idempotent legacy JSON import."""

    def __init__(self, db_path: Path, *, legacy_root: Path | None = None) -> None:
        self.db_path = db_path
        self.legacy_root = legacy_root or db_path.parent
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_db()
        except Exception:
            self._conn.close()
            raise

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._conn.executescript(_SCHEMA_SQL)
                self._conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")
            elif version < SQLITE_SCHEMA_VERSION:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                    if version < 2:
                        self._migrate_v1_to_v2_locked()
                    if version < 3:
                        self._migrate_v2_to_v3_locked()
                    if version < 4:
                        self._migrate_v3_to_v4_locked()
                    if version < 5:
                        self._migrate_v4_to_v5_locked()
                    self._conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

            self._migrate_legacy_json_locked()
            _restrict_permissions(self.db_path)

    def _migrate_v3_to_v4_locked(self) -> None:
        job_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        for col, col_type in (
            ("first_seen_at", "TEXT"),
            ("last_seen_at", "TEXT"),
            ("last_verified_at", "TEXT"),
            ("verify_status", "TEXT"),
            ("closed_at", "TEXT"),
            ("content_hash", "TEXT"),
            ("times_seen", "INTEGER NOT NULL DEFAULT 1"),
            ("possible_repost", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in job_cols:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {col_type}")
        self._conn.execute(
            "UPDATE jobs SET first_seen_at = COALESCE(first_seen_at, cached_at), "
            "last_seen_at = COALESCE(last_seen_at, cached_at)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_key TEXT NOT NULL REFERENCES jobs(key) ON DELETE CASCADE,
                canonical_url TEXT NOT NULL,
                change_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                detected_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_job_changes_key ON job_changes(job_key)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ats_registry (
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
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ats_registry_enabled ON ats_registry(enabled)"
        )

    def _migrate_v4_to_v5_locked(self) -> None:
        reg_cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(ats_registry)").fetchall()
        }
        for col, col_type in (
            ("categories_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("india_jobs_count", "INTEGER NOT NULL DEFAULT 0"),
            ("intern_jobs_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_verified_at", "TEXT"),
            ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("last_fetched_at", "TEXT"),
            ("etag", "TEXT"),
            ("last_modified", "TEXT"),
            ("content_hash", "TEXT"),
            ("suspended", "INTEGER NOT NULL DEFAULT 0"),
            ("suspended_reason", "TEXT"),
            ("backoff_until", "TEXT"),
        ):
            if col not in reg_cols:
                self._conn.execute(
                    f"ALTER TABLE ats_registry ADD COLUMN {col} {col_type}"
                )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ats_registry_active ON ats_registry(enabled, suspended)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS source_sync_state (
                source_key TEXT PRIMARY KEY,
                last_fetched_at TEXT,
                last_success_at TEXT,
                last_status TEXT NOT NULL DEFAULT 'unknown',
                etag TEXT,
                last_modified TEXT,
                content_hash TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                backoff_until TEXT,
                postings_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )

    def _migrate_v2_to_v3_locked(self) -> None:
        app_cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(applications)").fetchall()
        }
        for col in ("follow_up_at", "next_action", "profile_name", "applied_at"):
            if col not in app_cols:
                self._conn.execute(f"ALTER TABLE applications ADD COLUMN {col} TEXT")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_applications_follow_up_at ON applications(follow_up_at)"
        )
        ev_cols = {
            r["name"]
            for r in self._conn.execute(
                "PRAGMA table_info(application_events)"
            ).fetchall()
        }
        for col in ("follow_up_at", "next_action", "profile_name"):
            if col not in ev_cols:
                self._conn.execute(
                    f"ALTER TABLE application_events ADD COLUMN {col} TEXT"
                )

    def _migrate_v1_to_v2_locked(self) -> None:
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(profiles)").fetchall()
        }
        if "name" not in cols:
            self._conn.execute(
                "ALTER TABLE profiles ADD COLUMN name TEXT NOT NULL DEFAULT 'default'"
            )
        if "is_default" not in cols:
            self._conn.execute(
                "ALTER TABLE profiles ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_profiles_name ON profiles(name)"
        )

    def _migrate_legacy_json_locked(self) -> None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'legacy_json_migrated_at'"
        ).fetchone()
        if row is not None:
            return

        corrupt = 0
        self._conn.execute("BEGIN")
        try:
            # 1. Jobs
            jobs_dir = self.legacy_root / "jobs"
            if jobs_dir.is_dir():
                for path in sorted(jobs_dir.glob("*.json")):
                    parsed = self._read_legacy_envelope(path, "job")
                    if parsed is None:
                        corrupt += 1
                        continue
                    payload, cached_at = parsed
                    try:
                        job = JobPosting.model_validate(payload)
                    except Exception:  # noqa: BLE001  # tolerate corrupt legacy JSON
                        corrupt += 1
                        continue
                    self._upsert_job_locked(
                        path.stem, job, cached_at, ignore_existing=True
                    )

            # 2. Profiles
            profiles_dir = self.legacy_root / "profiles"
            if profiles_dir.is_dir():
                for path in sorted(profiles_dir.glob("*.json")):
                    parsed = self._read_legacy_envelope(path, "profile")
                    if parsed is None:
                        corrupt += 1
                        continue
                    payload, cached_at = parsed
                    try:
                        profile = ResumeProfile.model_validate(payload)
                    except Exception:  # noqa: BLE001  # tolerate corrupt legacy JSON
                        corrupt += 1
                        continue
                    self._conn.execute(
                        "INSERT OR IGNORE INTO profiles(key, cached_at, payload_json) VALUES (?, ?, ?)",
                        (
                            path.stem,
                            cached_at.isoformat(),
                            json.dumps(
                                profile.model_dump(mode="json"), ensure_ascii=False
                            ),
                        ),
                    )

            # 3. Applications
            apps_dir = self.legacy_root / "applications"
            if apps_dir.is_dir():
                for path in sorted(apps_dir.glob("*.json")):
                    parsed = self._read_legacy_envelope(path, "application")
                    if parsed is None:
                        corrupt += 1
                        continue
                    payload, cached_at = parsed
                    canon = str(payload.get("canonical_url") or "")
                    if not canon:
                        corrupt += 1
                        continue
                    canon = canonicalize_url(canon)
                    status = str(payload.get("status") or "new")
                    notes = str(payload.get("notes") or "")
                    source = str(payload.get("source") or "unknown")
                    title = str(payload.get("title") or "")
                    company = str(payload.get("company") or "")
                    updated_at = str(payload.get("updated_at") or cached_at.isoformat())
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO applications(
                            key, canonical_url, source, status, notes, title, company,
                            updated_at, cached_at, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            path.stem,
                            canon,
                            source,
                            status,
                            notes,
                            title,
                            company,
                            updated_at,
                            cached_at.isoformat(),
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                    if cur.rowcount:
                        self._conn.execute(
                            """
                            INSERT INTO application_events(
                                application_key, canonical_url, status, notes, created_at
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (path.stem, canon, status, notes, updated_at),
                        )

            # 4. Seen URLs
            seen_path = self.legacy_root / "seen_urls.json"
            if seen_path.is_file():
                try:
                    urls = json.loads(seen_path.read_text(encoding="utf-8"))
                    if isinstance(urls, list):
                        stamp = now_utc().isoformat()
                        for u in urls:
                            if isinstance(u, str) and u:
                                self._conn.execute(
                                    "INSERT OR IGNORE INTO seen_urls(canonical_url, first_seen_at) VALUES (?, ?)",
                                    (u, stamp),
                                )
                    else:
                        corrupt += 1
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    corrupt += 1

            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('legacy_json_migrated_at', ?)",
                (now_utc().isoformat(),),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('legacy_json_corrupt_count', ?)",
                (str(corrupt),),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        if corrupt:
            logger.warning(
                "Skipped %d corrupt legacy JSON entries during migration", corrupt
            )

    @staticmethod
    def _read_legacy_envelope(
        path: Path, expected_kind: str
    ) -> tuple[dict[str, Any], datetime] | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if (
            not isinstance(raw, dict)
            or type(raw.get("schema_version")) is not int
            or raw.get("schema_version") != 1
            or raw.get("kind") != expected_kind
        ):
            return None
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            return None
        try:
            cached_at = to_utc(datetime.fromisoformat(str(raw.get("cached_at", ""))))
        except (TypeError, ValueError):
            return None
        return payload, cached_at

    @staticmethod
    def _job_content_hash(job: JobPosting) -> str:
        basis = "|".join(
            [
                job.title.strip(),
                str(job.salary_min or ""),
                str(job.salary_max or ""),
                job.salary_currency or "",
                job.apply_url or "",
                job.description or "",
            ]
        )
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    def _upsert_job_locked(
        self,
        key: str,
        job: JobPosting,
        cached_at: datetime,
        *,
        ignore_existing: bool = False,
    ) -> None:
        now_iso = to_utc(cached_at).isoformat()
        new_hash = self._job_content_hash(job)
        payload_str = json.dumps(job.model_dump(mode="json"), ensure_ascii=False)
        posted_iso = to_utc(job.posted_at).isoformat() if job.posted_at else None

        existing = self._conn.execute(
            "SELECT payload_json, content_hash, first_seen_at FROM jobs WHERE key = ?",
            (key,),
        ).fetchone()

        if existing is not None:
            if ignore_existing:
                return
            old_payload = json.loads(existing["payload_json"])
            changes: list[tuple[str, str]] = []
            if (old_payload.get("apply_url") or None) != (job.apply_url or None):
                changes.append(("apply_url_changed", "Application URL updated"))
            if (
                old_payload.get("salary_min") != job.salary_min
                or old_payload.get("salary_max") != job.salary_max
                or old_payload.get("salary_currency") != job.salary_currency
            ):
                changes.append(("salary_changed", "Disclosed salary fields changed"))
            if (
                existing["content_hash"]
                and existing["content_hash"] != new_hash
                and (old_payload.get("description") or "") != (job.description or "")
            ):
                changes.append(
                    ("description_changed", "Job description content changed")
                )

            self._conn.execute(
                """
                UPDATE jobs SET
                    source = ?, canonical_url = ?, title = ?, company = ?,
                    locations_text = ?, tags_text = ?, description = ?,
                    posted_at = ?, cached_at = ?, payload_json = ?,
                    last_seen_at = ?, content_hash = ?,
                    times_seen = times_seen + 1
                WHERE key = ?
                """,
                (
                    job.source,
                    job.canonical_url,
                    job.title,
                    job.company or "",
                    " ".join(job.locations),
                    " ".join([*job.tags, *job.skill_hints]),
                    job.description or "",
                    posted_iso,
                    now_iso,
                    payload_str,
                    now_iso,
                    new_hash,
                    key,
                ),
            )
            for ctype, summary in changes:
                self._conn.execute(
                    """
                    INSERT INTO job_changes(job_key, canonical_url, change_type, summary, detected_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (key, job.canonical_url, ctype, summary, now_iso),
                )
            return

        # Detect possible repost: new URL matching a previously confirmed-closed listing
        possible_repost = 0
        if job.company:
            closed_match = self._conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE source = ? AND lower(company) = lower(?) AND lower(title) = lower(?)
                  AND closed_at IS NOT NULL AND key != ?
                LIMIT 1
                """,
                (job.source, job.company, job.title, key),
            ).fetchone()
            if closed_match is not None:
                possible_repost = 1

        self._conn.execute(
            """
            INSERT INTO jobs(
                key, source, canonical_url, title, company, locations_text,
                tags_text, description, posted_at, cached_at, payload_json,
                first_seen_at, last_seen_at, content_hash, times_seen, possible_repost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                key,
                job.source,
                job.canonical_url,
                job.title,
                job.company or "",
                " ".join(job.locations),
                " ".join([*job.tags, *job.skill_hints]),
                job.description or "",
                posted_iso,
                now_iso,
                payload_str,
                now_iso,
                now_iso,
                new_hash,
                possible_repost,
            ),
        )
        if possible_repost:
            self._conn.execute(
                """
                INSERT INTO job_changes(job_key, canonical_url, change_type, summary, detected_at)
                VALUES (?, ?, 'reposted', 'Matches a previously closed posting from the same source/company/title', ?)
                """,
                (key, job.canonical_url, now_iso),
            )

    def record_job_verification(
        self,
        key: str | None,
        *,
        status: str,
        checked_at: datetime,
        canonical_url: str | None = None,
    ) -> None:
        checked_iso = to_utc(checked_at).isoformat()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                rows = self._conn.execute(
                    """
                    SELECT key, canonical_url, closed_at FROM jobs
                    WHERE (key = ? OR canonical_url = ?)
                    AND (last_verified_at IS NULL OR last_verified_at < ?)
                    """,
                    (key, canonical_url, checked_iso),
                ).fetchall()
                for row in rows:
                    previous = row["closed_at"]
                    closure = previous
                    if status == "confirmed_closed":
                        closure = previous or checked_iso
                    elif status == "confirmed_live":
                        closure = None
                    self._conn.execute(
                        "UPDATE jobs SET last_verified_at = ?, verify_status = ?, "
                        "closed_at = ? WHERE key = ?",
                        (checked_iso, status, closure, row["key"]),
                    )
                    if previous != closure:
                        change = "closed" if closure else "reopened"
                        self._conn.execute(
                            """
                            INSERT INTO job_changes(
                                job_key, canonical_url, change_type, summary, detected_at
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                row["key"],
                                row["canonical_url"],
                                change,
                                status,
                                checked_iso,
                            ),
                        )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_job_lifecycle(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, first_seen_at, last_seen_at, last_verified_at,
                       verify_status, closed_at, content_hash, times_seen, possible_repost
                FROM jobs WHERE key = ?
                """,
                (key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_job_changes(self, key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT change_type, summary, detected_at
                FROM job_changes WHERE job_key = ? ORDER BY id ASC
                """,
                (key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_ats_registry_board(
        self,
        *,
        company_name: str,
        company_website: str | None,
        provider: str,
        board_token: str,
        board_url: str,
        discovery_provenance: str,
        enabled: bool = False,
        health_status: str = "unknown",
        categories: list[str] | None = None,
        india_jobs_count: int = 0,
        intern_jobs_count: int = 0,
        last_verified_at: str | None = None,
    ) -> dict[str, Any]:
        now_iso = now_utc().isoformat()
        cats_json = json.dumps(sorted(set(categories or [])))
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    """
                    INSERT INTO ats_registry(
                        company_name, company_website, provider, board_token, board_url,
                        discovery_provenance, enabled, health_status, categories_json,
                        india_jobs_count, intern_jobs_count, last_verified_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(provider, board_token) DO UPDATE SET
                        company_name = COALESCE(NULLIF(excluded.company_name, ''), ats_registry.company_name),
                        company_website = COALESCE(excluded.company_website, ats_registry.company_website),
                        board_url = excluded.board_url,
                        categories_json = CASE
                            WHEN excluded.categories_json != '[]' THEN excluded.categories_json
                            ELSE ats_registry.categories_json
                        END,
                        india_jobs_count = CASE
                            WHEN excluded.last_verified_at IS NOT NULL THEN excluded.india_jobs_count
                            ELSE ats_registry.india_jobs_count
                        END,
                        intern_jobs_count = CASE
                            WHEN excluded.last_verified_at IS NOT NULL THEN excluded.intern_jobs_count
                            ELSE ats_registry.intern_jobs_count
                        END,
                        last_verified_at = COALESCE(excluded.last_verified_at, ats_registry.last_verified_at),
                        updated_at = excluded.updated_at
                    """,
                    (
                        company_name,
                        company_website,
                        provider,
                        board_token,
                        board_url,
                        discovery_provenance,
                        int(enabled),
                        health_status,
                        cats_json,
                        int(india_jobs_count),
                        int(intern_jobs_count),
                        last_verified_at,
                        now_iso,
                        now_iso,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM ats_registry WHERE provider = ? AND board_token = ?",
                    (provider, board_token),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self._decode_ats_row(row) if row is not None else {}

    @staticmethod
    def _decode_ats_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled", 0))
        d["suspended"] = bool(d.get("suspended", 0))
        try:
            d["categories"] = json.loads(d.get("categories_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            d["categories"] = []
        return d

    def set_ats_board_enabled(
        self, provider: str, board_token: str, *, enabled: bool
    ) -> bool:
        now_iso = now_utc().isoformat()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE ats_registry SET enabled = ?, updated_at = ? WHERE provider = ? AND board_token = ?",
                (int(enabled), now_iso, provider, board_token),
            )
        return cur.rowcount > 0

    def record_ats_board_result(
        self,
        provider: str,
        board_token: str,
        *,
        status: str,
        india_jobs_count: int | None = None,
        intern_jobs_count: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        content_hash: str | None = None,
        error: str | None = None,
        persistent_invalid: bool = False,
    ) -> dict[str, Any]:
        """Update ATS board health, ETag/hash, backoff, or suspension without altering user `enabled`."""
        now_dt = now_utc()
        now_iso = now_dt.isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ats_registry WHERE provider = ? AND board_token = ?",
                (provider, board_token),
            ).fetchone()
            if row is None:
                return {}
            prev_failures = int(row["consecutive_failures"] or 0)
            if status in ("ok", "empty", "not_modified"):
                new_health = (
                    row["health_status"] if status == "not_modified" else status
                )
                self._conn.execute(
                    """
                    UPDATE ats_registry SET
                        health_status = ?,
                        last_success_at = ?,
                        last_verified_at = ?,
                        last_fetched_at = ?,
                        consecutive_failures = 0,
                        suspended = 0,
                        suspended_reason = NULL,
                        backoff_until = NULL,
                        last_error = NULL,
                        etag = COALESCE(?, etag),
                        last_modified = COALESCE(?, last_modified),
                        content_hash = COALESCE(?, content_hash),
                        india_jobs_count = COALESCE(?, india_jobs_count),
                        intern_jobs_count = COALESCE(?, intern_jobs_count),
                        updated_at = ?
                    WHERE provider = ? AND board_token = ?
                    """,
                    (
                        new_health,
                        now_iso,
                        now_iso,
                        now_iso,
                        etag,
                        last_modified,
                        content_hash,
                        india_jobs_count,
                        intern_jobs_count,
                        now_iso,
                        provider,
                        board_token,
                    ),
                )
            else:
                failures = prev_failures + 1
                backoff_s = min(3600, 60 * (2 ** min(failures - 1, 6)))
                backoff_iso = (now_dt + timedelta(seconds=backoff_s)).isoformat()
                suspend = (
                    1
                    if (persistent_invalid and failures >= 3)
                    else int(row["suspended"] or 0)
                )
                suspend_reason = (
                    (error or f"Persistent invalid board ({status})")[:240]
                    if suspend
                    else row["suspended_reason"]
                )
                self._conn.execute(
                    """
                    UPDATE ats_registry SET
                        health_status = ?,
                        last_failure_at = ?,
                        last_fetched_at = ?,
                        last_error = ?,
                        consecutive_failures = ?,
                        backoff_until = ?,
                        suspended = ?,
                        suspended_reason = ?,
                        updated_at = ?
                    WHERE provider = ? AND board_token = ?
                    """,
                    (
                        status,
                        now_iso,
                        now_iso,
                        (error or status)[:240],
                        failures,
                        backoff_iso,
                        suspend,
                        suspend_reason,
                        now_iso,
                        provider,
                        board_token,
                    ),
                )
            updated = self._conn.execute(
                "SELECT * FROM ats_registry WHERE provider = ? AND board_token = ?",
                (provider, board_token),
            ).fetchone()
        return self._decode_ats_row(updated) if updated is not None else {}

    def list_ats_registry(
        self, *, enabled_only: bool = False, exclude_suspended: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if enabled_only:
            clauses.append("enabled = 1")
        if exclude_suspended:
            clauses.append("suspended = 0")
        sql = "SELECT * FROM ats_registry"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY company_name ASC, provider ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [self._decode_ats_row(r) for r in rows]

    def get_source_sync_state(self, source_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM source_sync_state WHERE source_key = ?",
                (source_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def upsert_source_sync_state(
        self,
        source_key: str,
        *,
        status: str,
        etag: str | None = None,
        last_modified: str | None = None,
        content_hash: str | None = None,
        postings_count: int | None = None,
        backoff_seconds: int | None = None,
    ) -> dict[str, Any]:
        now_dt = now_utc()
        now_iso = now_dt.isoformat()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM source_sync_state WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            prev_failures = (
                int(existing["consecutive_failures"] or 0) if existing else 0
            )
            if status in ("ok", "empty", "not_modified"):
                failures = 0
                backoff_until = None
                last_success_at = now_iso
            else:
                failures = prev_failures + 1
                delay = (
                    backoff_seconds
                    if backoff_seconds is not None
                    else min(1800, 30 * (2 ** min(failures - 1, 6)))
                )
                backoff_until = (now_dt + timedelta(seconds=delay)).isoformat()
                last_success_at = existing["last_success_at"] if existing else None

            self._conn.execute(
                """
                INSERT INTO source_sync_state(
                    source_key, last_fetched_at, last_success_at, last_status,
                    etag, last_modified, content_hash, consecutive_failures,
                    backoff_until, postings_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    last_fetched_at = excluded.last_fetched_at,
                    last_success_at = COALESCE(excluded.last_success_at, source_sync_state.last_success_at),
                    last_status = excluded.last_status,
                    etag = COALESCE(excluded.etag, source_sync_state.etag),
                    last_modified = COALESCE(excluded.last_modified, source_sync_state.last_modified),
                    content_hash = COALESCE(excluded.content_hash, source_sync_state.content_hash),
                    consecutive_failures = excluded.consecutive_failures,
                    backoff_until = excluded.backoff_until,
                    postings_count = COALESCE(excluded.postings_count, source_sync_state.postings_count),
                    updated_at = excluded.updated_at
                """,
                (
                    source_key,
                    now_iso,
                    last_success_at,
                    status,
                    etag,
                    last_modified,
                    content_hash,
                    failures,
                    backoff_until,
                    postings_count
                    if postings_count is not None
                    else (existing["postings_count"] if existing else 0),
                    now_iso,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM source_sync_state WHERE source_key = ?",
                (source_key,),
            ).fetchone()
        return dict(row) if row is not None else {}

    def seed_curated_ats_registry(
        self,
        entries: list[dict[str, Any]],
        *,
        enable_seeded: bool = False,
    ) -> int:
        """Idempotently seed curated ATS entries without overwriting user `enabled` choices."""
        now_iso = now_utc().isoformat()
        inserted = 0
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for entry in entries:
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO ats_registry(
                            company_name, company_website, provider, board_token, board_url,
                            discovery_provenance, enabled, health_status, categories_json,
                            india_jobs_count, intern_jobs_count, last_verified_at,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry["company_name"],
                            entry.get("company_website"),
                            entry["provider"],
                            entry["board_token"],
                            entry["board_url"],
                            entry.get("discovery_provenance", "curated_verified"),
                            int(enable_seeded),
                            entry.get("health_status", "ok"),
                            json.dumps(sorted(set(entry.get("categories") or []))),
                            int(entry.get("india_jobs_count") or 0),
                            int(entry.get("intern_jobs_count") or 0),
                            entry.get("last_verified_at"),
                            now_iso,
                            now_iso,
                        ),
                    )
                    inserted += cur.rowcount
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return inserted

    def save_job(self, key: str, job: JobPosting, *, cached_at: datetime) -> Path:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._upsert_job_locked(key, job, cached_at)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return self.db_path

    def save_jobs(
        self, items: list[tuple[str, JobPosting]], *, cached_at: datetime
    ) -> list[Path]:
        if not items:
            return []
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for key, job in items:
                    self._upsert_job_locked(key, job, cached_at)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return [self.db_path] * len(items)

    def load_job(self, key: str) -> tuple[dict[str, Any], datetime] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, cached_at FROM jobs WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), to_utc(
            datetime.fromisoformat(row["cached_at"])
        )

    def find_job_by_url(
        self, canonical_url: str
    ) -> tuple[dict[str, Any], datetime] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, cached_at FROM jobs WHERE canonical_url = ? ORDER BY cached_at DESC LIMIT 1",
                (canonical_url,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), to_utc(
            datetime.fromisoformat(row["cached_at"])
        )

    def iter_jobs(self) -> list[tuple[dict[str, Any], datetime]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json, cached_at FROM jobs ORDER BY key ASC"
            ).fetchall()
        return [
            (
                json.loads(r["payload_json"]),
                to_utc(datetime.fromisoformat(r["cached_at"])),
            )
            for r in rows
        ]

    def search_jobs_fts(
        self, query: str, *, limit: int = 50, offset: int = 0, max_scan: int = 500
    ) -> list[dict[str, Any]]:
        """Search cached jobs via FTS5 BM25 with punctuation-sensitive post-filtering.

        Scans up to ``max_scan`` BM25-ordered candidates, applies boundary-aware
        ``skills.match_query_to_job`` post-filtering, and then applies ``offset`` and
        ``limit`` pagination so irrelevant FTS5 token collisions never truncate pages.
        """
        import re

        from career_scout.skills import match_query_to_job, parse_query_intent

        scan_limit = min(500, max(0, max_scan))
        if not scan_limit or limit <= 0 or not query.strip():
            return []
        intent = parse_query_intent(query)
        from career_scout.skills import SKILL_ALIASES, canonicalize_skill

        groups = []
        for term in (*intent.skills, *intent.required_terms):
            canonical = canonicalize_skill(term)
            alternatives = [term, canonical]
            alternatives.extend(k for k, v in SKILL_ALIASES.items() if v == canonical)
            groups.append(alternatives)
        if intent.role_phrases and not intent.skills:
            if intent.is_intern:
                groups.append(
                    (
                        *intent.role_phrases,
                        "intern",
                        "internship",
                        "co-op",
                        "university placement",
                    )
                )
            else:
                groups.append(intent.role_phrases)
        if not intent.role_phrases and intent.other_terms:
            groups.extend((term,) for term in intent.other_terms)
        if not groups and not (intent.excluded_terms or intent.seniority):
            groups.append((query,))
        expressions = []
        for alternatives in groups:
            phrases = dict.fromkeys(
                " ".join(re.findall(r"[^\W_]+", term.casefold()))
                for term in alternatives
            )
            if any(phrases):
                expressions.append(
                    "("
                    + " OR ".join(f'"{phrase}"' for phrase in phrases if phrase)
                    + ")"
                )
        fts_expr = " AND ".join(expressions)
        with self._lock:
            if fts_expr:
                rows = self._conn.execute(
                    """
                    SELECT j.payload_json
                    FROM jobs_fts f
                    JOIN jobs j ON j.rowid = f.rowid
                    WHERE jobs_fts MATCH ?
                    ORDER BY bm25(jobs_fts), j.rowid
                    LIMIT ?
                    """,
                    (fts_expr, scan_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM jobs ORDER BY cached_at DESC, rowid LIMIT ?",
                    (scan_limit,),
                ).fetchall()

        filtered: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            if match_query_to_job(intent, payload):
                filtered.append(payload)

        start = max(0, offset)
        return filtered[start : start + max(0, limit)]

    def delete_job(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE key = ?", (key,))
        return cur.rowcount > 0

    def save_profile(
        self,
        key: str,
        profile: ResumeProfile,
        *,
        cached_at: datetime,
        name: str = "default",
        set_default: bool = False,
    ) -> Path:
        payload = json.dumps(profile.model_dump(mode="json"), ensure_ascii=False)
        clean_name = name.strip() or "default"
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                if set_default:
                    self._conn.execute(
                        "UPDATE profiles SET is_default = 0 WHERE is_default = 1"
                    )
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO profiles(
                        key, cached_at, payload_json, name, is_default
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        to_utc(cached_at).isoformat(),
                        payload,
                        clean_name,
                        1 if set_default else 0,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return self.db_path

    def load_profile(self, key: str) -> tuple[dict[str, Any], datetime] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, cached_at FROM profiles WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), to_utc(
            datetime.fromisoformat(row["cached_at"])
        )

    def load_latest_profile(
        self, *, profile_name: str | None = None
    ) -> tuple[dict[str, Any], datetime] | None:
        with self._lock:
            if profile_name:
                row = self._conn.execute(
                    "SELECT payload_json, cached_at FROM profiles WHERE name = ? ORDER BY cached_at DESC LIMIT 1",
                    (profile_name.strip(),),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT payload_json, cached_at FROM profiles ORDER BY is_default DESC, cached_at DESC LIMIT 1"
                ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), to_utc(
            datetime.fromisoformat(row["cached_at"])
        )

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, is_default, cached_at, payload_json FROM profiles ORDER BY is_default DESC, cached_at DESC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            data = json.loads(r["payload_json"])
            skills = data.get("skills") or []
            out.append(
                {
                    "name": r["name"],
                    "is_default": bool(r["is_default"]),
                    "skills_count": len(skills) if isinstance(skills, list) else 0,
                    "years_experience": data.get("years_experience"),
                    "seniority_band": data.get("seniority_band"),
                    "cached_at": r["cached_at"],
                }
            )
        return out

    def delete_profile(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM profiles WHERE key = ?", (key,))
        return cur.rowcount > 0

    def save_application(
        self,
        key: str,
        *,
        canonical_url: str,
        source: str,
        status: str,
        notes: str,
        title: str,
        company: str,
        updated_at: datetime,
        cached_at: datetime,
        payload: dict[str, Any],
        follow_up_at: datetime | None = None,
        next_action: str | None = None,
        profile_name: str | None = None,
        applied_at: datetime | None = None,
    ) -> Path:
        follow_str = to_utc(follow_up_at).isoformat() if follow_up_at else None
        applied_str = to_utc(applied_at).isoformat() if applied_at else None
        updated_str = to_utc(updated_at).isoformat()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                existing = self._conn.execute(
                    "SELECT status, notes, follow_up_at, next_action, profile_name, applied_at FROM applications WHERE key = ?",
                    (key,),
                ).fetchone()
                # Auto-stamp applied_at on first transition to 'applied' and preserve thereafter
                existing_applied = existing["applied_at"] if existing else None
                final_applied = existing_applied or applied_str
                if final_applied is None and status == "applied":
                    final_applied = updated_str

                final_payload = dict(payload)
                final_payload["applied_at"] = final_applied

                self._conn.execute(
                    """
                    INSERT INTO applications(
                        key, canonical_url, source, status, notes, title, company,
                        updated_at, cached_at, payload_json,
                        follow_up_at, next_action, profile_name, applied_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        canonical_url = excluded.canonical_url,
                        source = excluded.source,
                        status = excluded.status,
                        notes = excluded.notes,
                        title = excluded.title,
                        company = excluded.company,
                        updated_at = excluded.updated_at,
                        cached_at = excluded.cached_at,
                        payload_json = excluded.payload_json,
                        follow_up_at = excluded.follow_up_at,
                        next_action = excluded.next_action,
                        profile_name = excluded.profile_name,
                        applied_at = COALESCE(applications.applied_at, excluded.applied_at)
                    """,
                    (
                        key,
                        canonical_url,
                        source,
                        status,
                        notes,
                        title,
                        company,
                        updated_str,
                        to_utc(cached_at).isoformat(),
                        json.dumps(final_payload, ensure_ascii=False),
                        follow_str,
                        next_action,
                        profile_name,
                        final_applied,
                    ),
                )
                # Idempotent: only append event when new or tracked fields changed
                changed = existing is None or (
                    existing["status"] != status
                    or existing["notes"] != notes
                    or existing["follow_up_at"] != follow_str
                    or existing["next_action"] != next_action
                    or existing["profile_name"] != profile_name
                )
                if changed:
                    self._conn.execute(
                        """
                        INSERT INTO application_events(
                            application_key, canonical_url, status, notes, created_at,
                            follow_up_at, next_action, profile_name
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            key,
                            canonical_url,
                            status,
                            notes,
                            updated_str,
                            follow_str,
                            next_action,
                            profile_name,
                        ),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return self.db_path

    def list_all_application_events(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT application_key, canonical_url, status, notes, created_at, follow_up_at, next_action, profile_name "
                "FROM application_events ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def load_application(self, key: str) -> tuple[dict[str, Any], datetime] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, cached_at FROM applications WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), to_utc(
            datetime.fromisoformat(row["cached_at"])
        )

    def list_applications(
        self, *, status: str | None = None
    ) -> list[tuple[dict[str, Any], datetime]]:
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT payload_json, cached_at FROM applications ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json, cached_at FROM applications WHERE status = ? ORDER BY updated_at DESC",
                    (status,),
                ).fetchall()
        return [
            (
                json.loads(r["payload_json"]),
                to_utc(datetime.fromisoformat(r["cached_at"])),
            )
            for r in rows
        ]

    def list_application_events(self, key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT canonical_url, status, notes, created_at FROM application_events WHERE application_key = ? ORDER BY id ASC",
                (key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_application(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM applications WHERE key = ?", (key,))
        return cur.rowcount > 0

    def load_seen_urls(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT canonical_url FROM seen_urls").fetchall()
        return {r["canonical_url"] for r in rows}

    def save_seen_urls(self, urls: set[str]) -> None:
        if not urls:
            return
        stamp = now_utc().isoformat()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for u in sorted(urls):
                    self._conn.execute(
                        "INSERT OR IGNORE INTO seen_urls(canonical_url, first_seen_at) VALUES (?, ?)",
                        (u, stamp),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def prune_expired(
        self, *, job_ttl: timedelta, profile_ttl: timedelta, now: datetime
    ) -> int:
        stamp = to_utc(now)
        job_cutoff = (stamp - job_ttl).isoformat()
        profile_cutoff = (stamp - profile_ttl).isoformat()
        with self._lock:
            c1 = self._conn.execute(
                "DELETE FROM jobs WHERE cached_at < ?", (job_cutoff,)
            ).rowcount
            c2 = self._conn.execute(
                "DELETE FROM profiles WHERE cached_at < ?", (profile_cutoff,)
            ).rowcount
        return int(c1 + c2)

    def meta_value(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def close(self) -> None:
        with self._lock, suppress(sqlite3.Error):
            self._conn.close()


_STORE_LOCK = threading.Lock()
_STORES: dict[Path, SqliteStore] = {}


def get_sqlite_store(root: Path) -> SqliteStore:
    """Return a cached SqliteStore for ``root`` (keyed by resolved DB path)."""
    db_path = resolve_db_path(root).resolve()
    with _STORE_LOCK:
        store = _STORES.get(db_path)
        if store is None:
            store = SqliteStore(db_path, legacy_root=root)
            _STORES[db_path] = store
        return store


def close_all_stores() -> None:
    """Close all cached SqliteStore connections."""
    with _STORE_LOCK:
        for store in _STORES.values():
            store.close()
        _STORES.clear()
