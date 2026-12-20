"""Batch 3 regression tests for software internship retrieval precision and recall."""

from __future__ import annotations

from career_scout.models import JobPosting
from career_scout.skills import match_query_to_job, parse_query_intent


def _job(
    title: str,
    *,
    description: str = "",
    employment_types: list[str] | None = None,
    tags: list[str] | None = None,
    url_suffix: str = "1",
) -> JobPosting:
    return JobPosting(
        title=title,
        company="Acme",
        url=f"https://example.org/jobs/{url_suffix}",
        source="test",
        description=description,
        employment_types=employment_types or [],
        tags=tags or [],
    )


def test_software_internship_recovers_title_and_employment_type_variants() -> None:
    intent = parse_query_intent("Software Engineering Intern")
    positives = [
        _job(
            "Software Engineer, Intern — Observability",
            description="Ship a Go tracing exporter.",
            url_suffix="1",
        ),
        _job(
            "Software Developer Intern",
            description="Build Java microservices.",
            url_suffix="2",
        ),
        _job(
            "SDE Intern",
            description="Work on distributed storage in C++.",
            url_suffix="3",
        ),
        _job(
            "SWE Intern (Summer)",
            description="Full-stack TypeScript and React.",
            url_suffix="4",
        ),
        _job(
            "Backend Engineering Intern",
            description="Python and FastAPI services.",
            url_suffix="5",
        ),
        _job(
            "Frontend Engineering Intern", description="React and CSS.", url_suffix="6"
        ),
        _job(
            "Full Stack Intern", description="Node.js and PostgreSQL.", url_suffix="7"
        ),
        _job(
            "Software Engineering Co-op, Payments",
            description="Six-month student placement in Python.",
            url_suffix="8",
        ),
        _job(
            "Backend Developer, University Placement",
            description="Paid internship for undergraduates building REST endpoints in Python and PostgreSQL.",
            employment_types=["Internship"],
            url_suffix="9",
        ),
        _job(
            "Summer Intern, API Tooling",
            description="Implement Python SDK generators and test API compatibility under a software engineer mentor.",
            url_suffix="10",
        ),
    ]
    for job in positives:
        assert match_query_to_job(intent, job), f"Expected match for {job.title!r}"


def test_software_internship_rejects_non_software_and_fulltime_false_positives() -> (
    None
):
    intent = parse_query_intent("Software Engineering Intern")
    negatives = [
        _job(
            "Engineering Internship — Power Grid Planning",
            description="Review transformer layouts and load-flow studies. No programming duties.",
            url_suffix="n1",
        ),
        _job(
            "Mechanical Engineering Intern",
            description="CAD modeling in SolidWorks and thermal simulation.",
            url_suffix="n2",
        ),
        _job(
            "International Software Engineer",
            description="Own Python API delivery and mentor our internship cohort.",
            url_suffix="n3",
        ),
        _job(
            "Senior Software Engineering Manager",
            description="Manage four IC teams and design an internship program.",
            url_suffix="n4",
        ),
        _job(
            "Go-to-Market Intern",
            description="Create sales enablement material for enterprise software. No software development responsibilities.",
            url_suffix="n5",
        ),
    ]
    for job in negatives:
        assert not match_query_to_job(intent, job), (
            f"Expected rejection for {job.title!r}"
        )
