"""Unit tests for Phase 2-5 upgrades: short-skill matching, 4-tier apply URL extraction, compact mode, get_job_details."""

import hashlib
from datetime import UTC, datetime

import pytest

from career_scout.models import (
    FitScore,
    JobPosting,
    JobRankingResult,
    JobSearchResult,
    RankedJob,
    ResumeProfile,
    VerificationResult,
)
from career_scout.rank import (
    score_skills,
)
from career_scout.server import (
    get_job_details,
)
from career_scout.store import (
    save_job,
    save_profile,
)
from career_scout.verify import (
    _extract_apply_url,
    _find_apply_url_in_json,
)


def make_sha256(content: str) -> str:
    """Generate a valid SHA256 for testing."""
    return hashlib.sha256(content.encode()).hexdigest()


def make_profile(
    skills: list[str], core_skills: list[str] | None = None, **kwargs
) -> "ResumeProfile":
    """Create a ResumeProfile with valid SHA256."""
    from career_scout.models import ResumeProfile

    skills = skills or []
    core = core_skills or skills[:3]
    content = f"test-profile-{'-'.join(skills)}"
    sha = hashlib.sha256(content.encode()).hexdigest()
    return ResumeProfile(
        raw_text="",
        skills=skills,
        core_skills=core,
        years_experience=2.0,
        seniority_band="mid",
        locations=["Remote"],
        remote_preference="remote",
        content_sha256=sha,
        **kwargs,
    )


def make_job(
    title: str,
    company: str,
    skills: list[str],
    description: str | None = None,
    **kwargs,
) -> "JobPosting":
    """Create a JobPosting with standard defaults."""
    from career_scout.models import JobPosting

    desc = description or f"{title} at {company}. Skills: {', '.join(skills)}"
    return JobPosting(
        source="test",
        title=title,
        company=company,
        url=f"https://example.com/job/{hash(title) % 10000}",
        description=desc,
        skill_hints=skills,
        posted_at=datetime.now(UTC),
        **kwargs,
    )


class TestShortSkillMatching:
    """Test that short tech skills (1-3 chars) are matched correctly."""

    def test_c_is_matched(self):
        """C should be matched in job descriptions."""
        job = make_job(
            "C Developer",
            "TestCo",
            ["C"],
            "We need a C developer with systems programming experience.",
        )
        profile = make_profile(["C", "Python"], core_skills=["C"])
        result = score_skills(profile, job)
        assert "C" in result.matched
        assert result.score > 50

    def test_go_is_matched(self):
        """Go should be matched in job descriptions."""
        job = make_job(
            "Go Developer",
            "TestCo",
            ["Go"],
            "We need a Go developer for microservices.",
        )
        profile = make_profile(["Go", "Python"], core_skills=["Go"])
        result = score_skills(profile, job)
        assert "Go" in result.matched
        assert result.score > 50

    def test_sql_is_matched(self):
        """SQL should be matched in job descriptions."""
        job = make_job(
            "SQL Developer",
            "TestCo",
            ["SQL"],
            "Strong SQL skills required for database optimization.",
        )
        profile = make_profile(["SQL", "Python"], core_skills=["SQL"])
        result = score_skills(profile, job)
        assert "SQL" in result.matched
        assert result.score > 50

    def test_aws_is_matched(self):
        """AWS should be matched in job descriptions."""
        job = make_job(
            "Cloud Engineer",
            "TestCo",
            ["AWS"],
            "AWS experience required for cloud infrastructure.",
        )
        profile = make_profile(["AWS", "Docker"], core_skills=["AWS"])
        result = score_skills(profile, job)
        assert "AWS" in result.matched
        assert result.score > 50

    def test_k8s_is_matched(self):
        """K8s should be matched in job descriptions."""
        job = make_job(
            "DevOps Engineer",
            "TestCo",
            ["Kubernetes", "K8s"],
            "Kubernetes (K8s) experience required.",
        )
        profile = make_profile(["K8s", "Docker"], core_skills=["K8s"])
        result = score_skills(profile, job)
        assert "Kubernetes" in result.matched
        assert result.score > 50

    def test_rust_is_matched(self):
        """Rust should be matched in job descriptions."""
        job = make_job(
            "Rust Developer",
            "TestCo",
            ["Rust"],
            "Rust experience for systems programming.",
        )
        profile = make_profile(["Rust", "C++"], core_skills=["Rust"])
        result = score_skills(profile, job)
        assert "Rust" in result.matched
        assert result.score > 50

    def test_jwt_is_matched(self):
        """JWT should be matched in job descriptions."""
        job = make_job(
            "Backend Engineer",
            "TestCo",
            ["JWT"],
            "JWT authentication implementation required.",
        )
        profile = make_profile(["JWT", "OAuth"], core_skills=["JWT"])
        result = score_skills(profile, job)
        assert "JWT" in result.matched
        assert result.score > 50

    def test_go_not_false_positive_in_go_to_market(self):
        """'go' in 'go to market' should NOT match as Go skill."""
        job = make_job(
            "Product Manager",
            "TestCo",
            ["Strategy"],
            "Go to market strategy for new product launch.",
        )
        profile = make_profile(["Go", "Python"], core_skills=["Go"])
        result = score_skills(profile, job)
        # Should NOT match Go because "go" appears as common word, not skill
        assert "Go" not in result.matched or result.score < 50

    def test_c_not_false_positive_in_ac_grade(self):
        """'c' in 'a c grade' should NOT match as C skill."""
        job = make_job(
            "Teacher", "TestCo", ["Teaching"], "Received a c grade on the assignment."
        )
        profile = make_profile(["C", "Python"], core_skills=["C"])
        result = score_skills(profile, job)
        # Should NOT match C because "c" appears as grade, not skill
        assert "C" not in result.matched or result.score < 50


class TestFourTierApplyUrlExtraction:
    """Test the 4-tier apply URL extraction in verify.py"""

    def test_tier1_json_ld(self):
        """Tier 1: JSON-LD structured data (schema.org JobPosting)"""
        html = """
        <html>
        <script type="application/ld+json">
        {
            "@type": "JobPosting",
            "title": "Software Engineer",
            "applyUrl": "https://company.greenhouse.io/jobs/12345",
            "hiringOrganization": {"@type": "Organization", "sameAs": "https://company.com"}
        }
        </script>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.greenhouse.io/jobs/12345"

    def test_tier1_json_ld_with_hiring_org_sameas(self):
        """Tier 1: JSON-LD with hiringOrganization.sameAs"""
        html = """
        <html>
        <script type="application/ld+json">
        {
            "@type": "JobPosting",
            "title": "Software Engineer",
            "hiringOrganization": {"@type": "Organization", "sameAs": "https://company.com/careers"}
        }
        </script>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.com/careers"

    def test_tier2_next_data(self):
        """Tier 2: Next.js __NEXT_DATA__"""
        html = """
        <html>
        <script id="__NEXT_DATA__" type="application/json">
        {"props": {"pageProps": {"job": {"applyUrl": "https://company.lever.co/jobs/abc123"}}}}
        </script>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.lever.co/jobs/abc123"

    def test_tier2_initial_state(self):
        """Tier 2: window.__INITIAL_STATE__"""
        html = """
        <html>
        <script>
        window.__INITIAL_STATE__ = {"job": {"applyUrl": "https://company.workday.com/jobs/456", "title": "Engineer"}}
        </script>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.workday.com/jobs/456"

    def test_tier3_dom_attributes_greenhouse(self):
        """Tier 3: DOM attributes - Greenhouse link"""
        html = """
        <html>
        <a href="https://boards.greenhouse.io/company/jobs/12345" class="apply-button">Apply Now</a>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert "greenhouse.io" in url

    def test_tier3_dom_attributes_lever(self):
        """Tier 3: DOM attributes - Lever link"""
        html = """
        <html>
        <a href="https://jobs.lever.co/company/abc123" data-apply-url="https://jobs.lever.co/company/abc123/apply">Apply</a>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert "lever.co" in url

    def test_tier3_button_data_attributes(self):
        """Tier 3: Button with data-apply-url"""
        html = """
        <html>
        <button data-apply-url="https://company.workday.com/jobs/789/apply">Apply Now</button>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.workday.com/jobs/789/apply"

    def test_tier4_regex_fallback(self):
        """Tier 4: Regex fallback"""
        html = """
        <html>
        <a href="https://company.com/careers/apply/123">Apply Now</a>
        </html>
        """
        url = _extract_apply_url(html, "https://example.com/job/1")
        assert url == "https://company.com/careers/apply/123"

    def test_find_apply_url_in_json_recursive(self):
        """Test recursive JSON search for apply URL"""
        data = {
            "job": {
                "details": {
                    "application": {
                        "externalApplyUrl": "https://company.workday.com/jobs/999"
                    }
                }
            }
        }
        result = _find_apply_url_in_json(data)
        assert result == "https://company.workday.com/jobs/999"


class TestCompactMode:
    """Test compact mode functionality"""

    def test_job_search_result_compact(self):
        """Test JobSearchResult.compact() returns compact version"""
        job = JobPosting(
            source="test",
            title="Engineer",
            company="TestCo",
            url="https://example.com/job/1",
            description="A" * 5000,  # Long description
            skill_hints=["Python"],
        )
        result = JobSearchResult(
            query="python", jobs=[job], source_health=[], max_age_days=14, total_found=1
        )
        compact = result.compact()
        assert compact.total_found == 1
        assert len(compact.jobs) == 0
        assert compact.source_health == []

    def test_job_ranking_result_compact(self):
        """Test JobRankingResult.compact() returns compact version"""
        job = JobPosting(
            source="test",
            title="Engineer",
            company="TestCo",
            url="https://example.com/job/1",
        )
        fit = FitScore(
            score=80.0,
            skill_score=80.0,
            experience_score=80.0,
            location_score=80.0,
            recency_score=80.0,
            matched_skills=["Python"],
            missing_skills=[],
            exp_band_ok=True,
            posted_age_days=1.0,
            why="Good match",
        )
        ranked = RankedJob(job=job, fit=fit)
        result = JobRankingResult(ranked=[ranked], excluded=[ranked], max_age_days=14)
        compact = result.compact(limit=1)
        assert len(compact.ranked) == 1
        assert len(compact.excluded) == 0

    def test_find_jobs_for_resume_compact(self):
        """Compact FindJobsResult drops raw jobs/exclusions but keeps diagnostics."""
        from career_scout.models import (
            FindJobsResult,
            ResumeParseResult,
            VerificationReport,
        )

        job = JobPosting(
            source="test",
            title="Engineer",
            company="TestCo",
            url="https://example.com/job/1",
            skill_hints=["Python"],
        )
        fit = FitScore(
            score=80.0,
            skill_score=80.0,
            experience_score=80.0,
            location_score=80.0,
            recency_score=80.0,
            matched_skills=["Python"],
            missing_skills=[],
            exp_band_ok=True,
            posted_age_days=1.0,
            why="Good match",
        )
        ranked = RankedJob(job=job, fit=fit)
        result = FindJobsResult(
            resume=ResumeParseResult(
                resume_path="r.md", profile=ResumeProfile(skills=["Python"])
            ),
            search=JobSearchResult(
                query="python", jobs=[job], total_found=1, max_age_days=None
            ),
            ranking=JobRankingResult(ranked=[ranked], excluded=[ranked]),
            verification=VerificationReport(
                results=[
                    VerificationResult(
                        url=job.url, is_live=True, matched_tokens=["Engineer"]
                    )
                ]
            ),
        )
        compact = result.compact(limit=1)
        assert compact.search.jobs == []
        assert compact.search.total_found == 1
        assert compact.search.max_age_days is None
        assert len(compact.ranking.ranked) == 1
        assert compact.ranking.excluded == []
        assert compact.verification.live_count == 1


class TestGetJobDetails:
    """Test get_job_details tool"""

    @pytest.mark.asyncio
    async def test_get_job_details_from_cache(self, tmp_path, monkeypatch):
        """get_job_details returns the cached job from the server cache root."""
        import career_scout.server as srv

        cache_root = tmp_path / "cache"
        monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: cache_root)
        job = JobPosting(
            source="test",
            title="Senior Engineer",
            company="TestCo",
            url="https://example.com/job/123",
            description="Full description here..." * 100,
            skill_hints=["Python", "Django"],
            posted_at=datetime.now(UTC),
        )
        save_job(job, root=cache_root)

        job_found = await get_job_details("https://example.com/job/123")
        assert job_found == job
        assert await get_job_details("https://example.com/absent") is None


class TestApplicationStateTracking:
    """Application tracking round-trips through the store envelope."""

    async def test_applications_json_structure(self, tmp_path, monkeypatch):
        import career_scout.server as srv
        from career_scout.store import list_applications

        monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)
        result = await srv.track_application(
            canonical_url="https://example.com/job/1",
            title="Engineer",
            source="test",
            company="TestCo",
            status="applied",
        )
        assert result["success"] is True
        entries = list_applications(root=tmp_path)
        assert len(entries) == 1
        assert entries[0].title == "Engineer"
        assert str(entries[0].status) == "applied"

    async def test_update_job_status(self, tmp_path, monkeypatch):
        import career_scout.server as srv
        from career_scout.store import list_applications

        monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)
        await srv.track_application(
            canonical_url="https://example.com/job/1", title="Engineer", status="saved"
        )
        updated = await srv.track_application(
            canonical_url="https://example.com/job/1",
            title="Engineer",
            status="interview",
        )
        assert updated["success"] is True
        entries = list_applications(root=tmp_path)
        assert len(entries) == 1
        assert str(entries[0].status) == "interview"

    async def test_list_tracked_jobs(self, tmp_path, monkeypatch):
        import career_scout.server as srv

        monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)
        await srv.track_application(
            canonical_url="https://example.com/job/1", title="One", status="applied"
        )
        await srv.track_application(
            canonical_url="https://example.com/job/2", title="Two", status="rejected"
        )
        status = await srv.get_application_status()
        assert status["total"] == 2
        assert status["counts_by_status"] == {"applied": 1, "rejected": 1}
        assert len(status["applications"]) == 2


class TestTailorResumeForJob:
    """Tailoring compares normalized skills against a cached job."""

    async def test_tailoring_report_structure(self, tmp_path, monkeypatch):
        import career_scout.server as srv
        from career_scout.store import save_job as store_save_job

        monkeypatch.setattr(srv, "resolve_cache_root", lambda *_args: tmp_path)
        profile = make_profile(["Python", "Go"], core_skills=["Go"])
        save_profile(profile, root=tmp_path)
        job = JobPosting(
            source="test",
            title="Platform Engineer",
            url="https://example.com/job/9",
            skill_hints=["Golang", "Python"],
            description="Build services in Python.",
        )
        store_save_job(job, root=tmp_path)

        report = await srv.tailor_resume_for_job(job.canonical_url)
        assert report.success, report.error
        assert report.matched_must_have == ["Go"]
        assert report.missing_must_have == []
        assert isinstance(report.ats_keywords_to_inject, list)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
