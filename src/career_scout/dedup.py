"""Deterministic cross-portal job deduplication."""

from __future__ import annotations

import re
from collections.abc import Iterable

from career_scout.models import (
    JobPosting,
    canonicalize_url,
    has_distinct_apply_url,
)

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^a-z0-9+#.\s]")

_GENERIC_COMPANIES = frozenset(
    {"unknown", "confidential", "hiring", "stealth", "na", "none", "company"}
)
_VAGUE_TITLES = frozenset(
    {
        "engineer",
        "developer",
        "manager",
        "intern",
        "analyst",
        "designer",
        "lead",
        "consultant",
        "software engineer",
        "software developer",
    }
)
_ATS_PREFIXES = ("greenhouse:", "lever:", "ashby:")


def _norm_text(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = _PUNCT_RE.sub(" ", raw.lower())
    return _WS_RE.sub(" ", cleaned).strip()


def _location_bucket(job: JobPosting) -> str:
    locs = [_norm_text(loc) for loc in job.locations if _norm_text(loc)]
    if job.is_remote or any("remote" in loc for loc in locs):
        return "remote"
    if not locs:
        return ""
    # Use primary city/region token (before comma if any)
    first = job.locations[0].split(",")[0]
    return _norm_text(first)


def _fingerprint(job: JobPosting) -> tuple[str, str, str] | None:
    company = _norm_text(job.company)
    title = _norm_text(job.title)
    if len(company) < 2 or company in _GENERIC_COMPANIES:
        return None
    if len(title) < 4 or title in _VAGUE_TITLES:
        return None
    return (company, title, _location_bucket(job))


def _richness_key(job: JobPosting) -> tuple[int, int, int, float, int]:
    is_direct_ats = int(job.source.startswith(_ATS_PREFIXES))
    has_apply = int(has_distinct_apply_url(job))
    has_date = int(job.posted_at is not None)
    ts = job.posted_at.timestamp() if job.posted_at is not None else 0.0
    desc_len = len(job.description or "") + (50 if job.company else 0)
    return (is_direct_ats, has_apply, has_date, ts, desc_len)


def _merge_records(winner: JobPosting, loser: JobPosting) -> JobPosting:
    alt_sources = list(
        dict.fromkeys(
            [
                *winner.alternate_sources,
                *([] if loser.source == winner.source else [loser.source]),
                *loser.alternate_sources,
            ]
        )
    )
    loser_canon = canonicalize_url(loser.url)
    winner_canon = canonicalize_url(winner.url)
    dup_urls = list(
        dict.fromkeys(
            [
                *winner.duplicate_urls,
                *([] if loser_canon == winner_canon else [loser_canon]),
                *loser.duplicate_urls,
            ]
        )
    )
    updates: dict[str, object] = {
        "alternate_sources": alt_sources,
        "duplicate_urls": dup_urls,
    }
    if not winner.apply_url and loser.apply_url:
        updates["apply_url"] = loser.apply_url
    if winner.posted_at is None and loser.posted_at is not None:
        updates["posted_at"] = loser.posted_at
        updates["posted_at_basis"] = loser.posted_at_basis
    if not winner.description and loser.description:
        updates["description"] = loser.description
    if not winner.locations and loser.locations:
        updates["locations"] = loser.locations
    if loser.skill_hints:
        merged_hints = list(dict.fromkeys([*winner.skill_hints, *loser.skill_hints]))
        if merged_hints != winner.skill_hints:
            updates["skill_hints"] = merged_hints
    return winner.model_copy(update=updates)


def deduplicate_jobs(jobs: Iterable[JobPosting]) -> tuple[list[JobPosting], int]:
    """Collapse duplicate postings across portals, returning ``(unique_jobs, collapsed_count)``."""
    records: list[JobPosting] = []
    by_url: dict[str, int] = {}
    by_fp: dict[tuple[str, str, str], int] = {}
    collapsed = 0

    for job in jobs:
        canon_url = canonicalize_url(job.url)
        if not canon_url:
            continue
        canon_apply = canonicalize_url(job.apply_url) if job.apply_url else None

        match_idx = by_url.get(canon_url)
        if match_idx is None and canon_apply:
            match_idx = by_url.get(canon_apply)
        fp = _fingerprint(job)
        if match_idx is None and fp is not None:
            match_idx = by_fp.get(fp)

        if match_idx is None:
            idx = len(records)
            records.append(job)
            by_url[canon_url] = idx
            if canon_apply:
                by_url[canon_apply] = idx
            if fp is not None:
                by_fp[fp] = idx
            continue

        collapsed += 1
        existing = records[match_idx]
        if _richness_key(job) > _richness_key(existing):
            merged = _merge_records(job, existing)
        else:
            merged = _merge_records(existing, job)
        records[match_idx] = merged
        by_url[canon_url] = match_idx
        if canon_apply:
            by_url[canon_apply] = match_idx
        if fp is not None:
            by_fp[fp] = match_idx

    return records, collapsed
