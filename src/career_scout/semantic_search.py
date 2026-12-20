"""Local lexical and vector retrieval with deterministic eligibility and explanations."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from pydantic import ValidationError

from career_scout.dedup import deduplicate_jobs
from career_scout.market_intelligence import (
    _classify_job_employment_type,
    _classify_work_mode,
)
from career_scout.models import (
    JobPosting,
    ResumeProfile,
    RetrievalMode,
    SearchConstraints,
    canonicalize_url,
    now_utc,
)
from career_scout.rank import _build_profile_cache, score_job
from career_scout.semantic_backend import (
    MAX_TEXT,
    EmbeddingBackend,
    SemanticConfig,
    SemanticError,
    get_backend,
)
from career_scout.semantic_index import (
    index_connection,
    index_status,
    nearest,
    normalized_vectors,
)
from career_scout.skills import (
    canonicalize_skill,
    categorize_jd_skills,
    has_internship_signal,
    match_query_to_job,
    parse_query_intent,
)
from career_scout.sqlite_store import (
    SQLITE_SCHEMA_VERSION,
    SqliteStore,
    resolve_db_path,
)

_REQUIRED_LINE = re.compile(
    r"\b(?:required|requirement|must[- ]have|mandatory)\b", re.IGNORECASE
)


def _profile_query(profile: ResumeProfile | None) -> str:
    if profile is None:
        return ""
    return " ".join(
        (*profile.titles[:6], *profile.core_skills[:12], *profile.skills[:24])
    )[:MAX_TEXT]


def _bounded_profile(profile: ResumeProfile) -> ResumeProfile:
    fields = (profile.titles, profile.core_skills, profile.skills, profile.locations)
    if any(
        len(values) > 64 or any(len(value) > 256 for value in values)
        for values in fields
    ):
        raise SemanticError(
            "input_limit",
            "Profile ranking fields support 64 entries of 256 characters each.",
        )
    return profile


def _job_from_row(row: sqlite3.Row) -> JobPosting:
    return JobPosting.model_validate_json(row["payload_json"])


def _seed_job(conn: sqlite3.Connection, url: str) -> JobPosting:
    row = conn.execute(
        """SELECT payload_json FROM jobs WHERE canonical_url = ?
        ORDER BY cached_at DESC, key LIMIT 1""",
        (canonicalize_url(url),),
    ).fetchone()
    if row is None:
        raise SemanticError(
            "job_not_found", "The seed job is absent from the local cache."
        )
    return _job_from_row(row)


def search_index(
    path: Path,
    config: SemanticConfig,
    *,
    query: str = "",
    mode: RetrievalMode = "hybrid",
    profile: ResumeProfile | None = None,
    constraints: SearchConstraints | None = None,
    similar_to: str | None = None,
    limit: int = 20,
    backend: EmbeddingBackend | None = None,
) -> dict:
    if mode not in ("lexical", "semantic", "hybrid"):
        raise SemanticError(
            "invalid_mode", "Use lexical, semantic, or hybrid retrieval."
        )
    if (
        not 1 <= limit <= 50
        or len(query) > MAX_TEXT
        or len(similar_to or "") > MAX_TEXT
    ):
        raise SemanticError(
            "input_limit",
            "Query and seed URL are limited to 4,096 characters and 1–50 results.",
        )
    if profile is not None:
        _bounded_profile(profile)
    constraints = constraints or SearchConstraints()
    # A request location is also checked independently of a supplied candidate location.
    geography = (
        ResumeProfile(locations=[constraints.location])
        if constraints.location
        else None
    )
    candidate = profile or geography or ResumeProfile()
    candidate_cache = _build_profile_cache(candidate)
    timings = {}
    with index_connection(path) as conn:
        seed = _seed_job(conn, similar_to) if similar_to else None
        query = (
            seed.title[:MAX_TEXT] if seed else query.strip() or _profile_query(profile)
        )
        if not query:
            raise SemanticError(
                "missing_query",
                "Supply a query, structured candidate profile, or cached job URL.",
            )
        # Preserve explicit +/-/quoted and seniority clauses for dense candidates.
        # A seed title is evidence for similarity and carries no search operators.
        intent = parse_query_intent(query if not seed else "")
        hard_intent = replace(
            intent, raw_query="", skills=(), role_phrases=(), other_terms=()
        )
        budget = max(50, limit * 5)
        coverage = None
        issue = None
        dense = []
        used = mode
        if mode != "lexical":
            try:
                if not config.enabled:
                    raise SemanticError(
                        "disabled", "Local semantic inference is disabled."
                    )
                coverage = index_status(conn, config)
                if not coverage["indexed"]:
                    raise SemanticError(
                        "index_unavailable",
                        "No compatible job embeddings are available.",
                    )
                start = perf_counter()
                engine = backend or get_backend(config)
                timings["backend_access_ms"] = (perf_counter() - start) * 1000
                text = (
                    f"{seed.title[:512]}\n{(seed.description or '')[:MAX_TEXT]}"[
                        :MAX_TEXT
                    ]
                    if seed
                    else query
                )
                start = perf_counter()
                vector = normalized_vectors(
                    engine.embed([text], query=seed is None), 1
                )[0]
                timings["query_embedding_ms"] = (perf_counter() - start) * 1000
                start = perf_counter()
                dense, invalid = nearest(conn, config, vector, limit=budget)
                timings["vector_retrieval_ms"] = (perf_counter() - start) * 1000
                if invalid:
                    issue = {
                        "code": "invalid_index_vectors",
                        "message": "Invalid vectors were skipped. Remove and rebuild the index.",
                    }
                if not dense:
                    raise SemanticError(
                        "index_unavailable", "The index has no usable vectors."
                    )
                if coverage["status"] == "partial":
                    used = "hybrid"
                    issue = issue or {
                        "code": "partial_index",
                        "message": "Vector coverage is partial. Lexical candidates are included.",
                    }
            except SemanticError as exc:
                used = "lexical"
                issue = exc.as_dict()

        start = perf_counter()
        lexical = (
            SqliteStore.search_job_rows_fts(conn, query, limit=budget)
            if used != "semantic"
            else []
        )
        timings["lexical_retrieval_ms"] = (perf_counter() - start) * 1000
        start = perf_counter()
        evidence = {
            key: {"lexical_rank": rank, "semantic_rank": None, "cosine": None}
            for rank, (key, _) in enumerate(lexical, 1)
        }
        for rank, (key, cosine) in enumerate(dense, 1):
            evidence.setdefault(key, {"lexical_rank": None}).update(
                semantic_rank=rank, cosine=round(cosine, 6)
            )

        # SQLite supports at least 999 bound parameters. Fetch the union in bounded blocks.
        keys = list(evidence)
        rows = {}
        for offset in range(0, len(keys), 500):
            block = keys[offset : offset + 500]
            placeholders = ",".join("?" for _ in block)
            for row in conn.execute(
                f"SELECT key, payload_json FROM jobs WHERE key IN ({placeholders})",
                block,
            ):
                rows[row["key"]] = row

        jobs = {key: _job_from_row(row) for key, row in rows.items()}
        identities = {
            key: {
                job.canonical_url,
                canonicalize_url(job.apply_url or ""),
                *job.duplicate_urls,
            }
            for key, job in jobs.items()
        }
        closed = SqliteStore.closed_urls(
            conn, (url for urls in identities.values() for url in urls)
        )
        now = now_utc()
        accepted = []
        excluded = []
        for key, ev in evidence.items():
            job = jobs[key]
            if seed and job.canonical_url == seed.canonical_url:
                continue
            fit = score_job(candidate, job, now=now, _cache=candidate_cache)
            reasons = constraint_exclusions(job, hard_intent, constraints)
            if identities[key] & closed:
                reasons.append("Confirmed closure in the local cache.")
            if geography is not None and profile is not None:
                geo_fit = score_job(geography, job, now=now)
                if geo_fit.eligibility == "incompatible":
                    reasons.extend(geo_fit.eligibility_reasons)
            if fit.eligibility == "incompatible" or not fit.exp_band_ok:
                reasons.extend(fit.eligibility_reasons or [fit.why])
            if reasons:
                excluded.append(
                    {
                        "url": job.canonical_url,
                        "title": job.title,
                        "reasons": list(dict.fromkeys(reasons)),
                    }
                )
                continue
            # Favor established exact retrieval. A separate profile list contributes
            # only when concrete role/skill evidence actually matched.
            accepted.append((key, job, fit, ev))

        profile_ranks = {}
        if profile is not None and used == "hybrid":
            ordered = sorted(
                accepted,
                key=lambda item: (-item[2].score, item[1].canonical_url, item[0]),
            )
            profile_ranks = {
                key: rank
                for rank, (key, _, fit, _) in enumerate(ordered, 1)
                if fit.matched_skills
            }

        def order(item):
            key, job, fit, ev = item
            rank = ev["lexical_rank"]
            dense_rank = ev["semantic_rank"]
            profile_rank = profile_ranks.get(key)
            ev["profile_rank"] = profile_rank
            ev["rrf_score"] = (
                (2.5 / (60 + rank) if rank else 0)
                + (1 / (60 + dense_rank) if dense_rank else 0)
                + (0.25 / (60 + profile_rank) if profile_rank else 0)
            )
            return (
                -ev["rrf_score"],
                -fit.score if profile else 0,
                job.canonical_url,
                key,
            )

        accepted.sort(key=order)
        # Keep the best ranked identity in each dedup cluster. Eligibility is checked
        # against the exact returned record, so merged evidence cannot change the tier.
        seen = set()
        unique = []
        for key, job, fit, ev in accepted:
            if job.canonical_url not in seen:
                unique.append((key, job, fit, ev))
                seen.add(job.canonical_url)
        clean, _ = deduplicate_jobs(item[1] for item in unique)
        by_identity = {item[1].canonical_url: item for item in unique}
        accepted = sorted((by_identity[job.canonical_url] for job in clean), key=order)
        if used == "hybrid" and any(item[3]["lexical_rank"] for item in accepted):
            supplemental = max(3, limit // 4)
            exact = [item for item in accepted if item[3]["lexical_rank"] is not None]
            expansions = [item for item in accepted if item[3]["lexical_rank"] is None]
            accepted = sorted([*exact, *expansions[:supplemental]], key=order)
        timings["ranking_ms"] = (perf_counter() - start) * 1000

    results = []
    for key, job, fit, ev in accepted[:limit]:
        tier = (
            "recommended"
            if profile is not None and fit.eligibility == "eligible"
            else "review_required"
        )
        if profile is None:
            reasons = [
                *fit.eligibility_reasons,
                "Candidate eligibility requires a structured profile.",
            ]
        else:
            reasons = fit.eligibility_reasons
        result = {
            "job": job.model_dump(mode="json"),
            "job_key": key,
            "tier": tier,
            "fit": fit.model_dump(mode="json") if profile is not None else None,
            "eligibility_reasons": reasons,
            "relevance": ev,
        }
        if profile is not None:
            result["skill_evidence"] = _skill_evidence(profile, job)
        results.append(result)
    return {
        "success": True,
        "requested_mode": mode,
        "used_mode": used,
        "index": coverage,
        "fallback": issue,
        "timings_ms": timings,
        "results": results,
        "recommended": [r["job_key"] for r in results if r["tier"] == "recommended"],
        "review_required": [
            r["job_key"] for r in results if r["tier"] == "review_required"
        ],
        "excluded": excluded[:limit],
        "excluded_count": len(excluded),
    }


def constraint_exclusions(job, intent, constraints):
    reasons = []
    if not match_query_to_job(intent, job):
        reasons.append("Explicit keyword or seniority constraint is incompatible.")
    if constraints.remote_only and (
        job.is_remote is False or _classify_work_mode(job) != "remote"
    ):
        reasons.append("Explicit remote-only filter requires remote evidence.")
    if constraints.employment_type:
        job_type = _classify_job_employment_type(job).replace("_", "-")
        if job_type == "internship" and not has_internship_signal(
            job.title, job.employment_types
        ):
            job_type = "full-time-or-unspecified"
        if job_type == "full-time-or-unspecified":
            type_evidence = " ".join((job.title, *job.employment_types)).casefold()
            if "full time" in type_evidence.replace("-", " ").replace("_", " "):
                job_type = "full-time"
        if job_type != constraints.employment_type:
            reasons.append(
                "Explicit employment-type filter requires matching evidence."
            )
    return reasons


def _skill_evidence(profile: ResumeProfile, job: JobPosting) -> dict:
    canonical = {canonicalize_skill(skill) for skill in profile.skills}
    description = job.description or ""
    _, preferred = categorize_jd_skills(description)
    explicit_lines = "\n".join(
        line
        for line in description.splitlines()
        if _REQUIRED_LINE.search(line)
        and not re.search(r"\bnot required\b", line, re.IGNORECASE)
    )
    required, _ = categorize_jd_skills(explicit_lines)
    required_set = set(required)
    return {
        "candidate_declared": profile.skills,
        "canonical_aliases": {
            skill: canonicalize_skill(skill)
            for skill in profile.skills
            if skill != canonicalize_skill(skill)
        },
        "explicit_required_overlap": sorted(required_set & canonical),
        "required_skills_unverified": sorted(required_set - canonical),
        "transferable_skill_signals": sorted(
            (required_set | set(preferred)) & canonical
        ),
        "related_skill_suggestions": sorted(set(preferred) - canonical)[:10]
        if (required_set | set(preferred)) & canonical
        else [],
        "note": "Related suggestions are based on co-occurrence in the posting. Candidate proficiency and qualifications require separate evidence.",
    }


def run_semantic_action(
    root: Path,
    action: str,
    *,
    query: str = "",
    mode: RetrievalMode = "hybrid",
    profile: ResumeProfile | None = None,
    constraints: SearchConstraints | None = None,
    similar_to: str | None = None,
    limit: int = 20,
    max_batches: int = 100,
) -> dict:
    from career_scout.semantic_backend import backend_status
    from career_scout.semantic_index import build_index, remove_index

    try:
        config = SemanticConfig.from_environment(root)
        path = resolve_db_path(root)
        if action == "status":
            return {"success": True, **backend_status(config)}
        if action == "index-status":
            with index_connection(path) as conn:
                return {"success": True, **index_status(conn, config)}
        if action == "remove":
            return {"success": True, "removed": remove_index(path)}
        if action in ("build", "refresh"):
            if not config.enabled:
                raise SemanticError(
                    "disabled", "Set CAREER_SCOUT_SEMANTIC=1 to build the local index."
                )
            if not path.is_file():
                raise SemanticError(
                    "database_unavailable", "Cache jobs before building the index."
                )
            # The explicit write command may migrate an existing jobs database.
            with index_connection(path) as conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SQLITE_SCHEMA_VERSION:
                raise SemanticError(
                    "unsupported_schema",
                    "The database needs a newer version of career-scout-mcp.",
                )
            if version < SQLITE_SCHEMA_VERSION:
                SqliteStore(path, import_legacy=False).close()
            return {
                "success": True,
                **build_index(path, config, max_batches=max_batches),
            }
        return search_index(
            path,
            config,
            query=query,
            mode=mode,
            profile=profile,
            constraints=constraints,
            similar_to=similar_to,
            limit=limit,
        )
    except SemanticError as exc:
        return {"success": False, "error": exc.as_dict()}
    except (sqlite3.Error, ValidationError):
        return {
            "success": False,
            "error": {
                "code": "database_error",
                "message": "Could not read or update the local jobs database.",
            },
        }
