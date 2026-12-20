"""Batch 2 regression tests for geographic/seniority eligibility and ranking quality."""

from __future__ import annotations

from datetime import UTC, datetime

from career_scout.models import JobPosting, ResumeProfile
from career_scout.rank import rank_jobs, score_job


def _job(
    title: str,
    *,
    company: str = "Acme",
    locations: list[str] | None = None,
    is_remote: bool | None = None,
    description: str = "Build backend services in Python and PostgreSQL.",
    url_suffix: str = "1",
) -> JobPosting:
    return JobPosting(
        title=title,
        company=company,
        url=f"https://example.com/jobs/{url_suffix}",
        source="weworkremotely",
        locations=locations or [],
        is_remote=is_remote,
        description=description,
        posted_at=datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
    )


def test_remote_geo_restrictions_exclude_incompatible_india_candidate() -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    india_profile = ResumeProfile(
        titles=["Backend Engineer"],
        skills=["Python", "PostgreSQL", "Docker"],
        core_skills=["Python", "PostgreSQL"],
        years_experience=3.0,
        seniority_band="mid",
        locations=["India", "Bengaluru"],
        remote_preference="remote",
    )
    jobs = [
        _job(
            "Backend Engineer", locations=["USA Only"], is_remote=True, url_suffix="usa"
        ),
        _job(
            "Backend Engineer",
            locations=["Latin America Only"],
            is_remote=True,
            url_suffix="latam",
        ),
        _job(
            "Backend Engineer", locations=["UK Only"], is_remote=True, url_suffix="uk"
        ),
        _job(
            "Backend Engineer",
            locations=["North America Only"],
            is_remote=True,
            url_suffix="na",
        ),
        _job(
            "Backend Engineer", locations=["EU Only"], is_remote=True, url_suffix="eu"
        ),
        _job(
            "Backend Engineer",
            locations=["Remote"],
            is_remote=True,
            description="Must be authorized to work in the US without sponsorship. Python and PostgreSQL.",
            url_suffix="us-auth",
        ),
        _job(
            "Backend Engineer",
            locations=["Anywhere in the World"],
            is_remote=True,
            url_suffix="world",
        ),
        _job(
            "Backend Engineer",
            locations=["APAC Only"],
            is_remote=True,
            url_suffix="apac",
        ),
    ]
    res = rank_jobs(india_profile, jobs, now=now, min_score=30.0)
    ranked_urls = {r.job.url for r in res.ranked}
    assert ranked_urls == {
        "https://example.com/jobs/world",
        "https://example.com/jobs/apac",
        "https://example.com/jobs/us-auth",
    }
    assert next(r.fit.eligibility for r in res.ranked if r.job.url.endswith("/us-auth")) == "unknown"
    for ex in res.excluded:
        assert ex.fit.eligibility == "incompatible"
        assert ex.fit.eligibility_reasons


def test_hq_mention_is_not_mistaken_for_geo_restriction() -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    india_profile = ResumeProfile(
        titles=["Software Engineer"],
        skills=["Python", "PostgreSQL"],
        core_skills=["Python"],
        years_experience=2.0,
        seniority_band="mid",
        locations=["India"],
        remote_preference="remote",
    )
    job = _job(
        "Software Engineer",
        locations=["Anywhere in the World"],
        is_remote=True,
        description="Founded and headquartered in San Francisco, US. Work remotely from anywhere in Python.",
        url_suffix="hq",
    )
    fit = score_job(india_profile, job, now=now)
    assert fit.eligibility == "eligible"


def test_unknown_remote_eligibility_remains_visible_as_uncertain() -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    india_profile = ResumeProfile(
        titles=["Backend Engineer"],
        skills=["Python", "PostgreSQL"],
        core_skills=["Python"],
        years_experience=2.0,
        seniority_band="mid",
        locations=["India"],
        remote_preference="remote",
    )
    job = _job("Backend Engineer", locations=[], is_remote=True, url_suffix="unstated")
    fit = score_job(india_profile, job, now=now)
    assert fit.eligibility == "unknown"
    assert any(
        "uncertain" in r.lower() or "unstated" in r.lower()
        for r in fit.eligibility_reasons
    )


def test_executive_and_senior_roles_excluded_for_intern() -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    intern = ResumeProfile(
        titles=["Software Engineering Intern"],
        skills=["Python", "Git"],
        core_skills=["Python"],
        years_experience=0.0,
        seniority_band="intern",
        locations=["India"],
        remote_preference="flexible",
    )
    jobs = [
        _job(
            "Vice President – Supply Chain Engineering",
            locations=["Anywhere in the World"],
            is_remote=True,
            description="",
            url_suffix="vp",
        ),
        _job(
            "RVP, Solution Engineering",
            locations=["Anywhere in the World"],
            is_remote=True,
            description="",
            url_suffix="rvp",
        ),
        _job(
            "Engineering Manager",
            locations=["Anywhere in the World"],
            is_remote=True,
            description="Python",
            url_suffix="em",
        ),
        _job(
            "Software Engineering Intern",
            locations=["Anywhere in the World"],
            is_remote=True,
            description="Python and Git.",
            url_suffix="intern",
        ),
    ]
    res = rank_jobs(intern, jobs, now=now, min_score=30.0)
    assert [r.job.url for r in res.ranked] == ["https://example.com/jobs/intern"]
    assert all(ex.fit.eligibility == "incompatible" for ex in res.excluded)


def test_empty_skill_vocabulary_does_not_outrank_matched_job() -> None:
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    prof = ResumeProfile(
        titles=["Backend Engineer"],
        skills=["Python", "PostgreSQL", "Docker"],
        core_skills=["Python", "PostgreSQL"],
        years_experience=2.0,
        seniority_band="mid",
        locations=["Remote"],
        remote_preference="remote",
    )
    no_skills = _job(
        "Backend Engineer",
        locations=["Anywhere in the World"],
        is_remote=True,
        description="Great team!",
        url_suffix="empty",
    )
    good_match = _job(
        "Backend Engineer",
        locations=["Anywhere in the World"],
        is_remote=True,
        description="Python, PostgreSQL, Docker.",
        url_suffix="match",
    )
    f_empty = score_job(prof, no_skills, now=now)
    f_match = score_job(prof, good_match, now=now)
    assert f_empty.skill_score is not None and f_empty.skill_score < 50.0
    assert f_match.score > f_empty.score


def test_description_hiring_restrictions_override_generic_worldwide_location() -> None:
    profile = ResumeProfile(
        titles=["Backend Engineer"],
        skills=["Python"],
        locations=["India"],
        years_experience=3,
        seniority_band="mid",
    )
    descriptions = (
        "Remote position only open to candidates residing in Canada. Build Python APIs.",
        "This position is US - Remote Eligible. Build Python APIs.",
        "Remote worldwide except India. Build Python APIs.",
        "Hiring in APAC only. Remote in Canada. Build Python APIs.",
    )
    jobs = [
        _job("Backend Engineer", locations=["Worldwide"], is_remote=True,
             description=description, url_suffix=str(i))
        for i, description in enumerate(descriptions)
    ]
    result = rank_jobs(profile, jobs, now=datetime(2026, 12, 19, tzinfo=UTC))
    assert not result.ranked
    assert [row.fit.eligibility for row in result.excluded] == ["incompatible"] * 4
