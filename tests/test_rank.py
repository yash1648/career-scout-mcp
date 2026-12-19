"""Offline rank + verify semantics tests."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from career_scout.models import JobPosting, ResumeProfile, SeniorityBand
from career_scout.rank import ExperienceBand, extract_experience_band, rank_jobs


def make_job(title: str, company: str, skills: list[str], posted_days_ago: int = 1,
             exp_text: str | None = None, location: str = "Remote", posted_at: datetime | None = None) -> JobPosting:
    """Helper to create a test job."""
    if posted_at is None:
        posted = datetime.now(UTC) - timedelta(days=posted_days_ago)
    else:
        posted = posted_at
    return JobPosting(
        source="test",
        title=title,
        company=company,
        url=f"https://example.com/job/{title.lower().replace(' ', '-')}",
        description=f"{title} at {company}. Skills: {', '.join(skills)}",
        posted_at=posted,
        skill_hints=skills,
        raw_experience_text=exp_text,
        location=location,
    )


def make_profile(skills: list[str], years: float = 1.0, seniority: SeniorityBand = "early_career",
                 locations: list[str] | None = None) -> ResumeProfile:
    """Helper to create a test profile."""
    if locations is None:
        locations = ["Remote"]
    test_content = f"test-profile-{'-'.join(skills)}-{years}"
    sha = hashlib.sha256(test_content.encode()).hexdigest()
    return ResumeProfile(
        raw_text="",
        skills=skills,
        core_skills=skills[:5],
        years_experience=years,
        seniority_band=seniority,
        locations=locations,
        remote_preference="remote",
        content_sha256=sha,
    )


class TestExtractExperienceBand:
    def test_parses_standard_range(self):
        job = make_job("Java Developer", "TestCo", ["Java"], exp_text="2 - 5 Years")
        band = extract_experience_band(job)
        assert isinstance(band, ExperienceBand)
        assert band.min_years == 2.0
        assert band.max_years == 5.0
        assert band.raw_text == "2 - 5 Years"

    def test_parses_en_dash(self):
        job = make_job("Java Developer", "TestCo", ["Java"], exp_text="0–1 Year (Freshers Eligible)")
        band = extract_experience_band(job)
        assert isinstance(band, ExperienceBand)
        assert band.min_years == 0.0
        assert band.max_years == 1.0
        assert band.raw_text == "0–1 Year"

    def test_parses_fresher(self):
        job = make_job("Java Developer", "TestCo", ["Java"], exp_text="Freshers welcome, 0-1 Year")
        band = extract_experience_band(job)
        assert isinstance(band, ExperienceBand)
        assert band.min_years == 0.0
        assert band.max_years == 1.0

    def test_returns_none_for_missing(self):
        job = make_job("Java Developer", "TestCo", ["Java"], exp_text=None)
        band = extract_experience_band(job)
        assert band.min_years is None
        assert band.max_years is None


class TestRankJobs:
    def test_skill_overlap_scoring(self):
        profile = make_profile(["Java", "Spring Boot", "PostgreSQL", "Docker"])
        jobs = [
            make_job("Java Developer", "Co1", ["Java", "Spring Boot", "PostgreSQL"], posted_days_ago=1),
            make_job("Python Developer", "Co2", ["Python", "Django"], posted_days_ago=1),
        ]
        result = rank_jobs(profile, jobs, now=datetime.now(UTC), min_score=50.0)
        assert len(result.ranked) == 1
        assert result.ranked[0].job.title == "Java Developer"
        assert result.ranked[0].fit.skill_score >= 70

    def test_experience_band_violation_excluded(self):
        profile = make_profile(["Java", "Spring Boot"], years=1.0)
        jobs = [
            make_job("Senior Java Developer", "Co1", ["Java", "Spring Boot"], 
                     posted_days_ago=1, exp_text="5 - 8 Years"),
        ]
        result = rank_jobs(profile, jobs, now=datetime.now(UTC))
        assert len(result.ranked) == 0
        assert len(result.excluded) == 1
        assert not result.excluded[0].fit.exp_band_ok
        assert result.excluded[0].fit.score <= 30  # hard cap

    def test_undated_listings_never_latest(self):
        profile = make_profile(["Java", "Spring Boot"])
        now = datetime.now(UTC)
        jobs = [
            make_job("Java Developer", "Co1", ["Java", "Spring Boot"], posted_at=now - timedelta(days=1)),
            make_job("Java Developer", "Co2", ["Java", "Spring Boot"], posted_at=None),  # undated
        ]
        result = rank_jobs(profile, jobs, now=now)
        # Dated job should rank higher even if skills are identical
        assert result.ranked[0].job.title == "Java Developer"
        assert result.ranked[0].job.posted_at is not None

    def test_deterministic_ordering(self):
        profile = make_profile(["Java", "Spring Boot"])
        jobs = [
            make_job("Java Developer A", "Co1", ["Java", "Spring Boot"], posted_days_ago=1),
            make_job("Java Developer B", "Co2", ["Java", "Spring Boot"], posted_days_ago=1),
        ]
        result1 = rank_jobs(profile, jobs, now=datetime.now(UTC))
        result2 = rank_jobs(profile, jobs, now=datetime.now(UTC))
        assert [r.job.title for r in result1.ranked] == [r.job.title for r in result2.ranked]

    def test_location_bonus_for_matching(self):
        profile = make_profile(["Java"], locations=["Pune, Maharashtra"])
        jobs = [
            make_job("Java Developer", "Co1", ["Java"], posted_days_ago=1, location="Pune, Maharashtra"),
            make_job("Java Developer", "Co2", ["Java"], posted_days_ago=1, location="Bangalore"),
        ]
        result = rank_jobs(profile, jobs, now=datetime.now(UTC))
        assert result.ranked[0].job.company == "Co1"
        assert result.ranked[0].fit.location_score > result.ranked[1].fit.location_score


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
