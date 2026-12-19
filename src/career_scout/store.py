"""Cache and profile persistence under ``~/.cache/career-scout/``.

Each rule here is the fix for a specific failure mode:

* **Root resolution honours ``XDG_CACHE_HOME``** so tests and sandboxes can point the whole
  cache somewhere temporary and run offline and deterministically. Resolution is anchored at
  the environment and ``Path.home()`` — never the caller's working directory or ``PATH``,
  because the MCP server is spawned as a child process by its host harness.
* **Writes are atomic**: a temp file in the *same* directory, then :func:`os.replace`. A
  crash mid-write can strand a temp file, but never leaves a corrupt entry at the final
  path. No fsync: entries are recomputable, so power-loss durability is not worth a sync
  per entry.
* **Every envelope carries ``schema_version``**; a mismatch is a *miss* (recompute), never
  a hard error, so shipping a model change cannot brick an existing cache directory.
* **The read path never raises.** Missing, zero-length, unreadable, wrongly-typed and
  corrupt-JSON files all degrade to a miss. ``stale`` (present, past TTL) is kept distinct
  from ``miss`` so the caller can decide whether to refresh instead of being forced to.
* **TTLs**: search results are volatile (6 h); a resume file rarely changes, so parsed
  profiles persist much longer (30 days) and are keyed by the SHA-256 of the input bytes —
  a *changed* resume gets a different key, so staleness rarely matters for profiles.
* **No secrets are persisted.** Only the domain models cross this boundary, and
  ``ResumeProfile`` deliberately carries no contact details (see models.py). The cache
  directory is created ``0700`` and entry files land ``0600`` (``mkstemp``'s default).

Layout::

    ~/.cache/career-scout/
        jobs/<sha256(source|canonical_url)>.json
        profiles/<sha256(resume bytes)>.json
"""

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from career_scout.models import (
    JobPosting,
    ResumeProfile,
    canonicalize_url,
    now_utc,
    to_utc,
)
from career_scout.sqlite_store import (
    close_all_stores,
    get_sqlite_store,
)

__all__ = [
    "JOB_TTL",
    "PROFILE_TTL",
    "SCHEMA_VERSION",
    "ApplicationEntry",
    "ApplicationStatus",
    "CacheResult",
    "CacheStatus",
    "close_store_connections",
    "content_key",
    "delete_application",
    "delete_job",
    "delete_profile",
    "find_job_by_url",
    "iter_jobs",
    "list_all_application_events",
    "list_application_events",
    "list_applications",
    "list_profiles",
    "load_application",
    "load_job",
    "load_latest_profile",
    "load_profile",
    "load_seen_urls",
    "prune_expired",
    "resolve_cache_root",
    "save_application",
    "save_job",
    "save_jobs",
    "save_profile",
    "save_seen_urls",
    "search_jobs_fts",
]

SCHEMA_VERSION = 1
"""Bump when the envelope layout or a model's meaning changes.

Old entries become instant misses (recompute) instead of load errors.
"""

JOB_TTL = timedelta(hours=6)
"""Search results go stale fast: listings appear and die within a day."""

PROFILE_TTL = timedelta(days=30)
"""A resume file rarely changes, and a changed file gets a new SHA-256 key anyway."""

_KINDS: tuple[tuple[str, str, timedelta], ...] = (
    ("job", "jobs", JOB_TTL),
    ("profile", "profiles", PROFILE_TTL),
)
"""(kind, subdirectory, ttl) for every cached entry type — one list, no drift."""

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

CacheStatus = Literal["hit", "stale", "miss"]

_T = TypeVar("_T", bound=BaseModel)


@dataclass(frozen=True)
class CacheResult(Generic[_T]):
    """Outcome of a lookup: a miss is a *value*, so the read path never raises.

    ``stale`` still carries ``value`` and ``cached_at`` — callers may serve it while
    refreshing in the background instead of showing nothing.
    """

    status: CacheStatus
    value: _T | None = None
    cached_at: datetime | None = None

    @property
    def is_hit(self) -> bool:
        return self.status == "hit"

    @property
    def is_stale(self) -> bool:
        return self.status == "stale"

    @property
    def is_miss(self) -> bool:
        return self.status == "miss"


# --------------------------------------------------------------------------------------
# Paths and keys
# --------------------------------------------------------------------------------------


def resolve_cache_root(root: Path | None = None) -> Path:
    """Absolute cache directory: explicit ``root`` (tests), else ``$XDG_CACHE_HOME``, else
    ``~/.cache``. A relative or empty ``XDG_CACHE_HOME`` violates the XDG spec and is ignored.
    """
    if root is not None:
        return Path(root).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if xdg.startswith("/") else Path.home() / ".cache"
    return base / "career-scout"


def content_key(data: bytes) -> str:
    """SHA-256 of raw resume bytes — the profile cache key and the value of
    ``ResumeProfile.content_sha256``."""
    return hashlib.sha256(data).hexdigest()


def _job_key(source: str, url: str) -> str:
    """Key by source + canonical URL so the same listing fetched twice hits one entry."""
    canonical = f"{source.strip().lower()}|{canonicalize_url(url)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entry_path(directory: Path, key: str) -> Path:
    """A 64-hex key can never traverse directories; anything else is a caller bug."""
    if not _HEX64.match(key):
        raise ValueError(f"invalid cache key {key!r}: expected 64 lowercase hex chars")
    return directory / f"{key}.json"


def _subdir(root: Path | None, name: str) -> Path:
    return resolve_cache_root(root) / name


# --------------------------------------------------------------------------------------
# Atomic write / tolerant read
# --------------------------------------------------------------------------------------


def _atomic_write(path: Path, text: str) -> bool:
    """Same-directory temp file + ``os.replace``: readers see the old entry or the new
    one, never a torn write. Returns False on any OS error — the cache is best-effort,
    and a failed write must not take the pipeline down.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    except OSError:
        return False
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with handle:
            handle.write(text)
        os.replace(tmp_name, path)
        return True
    except (OSError, UnicodeEncodeError):
        return False
    finally:
        # No-op after a successful replace; removes the temp file when writing failed.
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


def _envelope(
    kind: str, payload: dict[str, Any], now: datetime | None
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "cached_at": to_utc(now or now_utc()).isoformat(),
        "payload": payload,
    }


def _parse_timestamp(value: Any) -> datetime | None:
    """ISO-8601 string → aware UTC datetime; None when unusable (treated as a miss)."""
    if not isinstance(value, str):
        return None
    try:
        return to_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _read_envelope(path: Path, kind: str) -> tuple[dict[str, Any], datetime] | None:
    """Envelope payload + write time, or None for anything wrong — the read path never
    raises. None covers missing, zero-length, unreadable, non-JSON, wrongly-typed,
    wrong-kind and wrong-schema_version files: all of which are simply a miss.
    """
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (
        OSError,
        ValueError,
    ):  # OSError: missing/unreadable; ValueError: bad JSON/encoding
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION or raw.get("kind") != kind:
        return None
    payload = raw.get("payload")
    cached_at = _parse_timestamp(raw.get("cached_at"))
    if not isinstance(payload, dict) or cached_at is None:
        return None
    return payload, cached_at


def _load_entry(
    path: Path,
    kind: str,
    ttl: timedelta,
    model_cls: type[_T],
    now: datetime | None,
) -> CacheResult[_T]:
    envelope = _read_envelope(path, kind)
    if envelope is None:
        return CacheResult(status="miss")
    payload, cached_at = envelope
    try:
        value = model_cls.model_validate(payload)
    except ValidationError:
        return CacheResult(status="miss")
    age = to_utc(now or now_utc()) - cached_at
    return CacheResult(
        status="stale" if age > ttl else "hit", value=value, cached_at=cached_at
    )


def _delete(path: Path) -> bool:
    """True when a file was actually removed; never raises."""
    try:
        path.unlink()
        return True
    except OSError:  # includes FileNotFoundError: already gone counts as "not deleted"
        return False


# --------------------------------------------------------------------------------------
# Public API — jobs
# --------------------------------------------------------------------------------------


def _store(root: Path | None = None):
    return get_sqlite_store(resolve_cache_root(root))


def close_store_connections() -> None:
    """Close all open SQLite store connections deterministically."""
    close_all_stores()


def save_job(
    job: JobPosting, *, root: Path | None = None, now: datetime | None = None
) -> Path | None:
    """Persist one posting; the database path on success, None when the write failed."""
    stamp = to_utc(now or now_utc())
    return _store(root).save_job(_job_key(job.source, job.url), job, cached_at=stamp)


def save_jobs(
    jobs: Iterable[JobPosting], *, root: Path | None = None, now: datetime | None = None
) -> int:
    """Persist a whole search batch; the number of entries actually written."""
    stamp = to_utc(now or now_utc())
    items = [(_job_key(job.source, job.url), job) for job in jobs]
    return len(_store(root).save_jobs(items, cached_at=stamp))


def load_job(
    source: str, url: str, *, root: Path | None = None, now: datetime | None = None
) -> CacheResult[JobPosting]:
    """Look up one posting by source + canonical URL. Miss when absent, stale or corrupt."""
    row = _store(root).load_job(_job_key(source, url))
    if row is None:
        return CacheResult(status="miss")
    payload, cached_at = row
    try:
        value = JobPosting.model_validate(payload)
    except ValidationError:
        return CacheResult(status="miss")
    age = to_utc(now or now_utc()) - cached_at
    return CacheResult(
        status="stale" if age > JOB_TTL else "hit", value=value, cached_at=cached_at
    )


def delete_job(source: str, url: str, *, root: Path | None = None) -> bool:
    """Remove one posting entry; True when a row was actually deleted."""
    return _store(root).delete_job(_job_key(source, url))


def iter_jobs(*, root: Path | None = None) -> list[JobPosting]:
    """All valid cached postings in deterministic key order (stale included)."""
    jobs: list[JobPosting] = []
    for payload, _ in _store(root).iter_jobs():
        try:
            jobs.append(JobPosting.model_validate(payload))
        except ValidationError:
            continue
    return jobs


def search_jobs_fts(
    query: str,
    *,
    root: Path | None = None,
    limit: int = 50,
    offset: int = 0,
    max_scan: int = 500,
) -> list[JobPosting]:
    """Full-text search over cached jobs via SQLite FTS5 with bounded punctuation post-filter."""
    # unicode61 strips +, #, and leading .; post-filter those tokens strictly within max_scan.
    special_tokens = [
        tok
        for tok in re.findall(r"[A-Za-z0-9_+#.-]+", query)
        if any(ch in tok for ch in ("+", "#")) or tok.startswith(".")
    ]
    fetch_limit = max(limit + offset, max_scan) if special_tokens else limit
    fetch_offset = 0 if special_tokens else offset
    matched_jobs: list[JobPosting] = []
    for payload in _store(root).search_jobs_fts(
        query, limit=fetch_limit, offset=fetch_offset
    ):
        try:
            job = JobPosting.model_validate(payload)
        except ValidationError:
            continue
        if special_tokens:
            haystack = " ".join(
                [
                    job.title,
                    job.company or "",
                    job.description or "",
                    *job.tags,
                    *job.skill_hints,
                ]
            )
            if not all(
                re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", haystack, re.IGNORECASE)
                for tok in special_tokens
            ):
                continue
        matched_jobs.append(job)
    if special_tokens:
        start = max(0, offset)
        return matched_jobs[start : start + limit]
    return matched_jobs[:limit]


def find_job_by_url(url: str, *, root: Path | None = None) -> JobPosting | None:
    """Find a cached posting by canonical or raw URL (stale included)."""
    if not isinstance(url, str) or not url.strip():
        return None
    target = canonicalize_url(url.strip())
    row = _store(root).find_job_by_url(target)
    if row is not None:
        try:
            return JobPosting.model_validate(row[0])
        except ValidationError:
            return None
    for job in iter_jobs(root=root):
        if job.canonical_url == target or job.url == url.strip():
            return job
    return None


# --------------------------------------------------------------------------------------
# Public API — resume profiles
# --------------------------------------------------------------------------------------


def save_profile(
    profile: ResumeProfile,
    *,
    root: Path | None = None,
    now: datetime | None = None,
    profile_name: str = "default",
    set_default: bool = False,
) -> Path | None:
    """Persist a parsed profile, keyed by ``profile.content_sha256``."""
    if profile.content_sha256 is None:
        raise ValueError(
            "ResumeProfile.content_sha256 is required to cache the profile"
        )
    if not _HEX64.match(profile.content_sha256):
        raise ValueError(
            f"invalid cache key {profile.content_sha256!r}: expected 64 lowercase hex chars"
        )
    stamp = to_utc(now or now_utc())
    return _store(root).save_profile(
        profile.content_sha256,
        profile,
        cached_at=stamp,
        name=profile_name,
        set_default=set_default,
    )


def load_profile(
    content_sha256: str, *, root: Path | None = None, now: datetime | None = None
) -> CacheResult[ResumeProfile]:
    """Look up a profile by the SHA-256 of the resume bytes (see :func:`content_key`)."""
    if not _HEX64.match(content_sha256):
        return CacheResult(status="miss")
    row = _store(root).load_profile(content_sha256)
    if row is None:
        return CacheResult(status="miss")
    payload, cached_at = row
    try:
        value = ResumeProfile.model_validate(payload)
    except ValidationError:
        return CacheResult(status="miss")
    age = to_utc(now or now_utc()) - cached_at
    return CacheResult(
        status="stale" if age > PROFILE_TTL else "hit", value=value, cached_at=cached_at
    )


def delete_profile(content_sha256: str, *, root: Path | None = None) -> bool:
    """Remove one profile entry; True when a row was actually deleted."""
    if not _HEX64.match(content_sha256):
        return False
    return _store(root).delete_profile(content_sha256)


def load_latest_profile(
    *,
    root: Path | None = None,
    now: datetime | None = None,
    profile_name: str | None = None,
) -> CacheResult[ResumeProfile]:
    """Most recently cached (or named/default) profile by envelope time (stale included)."""
    row = _store(root).load_latest_profile(profile_name=profile_name)
    if row is None:
        return CacheResult(status="miss")
    payload, cached_at = row
    try:
        value = ResumeProfile.model_validate(payload)
    except ValidationError:
        return CacheResult(status="miss")
    age = to_utc(now or now_utc()) - cached_at
    return CacheResult(
        status="stale" if age > PROFILE_TTL else "hit", value=value, cached_at=cached_at
    )


def list_profiles(*, root: Path | None = None) -> list[dict[str, Any]]:
    """Return profile metadata summaries (no raw resume text or file paths)."""
    return _store(root).list_profiles()


# --------------------------------------------------------------------------------------
# Application tracking
# --------------------------------------------------------------------------------------
# Stores user application state: new/saved/applied/dismissed
# Keyed by canonical URL (SHA-256 of source|canonical_url)
# Stored in ~/.cache/career-scout/applications/<sha256>.json


class ApplicationStatus(str, Enum):
    """User's application state for a job."""

    NEW = "new"
    SAVED = "saved"
    APPLIED = "applied"
    ACKNOWLEDGED = "acknowledged"
    ASSESSMENT = "assessment"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    GHOSTED = "ghosted"
    DISMISSED = "dismissed"


class ApplicationEntry(BaseModel):
    """User's application state for a specific job."""

    canonical_url: str
    source: str
    status: ApplicationStatus = ApplicationStatus.NEW
    notes: str = ""
    updated_at: datetime = Field(default_factory=now_utc)
    title: str = ""
    company: str = ""
    follow_up_at: datetime | None = None
    next_action: str | None = None
    profile_name: str | None = None
    applied_at: datetime | None = None

    model_config = ConfigDict(use_enum_values=True)


def _application_key(canonical_url: str) -> str:
    """Key by canonical URL so the same listing tracked once."""
    return hashlib.sha256(canonicalize_url(canonical_url).encode("utf-8")).hexdigest()


def _application_path(root: Path | None, canonical_url: str) -> Path:
    """Path for application entry."""
    key = _application_key(canonical_url)
    if not _HEX64.match(key):
        raise ValueError(
            f"invalid application key {key!r}: expected 64 lowercase hex chars"
        )
    return _subdir(root, "applications") / f"{key}.json"


def _application_envelope(
    payload: dict[str, Any], now: datetime | None
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "application",
        "cached_at": to_utc(now or now_utc()).isoformat(),
        "payload": payload,
    }


def save_application(
    entry: ApplicationEntry, *, root: Path | None = None, now: datetime | None = None
) -> Path | None:
    """Persist an application entry; returns db path on success, None on failure."""
    stamp = to_utc(now or now_utc())
    key = _application_key(entry.canonical_url)
    return _store(root).save_application(
        key,
        canonical_url=canonicalize_url(entry.canonical_url),
        source=entry.source,
        status=entry.status.value
        if isinstance(entry.status, Enum)
        else str(entry.status),
        notes=entry.notes,
        title=entry.title,
        company=entry.company,
        updated_at=entry.updated_at,
        cached_at=stamp,
        payload=entry.model_dump(mode="json"),
        follow_up_at=entry.follow_up_at,
        next_action=entry.next_action,
        profile_name=entry.profile_name,
        applied_at=entry.applied_at,
    )


def load_application(
    canonical_url: str, *, root: Path | None = None, now: datetime | None = None
) -> CacheResult[ApplicationEntry]:
    """Look up an application by canonical URL."""
    row = _store(root).load_application(_application_key(canonical_url))
    if row is None:
        return CacheResult(status="miss")
    payload, cached_at = row
    try:
        value = ApplicationEntry.model_validate(payload)
    except ValidationError:
        return CacheResult(status="miss")
    age = to_utc(now or now_utc()) - cached_at
    return CacheResult(
        status="stale" if age > PROFILE_TTL else "hit", value=value, cached_at=cached_at
    )


def list_applications(
    status: ApplicationStatus | None = None,
    *,
    root: Path | None = None,
    now: datetime | None = None,
) -> list[ApplicationEntry]:
    """List all applications, optionally filtered by status."""
    entries: list[ApplicationEntry] = []
    status_val = status.value if status is not None else None
    for payload, _ in _store(root).list_applications(status=status_val):
        try:
            entries.append(ApplicationEntry.model_validate(payload))
        except ValidationError:
            continue
    return entries


def list_application_events(
    canonical_url: str, *, root: Path | None = None
) -> list[dict[str, Any]]:
    """Return chronological status/notes transition events for an application."""
    return _store(root).list_application_events(_application_key(canonical_url))


def list_all_application_events(*, root: Path | None = None) -> list[dict[str, Any]]:
    """Return all chronological application transition events across tracked jobs."""
    return _store(root).list_all_application_events()


def delete_application(canonical_url: str, *, root: Path | None = None) -> bool:
    """Remove one application entry; True when a row was actually deleted."""
    return _store(root).delete_application(_application_key(canonical_url))


def load_seen_urls(*, root: Path | None = None) -> set[str]:
    """Load previously seen canonical URLs from the store."""
    return _store(root).load_seen_urls()


def save_seen_urls(urls: set[str], *, root: Path | None = None) -> None:
    """Persist seen canonical URLs into the store."""
    _store(root).save_seen_urls(urls)


# --------------------------------------------------------------------------------------
# Housekeeping
# --------------------------------------------------------------------------------------


def prune_expired(*, root: Path | None = None, now: datetime | None = None) -> int:
    """Delete entries past their TTL; returns how many rows were removed."""
    return _store(root).prune_expired(
        job_ttl=JOB_TTL, profile_ttl=PROFILE_TTL, now=now or now_utc()
    )
