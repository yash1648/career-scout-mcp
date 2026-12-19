"""SQLite (WAL + FTS5) persistence backend with zero-data-loss JSON migration."""

from __future__ import annotations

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

SQLITE_SCHEMA_VERSION = 3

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
    payload_json TEXT NOT NULL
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
        self._init_db()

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
                if version < 2:
                    self._migrate_v1_to_v2_locked()
                if version < 3:
                    self._migrate_v2_to_v3_locked()
                self._conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")

            self._migrate_legacy_json_locked()
            _restrict_permissions(self.db_path)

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

    def _upsert_job_locked(
        self,
        key: str,
        job: JobPosting,
        cached_at: datetime,
        *,
        ignore_existing: bool = False,
    ) -> None:
        verb = "INSERT OR IGNORE" if ignore_existing else "INSERT OR REPLACE"
        self._conn.execute(
            f"""
            {verb} INTO jobs(
                key, source, canonical_url, title, company, locations_text,
                tags_text, description, posted_at, cached_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                to_utc(job.posted_at).isoformat() if job.posted_at else None,
                to_utc(cached_at).isoformat(),
                json.dumps(job.model_dump(mode="json"), ensure_ascii=False),
            ),
        )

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
        self, query: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        import re

        # Extract word-like tokens so punctuation/operators (C++, OR, *, :, -) never crash FTS5.
        raw_tokens = re.findall(r"[A-Za-z0-9_+#.-]+", query)
        safe_tokens = [tok.strip(".-") for tok in raw_tokens if tok.strip(".-")]
        if not safe_tokens:
            return []
        fts_expr = " AND ".join(f'"{tok.replace(chr(34), "")}"' for tok in safe_tokens)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.payload_json
                FROM jobs_fts f
                JOIN jobs j ON j.rowid = f.rowid
                WHERE jobs_fts MATCH ?
                ORDER BY bm25(jobs_fts)
                LIMIT ? OFFSET ?
                """,
                (fts_expr, limit, max(0, offset)),
            ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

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
