"""End-to-end MCP pipeline integration tests for v0.4.0 routing and compatibility."""

from __future__ import annotations

from unittest.mock import AsyncMock

from career_scout import server
from career_scout.models import JobPosting, now_utc


async def test_search_jobs_india_routing_and_python_rss_integration(
    tmp_path, monkeypatch
) -> None:
    t_now = now_utc()

    def _adapter(jobs):
        m = AsyncMock()
        m.fetch.return_value = jobs
        m.aclose = AsyncMock()
        return m

    hasjob_job = JobPosting(
        source="hasjob",
        title="Software Engineer Internship",
        company="Acme India",
        url="https://hasjob.co/acme/intern-1",
        locations=["Bengaluru, India"],
        employment_types=["Internship"],
        description="Python FastAPI intern.",
        posted_at=t_now,
    )
    py_job = JobPosting(
        source="python_org_rss",
        title="Python Software Intern",
        company="GlobalPy",
        url="https://www.python.org/jobs/9001/",
        locations=["Remote, India"],
        is_remote=True,
        employment_types=["Internship"],
        description="Python Django intern.",
        posted_at=t_now,
    )

    fake_adapters = {
        "remotive": _adapter([]),
        "arbeitnow": _adapter([]),
        "jobicy": _adapter([]),
        "remoteok": _adapter([]),
        "himalayas": _adapter([]),
        "freshersworld": _adapter([]),
        "hasjob": _adapter([hasjob_job]),
        "hirist": _adapter([]),
        "weworkremotely": _adapter([]),
        "ats_boards": _adapter([]),
        "python_org_rss": _adapter([py_job]),
        "exa": _adapter([]),
    }

    ctx = server.AppContext(cache_root=tmp_path)
    ctx.adapter_instances = fake_adapters
    monkeypatch.setattr(server, "_create_app_context", lambda: ctx)

    res = await server.search_jobs(
        query="python software intern",
        location="Bengaluru, India",
        include_web_search=False,
        include_optional=False,
    )
    assert res.success is True
    assert res.routing is not None
    assert res.routing["routing_reason"] == "india_intern_or_fresher"
    assert "hasjob" in res.routing["selected_sources"]
    assert "python_org_rss" in res.routing["selected_sources"]
    # Global remote boards deferred to fallback_sources for India intern search
    assert "remotive" in res.routing["fallback_sources"]
    assert fake_adapters["remotive"].fetch.await_count == 0
    assert {j.source for j in res.jobs} == {"hasjob", "python_org_rss"}
