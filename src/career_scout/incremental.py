"""Incremental discovery, conditional HTTP (ETag/304), TTL freshness, and bounded budgets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from career_scout.adapters.base import PortalFetchError
from career_scout.models import JobPosting, now_utc, parse_posted_at
from career_scout.sqlite_store import SqliteStore

DEFAULT_PORTAL_TTL_SECONDS = 1800
DEFAULT_ATS_TTL_SECONDS = 7200
FULL_INVENTORY_SOURCES = frozenset(
    {
        "hasjob",
        "python_org_rss",
        "remotive",
        "remoteok",
        "himalayas",
        "weworkremotely",
        "arbeitnow",
        "jobicy",
    }
)


def make_query_cache_key(
    source: str, query: str = "", filters: dict[str, Any] | None = None
) -> str:
    """Build a query-aware sync key for query-scoped sources, or a source key for full feeds."""
    if source in FULL_INVENTORY_SOURCES or source.startswith("ats:"):
        return source
    payload = json.dumps(
        {"q": query.strip().lower(), "f": filters or {}},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"{source}:q:{digest}"


def is_fresh(
    sync_state: dict[str, Any] | None,
    *,
    ttl_seconds: int,
    current_time: datetime | None = None,
) -> bool:
    """Return True when ``sync_state`` has a successful fetch within ``ttl_seconds``."""
    if not sync_state or ttl_seconds <= 0:
        return False
    if sync_state.get("last_status") not in ("ok", "empty", "not_modified"):
        return False
    raw_ts = sync_state.get("last_fetched_at") or sync_state.get("last_success_at")
    dt = parse_posted_at(raw_ts)
    if dt is None:
        return False
    now = current_time or now_utc()
    return (now - dt).total_seconds() <= ttl_seconds


@dataclass(slots=True)
class ConditionalFetchResult:
    """Result of an ETag/Last-Modified-aware bounded HTTP GET."""

    status_code: int
    not_modified: bool
    content: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    content_hash: str | None = None


async def conditional_get_bounded(
    client: httpx.AsyncClient,
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = 8 * 1024 * 1024,
    timeout: float = 15.0,
    extra_headers: dict[str, str] | None = None,
) -> ConditionalFetchResult:
    """Perform a bounded GET with If-None-Match / If-Modified-Since and 304 handling."""
    headers = dict(extra_headers or {})
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    async with client.stream(
        "GET", url, headers=headers, follow_redirects=False, timeout=timeout
    ) as resp:
        if resp.status_code == 304:
            return ConditionalFetchResult(
                status_code=304,
                not_modified=True,
                etag=resp.headers.get("etag") or etag,
                last_modified=resp.headers.get("last-modified") or last_modified,
            )
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise PortalFetchError("error", f"Response exceeded {max_bytes} bytes")
            chunks.append(chunk)
        body = b"".join(chunks)
        return ConditionalFetchResult(
            status_code=resp.status_code,
            not_modified=False,
            content=body,
            etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
            content_hash=hashlib.sha256(body).hexdigest(),
        )


class HostRateLimiter:
    """Per-host concurrency semaphore and minimum request spacing."""

    def __init__(self, *, max_per_host: int = 2, min_interval_s: float = 0.0) -> None:
        self._max_per_host = max(1, max_per_host)
        self._min_interval_s = max(0.0, min_interval_s)
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._last_call: dict[str, float] = defaultdict(float)

    def _sem_for(self, host: str) -> asyncio.Semaphore:
        if host not in self._sems:
            self._sems[host] = asyncio.Semaphore(self._max_per_host)
        return self._sems[host]

    async def acquire(self, url: str) -> str:
        host = (urlsplit(url).hostname or "default").lower()
        sem = self._sem_for(host)
        await sem.acquire()
        if self._min_interval_s > 0:
            elapsed = time.monotonic() - self._last_call[host]
            if elapsed < self._min_interval_s:
                await asyncio.sleep(self._min_interval_s - elapsed)
        self._last_call[host] = time.monotonic()
        return host

    def release(self, host: str) -> None:
        if host in self._sems:
            self._sems[host].release()


@dataclass(slots=True)
class DiscoveryBudget:
    """Global request and wall-clock budget for incremental discovery."""

    max_requests: int = 40
    max_wall_seconds: float = 15.0
    requests_used: int = 0
    started_at: float = field(default_factory=time.monotonic)
    exhausted_reason: str | None = None

    def try_consume(self) -> bool:
        if (time.monotonic() - self.started_at) >= self.max_wall_seconds:
            self.exhausted_reason = "wall_clock_budget_exhausted"
            return False
        if self.requests_used >= self.max_requests:
            self.exhausted_reason = "request_budget_exhausted"
            return False
        self.requests_used += 1
        return True

    @property
    def remaining_wall_seconds(self) -> float:
        return max(0.0, self.max_wall_seconds - (time.monotonic() - self.started_at))


def select_fair_ats_boards(
    boards: list[dict[str, Any]], *, limit: int
) -> list[dict[str, Any]]:
    """Select active boards fairly, prioritizing never-fetched / oldest-fetched boards."""
    active = [b for b in boards if not b.get("suspended")]
    return sorted(
        active,
        key=lambda b: (
            0 if not b.get("last_fetched_at") else 1,
            str(b.get("last_fetched_at") or ""),
            str(b.get("provider") or ""),
            str(b.get("board_token") or ""),
        ),
    )[: max(0, limit)]


def read_cached_jobs_without_mutation(
    store: SqliteStore,
    *,
    query: str,
    limit: int = 50,
    sources: set[str] | None = None,
) -> list[JobPosting]:
    """Query SQLite FTS5 cache without mutating times_seen or lifecycle state."""
    rows = store.search_jobs_fts(query, limit=limit, offset=0)
    jobs = [JobPosting.model_validate(r) for r in rows]
    if sources is None:
        return jobs
    return [
        j for j in jobs if j.source in sources or j.source.split(":", 1)[0] in sources
    ]
