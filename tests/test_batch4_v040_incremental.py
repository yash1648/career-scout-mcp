"""Offline regression tests for Batch 4: incremental discovery, 304, TTL, budgets, and cache latency."""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path

import httpx

from career_scout.incremental import (
    DiscoveryBudget,
    HostRateLimiter,
    conditional_get_bounded,
    is_fresh,
    make_query_cache_key,
    read_cached_jobs_without_mutation,
    select_fair_ats_boards,
)
from career_scout.models import JobPosting, now_utc
from career_scout.sqlite_store import SqliteStore


def test_query_cache_keys_and_ttl_freshness() -> None:
    assert make_query_cache_key("hasjob", "python", {"location": "India"}) == "hasjob"
    k1 = make_query_cache_key("hirist", "python", {"location": "India"})
    k2 = make_query_cache_key("hirist", "java", {"location": "India"})
    assert k1 != k2
    assert k1.startswith("hirist:q:")

    now = now_utc()
    fresh_state = {
        "last_status": "ok",
        "last_fetched_at": (now - timedelta(minutes=5)).isoformat(),
    }
    stale_state = {
        "last_status": "ok",
        "last_fetched_at": (now - timedelta(hours=2)).isoformat(),
    }
    err_state = {
        "last_status": "rate_limited",
        "last_fetched_at": now.isoformat(),
    }
    assert is_fresh(fresh_state, ttl_seconds=1800, current_time=now) is True
    assert is_fresh(stale_state, ttl_seconds=1800, current_time=now) is False
    assert is_fresh(err_state, ttl_seconds=1800, current_time=now) is False


async def test_conditional_get_handles_200_and_304() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'}, request=request)
        return httpx.Response(
            200,
            content=b'{"jobs": []}',
            headers={"ETag": '"v1"', "Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT"},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r1 = await conditional_get_bounded(client, "https://example.test/feed")
        assert r1.not_modified is False
        assert r1.etag == '"v1"'
        assert r1.content_hash is not None

        r2 = await conditional_get_bounded(
            client,
            "https://example.test/feed",
            etag=r1.etag,
            last_modified=r1.last_modified,
        )
        assert r2.not_modified is True
        assert r2.status_code == 304
        assert r2.content == b""


async def test_host_rate_limiter_and_budget() -> None:
    limiter = HostRateLimiter(max_per_host=1, min_interval_s=0.0)
    host = await limiter.acquire("https://api.example.test/jobs")
    assert host == "api.example.test"
    limiter.release(host)

    budget = DiscoveryBudget(max_requests=2, max_wall_seconds=5.0)
    assert budget.try_consume() is True
    assert budget.try_consume() is True
    assert budget.try_consume() is False
    assert budget.exhausted_reason == "request_budget_exhausted"


def test_fair_board_rotation_and_cache_read_preserves_observation_count(
    tmp_path: Path,
) -> None:
    boards = [
        {
            "provider": "greenhouse",
            "board_token": "b1",
            "last_fetched_at": "2026-12-20T04:00:00+00:00",
            "suspended": False,
        },
        {
            "provider": "greenhouse",
            "board_token": "b2",
            "last_fetched_at": None,
            "suspended": False,
        },
        {
            "provider": "greenhouse",
            "board_token": "b3",
            "last_fetched_at": "2026-12-20T01:00:00+00:00",
            "suspended": False,
        },
        {
            "provider": "greenhouse",
            "board_token": "b4",
            "last_fetched_at": None,
            "suspended": True,
        },
    ]
    picked = select_fair_ats_boards(boards, limit=2)
    assert [b["board_token"] for b in picked] == ["b2", "b3"]

    store = SqliteStore(tmp_path / "career.db")
    try:
        job = JobPosting(
            source="hasjob",
            title="Python Backend Intern",
            company="Acme India",
            url="https://hasjob.co/acme/1",
            locations=["Bengaluru, India"],
            description="Build FastAPI services in Python.",
        )
        store.save_job("hasjob_1", job, cached_at=now_utc())
        before = store._conn.execute(
            "SELECT times_seen, closed_at FROM jobs WHERE key = 'hasjob_1'"
        ).fetchone()
        assert before["times_seen"] == 1
        assert before["closed_at"] is None

        t0 = time.perf_counter()
        cached = read_cached_jobs_without_mutation(
            store, query="python", limit=20, sources={"hasjob"}
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert len(cached) == 1
        assert elapsed_ms < 50.0

        after = store._conn.execute(
            "SELECT times_seen, closed_at FROM jobs WHERE key = 'hasjob_1'"
        ).fetchone()
        assert after["times_seen"] == 1
        assert after["closed_at"] is None
    finally:
        store.close()
