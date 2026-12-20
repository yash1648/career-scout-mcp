"""Reproduce the frozen v0.7 retrieval protocol against pinned local artifacts."""

import argparse
import json
import math
import tempfile
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from career_scout.market_intelligence import _classify_work_mode
from career_scout.models import JobPosting, ResumeProfile, now_utc
from career_scout.rank import rank_jobs
from career_scout.semantic_backend import SemanticConfig, get_backend
from career_scout.semantic_index import build_index
from career_scout.semantic_search import SearchConstraints, search_index
from career_scout.skills import filter_jobs_by_query_structured
from career_scout.sqlite_store import SqliteStore

ROOT = Path(__file__).resolve().parent
PUBLIC_DISTRACTORS = (
    "Associate Counsel, Vendor and Provider Contracting",
    "Junior Graduate Mechanical Engineer Jobs Opening in PaptecSERVICES at Kanchipuram, Chennai-Others, Chennai",
)


def corpus(data):
    jobs = {}
    for key, (title, desc, employment, *locations) in data["jobs"].items():
        jobs[key] = JobPosting(
            source="synthetic",
            source_id=key,
            title=title,
            description=desc,
            employment_types=[employment],
            locations=locations or [data["default_location"]],
            url=f"https://example.org/jobs/{key}",
            is_remote=locations[0] != data["default_location"] if locations else False,
        )
    public = json.loads((ROOT / "release-v030-corpus-judgments.json").read_text())
    urls = {
        entry["title"]: entry["url"]
        for rows in public["rankings"].values()
        for entry in rows
    }
    for i, title in enumerate(PUBLIC_DISTRACTORS):
        key = f"public-negative-{i}"
        jobs[key] = JobPosting(
            source="public-title-snapshot", source_id=key, title=title, url=urls[title]
        )
    return jobs


def deterministic(jobs, query, profile, constraints, closed, now):
    """v0.6 deterministic strict corpus filter and profile rank, with shared task constraints."""
    eligible = [
        job
        for key, job in jobs.items()
        if key not in closed
        and (not constraints.remote_only or _classify_work_mode(job) == "remote")
        and (
            not constraints.employment_type
            or constraints.employment_type in job.employment_types
        )
    ]
    result = rank_jobs(
        profile, filter_jobs_by_query_structured(eligible, query), now=now, min_score=0
    )
    return [
        (
            row.job.source_id,
            "recommended" if row.fit.eligibility == "eligible" else "review_required",
            False,
        )
        for row in result.ranked[:20]
    ]


def metrics(rows, case):
    grades = case["grades"]
    good = [grades.get(key, 0) for key, _, _ in rows]
    hard = set(case.get("hard", ()))
    unknown = set(case.get("unknown", ()))
    values = {}
    for k in (5, 10, 20):
        hits = sum(grade > 0 for grade in good[:k])
        values[f"returned_p{k}"] = hits / min(k, len(good)) if good else 0.0
        values[f"fixed_p{k}"] = hits / k
        values[f"recall{k}"] = hits / len(grades)

    def dcg(scores):
        return sum((2**x - 1) / math.log2(i + 2) for i, x in enumerate(scores[:10]))

    values["ndcg10"] = dcg(good) / dcg(sorted(grades.values(), reverse=True))
    values["mrr"] = next((1 / (i + 1) for i, grade in enumerate(good) if grade), 0.0)
    values["complete20"] = float(values["recall20"] == 1)
    values["hard_violations"] = sum(key in hard for key, _, _ in rows)
    values["unknown_returned"] = sum(key in unknown for key, _, _ in rows)
    values["unknown_errors"] = sum(
        key in unknown and tier != "review_required" for key, tier, _ in rows
    )
    dense = [key for key, _, sem in rows if sem]
    values["dense_false_positive_rate"] = (
        sum(key not in grades for key in dense) / len(dense) if dense else 0
    )
    return values


def evaluate(config, split):
    data = json.loads((ROOT / "v070-judgments.json").read_text())
    jobs = corpus(data)
    closed = data["closed"]
    backend = get_backend(config)
    now = now_utc()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "jobs.db"
        store = SqliteStore(path)
        store.save_jobs(list(jobs.items()), cached_at=now)
        for key in closed:
            store.record_job_verification(
                key, status="confirmed_closed", checked_at=now
            )
        store.close()
        assert build_index(path, config, backend=backend)["status"] == "complete"
        results = {}
        for mode in ("deterministic", "lexical", "semantic", "hybrid"):
            cases = []
            for case in data[split]:
                profile = ResumeProfile.model_validate(
                    data["profiles"][case["profile"]]
                )
                constraints = SearchConstraints.model_validate(
                    case.get("constraints", {})
                )
                query = case["query"]
                times = []
                for _ in range(3):
                    start = perf_counter()
                    if mode == "deterministic":
                        rows = deterministic(
                            jobs, query, profile, constraints, closed, now
                        )
                    else:
                        result = search_index(
                            path,
                            config,
                            query=query,
                            mode=mode,
                            profile=profile,
                            constraints=constraints,
                            limit=20,
                            backend=backend,
                        )
                        assert result["used_mode"] == mode
                        rows = [
                            (
                                r["job_key"],
                                r["tier"],
                                r["relevance"]["semantic_rank"] is not None,
                            )
                            for r in result["results"]
                        ]
                    times.append((perf_counter() - start) * 1000)
                cases.append(
                    {
                        "query": query,
                        "role": case["role"],
                        "kind": case["kind"],
                        "wall_ms": median(times),
                        "returned": rows,
                        **metrics(rows, case),
                    }
                )
            averages = {
                key: (
                    sum
                    if key in {"hard_violations", "unknown_returned", "unknown_errors"}
                    else mean
                )(c[key] for c in cases)
                for key in metrics([], data[split][0])
            }
            averages["wall_ms"] = median(c["wall_ms"] for c in cases)
            results[mode] = {"metrics": averages, "cases": cases}
    return {
        "jobs": len(jobs),
        "queries": len(data[split]),
        "split": split,
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("model_directory", type=Path)
    parser.add_argument("--split", choices=["dev", "holdout"], required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate(SemanticConfig(args.model_directory, enabled=True), args.split),
            indent=2,
        )
    )
