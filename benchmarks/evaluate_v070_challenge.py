"""Evaluate frozen v0.7.0 challenge postings with the pinned local model."""

import argparse
import json
import tempfile
from pathlib import Path
from statistics import mean

from evaluate_v070 import PUBLIC_DISTRACTORS, ROOT, metrics

from career_scout.models import JobPosting, ResumeProfile, SearchConstraints, now_utc
from career_scout.rank import rank_jobs
from career_scout.semantic_backend import SemanticConfig, get_backend
from career_scout.semantic_index import build_index, remove_index
from career_scout.semantic_search import constraint_exclusions, search_index
from career_scout.skills import match_query_to_job, parse_query_intent
from career_scout.sqlite_store import SqliteStore


def fixture(data):
    jobs, cases, closed = {}, [], set()
    for track, title, skill, duties, exact, paraphrase, category in data["tracks"]:
        employment = "internship" if category == "internship" else "full-time"
        target_years = 0 if category in {"internship", "fresher"} else 5
        profile = ResumeProfile(
            titles=[title],
            skills=[skill],
            years_experience=target_years,
            seniority_band="intern"
            if employment == "internship"
            else "early_career"
            if not target_years
            else "mid",
            locations=["Bengaluru, India"],
        )
        constraints = SearchConstraints(
            remote_only=category == "remote", employment_type=employment
        )
        grades = {}
        for variant, location, remote, grade in data["variants"]:
            key = f"{track}-{variant}"
            desc = f"{duties} with {skill}."
            suffix = {
                "local": "Local team",
                "global": "Global team",
                "india": "India remote team",
                "unknown": "Distributed team",
                "usa": "North America team",
                "senior": "Lead",
                "closed": "Archived team",
                "sales": "Sales Representative",
                "support": "Customer Support",
                "mechanical": "Facilities Technician",
            }[variant]
            if variant == "senior":
                desc += " Requires 12+ years."
            elif variant in {"sales", "support", "mechanical"}:
                desc = f"Handle {suffix.lower()} tasks for customers using products related to {skill}. No software development."
            elif target_years:
                desc += " Requires 4+ years."
            jobs[key] = JobPosting(
                source="challenge",
                source_id=key,
                company=f"Challenge {track} {variant}",
                url=f"https://example.org/challenge/{key}",
                title=f"{suffix} — {title}"
                if grade or variant in {"usa", "senior", "closed"}
                else suffix,
                description=desc,
                locations=[location],
                is_remote=remote,
                employment_types=[
                    employment
                    if grade or variant in {"senior", "usa", "closed"}
                    else "contract"
                ],
            )
            if grade and (not constraints.remote_only or remote):
                grades[key] = grade
            if variant == "closed":
                closed.add(key)
        for kind, query in (("exact", exact), ("paraphrase", paraphrase)):
            cases.append(
                {
                    "query": query,
                    "category": category,
                    "kind": kind,
                    "profile": profile,
                    "constraints": constraints,
                    "grades": grades,
                    "unknown": [f"{track}-unknown"],
                }
            )
    prior = json.loads((ROOT / "release-v030-corpus-judgments.json").read_text())
    public_urls = {
        row["title"]: row["url"] for rows in prior["rankings"].values() for row in rows
    }
    for i, title in enumerate(PUBLIC_DISTRACTORS):
        key = f"public-{i}"
        jobs[key] = JobPosting(
            source="public-title-snapshot",
            source_id=key,
            title=title,
            url=public_urls[title],
        )
    for case in cases:
        case["hard"] = sorted(
            closed | {key for key in jobs if key.endswith(("-usa", "-senior"))}
        )
    return jobs, cases, closed


def evaluate(config):
    jobs, cases, closed = fixture(
        json.loads((ROOT / "v070-challenge.json").read_text())
    )
    now = now_utc()
    backend = get_backend(config)
    modes = ("deterministic", "lexical", "semantic", "hybrid")
    results = {mode: [] for mode in modes}
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "challenge.db"
        store = SqliteStore(db)
        store.save_jobs(list(jobs.items()), cached_at=now)
        for key in closed:
            store.record_job_verification(
                key, status="confirmed_closed", checked_at=now
            )
        store.close()
        assert build_index(db, config, backend=backend)["status"] == "complete"
        for case in cases:
            profile, constraints, query = (
                case["profile"],
                case["constraints"],
                case["query"],
            )
            intent = parse_query_intent(query)
            candidates = [
                job
                for key, job in jobs.items()
                if key not in closed
                and match_query_to_job(intent, job)
                and not constraint_exclusions(job, intent, constraints)
            ]
            ranked = rank_jobs(profile, candidates, now=now, min_score=0)
            for mode in modes:
                if mode == "deterministic":
                    rows = [
                        (
                            j.job.source_id,
                            "recommended"
                            if j.fit.eligibility == "eligible"
                            else "review_required",
                            False,
                        )
                        for j in ranked.ranked[:20]
                    ]
                else:
                    response = search_index(
                        db,
                        config,
                        mode=mode,
                        query=query,
                        profile=profile,
                        constraints=constraints,
                        backend=backend,
                    )
                    assert response["used_mode"] == mode
                    rows = [
                        (
                            r["job_key"],
                            r["tier"],
                            r["relevance"]["semantic_rank"] is not None,
                        )
                        for r in response["results"]
                    ]
                results[mode].append(
                    {
                        "query": query,
                        "category": case["category"],
                        "kind": case["kind"],
                        "rows": rows,
                        **metrics(rows, case),
                    }
                )
        remove_index(db)
        fallback = search_index(
            db, config, mode="semantic", query=cases[0]["query"], backend=backend
        )
        assert (
            fallback["used_mode"] == "lexical"
            and fallback["fallback"]["code"] == "index_unavailable"
        )
        assert (
            build_index(db, config, max_batches=1, backend=backend)["status"]
            == "partial"
        )
        partial = search_index(
            db, config, mode="semantic", query=cases[0]["query"], backend=backend
        )
        assert (
            partial["used_mode"] == "hybrid"
            and partial["fallback"]["code"] == "partial_index"
        )
    summary = {}
    for mode, records in results.items():
        keys = metrics([], cases[0]).keys()
        summary[mode] = {
            key: (
                sum
                if key in {"hard_violations", "unknown_returned", "unknown_errors"}
                else mean
            )(c[key] for c in records)
            for key in keys
        }
    return {
        "jobs": len(jobs),
        "queries": len(cases),
        "results": results,
        "summary": summary,
        "missing": fallback["fallback"]["code"],
        "partial": partial["fallback"]["code"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("model_directory", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate(SemanticConfig(args.model_directory, enabled=True)), indent=2
        )
    )
