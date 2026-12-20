"""Micro-benchmarks for v0.8.0 application intelligence.

Measures plain-text resume ingestion, deterministic application analysis and
bundle generation on synthetic data. The optional semantic backend is reported
as unavailable when no local model is prepared; it is never downloaded here.
"""

from __future__ import annotations

import json
import resource
import statistics
import tempfile
import time
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

from career_scout.appintel.bundle import export_bundle
from career_scout.appintel.diagnostics import diagnose_resume
from career_scout.appintel.matching import match_requirements
from career_scout.appintel.readiness import build_readiness
from career_scout.appintel.requirements import extract_requirements
from career_scout.appintel.resume_ingest import extract_resume_text
from career_scout.appintel.semantic import semantic_hints

NOW = datetime(2026, 12, 20, tzinfo=UTC)

RESUME = """\
# Alex Example
Pune, India

## Skills
Python, FastAPI, PostgreSQL, Docker, AWS, Kubernetes, Terraform

## Experience
Senior Backend Engineer at Example Labs (Jan 2020 - Present)
- Built FastAPI services on AWS reducing latency by 30%.
Backend Engineer at Sample Co (2017 - 2019)
- Delivered PostgreSQL APIs with Docker.

## Education
B.Tech Computer Science, Example University (2016)

## Projects
Job API with FastAPI and PostgreSQL serving 10k requests.

## Achievements
Reduced deployment time by 40% using Terraform.
"""

JOB = """\
Senior Backend Engineer
Requirements:
- 5+ years of experience
- Python required
- FastAPI or Django required
- PostgreSQL required
- Kubernetes preferred
- Must be located in India
"""


def _timeit(fn, iterations: int) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return {
        "median_ms": round(statistics.median(samples), 2),
        "p95_ms": round(sorted(samples)[int(len(samples) * 0.95) - 1], 2),
        "max_ms": round(max(samples), 2),
        "iterations": iterations,
    }


def main() -> int:
    tracemalloc.start()
    resume = extract_resume_text(RESUME, fmt="md")
    requirements = extract_requirements(JOB)

    def analyse() -> None:
        local = extract_resume_text(RESUME, fmt="md")
        reqs = extract_requirements(JOB)
        report = match_requirements(reqs, local, today=NOW.date())
        build_readiness(report, local)
        diagnose_resume(local, today=NOW.date(), match_report=report)

    def bundle() -> None:
        report = match_requirements(requirements, resume, today=NOW.date())
        readiness = build_readiness(report, resume)
        with tempfile.TemporaryDirectory() as directory:
            export_bundle(
                Path(directory),
                {
                    "readme.md": "# bundle\n",
                    "matching.json": json.dumps(report.to_dict(), default=str),
                    "readiness.json": json.dumps(readiness.to_dict(), default=str),
                    "requirements.csv": "a,b\n1,2\n",
                },
            )

    results = {
        "resume_ingest_plain_text": _timeit(
            lambda: extract_resume_text(RESUME, fmt="md"), 200
        ),
        "deterministic_analysis": _timeit(analyse, 100),
        "bundle_generation": _timeit(bundle, 30),
    }
    _hints, semantic = semantic_hints(
        ["Kubernetes required"], ["Docker experience"], root=Path(".")
    )
    results["semantic_backend"] = {
        "available": semantic["available"],
        "reason": semantic["reason"],
        "warm_search_ms": None,
    }
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    results["tracemalloc_peak_mib"] = round(peak / (1024 * 1024), 2)
    results["max_rss_mib"] = round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
    )
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
