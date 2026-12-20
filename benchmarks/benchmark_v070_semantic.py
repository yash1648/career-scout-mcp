"""Benchmark quantized CPU inference and exact local retrieval in isolated runs."""

import argparse
import json
import resource
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter

from career_scout.models import JobPosting, ResumeProfile, now_utc
from career_scout.semantic_backend import SemanticConfig, get_backend
from career_scout.semantic_index import build_index
from career_scout.semantic_search import search_index
from career_scout.sqlite_store import SqliteStore

parser = argparse.ArgumentParser()
parser.add_argument("database", type=Path)
parser.add_argument("model_directory", type=Path)
parser.add_argument("--max-batches", type=int, default=625)
args = parser.parse_args()
SqliteStore(args.database).close()
before = args.database.stat().st_size
config = SemanticConfig(args.model_directory, enabled=True)
start = perf_counter()
backend = get_backend(config)
init = perf_counter() - start
start = perf_counter()
status = build_index(
    args.database, config, max_batches=args.max_batches, backend=backend
)
build = perf_counter() - start
print(
    json.dumps(
        {
            **status,
            "model_init_seconds": init,
            "build_seconds": build,
            "vectors_per_second": status["written"] / build,
            "incremental_database_bytes": args.database.stat().st_size - before,
            "index_peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / 1024,
        }
    ),
    flush=True,
)
profile = ResumeProfile(
    skills=["python", "postgresql"], years_experience=4, locations=["India"]
)
for mode in ("lexical", "semantic", "hybrid", "similar"):
    times = []
    phases = {}
    result = {}
    for _ in range(7):
        start = perf_counter()
        result = search_index(
            args.database,
            config,
            query="Python backend",
            mode="hybrid" if mode == "similar" else mode,
            similar_to="https://example.org/jobs/0" if mode == "similar" else None,
            profile=profile,
        )
        times.append((perf_counter() - start) * 1000)
        for key, value in result["timings_ms"].items():
            phases.setdefault(key, []).append(value)
    print(
        json.dumps(
            {
                "mode": mode,
                "actual_mode": result["used_mode"],
                "wall_median_ms": median(times),
                "phases_median_ms": {k: median(v) for k, v in phases.items()},
            }
        )
    )
with closing(sqlite3.connect(args.database)) as conn:
    key, payload = conn.execute(
        "SELECT key, payload_json FROM jobs WHERE key='0'"
    ).fetchone()
job = JobPosting.model_validate_json(payload)
store = SqliteStore(args.database)
edited_description = "Build Python web APIs and data models."
if job.description == edited_description:
    edited_description = "Maintain Python web APIs and database schemas."
store.save_job(
    key,
    job.model_copy(update={"description": edited_description}),
    cached_at=now_utc(),
)
store.close()
start = perf_counter()
status = build_index(args.database, config, max_batches=1, backend=backend)
print(
    json.dumps(
        {
            "incremental_ms": (perf_counter() - start) * 1000,
            "written": status["written"],
            "process_peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / 1024,
        }
    )
)
