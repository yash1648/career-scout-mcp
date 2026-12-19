"""Offline search and confirmation around the real server orchestration."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from career_scout import server
from career_scout.adapters import base
from career_scout.models import (
    JobPosting,
    ResumeParseResult,
    ResumeProfile,
    SourceHealth,
)

CORE = (
    "remotive",
    "arbeitnow",
    "jobicy",
    "remoteok",
    "himalayas",
    "freshersworld",
    "hirist",
    "weworkremotely",
    "ats_boards",
)
OPTIONAL = ("exa", "instahyre", "foundit", "bayt", "browser", "linkedin", "naukri")
NOW = datetime(2026, 1, 10, tzinfo=UTC)


def job(index, **kwargs):
    return JobPosting(
        source="remotive",
        title=f"Python Engineer Role {index}",
        url=f"https://jobs.example/listing/{index}",
        skill_hints=["Python"],
        posted_at=NOW,
        **kwargs,
    )


class Adapter:
    def __init__(self, name):
        self.fetch = AsyncMock(return_value=[])
        self.health = AsyncMock(
            return_value=SourceHealth(
                source=name,
                status="empty",
                reason="No results",
            )
        )


@pytest.fixture
def adapters(monkeypatch, tmp_path):
    registry = {name: Adapter(name) for name in (*CORE, *OPTIONAL)}
    monkeypatch.setattr(
        server,
        "_create_app_context",
        lambda: server.AppContext(
            cache_root=tmp_path, adapters_factory=lambda: registry
        ),
    )
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    monkeypatch.setattr(server, "now_utc", lambda: NOW)
    return registry


async def test_search_health_preserves_evidence_and_effective_age(
    adapters, monkeypatch
):
    adapters["remotive"].fetch.return_value = [job(0)]
    request = httpx.Request("GET", "https://portal.example/feed")
    for source, status in (("jobicy", 401), ("remoteok", 429), ("himalayas", 503)):
        response = httpx.Response(status, request=request)
        adapters[source].fetch.side_effect = httpx.HTTPStatusError(
            "unexpected status",
            request=request,
            response=response,
        )
    adapters["freshersworld"].fetch.side_effect = httpx.ReadTimeout(
        "slow", request=request
    )
    adapters["hirist"].fetch.side_effect = RuntimeError("internal")

    async def slow(*args):
        await asyncio.Event().wait()

    adapters["weworkremotely"].fetch.side_effect = slow
    monkeypatch.setattr(server, "PORTAL_FETCH_TIMEOUT_S", 0.05)
    result = await server.search_jobs(
        query="python",
        max_age_days=30,
        include_web_search=False,
    )
    health = {item.source: item for item in result.source_health}
    assert result.max_age_days == 30
    assert result.jobs == [job(0)]
    assert (health["remotive"].status, health["remotive"].http_status) == ("ok", None)
    assert health["arbeitnow"].status == "empty"
    assert (health["jobicy"].status, health["jobicy"].http_status) == (
        "needs_login",
        401,
    )
    assert (health["remoteok"].status, health["remoteok"].http_status) == (
        "blocked",
        429,
    )
    assert (health["himalayas"].status, health["himalayas"].http_status) == (
        "unavailable",
        503,
    )
    assert (
        health["freshersworld"].status
        == health["weworkremotely"].status
        == "unavailable"
    )
    assert "tim" in health["weworkremotely"].reason.lower()
    assert health["hirist"].status == "error"
    for name in OPTIONAL:
        adapters[name].fetch.assert_not_awaited()
    unlimited = await server.search_jobs(query="python", include_web_search=False)
    assert unlimited.max_age_days is None


async def test_partial_source_keeps_jobs(adapters):
    adapters["remotive"].fetch.side_effect = base.PortalFetchError(
        "partial",
        "1 feed failed",
        jobs=[job(0)],
    )
    report = await server.search_jobs(query="python", include_web_search=False)
    assert report.jobs == [job(0)]
    source = report.source_health[0]
    assert (source.source, source.status, source.posting_count) == (
        "remotive",
        "partial",
        1,
    )
    assert source.http_status is None
    assert "feed failed" in source.reason
    assert report.failing_source_count == 1


async def test_total_search_outage_is_not_a_successful_empty_search(adapters):
    for name in CORE:
        adapters[name].fetch.side_effect = httpx.ConnectError("offline")
    report = await server.search_jobs(query="python", include_web_search=False)
    assert report.jobs == []
    assert report.failing_source_count == len(CORE)
    assert not report.success and report.error


async def test_search_can_exclude_undated_jobs_without_an_age_cutoff(adapters):
    undated = JobPosting(
        source="remotive", title="Python Engineer", url="https://jobs.example/undated"
    )
    adapters["remotive"].fetch.return_value = [undated, job(0)]
    result = await server.search_jobs(
        query="python",
        include_undated=False,
        include_web_search=False,
    )
    assert result.max_age_days is None
    assert result.jobs == [job(0)]
    compact = await server.search_jobs(
        query="python", include_web_search=False, compact=True
    )
    assert compact.jobs == []
    assert compact.total_found == 2
    assert compact.undated_count == 1


async def test_disabled_optional_health_checks_are_not_called(adapters):
    adapters["hirist"].health.return_value = SourceHealth(
        source="wrong",
        status="ok",
        reason="Responded",
    )
    report = await server.source_health()
    assert report.source_count == report.ok_count == len(CORE)
    assert report.failing_count == 0
    assert {item.source for item in report.sources} == set(CORE)
    for name in OPTIONAL:
        adapters[name].health.assert_not_awaited()
    await server.search_jobs(
        query="python", include_optional=True, include_web_search=False
    )
    adapters["exa"].fetch.assert_not_awaited()


async def test_health_tool_reports_partial_as_incomplete(adapters):
    adapters["hirist"].health.return_value = SourceHealth(
        source="hirist",
        status="partial",
        reason="One component failed",
        posting_count=1,
    )
    result = await server.mcp.call_tool("source_health", {"include_optional": False})
    data = result.structured_content
    assert data["source_count"] == len(CORE)
    assert data["ok_count"] == len(CORE) - 1
    assert data["partial_count"] == data["failing_count"] == 1


async def test_resume_failure_does_not_contact_any_source(adapters, monkeypatch):
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda path, **kwargs: ResumeParseResult(
            success=False,
            error="missing fixture",
            resume_path=path,
        ),
    )
    result = await server.mcp.call_tool(
        "find_jobs_for_resume",
        {"resume_path": "missing.md", "max_age_days": 30, "compact": True},
    )
    data = result.structured_content
    assert not data["success"]
    assert "missing fixture" in data["error"]
    assert data["search"]["max_age_days"] == data["ranking"]["max_age_days"] == 30
    assert data["shortlist_size"] == data["verification_budget"] == 0
    for adapter in adapters.values():
        adapter.fetch.assert_not_awaited()


@pytest.mark.parametrize("compact", [False, True])
async def test_pipeline_refills_from_eligible_candidates_in_score_order(
    adapters,
    monkeypatch,
    compact,
):
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda path, **kwargs: ResumeParseResult(
            resume_path=path,
            profile=ResumeProfile(skills=["Python"]),
        ),
    )
    adapters["remotive"].fetch.return_value = [job(i) for i in range(6)]
    responses = {
        job(0).url: (200, "This position has been filled."),
        job(1).url: (403, "Access denied"),
        job(2).url: (200, "Missing title information"),
        job(3).url: (200, "Python Engineer Role 3"),
        job(4).url: (200, "Python Engineer Role 4"),
        job(5).url: (200, "Python Engineer Role 5"),
    }
    called = []

    async def fetch(url):
        called.append(url)
        code, body = responses[url]
        return code, url, body

    monkeypatch.setattr(
        server.AppContext, "ensure_verification_fetcher", lambda _self: fetch
    )
    result = await server.find_jobs_for_resume(
        "synthetic.md",
        query="python",
        limit=2,
        compact=compact,
        include_web_search=False,
        max_age_days=45,
    )
    assert [entry.job.url for entry in result.ranking.ranked] == [
        job(3).url,
        job(4).url,
    ]
    assert result.search.max_age_days == 45
    assert result.verification.dead_count == 1
    assert result.verification.blocked_count == 1
    assert result.verification.insufficient_evidence_count == 1
    assert result.verification.live_count == 2
    assert result.unverified_candidate_count == 1
    assert called == [job(i).url for i in range(5)]
    assert bool(result.search.jobs) is not compact


async def test_pipeline_respects_budget_and_never_fills_with_unverified(
    adapters, monkeypatch
):
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda path, **kwargs: ResumeParseResult(
            resume_path=path,
            profile=ResumeProfile(skills=["Python"]),
        ),
    )
    adapters["remotive"].fetch.return_value = [job(i) for i in range(9)]
    fetch = AsyncMock(side_effect=lambda url: (503, url, "Unavailable"))
    monkeypatch.setattr(
        server.AppContext, "ensure_verification_fetcher", lambda _self: fetch
    )
    result = await server.find_jobs_for_resume(
        "synthetic.md",
        query="python",
        limit=2,
        include_web_search=False,
    )
    assert result.shortlist_size == 0
    assert 2 < result.verification_budget < 9
    assert fetch.await_count == result.verification_budget
    assert result.verification.unreachable_count == fetch.await_count
    assert result.unverified_candidate_count == 9 - fetch.await_count


async def test_pipeline_bounds_concurrency_and_preserves_score_order(
    adapters, monkeypatch
):
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda path, **kwargs: ResumeParseResult(
            resume_path=path,
            profile=ResumeProfile(skills=["Python"]),
        ),
    )
    adapters["remotive"].fetch.return_value = [job(i) for i in range(7)]
    release_first = asyncio.Event()
    active = peak = 0

    async def fetch(url):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        index = int(url.rsplit("/", 1)[1])
        try:
            if index == 0:
                await release_first.wait()
            if index == 4:
                release_first.set()
            return 200, url, f"Python Engineer Role {index}"
        finally:
            active -= 1

    monkeypatch.setattr(
        server.AppContext, "ensure_verification_fetcher", lambda _self: fetch
    )
    result = await asyncio.wait_for(
        server.find_jobs_for_resume(
            "synthetic.md",
            query="python",
            limit=7,
            include_web_search=False,
        ),
        timeout=2,
    )
    assert peak <= 5
    assert [row.job.url for row in result.ranking.ranked] == [
        job(i).url for i in range(7)
    ]


async def test_discovered_stale_date_does_not_enter_shortlist(adapters, monkeypatch):
    profile = ResumeProfile(skills=["Python"])
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda path, **kwargs: ResumeParseResult(resume_path=path, profile=profile),
    )
    stale, fresh = (job(i).model_copy(update={"posted_at": None}) for i in range(2))
    adapters["remotive"].fetch.return_value = [stale, fresh]

    async def fetch(url):
        date = "2025-01-01" if url == stale.url else "2026-01-08"
        index = int(url.rsplit("/", 1)[1])
        return 200, url, f'Python Engineer Role {index}<time datetime="{date}"></time>'

    monkeypatch.setattr(
        server.AppContext, "ensure_verification_fetcher", lambda _self: fetch
    )
    result = await server.find_jobs_for_resume(
        "synthetic.md",
        query="python",
        limit=1,
        include_web_search=False,
    )
    assert [item.job.url for item in result.ranking.ranked] == [fresh.url]
    assert result.verification.live_count == 2
    assert result.age_filtered_after_verification == 1
