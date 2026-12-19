"""Offline tests for salary extraction, ranking breakdown, and analyze_skill_gaps."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout import server
from career_scout.models import JobPosting, ResumeProfile
from career_scout.rank import rank_jobs
from career_scout.salary import aggregate_salary_insights, extract_salary_signal
from career_scout.store import save_job, save_profile


def test_salary_extraction_and_non_salary_rejection() -> None:
    inr_job = JobPosting(
        source="hirist",
        title="Backend Engineer",
        url="https://jobs.example/inr",
        description="Compensation: 12-18 LPA based on experience.",
    )
    sig_inr = extract_salary_signal(inr_job)
    assert sig_inr is not None
    assert (
        sig_inr.min_amount,
        sig_inr.max_amount,
        sig_inr.currency,
        sig_inr.period,
    ) == (
        1_200_000.0,
        1_800_000.0,
        "INR",
        "annual",
    )

    usd_hourly = JobPosting(
        source="remotive",
        title="Contract Engineer",
        url="https://jobs.example/hr",
        description="Rate: $60 - $80/hr remote.",
    )
    sig_hr = extract_salary_signal(usd_hourly)
    assert sig_hr is not None
    assert (sig_hr.min_amount, sig_hr.max_amount, sig_hr.currency, sig_hr.period) == (
        60.0,
        80.0,
        "USD",
        "hourly",
    )

    non_salary = JobPosting(
        source="remotive",
        title="Platform Engineer",
        url="https://jobs.example/nonsal",
        description="In 2026 we serve 100k users and 50k requests/sec with $5 credits.",
    )
    assert extract_salary_signal(non_salary) is None


def test_salary_aggregation_low_n_guard_and_buckets() -> None:
    jobs = [
        JobPosting(
            source="remotive",
            title=f"Eng {i}",
            url=f"https://jobs.example/s/{i}",
            salary_min=100_000 + i * 10_000,
            salary_max=120_000 + i * 10_000,
            salary_currency="USD",
            salary_period="annual",
        )
        for i in range(3)
    ] + [
        JobPosting(
            source="hirist",
            title="INR Eng",
            url="https://jobs.example/s/inr",
            description="10-14 LPA",
        ),
        JobPosting(
            source="remotive",
            title="Undisclosed",
            url="https://jobs.example/s/none",
            description="Competitive package.",
        ),
    ]
    insights = aggregate_salary_insights(jobs)
    assert insights["jobs_analyzed"] == 5
    assert insights["disclosed_count"] == 4
    assert insights["undisclosed_count"] == 1
    by_cur = {(b["currency"], b["period"]): b for b in insights["buckets"]}
    assert by_cur[("USD", "annual")]["n"] == 3
    assert by_cur[("USD", "annual")]["low_sample_size"] is False
    assert by_cur[("USD", "annual")]["median"] == 120_000.0
    assert by_cur[("INR", "annual")]["n"] == 1
    assert by_cur[("INR", "annual")]["low_sample_size"] is True
    assert by_cur[("INR", "annual")]["median"] is None


def test_ranking_breakdown_preserves_scores() -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    profile = ResumeProfile(
        skills=["Python", "FastAPI"],
        core_skills=["Python"],
        years_experience=3.0,
        locations=["Remote"],
        remote_preference="remote",
        content_sha256="d" * 64,
    )
    job = JobPosting(
        source="remotive",
        title="Python Backend Engineer",
        url="https://jobs.example/1",
        description="Looking for Python, FastAPI, Kubernetes.",
        locations=["Remote"],
        is_remote=True,
        posted_at=now,
    )
    res = rank_jobs(profile, [job], now=now, min_score=0.0)
    assert len(res.ranked) == 1
    fit = res.ranked[0].fit
    assert fit.breakdown is not None
    assert fit.breakdown.skill_score == fit.skill_score
    assert fit.breakdown.experience_score == fit.experience_score
    assert fit.breakdown.location_score == fit.location_score
    assert fit.breakdown.recency_score == fit.recency_score


@pytest.mark.asyncio
async def test_analyze_skill_gaps_and_profiles_resource(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)

    # Empty cache without profile -> structured failure
    empty_res = await server.analyze_skill_gaps()
    assert empty_res["success"] is False

    profile = ResumeProfile(
        skills=["Python", "FastAPI"],
        core_skills=["Python"],
        years_experience=3.0,
        content_sha256="e" * 64,
    )
    save_profile(profile, root=tmp_path, profile_name="backend", set_default=True)

    for i in range(4):
        save_job(
            JobPosting(
                source="remotive",
                title=f"Python Engineer {i}",
                url=f"https://jobs.example/gap/{i}",
                description="Python, FastAPI, Kubernetes, Docker, $120k - $140k",
                locations=["Remote"],
                is_remote=True,
                posted_at=datetime(2026, 12, 18, tzinfo=UTC),
            ),
            root=tmp_path,
        )

    res = await server.analyze_skill_gaps(
        query="Python", location="remote", profile_name="backend"
    )
    assert res["success"] is True
    assert res["jobs_analyzed"] == 4
    missing_map = {item["skill"]: item for item in res["missing_skills"]}
    assert missing_map["kubernetes"]["jobs_requiring"] == 4
    assert missing_map["kubernetes"]["frequency"] == 1.0
    assert len(missing_map["kubernetes"]["example_urls"]) == 3
    assert res["salary_insights"]["disclosed_count"] == 4

    # Verify career://profiles resource
    prof_res = await server.mcp.read_resource("career://profiles")
    prof_data = json.loads(prof_res[0].content)
    assert len(prof_data["profiles"]) == 1
    assert prof_data["profiles"][0]["name"] == "backend"
    assert prof_data["profiles"][0]["is_default"] is True

    # Verify annotations on analyze_skill_gaps
    tools = {t.name: t for t in await server.mcp.list_tools()}
    ann = tools["analyze_skill_gaps"].annotations
    assert (
        ann.read_only_hint,
        ann.idempotent_hint,
        ann.destructive_hint,
        ann.open_world_hint,
    ) == (
        True,
        True,
        False,
        False,
    )
