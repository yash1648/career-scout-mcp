"""SQLite (WAL + FTS5) persistence backend with zero-data-loss JSON migration."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
from collections.abc import Iterable, Iterator
from contextlib import closing, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from career_scout.models import (
    JobPosting,
    ResumeProfile,
    canonicalize_url,
    now_utc,
    to_utc,
)
from career_scout.skills import (
    SKILL_FEATURE_VERSION,
    compute_skill_content_digest,
    extract_job_skill_features,
)

logger = logging.getLogger(__name__)

SQLITE_SCHEMA_VERSION = 10

_REPOST_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_jobs_closed_identity
ON jobs(source, lower(company), lower(title)) WHERE closed_at IS NOT NULL
"""

# v10: additive application-intelligence tables. No existing table is altered.
_APPLICATION_INTELLIGENCE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS resume_documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content_sha256 TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        format TEXT NOT NULL,
        text TEXT NOT NULL,
        text_sha256 TEXT NOT NULL,
        text_chars INTEGER NOT NULL,
        imported_at TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 0,
        source_path TEXT,
        warnings_json TEXT NOT NULL DEFAULT '[]',
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )""",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_resume_active "
        "ON resume_documents(is_active) WHERE is_active = 1"
    ),
    "CREATE INDEX IF NOT EXISTS idx_resume_imported ON resume_documents(imported_at)",
    """CREATE TABLE IF NOT EXISTS resume_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL
            REFERENCES resume_documents(id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        status TEXT NOT NULL,
        source_section TEXT NOT NULL,
        source_line_start INTEGER NOT NULL DEFAULT 0,
        source_line_end INTEGER NOT NULL DEFAULT 0,
        excerpt TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(document_id, evidence_id)
    )""",
    (
        "CREATE INDEX IF NOT EXISTS idx_resume_evidence_doc "
        "ON resume_evidence(document_id, kind)"
    ),
    """CREATE TABLE IF NOT EXISTS application_preparations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_url TEXT NOT NULL,
        document_id INTEGER
            REFERENCES resume_documents(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    (
        "CREATE INDEX IF NOT EXISTS idx_app_prep_job "
        "ON application_preparations(job_url, created_at)"
    ),
    """CREATE TABLE IF NOT EXISTS resume_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER,
        action TEXT NOT NULL,
        created_at TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}'
    )""",
)

_SEMANTIC_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS job_embeddings (
        job_key TEXT PRIMARY KEY REFERENCES jobs(key) ON DELETE CASCADE,
        index_id TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        vector BLOB NOT NULL CHECK(typeof(vector) = 'blob' AND length(vector) = 1536)
    )""",
    """CREATE TABLE IF NOT EXISTS embedding_generation (
        id INTEGER PRIMARY KEY CHECK(id = 1),
        epoch INTEGER NOT NULL
    )""",
    "INSERT OR IGNORE INTO embedding_generation VALUES (1, 0)",
    """CREATE TRIGGER IF NOT EXISTS jobs_embeddings_invalidate
    AFTER UPDATE OF title, description ON jobs
    WHEN old.title IS NOT new.title OR old.description IS NOT new.description
    BEGIN
        DELETE FROM job_embeddings WHERE job_key = new.key;
    END""",
    "CREATE INDEX IF NOT EXISTS idx_jobs_analytics ON jobs(COALESCE(posted_at, cached_at))",
    _REPOST_INDEX_SQL,
)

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

CREATE TABLE IF NOT EXISTS saved_searches (
    search_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    profile_name TEXT NOT NULL DEFAULT 'default',
    query TEXT NOT NULL,
    skills_json TEXT NOT NULL DEFAULT '[]',
    location TEXT,
    seniority TEXT,
    employment_type TEXT,
    explicit_sources_json TEXT,
    min_score REAL NOT NULL DEFAULT 0.0,
    include_review_required INTEGER NOT NULL DEFAULT 0,
    interval_minutes INTEGER NOT NULL DEFAULT 360,
    enabled INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0,
    notify_on_new INTEGER NOT NULL DEFAULT 1,
    notify_on_review INTEGER NOT NULL DEFAULT 0,
    notify_on_change INTEGER NOT NULL DEFAULT 0,
    initial_digest INTEGER NOT NULL DEFAULT 0,
    baseline_completed INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    next_run_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    backoff_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_saved_searches_due ON saved_searches(enabled, paused, next_run_at);

CREATE TABLE IF NOT EXISTS monitoring_runs (
    run_id TEXT PRIMARY KEY,
    search_id TEXT NOT NULL REFERENCES saved_searches(search_id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    jobs_fetched INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    closed_count INTEGER NOT NULL DEFAULT 0,
    newly_eligible_count INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_monitoring_runs_search ON monitoring_runs(search_id, started_at DESC);

CREATE TABLE IF NOT EXISTS scheduler_leases (
    search_id TEXT PRIMARY KEY REFERENCES saved_searches(search_id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_observations (
    search_id TEXT NOT NULL REFERENCES saved_searches(search_id) ON DELETE CASCADE,
    canonical_url TEXT NOT NULL,
    job_key TEXT,
    content_hash TEXT,
    eligibility TEXT NOT NULL DEFAULT 'unknown',
    score REAL NOT NULL DEFAULT 0.0,
    verify_status TEXT,
    first_observed_at TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    PRIMARY KEY (search_id, canonical_url)
);

CREATE TABLE IF NOT EXISTS notification_outbox (
    notification_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    destination TEXT NOT NULL DEFAULT 'local',
    search_id TEXT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'unread',
    delivery_status TEXT NOT NULL DEFAULT 'delivered',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    delivered_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notification_outbox_status ON notification_outbox(status, created_at DESC);

CREATE TABLE IF NOT EXISTS notification_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id TEXT NOT NULL REFERENCES notification_outbox(notification_id) ON DELETE CASCADE,
    destination TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_preferences (
    pref_key TEXT PRIMARY KEY,
    desktop_enabled INTEGER NOT NULL DEFAULT 0,
    quiet_hours_start TEXT,
    quiet_hours_end TEXT,
    timezone_name TEXT NOT NULL DEFAULT 'UTC',
    digest_frequency TEXT NOT NULL DEFAULT 'daily',
    last_digest_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    period_type TEXT NOT NULL,
    period_key TEXT NOT NULL,
    cohort_key TEXT NOT NULL,
    cohort_json TEXT NOT NULL,
    source_coverage_json TEXT NOT NULL,
    total_jobs INTEGER NOT NULL,
    analyzable_descriptions INTEGER NOT NULL,
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(period_type, period_key, cohort_key)
);

CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup ON market_snapshots(cohort_key, period_type, period_key);

CREATE TABLE IF NOT EXISTS job_skill_features (
    job_key TEXT PRIMARY KEY REFERENCES jobs(key) ON DELETE CASCADE,
    feature_version TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    all_skills_json TEXT NOT NULL,
    required_skills_json TEXT NOT NULL,
    preferred_skills_json TEXT NOT NULL,
    computed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_skill_features_ver ON job_skill_features(feature_version);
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

    def __init__(
        self,
        db_path: Path,
        *,
        legacy_root: Path | None = None,
        import_legacy: bool = True,
    ) -> None:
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
            self._init_db(import_legacy=import_legacy)
        except Exception:
            self._conn.close()
            raise

    def _init_db(self, *, import_legacy: bool) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SQLITE_SCHEMA_VERSION:
                raise ValueError(
                    f"Unsupported database schema version {version} "
                    f"(max supported: {SQLITE_SCHEMA_VERSION})"
                )
            if version == 0:
                try:
                    self._conn.executescript("BEGIN IMMEDIATE; " + _SCHEMA_SQL)
                    self._migrate_v8_to_v9_locked()
                    self._migrate_v9_to_v10_locked()
                    self._conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")
                    self._conn.execute("COMMIT")
                except Exception:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise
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
                    if version < 6:
                        self._migrate_v5_to_v6_locked()
                    if version < 7:
                        self._migrate_v6_to_v7_locked()
                    if version < 8:
                        self._migrate_v7_to_v8_locked()
                    if version < 9:
                        self._migrate_v8_to_v9_locked()
                    if version < 10:
                        self._migrate_v9_to_v10_locked()
                    self._conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

            if import_legacy:
                self._migrate_legacy_json_locked()
            _restrict_permissions(self.db_path)

    def _migrate_v8_to_v9_locked(self) -> None:
        for statement in _SEMANTIC_SCHEMA:
            self._conn.execute(statement)

    def _migrate_v9_to_v10_locked(self) -> None:
        for statement in _APPLICATION_INTELLIGENCE_SCHEMA:
            self._conn.execute(statement)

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

    def _migrate_v5_to_v6_locked(self) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS saved_searches (
                search_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                profile_name TEXT NOT NULL DEFAULT 'default',
                query TEXT NOT NULL,
                skills_json TEXT NOT NULL DEFAULT '[]',
                location TEXT,
                seniority TEXT,
                employment_type TEXT,
                explicit_sources_json TEXT,
                min_score REAL NOT NULL DEFAULT 0.0,
                include_review_required INTEGER NOT NULL DEFAULT 0,
                interval_minutes INTEGER NOT NULL DEFAULT 360,
                enabled INTEGER NOT NULL DEFAULT 1,
                paused INTEGER NOT NULL DEFAULT 0,
                notify_on_new INTEGER NOT NULL DEFAULT 1,
                notify_on_review INTEGER NOT NULL DEFAULT 0,
                notify_on_change INTEGER NOT NULL DEFAULT 0,
                initial_digest INTEGER NOT NULL DEFAULT 0,
                baseline_completed INTEGER NOT NULL DEFAULT 0,
                last_run_at TEXT,
                next_run_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                backoff_until TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_saved_searches_due ON saved_searches(enabled, paused, next_run_at)",
            """
            CREATE TABLE IF NOT EXISTS monitoring_runs (
                run_id TEXT PRIMARY KEY,
                search_id TEXT NOT NULL REFERENCES saved_searches(search_id) ON DELETE CASCADE,
                worker_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                jobs_fetched INTEGER NOT NULL DEFAULT 0,
                new_count INTEGER NOT NULL DEFAULT 0,
                changed_count INTEGER NOT NULL DEFAULT 0,
                closed_count INTEGER NOT NULL DEFAULT 0,
                newly_eligible_count INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_monitoring_runs_search ON monitoring_runs(search_id, started_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS scheduler_leases (
                search_id TEXT PRIMARY KEY REFERENCES saved_searches(search_id) ON DELETE CASCADE,
                worker_id TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS search_observations (
                search_id TEXT NOT NULL REFERENCES saved_searches(search_id) ON DELETE CASCADE,
                canonical_url TEXT NOT NULL,
                job_key TEXT,
                content_hash TEXT,
                eligibility TEXT NOT NULL DEFAULT 'unknown',
                score REAL NOT NULL DEFAULT 0.0,
                verify_status TEXT,
                first_observed_at TEXT NOT NULL,
                last_observed_at TEXT NOT NULL,
                PRIMARY KEY (search_id, canonical_url)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS notification_outbox (
                notification_id TEXT PRIMARY KEY,
                dedup_key TEXT NOT NULL UNIQUE,
                event_type TEXT NOT NULL,
                destination TEXT NOT NULL DEFAULT 'local',
                search_id TEXT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'unread',
                delivery_status TEXT NOT NULL DEFAULT 'delivered',
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                delivered_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_notification_outbox_status ON notification_outbox(status, created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS notification_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                notification_id TEXT NOT NULL REFERENCES notification_outbox(notification_id) ON DELETE CASCADE,
                destination TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                attempted_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS notification_preferences (
                pref_key TEXT PRIMARY KEY,
                desktop_enabled INTEGER NOT NULL DEFAULT 0,
                quiet_hours_start TEXT,
                quiet_hours_end TEXT,
                timezone_name TEXT NOT NULL DEFAULT 'UTC',
                digest_frequency TEXT NOT NULL DEFAULT 'daily',
                last_digest_at TEXT,
                updated_at TEXT NOT NULL
            )
            """,
        )
        for stmt in statements:
            self._conn.execute(stmt)

    def _migrate_v6_to_v7_locked(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                period_type TEXT NOT NULL,
                period_key TEXT NOT NULL,
                cohort_key TEXT NOT NULL,
                cohort_json TEXT NOT NULL,
                source_coverage_json TEXT NOT NULL,
                total_jobs INTEGER NOT NULL,
                analyzable_descriptions INTEGER NOT NULL,
                metrics_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(period_type, period_key, cohort_key)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup ON market_snapshots(cohort_key, period_type, period_key)"
        )

    def _migrate_v7_to_v8_locked(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_skill_features (
                job_key TEXT PRIMARY KEY REFERENCES jobs(key) ON DELETE CASCADE,
                feature_version TEXT NOT NULL,
                content_digest TEXT NOT NULL,
                all_skills_json TEXT NOT NULL,
                required_skills_json TEXT NOT NULL,
                preferred_skills_json TEXT NOT NULL,
                computed_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_job_skill_features_ver ON job_skill_features(feature_version)"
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
            self._upsert_job_skill_features_locked(key, job, now_iso)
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
        self._upsert_job_skill_features_locked(key, job, now_iso)

    def _upsert_job_skill_features_locked(
        self, key: str, job: JobPosting | dict[str, Any], now_iso: str
    ) -> bool:
        digest = compute_skill_content_digest(job)
        existing = self._conn.execute(
            "SELECT feature_version, content_digest FROM job_skill_features WHERE job_key = ?",
            (key,),
        ).fetchone()
        if (
            existing is not None
            and existing["feature_version"] == SKILL_FEATURE_VERSION
            and existing["content_digest"] == digest
        ):
            return False
        _, all_sk, req_sk, pref_sk = extract_job_skill_features(job, digest=digest)
        self._conn.execute(
            """
            INSERT INTO job_skill_features(
                job_key, feature_version, content_digest,
                all_skills_json, required_skills_json, preferred_skills_json, computed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_key) DO UPDATE SET
                feature_version = excluded.feature_version,
                content_digest = excluded.content_digest,
                all_skills_json = excluded.all_skills_json,
                required_skills_json = excluded.required_skills_json,
                preferred_skills_json = excluded.preferred_skills_json,
                computed_at = excluded.computed_at
            """,
            (
                key,
                SKILL_FEATURE_VERSION,
                digest,
                json.dumps(all_sk),
                json.dumps(req_sk),
                json.dumps(pref_sk),
                now_iso,
            ),
        )
        return True

    def backfill_skill_features(
        self, *, batch_size: int = 500, max_batches: int = 200
    ) -> dict[str, int]:
        """Bounded, resumable backfill of ``job_skill_features`` for uncached or stale rows."""
        updated = 0
        batches = 0
        now_iso = now_utc().isoformat()
        with self._lock:
            while batches < max_batches:
                rows = self._conn.execute(
                    """
                    SELECT j.key, j.payload_json
                    FROM jobs j
                    LEFT JOIN job_skill_features f ON f.job_key = j.key
                    WHERE f.job_key IS NULL OR f.feature_version != ?
                    LIMIT ?
                    """,
                    (SKILL_FEATURE_VERSION, max(1, batch_size)),
                ).fetchall()
                if not rows:
                    break
                batches += 1
                self._conn.execute("BEGIN")
                try:
                    for r in rows:
                        try:
                            payload = json.loads(r["payload_json"])
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if self._upsert_job_skill_features_locked(
                            r["key"], payload, now_iso
                        ):
                            updated += 1
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
                if len(rows) < batch_size:
                    break
        return {"batches": batches, "updated": updated}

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

    # ----------------------------------------------------------------------------------
    # Application intelligence (SQLite v10)
    # ----------------------------------------------------------------------------------

    @staticmethod
    def _resume_row(row: sqlite3.Row, *, include_text: bool) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": row["id"],
            "content_sha256": row["content_sha256"],
            "display_name": row["display_name"],
            "format": row["format"],
            "text_sha256": row["text_sha256"],
            "text_chars": row["text_chars"],
            "imported_at": row["imported_at"],
            "is_active": bool(row["is_active"]),
            "warnings": json.loads(row["warnings_json"] or "[]"),
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }
        if include_text:
            data["text"] = row["text"]
        return data

    def save_resume_document(
        self,
        *,
        content_sha256: str,
        display_name: str,
        document_format: str,
        text: str,
        text_sha256: str,
        text_chars: int,
        warnings: list[str],
        metadata: dict[str, Any],
        evidence: list[dict[str, Any]],
        source_path: str | None = None,
        activate: bool = False,
        imported_at: datetime | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a resume version and its evidence atomically.

        Returns ``(document, created)``. A duplicate content digest returns the
        existing document with ``created=False`` and never overwrites it.
        """
        stamp = to_utc(imported_at or now_utc()).isoformat()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM resume_documents WHERE content_sha256 = ?",
                    (content_sha256,),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("ROLLBACK")
                    return self._resume_row(existing, include_text=False), False
                if activate:
                    self._conn.execute(
                        "UPDATE resume_documents SET is_active = 0 WHERE is_active = 1"
                    )
                cursor = self._conn.execute(
                    """
                    INSERT INTO resume_documents(
                        content_sha256, display_name, format, text, text_sha256,
                        text_chars, imported_at, is_active, source_path,
                        warnings_json, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        content_sha256,
                        display_name,
                        document_format,
                        text,
                        text_sha256,
                        text_chars,
                        stamp,
                        1 if activate else 0,
                        source_path,
                        json.dumps(warnings),
                        json.dumps(metadata),
                    ),
                )
                document_id = int(cursor.lastrowid or 0)
                for item in evidence:
                    source = item.get("source") or {}
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO resume_evidence(
                            document_id, evidence_id, kind, value, status,
                            source_section, source_line_start, source_line_end,
                            excerpt, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            document_id,
                            str(item.get("evidence_id", "")),
                            str(item.get("kind", "unknown")),
                            str(item.get("value", "")),
                            str(item.get("status", "unknown")),
                            str(source.get("section", "")),
                            int(source.get("line_start", 0) or 0),
                            int(source.get("line_end", 0) or 0),
                            str(item.get("excerpt", "")),
                            json.dumps(item.get("metadata") or {}),
                        ),
                    )
                self._conn.execute(
                    "INSERT INTO resume_events(document_id, action, created_at, detail_json) "
                    "VALUES (?, 'imported', ?, ?)",
                    (
                        document_id,
                        stamp,
                        json.dumps(
                            {"content_sha256": content_sha256, "activate": activate}
                        ),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
            row = self._conn.execute(
                "SELECT * FROM resume_documents WHERE id = ?", (document_id,)
            ).fetchone()
        return self._resume_row(row, include_text=False), True

    def list_resume_documents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.*, (
                    SELECT COUNT(*) FROM resume_evidence e
                    WHERE e.document_id = d.id
                ) AS evidence_count
                FROM resume_documents d
                ORDER BY d.is_active DESC, d.imported_at DESC, d.id DESC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "content_sha256": row["content_sha256"],
                    "display_name": row["display_name"],
                    "format": row["format"],
                    "text_sha256": row["text_sha256"],
                    "text_chars": row["text_chars"],
                    "imported_at": row["imported_at"],
                    "is_active": bool(row["is_active"]),
                    "evidence_count": row["evidence_count"],
                }
            )
        return out

    def get_resume_document(
        self, document_id: int, *, include_text: bool = True
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM resume_documents WHERE id = ?", (document_id,)
            ).fetchone()
        return self._resume_row(row, include_text=include_text) if row else None

    def get_active_resume_document(
        self, *, include_text: bool = True
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM resume_documents WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        return self._resume_row(row, include_text=include_text) if row else None

    def find_resume_by_digest(self, content_sha256: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM resume_documents WHERE content_sha256 = ?",
                (content_sha256,),
            ).fetchone()
        return self._resume_row(row, include_text=False) if row else None

    def set_active_resume_document(self, document_id: int) -> bool:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                exists = self._conn.execute(
                    "SELECT 1 FROM resume_documents WHERE id = ?", (document_id,)
                ).fetchone()
                if exists is None:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    "UPDATE resume_documents SET is_active = 0 WHERE is_active = 1"
                )
                self._conn.execute(
                    "UPDATE resume_documents SET is_active = 1 WHERE id = ?",
                    (document_id,),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return True

    def list_resume_evidence(
        self, document_id: int, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM resume_evidence WHERE document_id = ?"
        params: list[Any] = [document_id]
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            {
                "row_id": row["id"],
                "document_id": row["document_id"],
                "evidence_id": row["evidence_id"],
                "kind": row["kind"],
                "value": row["value"],
                "status": row["status"],
                "source": {
                    "section": row["source_section"],
                    "line_start": row["source_line_start"],
                    "line_end": row["source_line_end"],
                },
                "excerpt": row["excerpt"],
                "metadata": json.loads(row["metadata_json"] or "{}"),
            }
            for row in rows
        ]

    def update_resume_evidence(
        self,
        document_id: int,
        evidence_id: str,
        *,
        status: str | None = None,
        value: str | None = None,
    ) -> dict[str, Any] | None:
        assignments: list[str] = []
        params: list[Any] = []
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if value is not None:
            assignments.append("value = ?")
            params.append(value)
        if not assignments:
            return None
        params.extend([document_id, evidence_id])
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE resume_evidence SET {', '.join(assignments)} "
                "WHERE document_id = ? AND evidence_id = ?",
                params,
            )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM resume_evidence WHERE document_id = ? AND evidence_id = ?",
                (document_id, evidence_id),
            ).fetchone()
        return {
            "evidence_id": row["evidence_id"],
            "kind": row["kind"],
            "value": row["value"],
            "status": row["status"],
        }

    def delete_resume_document(self, document_id: int) -> bool:
        """Delete a resume version and its evidence; preparation history is kept."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                row = self._conn.execute(
                    "SELECT content_sha256 FROM resume_documents WHERE id = ?",
                    (document_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    "DELETE FROM resume_documents WHERE id = ?", (document_id,)
                )
                self._conn.execute(
                    "INSERT INTO resume_events(document_id, action, created_at, detail_json) "
                    "VALUES (?, 'deleted', ?, ?)",
                    (
                        document_id,
                        now_utc().isoformat(),
                        json.dumps({"content_sha256": row["content_sha256"]}),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return True

    def save_application_preparation(
        self,
        *,
        job_url: str,
        document_id: int | None,
        kind: str,
        payload: dict[str, Any],
        created_at: datetime | None = None,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO application_preparations("
                "job_url, document_id, kind, created_at, payload_json"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    job_url,
                    document_id,
                    kind,
                    to_utc(created_at or now_utc()).isoformat(),
                    json.dumps(payload, default=str),
                ),
            )
            _restrict_permissions(self.db_path)
        return int(cursor.lastrowid or 0)

    def list_application_preparations(
        self,
        *,
        job_url: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM application_preparations WHERE 1 = 1"
        params: list[Any] = []
        if job_url:
            query += " AND job_url = ?"
            params.append(job_url)
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            {
                "id": row["id"],
                "job_url": row["job_url"],
                "document_id": row["document_id"],
                "kind": row["kind"],
                "created_at": row["created_at"],
                "payload": json.loads(row["payload_json"] or "{}"),
            }
            for row in rows
        ]

    def delete_application_preparation(self, preparation_id: int) -> bool:
        """Remove one retained preparation record independently of resume history."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM application_preparations WHERE id = ?",
                (preparation_id,),
            )
        return cursor.rowcount > 0

    def list_resume_events(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM resume_events ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "document_id": row["document_id"],
                "action": row["action"],
                "created_at": row["created_at"],
                "detail": json.loads(row["detail_json"] or "{}"),
            }
            for row in rows
        ]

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
        return [self.db_path] * self.save_job_items(items, cached_at=cached_at)

    def save_job_items(
        self, items: Iterable[tuple[str, JobPosting]], *, cached_at: datetime
    ) -> int:
        """Persist one atomic batch while consuming its input once."""
        count = 0
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for key, job in items:
                    self._upsert_job_locked(key, job, cached_at)
                    count += 1
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            _restrict_permissions(self.db_path)
        return count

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

    @staticmethod
    def closed_urls(conn: sqlite3.Connection, urls: Iterable[str]) -> set[str]:
        """Return confirmed closures for a bounded batch of listing identities."""
        keys = sorted(set(filter(None, urls)))
        closed: set[str] = set()
        for i in range(0, len(keys), 500):
            block = keys[i : i + 500]
            placeholders = ",".join("?" for _ in block)
            rows = conn.execute(
                f"""SELECT canonical_url FROM jobs WHERE canonical_url IN ({placeholders})
                AND (closed_at IS NOT NULL OR verify_status = 'confirmed_closed')""",
                block,
            )
            closed.update(row[0] for row in rows)
        return closed

    def confirmed_closed_urls(self, urls: Iterable[str]) -> set[str]:
        with self._lock:
            return self.closed_urls(self._conn, urls)

    def search_jobs_fts(
        self, query: str, *, limit: int = 50, offset: int = 0, max_scan: int = 500
    ) -> list[dict[str, Any]]:
        """Search cached jobs via FTS5 BM25 with punctuation-sensitive post-filtering.

        Scans up to ``max_scan`` BM25-ordered candidates, applies boundary-aware
        ``skills.match_query_to_job`` post-filtering, and then applies ``offset`` and
        ``limit`` pagination so irrelevant FTS5 token collisions never truncate pages.
        """
        with self._lock:
            return [
                payload
                for _, payload in self.search_job_rows_fts(
                    self._conn,
                    query,
                    limit=limit,
                    offset=offset,
                    max_scan=max_scan,
                    exclude_closed=True,
                )
            ]

    @staticmethod
    def search_job_rows_fts(
        conn: sqlite3.Connection,
        query: str,
        *,
        limit: int = 50,
        offset: int = 0,
        max_scan: int = 500,
        exclude_closed: bool = False,
    ) -> list[tuple[str, dict[str, Any]]]:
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
        if fts_expr:
            rows = conn.execute(
                """
                SELECT j.key, j.payload_json
                FROM jobs_fts f
                JOIN jobs j ON j.rowid = f.rowid
                WHERE jobs_fts MATCH ?
                ORDER BY bm25(jobs_fts), j.rowid
                LIMIT ?
                """,
                (fts_expr, scan_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT key, payload_json FROM jobs ORDER BY cached_at DESC, rowid LIMIT ?",
                (scan_limit,),
            ).fetchall()

        filtered: list[tuple[str, dict[str, Any]]] = []
        start = max(0, offset)
        for offset_in_rows in range(0, len(rows), 32):
            block = rows[offset_in_rows : offset_in_rows + 32]
            decoded = [(row["key"], json.loads(row["payload_json"])) for row in block]
            if exclude_closed:
                identities = [
                    {
                        canonicalize_url(url)
                        for url in (
                            payload.get("url"),
                            payload.get("apply_url"),
                            *(payload.get("duplicate_urls") or ()),
                        )
                        if isinstance(url, str)
                    }
                    for _, payload in decoded
                ]
                closed = SqliteStore.closed_urls(
                    conn, (url for urls in identities for url in urls)
                )
                decoded = [
                    item
                    for item, urls in zip(decoded, identities, strict=True)
                    if not urls & closed
                ]
            for key, payload in decoded:
                if match_query_to_job(intent, payload):
                    filtered.append((key, payload))
                    if len(filtered) == start + limit:
                        return filtered[start:]
        return filtered[start : start + limit]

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

    # ── v0.5.0 Saved Searches, Leases, Monitoring Runs & Notifications ─────

    @staticmethod
    def _decode_saved_search(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["paused"] = bool(d["paused"])
        d["include_review_required"] = bool(d["include_review_required"])
        d["notify_on_new"] = bool(d["notify_on_new"])
        d["notify_on_review"] = bool(d["notify_on_review"])
        d["notify_on_change"] = bool(d["notify_on_change"])
        d["initial_digest"] = bool(d["initial_digest"])
        d["baseline_completed"] = bool(d["baseline_completed"])
        try:
            d["skills"] = json.loads(d.pop("skills_json", "[]") or "[]")
        except (TypeError, json.JSONDecodeError):
            d["skills"] = []
        raw_sources = d.pop("explicit_sources_json", None)
        try:
            d["explicit_sources"] = (
                json.loads(raw_sources) if raw_sources is not None else None
            )
        except (TypeError, json.JSONDecodeError):
            d["explicit_sources"] = None
        return d

    def upsert_saved_search(
        self,
        *,
        name: str,
        query: str,
        profile_name: str = "default",
        skills: list[str] | None = None,
        location: str | None = None,
        seniority: str | None = None,
        employment_type: str | None = None,
        explicit_sources: list[str] | None = None,
        min_score: float = 0.0,
        include_review_required: bool = False,
        interval_minutes: int = 360,
        enabled: bool = True,
        paused: bool = False,
        notify_on_new: bool = True,
        notify_on_review: bool = False,
        notify_on_change: bool = False,
        initial_digest: bool = False,
        current_time: datetime | None = None,
    ) -> dict[str, Any]:
        cleaned_name = name.strip()
        cleaned_query = query.strip()
        if not cleaned_name:
            raise ValueError("Saved search name must not be empty.")
        if not cleaned_query:
            raise ValueError("Saved search query must not be empty.")
        if interval_minutes < 15:
            raise ValueError("interval_minutes must be at least 15 minutes.")
        if not (0.0 <= min_score <= 100.0):
            raise ValueError("min_score must be between 0 and 100.")

        now_dt = to_utc(current_time) if current_time else now_utc()
        now_iso = now_dt.isoformat()
        search_id = hashlib.sha256(cleaned_name.lower().encode("utf-8")).hexdigest()[
            :16
        ]
        skills_json = json.dumps(list(skills or []))
        sources_json = (
            json.dumps(explicit_sources) if explicit_sources is not None else None
        )

        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    """
                    INSERT INTO saved_searches(
                        search_id, name, profile_name, query, skills_json, location,
                        seniority, employment_type, explicit_sources_json, min_score,
                        include_review_required, interval_minutes, enabled, paused,
                        notify_on_new, notify_on_review, notify_on_change, initial_digest,
                        next_run_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        profile_name = excluded.profile_name,
                        query = excluded.query,
                        skills_json = excluded.skills_json,
                        location = excluded.location,
                        seniority = excluded.seniority,
                        employment_type = excluded.employment_type,
                        explicit_sources_json = excluded.explicit_sources_json,
                        min_score = excluded.min_score,
                        include_review_required = excluded.include_review_required,
                        interval_minutes = excluded.interval_minutes,
                        enabled = excluded.enabled,
                        paused = excluded.paused,
                        notify_on_new = excluded.notify_on_new,
                        notify_on_review = excluded.notify_on_review,
                        notify_on_change = excluded.notify_on_change,
                        initial_digest = excluded.initial_digest,
                        updated_at = excluded.updated_at
                    """,
                    (
                        search_id,
                        cleaned_name,
                        profile_name.strip() or "default",
                        cleaned_query,
                        skills_json,
                        location,
                        seniority,
                        employment_type,
                        sources_json,
                        float(min_score),
                        int(include_review_required),
                        int(interval_minutes),
                        int(enabled),
                        int(paused),
                        int(notify_on_new),
                        int(notify_on_review),
                        int(notify_on_change),
                        int(initial_digest),
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM saved_searches WHERE name = ?",
                    (cleaned_name,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self._decode_saved_search(row) if row is not None else {}

    def get_saved_search(self, name_or_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saved_searches WHERE search_id = ? OR name = ?",
                (name_or_id, name_or_id),
            ).fetchone()
        return self._decode_saved_search(row) if row is not None else None

    def list_saved_searches(
        self, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM saved_searches"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY name ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [self._decode_saved_search(r) for r in rows]

    def list_due_saved_searches(
        self, *, current_time: datetime | None = None
    ) -> list[dict[str, Any]]:
        now_iso = (to_utc(current_time) if current_time else now_utc()).isoformat()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM saved_searches
                WHERE enabled = 1 AND paused = 0
                  AND (next_run_at IS NULL OR next_run_at <= ?)
                  AND (backoff_until IS NULL OR backoff_until <= ?)
                ORDER BY COALESCE(last_run_at, '') ASC, COALESCE(next_run_at, '') ASC
                """,
                (now_iso, now_iso),
            ).fetchall()
        return [self._decode_saved_search(r) for r in rows]

    def set_saved_search_state(
        self,
        name_or_id: str,
        *,
        enabled: bool | None = None,
        paused: bool | None = None,
    ) -> bool:
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_utc().isoformat()]
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(int(enabled))
        if paused is not None:
            updates.append("paused = ?")
            params.append(int(paused))
        params.extend([name_or_id, name_or_id])
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE saved_searches SET {', '.join(updates)} WHERE search_id = ? OR name = ?",
                params,
            )
        return cur.rowcount > 0

    def delete_saved_search(self, name_or_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM saved_searches WHERE search_id = ? OR name = ?",
                (name_or_id, name_or_id),
            )
        return cur.rowcount > 0

    def update_saved_search_schedule(
        self,
        search_id: str,
        *,
        success: bool,
        interval_minutes: int,
        baseline_completed: bool | None = None,
        current_time: datetime | None = None,
    ) -> None:
        now_dt = to_utc(current_time) if current_time else now_utc()
        now_iso = now_dt.isoformat()
        next_iso = (now_dt + timedelta(minutes=max(15, interval_minutes))).isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT consecutive_failures, baseline_completed FROM saved_searches WHERE search_id = ?",
                (search_id,),
            ).fetchone()
            if row is None:
                return
            if success:
                failures = 0
                backoff_iso = None
            else:
                failures = int(row["consecutive_failures"] or 0) + 1
                delay_s = min(3600, 60 * (2 ** min(failures - 1, 6)))
                backoff_iso = (now_dt + timedelta(seconds=delay_s)).isoformat()
            base_val = (
                int(baseline_completed)
                if baseline_completed is not None
                else int(row["baseline_completed"] or 0)
            )
            self._conn.execute(
                """
                UPDATE saved_searches SET
                    last_run_at = ?,
                    next_run_at = ?,
                    consecutive_failures = ?,
                    backoff_until = ?,
                    baseline_completed = ?,
                    updated_at = ?
                WHERE search_id = ?
                """,
                (
                    now_iso,
                    next_iso,
                    failures,
                    backoff_iso,
                    base_val,
                    now_iso,
                    search_id,
                ),
            )

    def acquire_search_lease(
        self,
        search_id: str,
        worker_id: str,
        *,
        ttl_seconds: int = 300,
        current_time: datetime | None = None,
    ) -> bool:
        """Atomically acquire or take over an expired lease for ``search_id``."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(seconds=max(1, ttl_seconds))).isoformat()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT worker_id, expires_at FROM scheduler_leases WHERE search_id = ?",
                    (search_id,),
                ).fetchone()
                if existing is not None and existing["expires_at"] > now_iso:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    """
                    INSERT INTO scheduler_leases(search_id, worker_id, acquired_at, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(search_id) DO UPDATE SET
                        worker_id = excluded.worker_id,
                        acquired_at = excluded.acquired_at,
                        expires_at = excluded.expires_at
                    """,
                    (search_id, worker_id, now_iso, exp_iso),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def verify_search_lease(
        self,
        search_id: str,
        worker_id: str,
        *,
        current_time: datetime | None = None,
    ) -> bool:
        """Return True iff ``worker_id`` currently holds an unexpired lease for ``search_id``."""
        now_iso = (to_utc(current_time) if current_time else now_utc()).isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT worker_id, expires_at FROM scheduler_leases WHERE search_id = ?",
                (search_id,),
            ).fetchone()
        return (
            row is not None
            and row["worker_id"] == worker_id
            and row["expires_at"] > now_iso
        )

    def renew_search_lease(
        self,
        search_id: str,
        worker_id: str,
        *,
        ttl_seconds: int = 300,
        current_time: datetime | None = None,
    ) -> bool:
        """Extend lease expiry iff ``worker_id`` still owns the active lease."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(seconds=max(1, ttl_seconds))).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE scheduler_leases
                SET expires_at = ?
                WHERE search_id = ? AND worker_id = ? AND expires_at > ?
                """,
                (exp_iso, search_id, worker_id, now_iso),
            )
        return cur.rowcount > 0

    def release_search_lease(self, search_id: str, worker_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM scheduler_leases WHERE search_id = ? AND worker_id = ?",
                (search_id, worker_id),
            )

    def record_monitoring_run_start(
        self,
        run_id: str,
        search_id: str,
        worker_id: str,
        *,
        started_at: datetime | None = None,
    ) -> None:
        iso = (to_utc(started_at) if started_at else now_utc()).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO monitoring_runs(run_id, search_id, worker_id, status, started_at)
                VALUES (?, ?, ?, 'running', ?)
                """,
                (run_id, search_id, worker_id, iso),
            )

    def finish_monitoring_run(
        self,
        run_id: str,
        *,
        status: str,
        jobs_fetched: int = 0,
        new_count: int = 0,
        changed_count: int = 0,
        closed_count: int = 0,
        newly_eligible_count: int = 0,
        error: str | None = None,
        finished_at: datetime | None = None,
    ) -> None:
        iso = (to_utc(finished_at) if finished_at else now_utc()).isoformat()
        with self._lock:
            self._conn.execute(
                """
                UPDATE monitoring_runs SET
                    status = ?,
                    finished_at = ?,
                    jobs_fetched = ?,
                    new_count = ?,
                    changed_count = ?,
                    closed_count = ?,
                    newly_eligible_count = ?,
                    error = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    iso,
                    jobs_fetched,
                    new_count,
                    changed_count,
                    closed_count,
                    newly_eligible_count,
                    error[:400] if error else None,
                    run_id,
                ),
            )

    def list_monitoring_runs(
        self, *, search_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        with self._lock:
            if search_id:
                rows = self._conn.execute(
                    "SELECT * FROM monitoring_runs WHERE search_id = ? ORDER BY started_at DESC LIMIT ?",
                    (search_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM monitoring_runs ORDER BY started_at DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_search_observations(self, search_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM search_observations WHERE search_id = ?",
                (search_id,),
            ).fetchall()
        return {str(r["canonical_url"]): dict(r) for r in rows}

    def upsert_search_observation(
        self,
        *,
        search_id: str,
        canonical_url: str,
        job_key: str | None,
        content_hash: str | None,
        eligibility: str,
        score: float,
        verify_status: str | None = None,
        observed_at: datetime | None = None,
    ) -> None:
        iso = (to_utc(observed_at) if observed_at else now_utc()).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO search_observations(
                    search_id, canonical_url, job_key, content_hash, eligibility,
                    score, verify_status, first_observed_at, last_observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(search_id, canonical_url) DO UPDATE SET
                    job_key = COALESCE(excluded.job_key, search_observations.job_key),
                    content_hash = excluded.content_hash,
                    eligibility = excluded.eligibility,
                    score = excluded.score,
                    verify_status = COALESCE(excluded.verify_status, search_observations.verify_status),
                    last_observed_at = excluded.last_observed_at
                """,
                (
                    search_id,
                    canonical_url,
                    job_key,
                    content_hash,
                    eligibility,
                    float(score),
                    verify_status,
                    iso,
                    iso,
                ),
            )

    def enqueue_notification(
        self,
        *,
        dedup_key: str,
        event_type: str,
        title: str,
        body: str,
        destination: str = "local",
        search_id: str | None = None,
        payload: dict[str, Any] | None = None,
        delivery_status: str = "delivered",
        created_at: datetime | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a notification idempotently by ``dedup_key``. Returns ``(row, created)``."""
        now_iso = (to_utc(created_at) if created_at else now_utc()).isoformat()
        notif_id = hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:20]
        delivered_iso = now_iso if delivery_status == "delivered" else None
        payload_json = json.dumps(payload or {}, sort_keys=True)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO notification_outbox(
                    notification_id, dedup_key, event_type, destination, search_id,
                    title, body, payload_json, status, delivery_status,
                    attempt_count, delivered_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?, ?, ?, ?, ?)
                """,
                (
                    notif_id,
                    dedup_key,
                    event_type,
                    destination,
                    search_id,
                    title[:300],
                    body[:2000],
                    payload_json,
                    delivery_status,
                    1 if delivery_status == "delivered" else 0,
                    delivered_iso,
                    now_iso,
                    now_iso,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM notification_outbox WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
        out = dict(row) if row is not None else {}
        if "payload_json" in out:
            try:
                out["payload"] = json.loads(out.pop("payload_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                out["payload"] = {}
        return out, cur.rowcount > 0

    def list_notifications(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM notification_outbox WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM notification_outbox ORDER BY created_at DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                d["payload"] = {}
            out.append(d)
        return out

    def update_notification_status(self, notification_id: str, status: str) -> bool:
        if status not in ("unread", "read", "acknowledged", "dismissed"):
            raise ValueError(f"Invalid notification status: {status!r}")
        now_iso = now_utc().isoformat()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE notification_outbox SET status = ?, updated_at = ? WHERE notification_id = ?",
                (status, now_iso, notification_id),
            )
        return cur.rowcount > 0

    def record_notification_attempt(
        self,
        notification_id: str,
        *,
        destination: str,
        status: str,
        delivery_status: str,
        error: str | None = None,
        next_attempt_at: datetime | None = None,
        attempted_at: datetime | None = None,
    ) -> None:
        iso = (to_utc(attempted_at) if attempted_at else now_utc()).isoformat()
        next_iso = to_utc(next_attempt_at).isoformat() if next_attempt_at else None
        deliv_iso = iso if delivery_status == "delivered" else None
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    """
                    INSERT INTO notification_attempts(notification_id, destination, status, error, attempted_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        notification_id,
                        destination,
                        status,
                        error[:300] if error else None,
                        iso,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE notification_outbox SET
                        delivery_status = ?,
                        attempt_count = attempt_count + 1,
                        next_attempt_at = ?,
                        delivered_at = COALESCE(?, delivered_at),
                        updated_at = ?
                    WHERE notification_id = ?
                    """,
                    (delivery_status, next_iso, deliv_iso, iso, notification_id),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_notification_preferences(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notification_preferences WHERE pref_key = 'default'"
            ).fetchone()
        if row is None:
            return {
                "pref_key": "default",
                "desktop_enabled": False,
                "quiet_hours_start": None,
                "quiet_hours_end": None,
                "timezone_name": "UTC",
                "digest_frequency": "daily",
                "last_digest_at": None,
            }
        d = dict(row)
        d["desktop_enabled"] = bool(d["desktop_enabled"])
        return d

    def update_notification_preferences(
        self,
        *,
        desktop_enabled: bool | None = None,
        quiet_hours_start: str | None = None,
        quiet_hours_end: str | None = None,
        timezone_name: str | None = None,
        digest_frequency: str | None = None,
        last_digest_at: datetime | None = None,
    ) -> dict[str, Any]:
        curr = self.get_notification_preferences()
        now_iso = now_utc().isoformat()
        d_en = curr["desktop_enabled"] if desktop_enabled is None else desktop_enabled
        q_start = (
            curr["quiet_hours_start"]
            if quiet_hours_start is None
            else quiet_hours_start
        )
        q_end = curr["quiet_hours_end"] if quiet_hours_end is None else quiet_hours_end
        tz = curr["timezone_name"] if timezone_name is None else timezone_name
        freq = (
            curr["digest_frequency"] if digest_frequency is None else digest_frequency
        )
        if freq not in ("daily", "weekly", "off"):
            raise ValueError("digest_frequency must be 'daily', 'weekly', or 'off'")
        l_dig = (
            to_utc(last_digest_at).isoformat()
            if last_digest_at is not None
            else curr["last_digest_at"]
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO notification_preferences(
                    pref_key, desktop_enabled, quiet_hours_start, quiet_hours_end,
                    timezone_name, digest_frequency, last_digest_at, updated_at
                ) VALUES ('default', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pref_key) DO UPDATE SET
                    desktop_enabled = excluded.desktop_enabled,
                    quiet_hours_start = excluded.quiet_hours_start,
                    quiet_hours_end = excluded.quiet_hours_end,
                    timezone_name = excluded.timezone_name,
                    digest_frequency = excluded.digest_frequency,
                    last_digest_at = excluded.last_digest_at,
                    updated_at = excluded.updated_at
                """,
                (int(d_en), q_start, q_end, tz, freq, l_dig, now_iso),
            )
        return self.get_notification_preferences()

    def list_jobs_for_analytics(self, *, limit: int = 50000) -> list[dict[str, Any]]:
        """Materialize analytical records for callers that need repeated passes."""
        return list(self.iter_jobs_for_analytics(limit=limit, validate_jobs=False))

    def iter_jobs_for_analytics(
        self,
        *,
        limit: int = 50000,
        include_skills: bool = True,
        validate_jobs: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """Read a consistent WAL snapshot while decoding one record at a time."""
        columns = """
            j.key, j.payload_json, j.first_seen_at, j.last_seen_at, j.verify_status,
            j.closed_at, j.times_seen, j.possible_repost
        """
        join = ""
        if include_skills:
            columns += """, f.feature_version, f.content_digest,
                f.all_skills_json, f.required_skills_json, f.preferred_skills_json"""
            join = "LEFT JOIN job_skill_features f ON f.job_key = j.key"
        with closing(
            sqlite3.connect(
                self.db_path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=5.0,
            )
        ) as conn:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""SELECT {columns} FROM jobs j {join}
                ORDER BY COALESCE(j.posted_at, j.cached_at) DESC, j.rowid DESC
                LIMIT ?""",
                (max(1, limit),),
            )
            yield from self._decode_analytics_rows(
                rows, include_skills=include_skills, validate_jobs=validate_jobs
            )

    @staticmethod
    def _decode_analytics_rows(
        rows: Iterator[sqlite3.Row], *, include_skills: bool, validate_jobs: bool
    ) -> Iterator[dict[str, Any]]:
        for r in rows:
            try:
                if validate_jobs:
                    payload = JobPosting.model_validate_json(r["payload_json"])
                    # Analytics use values and retain validated records for deduplication.
                    # Field presence is immaterial here and expensive on wide postings.
                    payload.model_fields_set.clear()
                else:
                    payload = json.loads(r["payload_json"])
            except ValidationError as exc:
                if all(error["type"] == "json_invalid" for error in exc.errors()):
                    continue
                raise
            except (TypeError, json.JSONDecodeError):
                continue
            sf: dict[str, Any] | None = None
            if include_skills and r["feature_version"] is not None:
                try:
                    sf = {
                        "feature_version": r["feature_version"],
                        "content_digest": r["content_digest"],
                        "all_skills": json.loads(r["all_skills_json"] or "[]"),
                        "required_skills": json.loads(
                            r["required_skills_json"] or "[]"
                        ),
                        "preferred_skills": json.loads(
                            r["preferred_skills_json"] or "[]"
                        ),
                    }
                except (TypeError, json.JSONDecodeError):
                    sf = None
            yield {
                "key": r["key"],
                "payload": payload,
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "verify_status": r["verify_status"],
                "closed_at": r["closed_at"],
                "times_seen": int(r["times_seen"] or 1),
                "possible_repost": bool(r["possible_repost"] or 0),
                "skill_features": sf,
            }

    def upsert_market_snapshot(
        self,
        *,
        period_type: str,
        period_key: str,
        cohort_key: str,
        cohort: dict[str, Any],
        source_coverage: list[str],
        total_jobs: int,
        analyzable_descriptions: int,
        metrics: dict[str, Any],
        created_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Idempotently store a market snapshot for ``(period_type, period_key, cohort_key)``."""
        now_iso = (to_utc(created_at) if created_at else now_utc()).isoformat()
        snap_id = hashlib.sha256(
            f"{period_type}:{period_key}:{cohort_key}".encode()
        ).hexdigest()[:20]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO market_snapshots(
                    snapshot_id, period_type, period_key, cohort_key, cohort_json,
                    source_coverage_json, total_jobs, analyzable_descriptions,
                    metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(period_type, period_key, cohort_key) DO UPDATE SET
                    cohort_json = excluded.cohort_json,
                    source_coverage_json = excluded.source_coverage_json,
                    total_jobs = excluded.total_jobs,
                    analyzable_descriptions = excluded.analyzable_descriptions,
                    metrics_json = excluded.metrics_json,
                    created_at = excluded.created_at
                """,
                (
                    snap_id,
                    period_type,
                    period_key,
                    cohort_key,
                    json.dumps(cohort, sort_keys=True),
                    json.dumps(sorted(set(source_coverage))),
                    int(total_jobs),
                    int(analyzable_descriptions),
                    json.dumps(metrics, sort_keys=True),
                    now_iso,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM market_snapshots WHERE snapshot_id = ?",
                (snap_id,),
            ).fetchone()
        return self._decode_snapshot_row(row) if row is not None else {}

    @staticmethod
    def _decode_snapshot_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for src_col, dst_col, default in (
            ("cohort_json", "cohort", {}),
            ("source_coverage_json", "source_coverage", []),
            ("metrics_json", "metrics", {}),
        ):
            try:
                d[dst_col] = json.loads(d.pop(src_col) or "null") or default
            except (TypeError, json.JSONDecodeError):
                d[dst_col] = default
        return d

    def list_market_snapshots(
        self,
        *,
        cohort_key: str | None = None,
        period_type: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if cohort_key:
            clauses.append("cohort_key = ?")
            params.append(cohort_key)
        if period_type:
            clauses.append("period_type = ?")
            params.append(period_type)
        sql = "SELECT * FROM market_snapshots"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY period_key ASC LIMIT ?"
        params.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._decode_snapshot_row(r) for r in rows]

    def backup_database(self, destination: str | Path) -> Path:
        """Create a consistent SQLite backup using ``Connection.backup()``."""
        dst_raw = Path(destination).expanduser()
        if dst_raw.is_symlink():
            raise ValueError("Backup destination must not be a symlink.")
        dst_path = dst_raw.resolve()
        dst_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dst_path.parent), prefix=f".{dst_path.name}.", suffix=".bak.tmp"
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with closing(sqlite3.connect(str(tmp_path))) as dst_conn:
                with self._lock:
                    self._conn.backup(dst_conn)
                check = dst_conn.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError("Backup failed PRAGMA integrity_check.")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, dst_path)
            return dst_path
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()


def restore_database(backup_path: str | Path, destination: str | Path) -> Path:
    """Restore a SQLite backup into a new destination without overwriting existing files."""
    src_raw = Path(backup_path).expanduser()
    if src_raw.is_symlink():
        raise ValueError("Backup source must not be a symlink.")
    src_path = src_raw.resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Backup file not found: {src_path}")

    dst_raw = Path(destination).expanduser()
    if dst_raw.is_symlink() or dst_raw.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing restore destination: {dst_raw}"
        )
    dst_path = dst_raw.resolve()
    dst_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    with closing(
        sqlite3.connect(src_path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    ) as src_conn:
        src_conn.execute("PRAGMA busy_timeout=5000")
        version_row = src_conn.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0]) if version_row else 0
        if version <= 0 or version > SQLITE_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported or uninitialized backup schema version {version} "
                f"(supported: 1..{SQLITE_SCHEMA_VERSION})."
            )
        check = src_conn.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError("Backup source failed PRAGMA integrity_check.")

        fd, tmp_name = tempfile.mkstemp(
            dir=str(dst_path.parent), prefix=f".{dst_path.name}.", suffix=".restore.tmp"
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with closing(sqlite3.connect(str(tmp_path))) as dst_conn:
                src_conn.backup(dst_conn)
                dst_check = dst_conn.execute("PRAGMA integrity_check").fetchone()
                if not dst_check or dst_check[0] != "ok":
                    raise RuntimeError("Restored database failed integrity check.")
            os.chmod(tmp_path, 0o600)
            if dst_path.exists():
                raise FileExistsError(
                    f"Refusing to overwrite existing restore destination: {dst_path}"
                )
            os.replace(tmp_path, dst_path)
            return dst_path
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()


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
