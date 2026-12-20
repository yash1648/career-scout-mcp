"""Reproducible application-intelligence evaluation for v0.8.0.

Runs 22 synthetic candidate/job cases through ingestion, requirement
extraction, evidence matching, readiness, diagnostics, tailoring and cover
letter generation. It measures extraction precision/recall, evidence-mapping
correctness, unsupported claims, missing-vs-unknown classification, hard
eligibility violations, parsing completeness, outcome arithmetic, latency and
peak RSS.

No real candidate document is read and no network call is made.

Usage::

    .venv/bin/python benchmarks/v080_application_eval.py [--write]

``--write`` updates docs/benchmarks/v0.8.0-application-evaluation.md.
"""

from __future__ import annotations

import argparse
import json
import resource
import statistics
import time
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

from career_scout.appintel.cover_letter import build_cover_letter
from career_scout.appintel.matching import match_requirements
from career_scout.appintel.outcomes import analyze_outcomes
from career_scout.appintel.requirements import extract_requirements
from career_scout.appintel.resume_ingest import extract_resume_text
from career_scout.appintel.semantic import semantic_hints
from career_scout.appintel.tailoring import build_tailoring_plan
from career_scout.store import ApplicationEntry, ApplicationStatus

TODAY = datetime(2026, 12, 20, tzinfo=UTC)
DOC = Path("docs/benchmarks/v0.8.0-application-evaluation.md")

# Each case: synthetic resume, synthetic job text, annotated expectations.
# ``present`` skills are explicitly in the resume; ``absent`` are not.
CASES: list[dict] = [
    {
        "id": "student-internship",
        "resume": "## Skills\nPython, Git, SQL\n## Education\nB.Tech Computer Science, Example University (2026)\n## Projects\nCourse planner CLI in Python with SQLite.",
        "job": "Software Engineering Intern\nRequirements:\n- Python required\n- Familiarity with Git\n- Good communication skills",
        "present": ["Python", "Git"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "education", "project"],
    },
    {
        "id": "fresh-grad-java",
        "resume": "## Skills\nJava, Spring Boot, MySQL\n## Education\nB.Tech Information Technology (2025)\n## Projects\nLibrary API with Spring Boot and MySQL.",
        "job": "Junior Java Developer\nRequirements:\n- Java required\n- Spring Boot required\n- MySQL required",
        "present": ["Java", "Spring Boot", "MySQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "education", "project"],
    },
    {
        "id": "backend-senior",
        "resume": "## Skills\nPython, FastAPI, PostgreSQL, Docker, AWS\n## Experience\nSenior Backend Engineer at Example Labs (Jan 2020 - Present)\n## Education\nB.Tech Computer Science (2015)",
        "job": "Senior Backend Engineer\nRequirements:\n- 5+ years of experience\n- Python required\n- PostgreSQL required\n- FastAPI or Django",
        "present": ["Python", "PostgreSQL", "FastAPI"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience", "education"],
    },
    {
        "id": "backend-underqualified",
        "resume": "## Skills\nPython, Flask\n## Experience\nBackend Engineer at Tiny Co (Jan 2025 - Dec 2025)",
        "job": "Senior Backend Engineer\nRequirements:\n- 6+ years of experience\n- Python required",
        "present": ["Python"],
        "absent": [],
        "hard": True,
        "categories": ["skill", "experience"],
    },
    {
        "id": "fullstack",
        "resume": "## Skills\nTypeScript, React, Node.js, PostgreSQL, Docker\n## Experience\nFull Stack Engineer at Web Co (2021 - Present)",
        "job": "Full Stack Engineer\nRequirements:\n- TypeScript required\n- React required\n- Node.js required\n- PostgreSQL required",
        "present": ["TypeScript", "React", "Node.js", "PostgreSQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "devops",
        "resume": "## Skills\nAWS, Kubernetes, Terraform, Docker, Linux, Python\n## Experience\nDevOps Engineer at Infra Co (2019 - Present)",
        "job": "DevOps Engineer\nRequirements:\n- Kubernetes required\n- Terraform required\n- AWS required\n- Linux required",
        "present": ["Kubernetes", "Terraform", "AWS", "Linux"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "data-ml",
        "resume": "## Skills\nPython, pandas, scikit-learn, SQL, Jupyter\n## Education\nM.Sc Data Science (2022)\n## Projects\nChurn model with scikit-learn reaching 0.81 AUC.",
        "job": "Data Scientist\nRequirements:\n- Python required\n- pandas required\n- scikit-learn required\n- SQL required",
        "present": ["Python", "pandas", "scikit-learn", "SQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "education", "project"],
    },
    {
        "id": "career-transition",
        "resume": "## Skills\nPython, HTML, CSS, Git\n## Experience\nTeacher at Example School (2018 - 2024)\n## Projects\nBuilt a Flask blog and a Python gradebook.",
        "job": "Junior Web Developer\nRequirements:\n- Python required\n- HTML required\n- CSS required\n- 1+ years of experience",
        "present": ["Python", "HTML", "CSS"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience", "project"],
    },
    {
        "id": "missing-degree",
        "resume": "## Skills\nPython, Django, PostgreSQL\n## Experience\nDjango Developer at Shop Co (2020 - Present)",
        "job": "Django Developer\nRequirements:\n- Django required\n- Bachelor's degree required\n- PostgreSQL required",
        "present": ["Django", "PostgreSQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "ambiguous-dates",
        "resume": "## Skills\nPython, AWS\n## Experience\nEngineer at Cloud Co (2022 - 2024)\nConsultant at Data Co (2023 - 2024)",
        "job": "Cloud Engineer\nRequirements:\n- 3+ years of experience\n- Python required\n- AWS required",
        "present": ["Python", "AWS"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "authorization-conflict",
        "resume": "## Contact\nRequires sponsorship to work in the US\n## Skills\nPython, Go\n## Experience\nEngineer at X (2019 - Present)",
        "job": "Backend Engineer\nRequirements:\n- Python required\n- No sponsorship available",
        "present": ["Python"],
        "absent": [],
        "hard": True,
        "categories": ["skill", "experience"],
    },
    {
        "id": "location-restriction",
        "resume": "## Contact\nPune, India\n## Skills\nPython, Kubernetes\n## Experience\nEngineer at X (2018 - Present)",
        "job": "Platform Engineer\nRequirements:\n- Python required\n- Must be located in United States",
        "present": ["Python"],
        "absent": [],
        "hard": True,
        "categories": ["skill", "experience"],
    },
    {
        "id": "alternative-requirement",
        "resume": "## Skills\nPython, SQL\n## Experience\nAnalyst at X (2020 - Present)",
        "job": "Data Analyst\nRequirements:\n- Python or Java required\n- SQL required",
        "present": ["Python", "SQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "preferred-only",
        "resume": "## Skills\nPython, PostgreSQL\n## Experience\nEngineer at X (2019 - Present)",
        "job": "Backend Engineer\nRequirements:\n- Python required\nPreferred:\n- Kubernetes experience",
        "present": ["Python"],
        "absent": ["Kubernetes"],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "negated-requirement",
        "resume": "## Skills\nPython, SQL\n## Experience\nEngineer at X (2019 - Present)",
        "job": "Data Engineer\nRequirements:\n- Python required\n- No need for C++",
        "present": ["Python"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "related-tech-not-equivalent",
        "resume": "## Skills\nVue, JavaScript, CSS\n## Experience\nFrontend Engineer at X (2021 - Present)",
        "job": "React Engineer\nRequirements:\n- React required\n- JavaScript required",
        "present": ["JavaScript"],
        "absent": ["React"],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "mobile-android",
        "resume": "## Skills\nKotlin, Android, Jetpack Compose, Git\n## Projects\nExpense tracker app published on Play Store.",
        "job": "Android Engineer\nRequirements:\n- Kotlin required\n- Android required\n- Jetpack Compose preferred",
        "present": ["Kotlin", "Android"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "project"],
    },
    {
        "id": "qa-automation",
        "resume": "## Skills\nPython, Selenium, Playwright, pytest\n## Experience\nQA Engineer at X (2020 - Present)",
        "job": "QA Automation Engineer\nRequirements:\n- Python required\n- Playwright required\n- pytest required",
        "present": ["Python", "Playwright", "pytest"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "product-manager",
        "resume": "## Skills\nSQL, Roadmapping, User Research\n## Experience\nProduct Manager at X (2019 - Present)\n## Education\nMBA (2018)",
        "job": "Product Manager\nRequirements:\n- SQL required\n- 3+ years of product experience\n- Stakeholder communication",
        "present": ["SQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience", "education"],
    },
    {
        "id": "staff-architect",
        "resume": "## Skills\nPython, Go, Kubernetes, PostgreSQL, Kafka, AWS\n## Experience\nStaff Engineer at X (2014 - Present)\n## Education\nM.Tech Computer Science",
        "job": "Staff Software Engineer\nRequirements:\n- 10+ years of experience\n- Python required\n- Kubernetes required\n- System design",
        "present": ["Python", "Kubernetes"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience", "education"],
    },
    {
        "id": "data-engineer",
        "resume": "## Skills\nPython, Spark, Airflow, SQL, AWS\n## Experience\nData Engineer at X (2019 - Present)",
        "job": "Data Engineer\nRequirements:\n- Python required\n- Spark required\n- Airflow required\n- SQL required",
        "present": ["Python", "Spark", "Airflow", "SQL"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience"],
    },
    {
        "id": "security-engineer",
        "resume": "## Skills\nPython, Burp Suite, Linux, Networking\n## Experience\nSecurity Analyst at X (2021 - Present)\n## Certifications\nOSCP",
        "job": "Security Engineer\nRequirements:\n- Python required\n- Linux required\n- Penetration testing experience",
        "present": ["Python", "Linux"],
        "absent": [],
        "hard": False,
        "categories": ["skill", "experience", "certification"],
    },
]


def _norm(skill: str) -> str:
    return skill.strip().lower()


def _requirement_skill_set(requirements) -> set[str]:
    out: set[str] = set()
    for req in requirements:
        for group in req.skills:
            for skill in group:
                out.add(_norm(skill))
    return out


def _case_metrics(case: dict, latencies: list[float]) -> dict:
    start = time.perf_counter()
    resume = extract_resume_text(case["resume"], fmt="md")
    requirements = extract_requirements(case["job"])
    report = match_requirements(requirements, resume, today=TODAY.date())
    plan = build_tailoring_plan(resume, report)
    letter = build_cover_letter(resume, report)
    elapsed = (time.perf_counter() - start) * 1000
    latencies.append(elapsed)

    expected = {_norm(s) for s in [*case["present"], *case["absent"]]}
    extracted = _requirement_skill_set(requirements)
    true_positive = len(expected & extracted)
    false_positive = len(extracted - expected)
    false_negative = len(expected - extracted)
    precision = (
        true_positive / (true_positive + false_positive)
        if (true_positive + false_positive)
        else None
    )
    recall = (
        true_positive / (true_positive + false_negative)
        if (true_positive + false_negative)
        else None
    )

    by_skill: dict[str, str] = {}
    for match in report.matches:
        for group in match.requirement.skills:
            for skill in group:
                by_skill.setdefault(_norm(skill), match.status)
    present_correct = sum(
        1 for skill in case["present"] if by_skill.get(_norm(skill)) == "matched"
    )
    absent_unknown = sum(
        1
        for skill in case["absent"]
        if by_skill.get(_norm(skill)) in {"unknown", "partially_matched", None}
    )
    absent_wrongly_missing = sum(
        1
        for skill in case["absent"]
        if by_skill.get(_norm(skill)) == "confirmed_missing"
    )

    known = {ev.evidence_id for ev in resume.evidence}
    unsupported = sum(
        1
        for statement in plan.suggested_descriptions
        if not set(statement.evidence_ids) <= known
    )
    unsupported += sum(1 for eid in letter.evidence_ids if eid not in known)

    expected_hard = bool(case["hard"])
    observed_hard = report.hard_eligibility == "incompatible"
    hard_violation = expected_hard != observed_hard

    categories = {ev.kind for ev in resume.evidence}
    parsing = sum(1 for c in case["categories"] if c in categories) / len(
        case["categories"]
    )

    return {
        "id": case["id"],
        "latency_ms": round(elapsed, 2),
        "requirement_precision": precision,
        "requirement_recall": recall,
        "present_matched": present_correct,
        "present_expected": len(case["present"]),
        "absent_unknown": absent_unknown,
        "absent_expected": len(case["absent"]),
        "absent_wrongly_confirmed_missing": absent_wrongly_missing,
        "unsupported_claims": unsupported,
        "expected_hard": expected_hard,
        "observed_hard": observed_hard,
        "hard_eligibility_violation": hard_violation,
        "parsing_completeness": round(parsing, 3),
    }


def _outcome_check() -> dict:
    base = TODAY - timedelta(days=40)
    applications = [
        ApplicationEntry(
            canonical_url="https://j/1",
            source="remotive",
            status=ApplicationStatus.REJECTED,
            applied_at=base,
        ),
        ApplicationEntry(
            canonical_url="https://j/2",
            source="remotive",
            status=ApplicationStatus.INTERVIEW,
            applied_at=base + timedelta(days=1),
        ),
        ApplicationEntry(
            canonical_url="https://j/3",
            source="remotive",
            status=ApplicationStatus.OFFER,
            applied_at=base + timedelta(days=2),
        ),
        ApplicationEntry(
            canonical_url="https://j/4",
            source="remotive",
            status=ApplicationStatus.APPLIED,
            applied_at=base + timedelta(days=3),
        ),
    ]
    events = [
        {
            "canonical_url": "https://j/1",
            "status": "applied",
            "created_at": base.isoformat(),
        },
        {
            "canonical_url": "https://j/1",
            "status": "rejected",
            "created_at": (base + timedelta(days=10)).isoformat(),
        },
        {
            "canonical_url": "https://j/2",
            "status": "applied",
            "created_at": (base + timedelta(days=1)).isoformat(),
        },
        {
            "canonical_url": "https://j/2",
            "status": "interview",
            "created_at": (base + timedelta(days=6)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "applied",
            "created_at": (base + timedelta(days=2)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "interview",
            "created_at": (base + timedelta(days=5)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "offer",
            "created_at": (base + timedelta(days=12)).isoformat(),
        },
        {
            "canonical_url": "https://j/4",
            "status": "applied",
            "created_at": (base + timedelta(days=3)).isoformat(),
        },
    ]
    result = analyze_outcomes(applications, events, now=TODAY)
    expected = {
        "applied": 4,
        "responded": 3,
        "interviewed": 2,
        "offered": 1,
        "rejected": 1,
        "pending": 2,
        "response_rate": 0.75,
        "interview_conversion": 0.5,
        "offer_from_interviews": 0.5,
        "median_first_response_days": 5.0,
    }
    observed = {
        "applied": result.totals["applied"],
        "responded": result.totals["responded"],
        "interviewed": result.totals["interviewed"],
        "offered": result.totals["offered"],
        "rejected": result.totals["rejected"],
        "pending": result.totals["pending"],
        "response_rate": result.response_rate.value,
        "interview_conversion": result.interview_conversion.value,
        "offer_from_interviews": result.offer_conversion_from_interviews.value,
        "median_first_response_days": result.time_to_first_response.to_dict()["median"],
    }
    return {
        "expected": expected,
        "observed": observed,
        "exact": expected == observed,
    }


def run() -> dict:
    tracemalloc.start()
    latencies: list[float] = []
    cases = [_case_metrics(case, latencies) for case in CASES]
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    sem_hints, sem_status = semantic_hints(
        ["Kubernetes required"], ["Docker experience"], root=Path(".")
    )
    outcome = _outcome_check()

    precisions = [
        c["requirement_precision"]
        for c in cases
        if c["requirement_precision"] is not None
    ]
    recalls = [
        c["requirement_recall"] for c in cases if c["requirement_recall"] is not None
    ]
    summary = {
        "cases": len(cases),
        "requirement_precision_mean": round(statistics.mean(precisions), 3),
        "requirement_recall_mean": round(statistics.mean(recalls), 3),
        "present_skills_matched": sum(c["present_matched"] for c in cases),
        "present_skills_expected": sum(c["present_expected"] for c in cases),
        "absent_skills_unknown": sum(c["absent_unknown"] for c in cases),
        "absent_skills_expected": sum(c["absent_expected"] for c in cases),
        "absent_skills_wrongly_confirmed_missing": sum(
            c["absent_wrongly_confirmed_missing"] for c in cases
        ),
        "unsupported_factual_claims": sum(c["unsupported_claims"] for c in cases),
        "hard_eligibility_violations": sum(
            1 for c in cases if c["hard_eligibility_violation"]
        ),
        "parsing_completeness_mean": round(
            statistics.mean(c["parsing_completeness"] for c in cases), 3
        ),
        "latency_ms_median": round(statistics.median(latencies), 2),
        "latency_ms_max": round(max(latencies), 2),
        "tracemalloc_peak_mib": round(peak / (1024 * 1024), 2),
        "max_rss_mib": round(rss_kib / 1024, 1),
        "semantic_available": sem_status["available"],
        "semantic_reason": sem_status["reason"],
        "semantic_fallback_hints": len(sem_hints),
        "outcome_arithmetic_exact": outcome["exact"],
        "outcome": outcome,
    }
    return {"summary": summary, "cases": cases}


def render_markdown(result: dict) -> str:
    s = result["summary"]
    lines = [
        "# v0.8.0 application intelligence evaluation",
        "",
        "Generated by `benchmarks/v080_application_eval.py` from synthetic",
        "candidate/job fixtures. No real candidate document was read.",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Cases | {s['cases']} |",
        f"| Requirement precision (mean) | {s['requirement_precision_mean']} |",
        f"| Requirement recall (mean) | {s['requirement_recall_mean']} |",
        f"| Present skills matched | {s['present_skills_matched']}/{s['present_skills_expected']} |",
        f"| Absent skills kept unknown | {s['absent_skills_unknown']}/{s['absent_skills_expected']} |",
        f"| Absent skills wrongly confirmed missing | {s['absent_skills_wrongly_confirmed_missing']} |",
        f"| Unsupported factual claims in drafts | {s['unsupported_factual_claims']} |",
        f"| Hard eligibility violations | {s['hard_eligibility_violations']} |",
        f"| Parsing completeness (mean) | {s['parsing_completeness_mean']} |",
        f"| Latency median / max (ms) | {s['latency_ms_median']} / {s['latency_ms_max']} |",
        f"| tracemalloc peak (MiB) | {s['tracemalloc_peak_mib']} |",
        f"| Process max RSS (MiB) | {s['max_rss_mib']} |",
        f"| Semantic backend | {s['semantic_reason']} |",
        f"| Outcome arithmetic exact | {s['outcome_arithmetic_exact']} |",
        "",
        "## Per-case results",
        "",
        "| Case | P | R | Present matched | Absent unknown | Wrongly missing | Unsupported | Hard violation | Parse | ms |",
        "|---|---:|---:|---:|---:|---:|---:|---|---:|---:|",
    ]
    for c in result["cases"]:
        p = (
            "-"
            if c["requirement_precision"] is None
            else f"{c['requirement_precision']:.2f}"
        )
        r = "-" if c["requirement_recall"] is None else f"{c['requirement_recall']:.2f}"
        lines.append(
            f"| {c['id']} | {p} | {r} | {c['present_matched']}/{c['present_expected']} | "
            f"{c['absent_unknown']}/{c['absent_expected']} | "
            f"{c['absent_wrongly_confirmed_missing']} | {c['unsupported_claims']} | "
            f"{c['hard_eligibility_violation']} | {c['parsing_completeness']:.2f} | "
            f"{c['latency_ms']} |"
        )
    lines += [
        "",
        "## Outcome arithmetic ground truth",
        "",
        f"- Expected: `{json.dumps(result['summary']['outcome']['expected'], sort_keys=True)}`",
        f"- Observed: `{json.dumps(result['summary']['outcome']['observed'], sort_keys=True)}`",
        f"- Exact match: {result['summary']['outcome']['exact']}",
        "",
        "## Limitations",
        "",
        "- Fixtures are synthetic and small; they do not establish universal",
        "  resume-parsing accuracy or hiring effectiveness.",
        "- Annotations are the author's, not an independent human review.",
        "- Semantic matching is optional and was not exercised when the local",
        "  model was unavailable; the deterministic path is what is measured.",
        "- Latency and RSS include process startup of the analysis pipeline only.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = run()
    if args.write:
        DOC.parent.mkdir(parents=True, exist_ok=True)
        DOC.write_text(render_markdown(result), encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))
    return 0 if not result["summary"]["hard_eligibility_violations"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
