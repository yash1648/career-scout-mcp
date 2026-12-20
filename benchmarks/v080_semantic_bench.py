"""Warm semantic application-matching latency and peak RSS (opt-in, offline).

Run with the semantic extra and prepared artifacts::

    CAREER_SCOUT_SEMANTIC=1 CAREER_SCOUT_MODEL_ROOT=<cache root> \
      python benchmarks/v080_semantic_bench.py
"""

from __future__ import annotations

import json
import os
import resource
import statistics
import time
from pathlib import Path

from career_scout.appintel.semantic import semantic_hints

REQUIREMENTS = [
    "Kubernetes required",
    "PostgreSQL required",
    "FastAPI or Django",
    "5+ years of backend experience",
    "Bachelor's degree required",
    "Must be located in India",
    "Graphic design preferred",
    "Work authorization required",
]
EVIDENCE = [
    "Managed Kubernetes clusters in production",
    "Designed PostgreSQL schemas and tuned queries",
    "Built FastAPI services with Python",
    "Senior Backend Engineer since 2020",
    "B.Tech Computer Science",
    "Based in Pune, India",
    "Docker and AWS operations",
    "Authorized to work in India",
]


def main() -> int:
    root = Path(os.getenv("CAREER_SCOUT_MODEL_ROOT", "")).expanduser()
    if not root:
        raise SystemExit("Set CAREER_SCOUT_MODEL_ROOT to a prepared cache root")
    os.environ.setdefault("CAREER_SCOUT_SEMANTIC", "1")
    warm_hints, warm_status = semantic_hints(REQUIREMENTS, EVIDENCE, root=root)
    samples: list[float] = []
    for _ in range(5):
        started = time.perf_counter()
        _hints, status = semantic_hints(REQUIREMENTS, EVIDENCE, root=root)
        samples.append((time.perf_counter() - started) * 1000)
        assert status["available"]
    report = {
        "available": warm_status["available"],
        "hints": len(warm_hints),
        "compared": warm_status.get("compared"),
        "warm_ms": {
            "median": round(statistics.median(samples), 2),
            "min": round(min(samples), 2),
            "max": round(max(samples), 2),
            "samples": [round(value, 2) for value in samples],
        },
        "max_rss_mib": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
        ),
        "persisted_candidate_embeddings": status["persisted_candidate_embeddings"],
        "remote_inference": status["remote_inference"],
        "model_downloads": status["model_downloads"],
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
