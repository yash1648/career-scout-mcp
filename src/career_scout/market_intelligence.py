"""Deterministic career & market intelligence over locally observed job corpora."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from career_scout.dedup import deduplicate_jobs
from career_scout.models import (
    JobPosting,
    ResumeProfile,
    now_utc,
    parse_posted_at,
    to_utc,
)
from career_scout.rank import score_job
from career_scout.salary import aggregate_salary_insights
from career_scout.skills import (
    SKILL_FEATURE_VERSION,
    canonicalize_skill,
    compute_skill_content_digest,
    extract_job_skill_features,
    match_query_to_job,
    parse_query_intent,
)
from career_scout.sqlite_store import SqliteStore

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:pvt\.?\s*ltd\.?|private\s+limited|limited|ltd\.?|inc\.?|llc|llp|corp\.?|corporation|technologies|labs)\b",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_INDIA_CITIES = (
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "mumbai",
    "delhi",
    "noida",
    "gurugram",
    "gurgaon",
    "chennai",
    "ahmedabad",
    "kolkata",
)

_COMMON_STACKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Python Backend (FastAPI/Django + PostgreSQL)", ("python", "postgresql")),
    ("Java Spring Boot + SQL", ("java", "spring boot", "sql")),
    ("TypeScript / React Full-Stack", ("typescript", "react")),
    ("Go + Kubernetes Cloud Native", ("go", "kubernetes")),
    ("Node.js + TypeScript", ("node.js", "typescript")),
    ("Python Data / ML (Python + SQL)", ("python", "sql")),
)


@dataclass(frozen=True, slots=True)
class CohortSpec:
    """Normalized analytical cohort definition."""

    role: str | None = None
    location: str | None = None
    country: str | None = None
    employment_type: str | None = None
    seniority: str | None = None
    remote_only: bool = False
    since: datetime | None = None
    until: datetime | None = None

    def cohort_key(self) -> str:
        payload = {
            "role": (self.role or "").strip().lower(),
            "location": (self.location or "").strip().lower(),
            "country": (self.country or "").strip().lower(),
            "employment_type": (self.employment_type or "").strip().lower(),
            "seniority": (self.seniority or "").strip().lower(),
            "remote_only": self.remote_only,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[
            :16
        ]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["since"] = to_utc(self.since).isoformat() if self.since else None
        d["until"] = to_utc(self.until).isoformat() if self.until else None
        return d


def _classify_job_seniority(job: JobPosting) -> str:
    blob = f"{job.title} {' '.join(job.employment_types)}".lower()
    if any(k in blob for k in ("intern", "internship")):
        return "intern"
    if any(
        k in blob for k in ("fresher", "new grad", "graduate", "entry", "junior", "jr.")
    ):
        return "fresher"
    if any(
        k in blob for k in ("staff", "principal", "lead", "architect", "senior", "sr.")
    ):
        return "senior"
    return "mid_or_unspecified"


def _classify_job_employment_type(job: JobPosting) -> str:
    blob = f"{job.title} {' '.join(job.employment_types)}".lower()
    if "intern" in blob:
        return "internship"
    if "contract" in blob or "freelance" in blob:
        return "contract"
    if "part-time" in blob or "part time" in blob:
        return "part_time"
    return "full_time_or_unspecified"


def _classify_work_mode(job: JobPosting) -> str:
    blob = f"{job.title} {' '.join(job.locations)} {' '.join(job.employment_types)}".lower()
    if "hybrid" in blob:
        return "hybrid"
    if job.is_remote is True or "remote" in blob:
        return "remote"
    if job.locations:
        return "onsite"
    return "unspecified"


def _classify_country(job: JobPosting) -> str:
    loc_blob = " ".join(job.locations).lower()
    if not loc_blob:
        return "unspecified"
    if "india" in loc_blob or any(c in loc_blob for c in _INDIA_CITIES):
        return "India"
    if any(
        k in loc_blob
        for k in (
            "united states",
            "usa",
            "u.s.",
            ", us",
            "san francisco",
            "new york",
            "seattle",
            "austin",
        )
    ):
        return "United States"
    if any(k in loc_blob for k in ("united kingdom", "uk", "london")):
        return "United Kingdom"
    if any(k in loc_blob for k in ("germany", "berlin", "munich")):
        return "Germany"
    if any(k in loc_blob for k in ("canada", "toronto", "vancouver")):
        return "Canada"
    if any(k in loc_blob for k in ("worldwide", "anywhere", "global")):
        return "Worldwide / Global"
    return "Other"


def normalize_company_identity(company: str | None) -> str:
    """Conservatively normalize a company name without merging distinct brands."""
    if not company or not company.strip():
        return "unknown_company"
    cleaned = _LEGAL_SUFFIX_RE.sub(" ", company.strip().lower())
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    return cleaned or "unknown_company"


CohortData = tuple[list[JobPosting], dict[str, dict[str, Any]], dict[str, Any]]

_JOB_DEFAULTS: dict[str, Any] = {
    name: (
        field.default_factory() if field.default_factory is not None else field.default
    )
    for name, field in JobPosting.model_fields.items()
    if not field.is_required()
}


_EMPTY_FIELDS_SET: set[str] = set()


def _fast_job_from_payload(payload: Any) -> JobPosting:
    """Construct a ``JobPosting`` from a persisted SQLite JSON dict without re-validating."""
    if isinstance(payload, JobPosting):
        return payload
    if isinstance(payload, dict) and {"source", "title", "url"} <= payload.keys():
        src = payload.get("source")
        title = payload.get("title")
        url = payload.get("url")
        if (
            isinstance(src, str)
            and src.strip()
            and isinstance(title, str)
            and title.strip()
            and isinstance(url, str)
            and url.strip().startswith(("http://", "https://"))
        ):
            merged = {**_JOB_DEFAULTS, **payload}
            list_ok = True
            for list_key in (
                "locations",
                "skill_hints",
                "alternate_sources",
                "duplicate_urls",
            ):
                val = merged.get(list_key)
                if not isinstance(val, list) or not all(
                    isinstance(item, str) for item in val
                ):
                    list_ok = False
                    break
                merged[list_key] = list(val)
            if list_ok:
                posted = merged.get("posted_at")
                if isinstance(posted, str):
                    merged["posted_at"] = parse_posted_at(posted)
                elif posted is not None and not isinstance(posted, datetime):
                    list_ok = False
            if list_ok:
                job = object.__new__(JobPosting)
                object.__setattr__(job, "__dict__", merged)
                object.__setattr__(job, "__pydantic_fields_set__", _EMPTY_FIELDS_SET)
                object.__setattr__(job, "__pydantic_extra__", None)
                object.__setattr__(job, "__pydantic_private__", None)
                return job
    return JobPosting.model_validate(payload)


def filter_cohort_jobs(
    records: Iterable[dict[str, Any] | JobPosting],
    cohort: CohortSpec | None = None,
) -> CohortData:
    """Deduplicate and filter job records into an analytical cohort with metadata."""
    spec = cohort or CohortSpec()
    meta_by_url: dict[str, dict[str, Any]] = {}

    def observed_jobs():
        for rec in records:
            if isinstance(rec, JobPosting):
                job = rec
                meta = {}
            else:
                try:
                    job = _fast_job_from_payload(rec["payload"])
                except (ValidationError, TypeError, ValueError):
                    continue
                meta = {
                    k: rec.get(k)
                    for k in (
                        "first_seen_at",
                        "last_seen_at",
                        "verify_status",
                        "closed_at",
                        "times_seen",
                        "possible_repost",
                        "skill_features",
                    )
                }
            # Observation window check (prevents future leakage into historical snapshots)
            obs_dt = (
                (parse_posted_at(meta.get("first_seen_at")) or job.posted_at)
                if spec.since or spec.until
                else None
            )
            if spec.since and obs_dt and to_utc(obs_dt) < to_utc(spec.since):
                continue
            if spec.until and obs_dt and to_utc(obs_dt) > to_utc(spec.until):
                continue
            meta_by_url.setdefault(job.canonical_url, meta)
            yield job

    deduped, dup_collapsed = deduplicate_jobs(observed_jobs())
    role_intent = (
        parse_query_intent(spec.role) if spec.role and spec.role.strip() else None
    )

    filtered: list[JobPosting] = []
    for job in deduped:
        if role_intent is not None and not match_query_to_job(role_intent, job):
            continue
        if spec.remote_only and _classify_work_mode(job) != "remote":
            continue
        if spec.location:
            loc_low = spec.location.strip().lower()
            loc_blob = " ".join(job.locations).lower()
            if loc_low == "india":
                if _classify_country(job) != "India":
                    continue
            elif loc_low not in loc_blob:
                continue
        if (
            spec.country
            and _classify_country(job).lower() != spec.country.strip().lower()
        ):
            continue
        if (
            spec.employment_type
            and spec.employment_type.strip().lower()
            not in _classify_job_employment_type(job)
        ):
            continue
        if spec.seniority and spec.seniority.strip().lower() != _classify_job_seniority(
            job
        ):
            continue
        filtered.append(job)

    analyzable = sum(1 for j in filtered if j.description and j.description.strip())
    total = len(filtered)
    missing_desc = total - analyzable
    sources = sorted({j.source.split(":", 1)[0] for j in filtered})

    cohort_meta = {
        "cohort_key": spec.cohort_key(),
        "filters": spec.to_dict(),
        "total_unique_jobs": total,
        "duplicates_collapsed": dup_collapsed,
        "analyzable_descriptions": analyzable,
        "missing_descriptions": missing_desc,
        "missing_description_rate_pct": round((missing_desc / total) * 100.0, 2)
        if total > 0
        else 0.0,
        "source_coverage": sources,
        "limitations": [
            "Statistics reflect locally observed postings from configured sources, not representative national labor-market totals.",
            "Jobs missing descriptions are excluded from text skill extraction denominators where noted.",
        ],
    }
    return filtered, meta_by_url, cohort_meta


def _resolve_job_skills(
    job: JobPosting, meta: dict[str, Any] | None = None
) -> tuple[set[str], list[str], list[str]]:
    """Return ``(all_skills, required_skills, preferred_skills)`` reusing valid precomputed features."""
    if meta:
        sf = meta.get("skill_features")
        if (
            isinstance(sf, dict)
            and sf.get("feature_version") == SKILL_FEATURE_VERSION
            and sf.get("content_digest") == compute_skill_content_digest(job)
        ):
            return (
                set(sf.get("all_skills") or ()),
                list(sf.get("required_skills") or ()),
                list(sf.get("preferred_skills") or ()),
            )
    _digest, all_sk, req_sk, pref_sk = extract_job_skill_features(job)
    return set(all_sk), req_sk, pref_sk


def _analyze_skill_demand_core(
    jobs: list[JobPosting],
    meta_by_url: dict[str, dict[str, Any]],
    cohort_meta: dict[str, Any],
    *,
    top_n: int = 20,
    historical_snapshots: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Counter[frozenset[str]]]:
    total = len(jobs)
    analyzable = cohort_meta["analyzable_descriptions"]

    skill_counts: Counter[str] = Counter()
    required_counts: Counter[str] = Counter()
    preferred_counts: Counter[str] = Counter()
    co_counts: Counter[tuple[str, str]] = Counter()
    job_skill_sets: Counter[frozenset[str]] = Counter()

    for job in jobs:
        sk, req_list, pref_list = _resolve_job_skills(
            job, meta_by_url.get(job.canonical_url)
        )
        job_skill_sets[frozenset(sk)] += 1
        for s in sk:
            skill_counts[s] += 1
        for req_s in req_list:
            required_counts[req_s] += 1
        for pref_s in pref_list:
            preferred_counts[pref_s] += 1
    for skills, count in job_skill_sets.items():
        for a, b in combinations(sorted(skills), 2):
            co_counts[(a, b)] += count

    denom = analyzable if analyzable > 0 else total
    top_skills = [
        {
            "skill": s,
            "count": cnt,
            "pct_of_cohort": round((cnt / total) * 100.0, 2) if total else 0.0,
            "pct_of_analyzable": round((cnt / denom) * 100.0, 2) if denom else 0.0,
            "explicit_required_count": required_counts.get(s, 0),
            "explicit_preferred_count": preferred_counts.get(s, 0),
        }
        for s, cnt in skill_counts.most_common(max(1, top_n))
    ]

    co_occurrence = [
        {"pair": [a, b], "count": cnt}
        for (a, b), cnt in co_counts.most_common(15)
        if cnt >= 2
    ]

    stacks = []
    for stack_name, req_set in _COMMON_STACKS:
        req = {canonicalize_skill(x) for x in req_set}
        matches = sum(count for js, count in job_skill_sets.items() if req.issubset(js))
        if matches > 0:
            stacks.append(
                {"stack": stack_name, "skills": sorted(req), "count": matches}
            )
    stacks.sort(key=lambda x: -x["count"])

    emerging_declining: dict[str, Any] = {
        "status": "insufficient_history",
        "signals": [],
    }
    if historical_snapshots and len(historical_snapshots) >= 2:
        prev_snap = historical_snapshots[-2]
        curr_snap = historical_snapshots[-1]
        prev_sk = prev_snap.get("metrics", {}).get("skill_pcts", {})
        curr_sk = curr_snap.get("metrics", {}).get("skill_pcts", {})
        if prev_sk and curr_sk:
            deltas = []
            for sk_name in set(prev_sk) | set(curr_sk):
                diff = round(curr_sk.get(sk_name, 0.0) - prev_sk.get(sk_name, 0.0), 2)
                if abs(diff) >= 5.0:
                    deltas.append({"skill": sk_name, "delta_pct_points": diff})
            deltas.sort(key=lambda x: -abs(x["delta_pct_points"]))
            emerging_declining = {"status": "ok", "signals": deltas[:10]}

    return (
        {
            "cohort": cohort_meta,
            "top_skills": top_skills,
            "skill_pcts": {
                s: round((cnt / total) * 100.0, 2) if total else 0.0
                for s, cnt in skill_counts.most_common(30)
            },
            "co_occurrence": co_occurrence,
            "common_stacks": stacks,
            "emerging_or_declining": emerging_declining,
        },
        job_skill_sets,
    )


def analyze_skill_demand(
    records: Iterable[dict[str, Any] | JobPosting],
    *,
    cohort: CohortSpec | None = None,
    _prepared: CohortData | None = None,
    top_n: int = 20,
    historical_snapshots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute canonical skill frequencies, required/preferred splits, co-occurrence, and stacks."""
    jobs, meta_by_url, cohort_meta = _prepared or filter_cohort_jobs(records, cohort)
    result, _ = _analyze_skill_demand_core(
        jobs,
        meta_by_url,
        cohort_meta,
        top_n=top_n,
        historical_snapshots=historical_snapshots,
    )
    return result


def analyze_career_insights(
    profile: ResumeProfile,
    records: Iterable[dict[str, Any] | JobPosting],
    *,
    cohort: CohortSpec | None = None,
    _prepared: CohortData | None = None,
    top_n: int = 10,
) -> dict[str, Any]:
    """Compute evidence-based candidate skill coverage, learning priorities, and what-if simulations."""
    jobs, meta_by_url, cohort_meta = _prepared or filter_cohort_jobs(records, cohort)
    demand, all_job_skills = _analyze_skill_demand_core(
        jobs, meta_by_url, cohort_meta, top_n=50
    )

    cand_skills = {canonicalize_skill(s) for s in profile.skills if s}
    unknown_profile_fields: list[str] = []
    if not cand_skills:
        unknown_profile_fields.append("skills")
    if profile.years_experience is None:
        unknown_profile_fields.append("years_experience")
    if not profile.locations:
        unknown_profile_fields.append("location")

    top_demand_map = {item["skill"]: item for item in demand["top_skills"]}
    matched_skills = sorted(s for s in cand_skills if s in top_demand_map)
    missing_items = [
        item for item in demand["top_skills"] if item["skill"] not in cand_skills
    ]

    # Complementary skills: co-occur frequently with candidate's existing skills
    comp_scores: Counter[str] = Counter()
    for co in demand["co_occurrence"]:
        a, b = co["pair"]
        if a in cand_skills and b not in cand_skills:
            comp_scores[b] += co["count"]
        elif b in cand_skills and a not in cand_skills:
            comp_scores[a] += co["count"]

    # Transferable skills: candidate skills appearing in >= 10% of cohort or >0 jobs
    transferable = [
        {"skill": s, "cohort_count": top_demand_map[s]["count"]} for s in matched_skills
    ]

    # What-if skill-match simulation: count jobs where candidate matches >= 50% of job's extracted skills
    def _matched_job_count(skill_set: set[str]) -> int:
        return sum(
            count
            for js, count in all_job_skills.items()
            if js and len(js & skill_set) / len(js) >= 0.5
        )

    baseline_matched_jobs = _matched_job_count(cand_skills)
    simulations = []
    for item in missing_items[:5]:
        sk = item["skill"]
        after_cnt = _matched_job_count(cand_skills | {sk})
        simulations.append(
            {
                "added_skill": sk,
                "cohort_demand_count": item["count"],
                "jobs_matched_before": baseline_matched_jobs,
                "jobs_matched_after": after_cnt,
                "incremental_jobs_matched": after_cnt - baseline_matched_jobs,
                "note": "Deterministic skill-match simulation only; not a hiring probability.",
            }
        )

    top10_demand = demand["top_skills"][:10]
    cov_pct = (
        round(
            (
                sum(1 for i in top10_demand if i["skill"] in cand_skills)
                / len(top10_demand)
            )
            * 100.0,
            2,
        )
        if top10_demand
        else 0.0
    )
    if cov_pct >= 60.0:
        readiness = "strong_alignment"
    elif cov_pct >= 30.0:
        readiness = "moderate_alignment"
    else:
        readiness = "early_foundation"

    return {
        "cohort": cohort_meta,
        "unknown_profile_fields": unknown_profile_fields,
        "top_10_skill_coverage_pct": cov_pct,
        "readiness_indicator": readiness,
        "readiness_disclaimer": "Evidence-based skill alignment indicator only; not a probability of getting hired.",
        "matched_skills": matched_skills,
        "confirmed_missing_skills": missing_items[:top_n],
        "learning_priorities": [
            {
                "skill": item["skill"],
                "reason": f"Appears in {item['count']}/{cohort_meta['total_unique_jobs']} unique cohort postings ({item['pct_of_cohort']}%).",
            }
            for item in missing_items[:top_n]
        ],
        "transferable_skills": transferable,
        "complementary_skills": [
            {"skill": s, "co_occurrence_weight": w}
            for s, w in comp_scores.most_common(5)
        ],
        "what_if_simulations": simulations,
    }


def analyze_company_hiring(
    records: Iterable[dict[str, Any] | JobPosting],
    *,
    cohort: CohortSpec | None = None,
    top_n: int = 25,
) -> dict[str, Any]:
    """Compute observed company-level hiring activity with conservative identity normalization."""
    jobs, meta_by_url, cohort_meta = filter_cohort_jobs(records, cohort)
    groups: dict[str, list[JobPosting]] = defaultdict(list)
    display_names: dict[str, Counter[str]] = defaultdict(Counter)

    for job in jobs:
        norm = normalize_company_identity(job.company)
        groups[norm].append(job)
        if job.company and job.company.strip():
            display_names[norm][job.company.strip()] += 1

    companies: list[dict[str, Any]] = []
    for norm, cjobs in groups.items():
        if norm == "unknown_company":
            continue
        disp = display_names[norm].most_common(1)[0][0]
        closures = 0
        reposts = 0
        first_seen: str | None = None
        last_seen: str | None = None
        for j in cjobs:
            m = meta_by_url.get(j.canonical_url, {})
            if m.get("verify_status") == "confirmed_closed" or m.get("closed_at"):
                closures += 1
            if m.get("possible_repost"):
                reposts += 1
            fs = m.get("first_seen_at") or (
                j.posted_at.isoformat() if j.posted_at else None
            )
            ls = m.get("last_seen_at") or fs
            if fs and (first_seen is None or fs < first_seen):
                first_seen = fs
            if ls and (last_seen is None or ls > last_seen):
                last_seen = ls

        companies.append(
            {
                "company": disp,
                "normalized_key": norm,
                "unique_openings": len(cjobs),
                "confirmed_closures": closures,
                "possible_reposts": reposts,
                "internship_count": sum(
                    1 for j in cjobs if _classify_job_employment_type(j) == "internship"
                ),
                "remote_compatible_count": sum(
                    1 for j in cjobs if _classify_work_mode(j) == "remote"
                ),
                "locations": sorted({loc for j in cjobs for loc in j.locations})[:10],
                "sample_roles": [j.title for j in cjobs[:5]],
                "sources": sorted({j.source.split(":", 1)[0] for j in cjobs}),
                "first_observed_at": first_seen,
                "last_observed_at": last_seen,
            }
        )

    companies.sort(key=lambda c: (-c["unique_openings"], c["company"]))
    return {
        "cohort": cohort_meta,
        "companies_observed": len(companies),
        "companies": companies[: max(1, top_n)],
        "limitations": [
            "Observed opening counts reflect public listings in the local cache, not actual hiring volume or headcount growth.",
            "Missing listings or failed refreshes are never interpreted as hiring freezes.",
        ],
    }


def analyze_geo_and_role_distribution(
    records: Iterable[dict[str, Any] | JobPosting],
    *,
    cohort: CohortSpec | None = None,
    _prepared: CohortData | None = None,
    profile: ResumeProfile | None = None,
) -> dict[str, Any]:
    """Summarize geographic, India-specific, work-mode, seniority, and eligibility distributions."""
    jobs, _meta, cohort_meta = _prepared or filter_cohort_jobs(records, cohort)
    countries: Counter[str] = Counter()
    india_cities: Counter[str] = Counter()
    work_modes: Counter[str] = Counter()
    seniorities: Counter[str] = Counter()
    emp_types: Counter[str] = Counter()
    elig_counts: Counter[str] = Counter()

    for job in jobs:
        c = _classify_country(job)
        countries[c] += 1
        if c == "India":
            loc_low = " ".join(job.locations).lower()
            matched_city = False
            for city in _INDIA_CITIES:
                if city in loc_low:
                    india_cities[
                        "Bengaluru"
                        if city == "bangalore"
                        else ("Gurugram" if city == "gurgaon" else city.title())
                    ] += 1
                    matched_city = True
            if "remote" in loc_low:
                india_cities["Remote India"] += 1
                matched_city = True
            if not matched_city:
                india_cities["India (Other/Unspecified)"] += 1
        work_modes[_classify_work_mode(job)] += 1
        seniorities[_classify_job_seniority(job)] += 1
        emp_types[_classify_job_employment_type(job)] += 1
        if profile is not None:
            fit = score_job(profile, job, now=now_utc())
            elig_counts[fit.eligibility] += 1

    return {
        "cohort": cohort_meta,
        "by_country": dict(countries.most_common()),
        "india_breakdown": dict(india_cities.most_common()),
        "by_work_mode": dict(work_modes),
        "by_seniority": dict(seniorities),
        "by_employment_type": dict(emp_types),
        "candidate_eligibility": dict(elig_counts) if profile is not None else None,
    }


def create_market_snapshot(
    store: SqliteStore,
    *,
    period_type: str = "daily",
    cohort: CohortSpec | None = None,
    current_time: datetime | None = None,
) -> dict[str, Any]:
    """Capture an idempotent historical market snapshot from currently observed cache."""
    now_dt = to_utc(current_time) if current_time else now_utc()
    if period_type == "weekly":
        iso = now_dt.isocalendar()
        period_key = f"{iso.year}-W{iso.week:02d}"
    else:
        period_type = "daily"
        period_key = now_dt.date().isoformat()

    spec = cohort or CohortSpec()
    # Enforce no future leakage into snapshot
    bounded_spec = CohortSpec(
        role=spec.role,
        location=spec.location,
        country=spec.country,
        employment_type=spec.employment_type,
        seniority=spec.seniority,
        remote_only=spec.remote_only,
        since=spec.since,
        until=spec.until or now_dt,
    )
    store.backfill_skill_features()
    records = store.iter_jobs_for_analytics(validate_jobs=False)
    jobs, meta_by_url, cohort_meta = filter_cohort_jobs(records, bounded_spec)
    demand, _ = _analyze_skill_demand_core(jobs, meta_by_url, cohort_meta, top_n=25)
    geo = analyze_geo_and_role_distribution(jobs, cohort=None)
    sal = aggregate_salary_insights(jobs)

    metrics = {
        "skill_pcts": demand["skill_pcts"],
        "top_skills": demand["top_skills"][:15],
        "by_country": geo["by_country"],
        "by_work_mode": geo["by_work_mode"],
        "by_seniority": geo["by_seniority"],
        "by_employment_type": geo["by_employment_type"],
        "salary_disclosed_count": sal["disclosed_count"],
    }
    return store.upsert_market_snapshot(
        period_type=period_type,
        period_key=period_key,
        cohort_key=bounded_spec.cohort_key(),
        cohort=bounded_spec.to_dict(),
        source_coverage=cohort_meta["source_coverage"],
        total_jobs=cohort_meta["total_unique_jobs"],
        analyzable_descriptions=cohort_meta["analyzable_descriptions"],
        metrics=metrics,
        created_at=now_dt,
    )


def analyze_historical_trends(
    store: SqliteStore,
    *,
    cohort: CohortSpec | None = None,
    period_type: str = "daily",
    limit: int = 30,
) -> dict[str, Any]:
    """Compare historical snapshots while qualifying shifts in source coverage."""
    spec = cohort or CohortSpec()
    snaps = store.list_market_snapshots(
        cohort_key=spec.cohort_key(), period_type=period_type, limit=limit
    )
    if len(snaps) < 2:
        return {
            "status": "insufficient_history",
            "snapshots_found": len(snaps),
            "snapshots": snaps,
            "limitations": [
                "At least 2 historical snapshots are required to compute comparable trends."
            ],
        }

    prev_s, curr_s = snaps[-2], snaps[-1]
    prev_src = set(prev_s.get("source_coverage") or [])
    curr_src = set(curr_s.get("source_coverage") or [])
    union = prev_src | curr_src
    jaccard = round(len(prev_src & curr_src) / len(union), 3) if union else 1.0
    comparable = jaccard >= 0.6

    prev_sk = prev_s.get("metrics", {}).get("skill_pcts", {})
    curr_sk = curr_s.get("metrics", {}).get("skill_pcts", {})
    skill_deltas = [
        {
            "skill": sk,
            "prev_pct": prev_sk.get(sk, 0.0),
            "curr_pct": curr_sk.get(sk, 0.0),
            "delta_pct_points": round(curr_sk.get(sk, 0.0) - prev_sk.get(sk, 0.0), 2),
        }
        for sk in sorted(set(prev_sk) | set(curr_sk))
    ]
    skill_deltas.sort(key=lambda x: -abs(x["delta_pct_points"]))

    return {
        "status": "ok" if comparable else "qualified_source_coverage_shift",
        "snapshots_compared": [prev_s["period_key"], curr_s["period_key"]],
        "source_coverage_jaccard": jaccard,
        "comparable_sources": comparable,
        "job_count_delta": curr_s["total_jobs"] - prev_s["total_jobs"],
        "top_skill_deltas": skill_deltas[:15] if comparable else [],
        "qualification": (
            None
            if comparable
            else f"Trend suppressed/qualified because source coverage changed (Jaccard={jaccard}): {sorted(prev_src)} vs {sorted(curr_src)}."
        ),
        "snapshots": snaps,
    }


def _csv_safe_cell(val: Any) -> str:
    """Neutralize CSV formula prefixes including whitespace/full-width triggers."""
    s = "" if val is None else str(val)
    stripped = s.lstrip(" \t\r\n")
    if stripped and stripped[0] in (
        "=",
        "+",
        "-",
        "@",
        "\uff1d",
        "\uff0b",
        "\uff0d",
        "\uff20",
    ):
        return f"'{s}"
    return s


def export_intelligence_report(
    report: dict[str, Any],
    *,
    output_path: Path,
    fmt: str = "markdown",
    allowed_root: Path | None = None,
) -> Path:
    """Safely export market intelligence to Markdown or CSV with traversal/symlink/CSV-injection guards."""
    root = (allowed_root or Path.cwd()).resolve()
    resolved = output_path.expanduser().resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Export path {resolved} escapes allowed directory {root}.")
    if output_path.is_symlink():
        raise ValueError("Refusing to overwrite symlink export target.")

    resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["section", "key", "value"])
        for sec, val in report.items():
            if isinstance(val, list):
                for idx, item in enumerate(val[:100]):
                    if isinstance(item, dict):
                        for k, v in item.items():
                            writer.writerow(
                                [
                                    _csv_safe_cell(f"{sec}[{idx}]"),
                                    _csv_safe_cell(k),
                                    _csv_safe_cell(v),
                                ]
                            )
                    else:
                        writer.writerow(
                            [
                                _csv_safe_cell(sec),
                                _csv_safe_cell(idx),
                                _csv_safe_cell(item),
                            ]
                        )
            else:
                writer.writerow(
                    [
                        _csv_safe_cell(sec),
                        "summary",
                        _csv_safe_cell(json.dumps(val, default=str)),
                    ]
                )
        content = buf.getvalue()
    else:
        lines = ["# Career & Market Intelligence Report", ""]
        for sec, val in report.items():
            lines.append(f"## {sec}")
            lines.append("```json")
            lines.append(json.dumps(val, indent=2, default=str)[:8000])
            lines.append("```")
            lines.append("")
        content = "\n".join(lines)

    tmp_path = resolved.with_name(f".{resolved.name}.{os.getpid()}.tmp")
    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, resolved)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return resolved
