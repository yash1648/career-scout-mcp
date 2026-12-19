"""End-to-end pipeline test on the real resume.

Live and personal-file dependent: runs only when CAREER_SCOUT_E2E=1.
"""

import os

import pytest

_TEST_RESUME_PATH = os.environ.get("CAREER_SCOUT_TEST_RESUME", "")

pytestmark = pytest.mark.skipif(
    os.environ.get("CAREER_SCOUT_E2E") != "1" or not _TEST_RESUME_PATH,
    reason="live e2e tests are opt-in (set CAREER_SCOUT_E2E=1 and CAREER_SCOUT_TEST_RESUME)",
)

from career_scout.server import find_jobs_for_resume


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_find_jobs_for_resume_real():
    """Full pipeline on the real resume.pdf."""
    result = await find_jobs_for_resume(
        resume_path=_TEST_RESUME_PATH,
        query="java spring boot pune",
        max_age_days=14,
        min_score=0.0,
        limit=10,
        include_optional_sources=False,
    )

    assert result.success, f"Pipeline failed: {result.error}"

    # Resume parse
    assert result.resume.success
    profile = result.resume.profile
    assert profile.years_experience is not None
    assert profile.years_experience > 0
    assert profile.seniority_band == "early_career"
    assert len(profile.skills) >= 30
    assert "Java" in profile.core_skills
    assert "Spring Boot" in profile.core_skills
    assert "PostgreSQL" in profile.core_skills
    assert "MySQL" in profile.core_skills
    assert "Docker" in profile.skills

    # Search
    assert result.search.total_found > 0
    assert {s.source for s in result.search.source_health} >= {"remotive", "arbeitnow"}

    # Ranking
    assert len(result.ranking.ranked) > 0
    # excluded may be empty if all jobs pass the threshold
    top = result.ranking.ranked[0]
    assert top.fit.score >= 0.0
    assert top.fit.exp_band_ok
    # Note: top job may have empty matched_skills if the job has no skill_hints
    # This is valid - it means the job exposes no skill signals

    # Verification: every ranked entry is a confirmed-live job
    assert result.verification.live_count == len(result.ranking.ranked)
    assert result.verification.total_checked >= len(result.ranking.ranked)
    assert result.success


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_find_jobs_for_resume_remote():
    """Full pipeline with remote preference."""
    result = await find_jobs_for_resume(
        resume_path=_TEST_RESUME_PATH,
        query="java spring boot remote",
        max_age_days=14,
        min_score=35.0,
        limit=5,
        include_optional_sources=False,
    )

    assert result.success
    assert result.search.total_found > 0
    # Remote-friendly portals should be in results
    sources = {s.source for s in result.search.source_health}
    assert "remotive" in sources
    assert "arbeitnow" in sources
    assert "jobicy" in sources


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-m", "e2e"])
