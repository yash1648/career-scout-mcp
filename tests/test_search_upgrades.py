"""Offline unit tests for Instahyre, WeWorkRemotely, Exa SSE/multi-site, latest-first sorting, and application tracking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from career_scout.adapters.exa import ExaAdapter
from career_scout.adapters.instahyre import extract_jobs as extract_instahyre_jobs
from career_scout.adapters.weworkremotely import parse_rss_items as parse_wwr_rss
from career_scout.models import JobPosting
from career_scout.server import (
    filter_jobs_by_age,
    get_application_status,
    sort_jobs_latest_first,
    track_application,
)


def test_instahyre_extract_jobs() -> None:
    payload = {
        "objects": [
            {
                "id": 425131,
                "title": "Senior Java Developer",
                "employer": {"company_name": "Razorpay"},
                "locations": ["Bangalore", "Work From Home"],
                "keywords": ["Java", "Spring Boot", "Microservices"],
                "public_url": "/job-425131-senior-java-developer-at-razorpay-bangalore/",
                "reviewed_at": "2026-11-29T10:00:00Z",
            }
        ],
        "meta": {"total_count": 1},
    }
    items = extract_instahyre_jobs(payload)
    assert len(items) == 1
    job = JobPosting.model_validate(items[0])
    assert job.source == "instahyre"
    assert job.source_id == "425131"
    assert job.company == "Razorpay"
    assert job.is_remote is True
    assert (
        job.url
        == "https://www.instahyre.com/job-425131-senior-java-developer-at-razorpay-bangalore/"
    )
    assert "Java" in job.skill_hints
    assert job.posted_at is not None


def test_weworkremotely_parse_rss() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Acme Corp: Senior Python Backend Engineer</title>
          <link>https://weworkremotely.com/remote-jobs/acme-senior-python</link>
          <pubDate>Mon, 30 Nov 2026 12:00:00 +0000</pubDate>
          <region>Anywhere in the World</region>
          <category>Back-End Programming</category>
          <description>&lt;p&gt;Build &lt;strong&gt;FastAPI&lt;/strong&gt; services.&lt;/p&gt;</description>
        </item>
      </channel>
    </rss>"""
    jobs = parse_wwr_rss(rss)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source == "weworkremotely"
    assert job.company == "Acme Corp"
    assert job.title == "Senior Python Backend Engineer"
    assert job.is_remote is True
    assert job.posted_at == datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    assert "Build FastAPI services." in (job.description or "")


@pytest.mark.asyncio
async def test_exa_sse_parsing_and_platform_inference() -> None:
    sse_body = (
        "event: message\n"
        'data: {"result":{"content":[{"type":"text","text":"'
        "Title: Infosys hiring Java Spring Boot Developer\\n"
        "URL: https://in.linkedin.com/jobs/view/java-spring-boot-4433447750\\n"
        "Published: 2026-11-29T08:00:00Z\\n"
        "Author: N/A\\n"
        "Highlights:\\n"
        "Bangalore, India\\n"
        "3-5 years experience with Java and Spring Boot.\\n"
        "---\\n"
        "Title: Backend Engineer job at Razorpay - Instahyre\\n"
        "URL: https://www.instahyre.com/job-998877-backend-engineer-at-razorpay/\\n"
        "Published: N/A\\n"
        "Highlights:\\n"
        "## at Razorpay\\n"
        "Go and PostgreSQL"
        '"}]}}\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            b'"method":"initialize"' in request.content
            or b'"method": "initialize"' in request.content
        ):
            return httpx.Response(
                200, headers={"mcp-session-id": "sess-123"}, json={"result": {}}
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse_body,
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = ExaAdapter(client=client)
        jobs = await adapter.fetch("java spring boot", {"multi_site": False})

    assert len(jobs) == 2
    li, inst = jobs
    assert li.source == "linkedin"
    assert li.source_id == "4433447750"
    assert li.company == "Infosys"
    assert li.posted_at is not None
    assert "3-5 years experience" in (li.description or "")

    assert inst.source == "instahyre"
    assert inst.source_id == "998877"
    assert inst.company == "Razorpay"


def test_sort_and_filter_latest_first() -> None:
    now = datetime.now(UTC)
    old_job = JobPosting(
        source="remotive",
        title="Old Job",
        url="https://example.com/old",
        posted_at=now - timedelta(days=20),
    )
    new_job = JobPosting(
        source="instahyre",
        title="New Job",
        url="https://example.com/new",
        posted_at=now - timedelta(hours=3),
    )
    undated_job = JobPosting(
        source="exa",
        title="Undated Job",
        url="https://example.com/undated",
        posted_at=None,
    )

    sorted_jobs = sort_jobs_latest_first([undated_job, old_job, new_job])
    assert [j.title for j in sorted_jobs] == ["New Job", "Old Job", "Undated Job"]

    recent_with_undated = filter_jobs_by_age(
        sorted_jobs, max_age_days=7, include_undated=True
    )
    assert [j.title for j in recent_with_undated] == ["New Job", "Undated Job"]

    recent_only = filter_jobs_by_age(sorted_jobs, max_age_days=7, include_undated=False)
    assert [j.title for j in recent_only] == ["New Job"]


@pytest.mark.asyncio
async def test_application_tracking_tools(tmp_path, monkeypatch) -> None:
    import career_scout.server as srv

    monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)

    res = await track_application(
        canonical_url="https://www.instahyre.com/job-123-backend/",
        title="Backend Engineer",
        source="instahyre",
        company="Razorpay",
        status="applied",
        notes="Applied via Instahyre",
    )
    assert res["success"] is True
    assert res["entry"]["status"] == "applied"

    status_res = await get_application_status()
    assert status_res["total"] == 1
    assert status_res["counts_by_status"]["applied"] == 1
    assert status_res["applications"][0]["company"] == "Razorpay"


def test_filter_jobs_by_query_removes_noise() -> None:
    from career_scout.server import filter_jobs_by_query

    java_job = JobPosting(
        source="arbeitnow",
        title="Backend Engineer (Spring Boot)",
        company="Acme",
        url="https://example.com/java",
        description="Build Java microservices.",
    )
    noise_job = JobPosting(
        source="arbeitnow",
        title="Customer Success Account Manager",
        company="Samsara",
        url="https://example.com/csm",
        description="Manage enterprise customer accounts and renewals.",
    )
    filtered = filter_jobs_by_query([java_job, noise_job], "java spring boot")
    assert [j.title for j in filtered] == ["Backend Engineer (Spring Boot)"]


def test_verify_enriches_undated_job() -> None:
    from career_scout.verify import _enrich_job_from_page

    job = JobPosting(
        source="linkedin",
        title="Java Developer",
        url="https://in.linkedin.com/jobs/view/123",
        posted_at=None,
    )
    html = '<script type="application/ld+json">{"datePosted": "2026-11-30T10:00:00Z"}</script>'
    enriched = _enrich_job_from_page(
        job, html, "Java Developer at Acme Corp " + "x" * 250
    )
    assert enriched is not job
    assert job.posted_at is job.description is None
    assert job.posted_at_basis == "unknown"
    assert enriched.posted_at == datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC)
    assert enriched.posted_at_basis == "source_reported"
    assert enriched.raw_posted_text == "2026-11-30T10:00:00Z"
    assert enriched.description is not None and len(enriched.description) > 200
    assert JobPosting.model_validate(enriched.model_dump()) == enriched

    job2 = JobPosting(
        source="exa",
        title="Python Developer",
        url="https://example.com/py",
        posted_at=None,
    )
    enriched2 = _enrich_job_from_page(
        job2, "<html></html>", "Posted 2 days ago - Python Developer"
    )
    assert enriched2 is not job2 and job2.posted_at is None
    assert enriched2.posted_at is not None
    assert enriched2.posted_at_basis == "derived_from_relative_text"
    assert enriched2.raw_posted_text == "Posted 2 days ago"


@pytest.mark.asyncio
async def test_analyze_outcomes_and_bundle(tmp_path, monkeypatch) -> None:
    import zipfile

    import career_scout.server as srv
    from career_scout.models import ResumeProfile
    from career_scout.store import save_job, save_profile

    monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)

    for i in range(3):
        await track_application(
            canonical_url=f"https://example.com/job-{i}",
            title=f"Backend Dev {i}",
            source="naukri",
            company=f"Co{i}",
            status="rejected",
        )
    analysis = await srv.analyze_application_outcomes()
    assert analysis["total_applied"] == 3
    assert analysis["consecutive_rejections"] == 3
    assert any("3 rejections in a row" in d for d in analysis["diagnostics"])

    # Bundle test
    profile = ResumeProfile(
        skills=["Java", "Spring Boot", "PostgreSQL"],
        years_experience=2.0,
        content_sha256="a" * 64,
    )
    save_profile(profile, root=tmp_path)
    job = JobPosting(
        source="instahyre",
        source_id="555",
        title="Java Spring Boot Developer",
        company="Razorpay",
        url="https://www.instahyre.com/job-555-java/",
        description="Looking for Java and Spring Boot engineer with PostgreSQL and Kafka.",
        skill_hints=["Java", "Spring Boot", "PostgreSQL", "Kafka"],
    )
    save_job(job, root=tmp_path)

    bundle_res = await srv.generate_application_bundle(
        canonical_urls=[job.canonical_url],
        output_dir=str(tmp_path / "out"),
    )
    assert bundle_res["success"] is True
    assert bundle_res["bundled_count"] == 1
    with zipfile.ZipFile(bundle_res["zip_path"], "r") as zf:
        names = zf.namelist()
        assert "job_tracker.csv" in names
        assert any("Resume_Razorpay" in n for n in names)
        assert any("CoverLetter_Razorpay" in n for n in names)


@pytest.mark.asyncio
async def test_find_jobs_for_resume_forwards_cron_flags(tmp_path, monkeypatch) -> None:
    import career_scout.server as srv
    from career_scout.models import (
        JobSearchResult,
        ResumeParseResult,
        ResumeProfile,
        VerificationReport,
    )

    monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)
    monkeypatch.setattr(
        srv,
        "parse_resume",
        lambda path, cache_dir=None: ResumeParseResult(
            success=True,
            resume_path=path,
            profile=ResumeProfile(skills=["Python"], years_experience=2.0),
        ),
    )

    captured: dict[str, object] = {}

    async def fake_search_all_portals(query, filters=None, **kwargs):
        captured["query"] = query
        captured.update(kwargs)
        return JobSearchResult(query=query, total_found=0, jobs=[], source_health=[])

    monkeypatch.setattr(srv, "_search_all_portals", fake_search_all_portals)
    monkeypatch.setattr(
        srv,
        "verify_jobs",
        AsyncMock(return_value=VerificationReport(results=[])),
    )

    res = await srv.find_jobs_for_resume(
        resume_path=str(tmp_path / "resume.pdf"),
        query="python backend",
        max_age_days=3,
        since_last_run=True,
        include_undated=False,
        strict_query=False,
        compact=True,
    )

    assert res.success is True
    assert captured["since_last_run"] is True
    assert captured["include_undated"] is False
    assert captured["strict_query"] is False
    assert captured["max_age_days"] == 3
    assert res.ranking.ranked == []
