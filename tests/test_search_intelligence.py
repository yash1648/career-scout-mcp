"""Batch 1 regression tests for unified query, skill, and FTS5 search intelligence."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from career_scout.models import JobPosting, ResumeProfile
from career_scout.rank import score_job
from career_scout.server import filter_jobs_by_query
from career_scout.skills import skill_present_in_text
from career_scout.sqlite_store import SqliteStore


def _job(
    title: str,
    *,
    company: str = "Acme",
    description: str = "",
    tags: list[str] | None = None,
    skill_hints: list[str] | None = None,
    employment_types: list[str] | None = None,
    url_suffix: str = "1",
) -> JobPosting:
    return JobPosting(
        title=title,
        company=company,
        url=f"https://example.com/jobs/{url_suffix}",
        source="arbeitnow",
        description=description,
        tags=tags or [],
        skill_hints=skill_hints or [],
        employment_types=employment_types or [],
    )


def test_query_java_does_not_match_javascript() -> None:
    jobs = [
        _job(
            "Frontend JavaScript Engineer",
            description="React and JavaScript ES6",
            url_suffix="js",
        ),
        _job(
            "Backend Java Engineer",
            description="Spring Boot and Java 21",
            url_suffix="java",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Java")
    assert [j.url for j in matched] == ["https://example.com/jobs/java"]


def test_query_go_does_not_match_english_or_google() -> None:
    jobs = [
        _job(
            "Account Executive",
            description="Good goals in this category at Google.",
            url_suffix="prose",
        ),
        _job(
            "Product Manager",
            description="Help us go to market faster and go live.",
            url_suffix="gtm",
        ),
        _job(
            "Backend Engineer (Go)",
            description="Build microservices in Go and PostgreSQL.",
            url_suffix="go",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Go")
    assert [j.url for j in matched] == ["https://example.com/jobs/go"]


def test_query_c_and_punctuation_skills_are_isolated() -> None:
    jobs = [
        _job(
            "UI Designer",
            description="HTML, CSS, and Section C compliance.",
            url_suffix="css",
        ),
        _job(
            "Systems Engineer (C++)",
            description="Modern C++20 low-latency engine.",
            url_suffix="cpp",
        ),
        _job(
            ".NET Engineer",
            description="ASP.NET Core and C# services.",
            url_suffix="cs",
        ),
        _job(
            "Embedded Firmware Engineer",
            description="Firmware in Embedded C and C programming.",
            url_suffix="c",
        ),
    ]
    assert [j.url for j in filter_jobs_by_query(jobs, "C")] == [
        "https://example.com/jobs/c"
    ]
    assert [j.url for j in filter_jobs_by_query(jobs, "C++")] == [
        "https://example.com/jobs/cpp"
    ]
    assert [j.url for j in filter_jobs_by_query(jobs, "C#")] == [
        "https://example.com/jobs/cs"
    ]


def test_query_intern_does_not_match_international_or_sales_or_senior() -> None:
    jobs = [
        _job(
            "Account Executive - International",
            description="International sales pipeline.",
            url_suffix="intl",
        ),
        _job(
            "Senior Software Engineer",
            description="8+ years building distributed systems.",
            url_suffix="sr",
        ),
        _job(
            "Software Engineering Intern",
            description="Summer internship in Python.",
            employment_types=["internship"],
            url_suffix="intern",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Software Engineering Intern")
    assert [j.url for j in matched] == ["https://example.com/jobs/intern"]


def test_query_python_developer_requires_python() -> None:
    jobs = [
        _job(
            "Business Developer",
            description="Drive enterprise partnerships.",
            url_suffix="biz",
        ),
        _job(
            "Senior Python Developer",
            description="Build FastAPI backends in Python.",
            url_suffix="py",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Python Developer")
    assert [j.url for j in matched] == ["https://example.com/jobs/py"]


def test_query_role_synonyms_and_seniority_separation() -> None:
    jobs = [
        _job("SDE I", description="Backend services in Java.", url_suffix="sde1"),
        _job(
            "Software Developer",
            description="Full lifecycle product development.",
            url_suffix="sd",
        ),
        _job(
            "Sales Operations Manager",
            description="CRM and revenue ops.",
            url_suffix="sales",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Software Engineer")
    assert {j.url for j in matched} == {
        "https://example.com/jobs/sde1",
        "https://example.com/jobs/sd",
    }

    # Seniority must not conflate junior and senior
    sen_jobs = [
        _job(
            "Junior Backend Developer",
            description="Entry level Python role.",
            url_suffix="jr",
        ),
        _job(
            "Senior Backend Engineer", description="Lead architecture.", url_suffix="sr"
        ),
    ]
    assert [
        j.url for j in filter_jobs_by_query(sen_jobs, "Junior Backend Developer")
    ] == ["https://example.com/jobs/jr"]


def test_query_required_and_excluded_terms() -> None:
    jobs = [
        _job(
            "Backend Engineer",
            description="Python and FastAPI microservices.",
            url_suffix="fast",
        ),
        _job(
            "Senior Backend Engineer",
            description="Python and FastAPI microservices.",
            url_suffix="sr_fast",
        ),
        _job(
            "Backend Engineer",
            description="Python and Django monolith.",
            url_suffix="dj",
        ),
    ]
    matched = filter_jobs_by_query(jobs, "Backend Engineer +FastAPI -Senior")
    assert [j.url for j in matched] == ["https://example.com/jobs/fast"]


def test_short_skills_matched_in_rank_body_and_contextual_go() -> None:
    assert not skill_present_in_text(
        "We need a go to market strategy and good goals.", "Go"
    )
    assert skill_present_in_text("Build backend APIs in Go and PostgreSQL.", "Go")
    assert not skill_present_in_text("Everything is ready to go.", "Go")
    assert not skill_present_in_text("Go where the customers are.", "Go")
    assert not skill_present_in_text("CSS layout and Section C compliance.", "C")
    assert skill_present_in_text("Firmware development in Embedded C.", "C")

    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    profile = ResumeProfile(
        titles=["Backend Engineer"],
        skills=["Go", "C++", "SQL", "AWS"],
        core_skills=["Go", "SQL"],
        years_experience=3.0,
        seniority_band="mid",
    )
    job = _job(
        "Backend Engineer",
        description="Looking for Go, C++, SQL, and AWS experience.",
        url_suffix="short",
    )
    fit = score_job(profile, job, now=now)
    assert set(fit.matched_skills) >= {"Go", "C++", "SQL", "AWS"}


def test_fts5_punctuation_postfilter_and_pagination_before_limit(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fts.db"
    store = SqliteStore(db_path)
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    items: list[tuple[str, JobPosting]] = []
    # 10 unrelated "C" / "C#" jobs that FTS5 unicode61 indexes under token "c"
    for i in range(10):
        j = _job(
            f"Section C Compliance Analyst {i}",
            description="C# and .NET and Section C",
            url_suffix=f"noise-{i}",
        )
        items.append((f"noise-{i}", j))
    # 3 real C++ jobs
    for i in range(3):
        j = _job(
            f"Systems C++ Engineer {i}",
            description="Modern C++20 engine",
            url_suffix=f"cpp-{i}",
        )
        items.append((f"cpp-{i}", j))

    store.save_jobs(items, cached_at=now)

    # C# must not match C++ jobs, and C++ must not match C# jobs
    cpp_page1 = store.search_jobs_fts("C++", limit=2, offset=0)
    cpp_page2 = store.search_jobs_fts("C++", limit=2, offset=2)
    assert len(cpp_page1) == 2
    assert len(cpp_page2) == 1
    assert all("C++" in item["title"] for item in cpp_page1 + cpp_page2)

    cs_hits = store.search_jobs_fts("C#", limit=10)
    assert len(cs_hits) == 10
    assert all("C++" not in item["title"] for item in cs_hits)
    store.close()
