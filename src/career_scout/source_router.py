"""Deterministic, explainable source router for v0.4.0 job discovery."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from career_scout.models import now_utc, parse_posted_at
from career_scout.skills import canonicalize_skill, parse_query_intent

INDIA_LOCATION_MARKERS = (
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "mumbai",
    "delhi",
    "ncr",
    "noida",
    "gurugram",
    "gurgaon",
    "chennai",
    "ahmedabad",
    "kolkata",
)
_GLOBAL_REMOTE_SOURCES = (
    "remotive",
    "remoteok",
    "himalayas",
    "weworkremotely",
    "arbeitnow",
    "jobicy",
)
_INDIA_PORTAL_SOURCES = ("hasjob", "freshersworld", "hirist")


@dataclass(frozen=True, slots=True)
class SourceRoutingPlan:
    """Explainable result of deterministic source selection."""

    selected_sources: list[str]
    skipped_sources: dict[str, str] = field(default_factory=dict)
    fallback_sources: list[str] = field(default_factory=list)
    selected_ats_boards: list[dict[str, Any]] = field(default_factory=list)
    routing_reason: str = ""

    def to_metadata(self) -> dict[str, Any]:
        return {
            "selected_sources": list(self.selected_sources),
            "skipped_sources": dict(self.skipped_sources),
            "fallback_sources": list(self.fallback_sources),
            "selected_ats_board_count": len(self.selected_ats_boards),
            "routing_reason": self.routing_reason,
        }


def _is_india_location(location: str | None) -> bool:
    if not location:
        return False
    low = location.lower()
    return any(m in low for m in INDIA_LOCATION_MARKERS)


def _in_backoff(state: dict[str, Any] | None, *, current_time: datetime) -> bool:
    if not state:
        return False
    raw = state.get("backoff_until")
    if not raw:
        return False
    dt = parse_posted_at(raw)
    return dt is not None and dt > current_time


def select_sources(
    *,
    query: str,
    location: str | None = None,
    remote_only: bool = False,
    employment_type: str | None = None,
    seniority: str | None = None,
    skills: Iterable[str] | None = None,
    explicit_sources: list[str] | None = None,
    available_sources: Iterable[str] | None = None,
    adzuna_configured: bool = False,
    sync_states: dict[str, dict[str, Any]] | None = None,
    ats_boards: list[dict[str, Any]] | None = None,
    max_ats_boards: int = 25,
    current_time: datetime | None = None,
) -> SourceRoutingPlan:
    """Select and prioritize job sources deterministically based on candidate intent."""
    now = current_time or now_utc()
    avail = set(
        available_sources
        or (
            *_INDIA_PORTAL_SOURCES,
            *_GLOBAL_REMOTE_SOURCES,
            "ats_boards",
            "python_org_rss",
            "adzuna",
        )
    )

    # Preserve explicit user override verbatim
    if explicit_sources is not None:
        selected = [s for s in explicit_sources if s in avail]
        skipped = {
            s: "not_in_available_sources" for s in explicit_sources if s not in avail
        }
        return SourceRoutingPlan(
            selected_sources=selected,
            skipped_sources=skipped,
            selected_ats_boards=list(ats_boards or [])[:max_ats_boards]
            if "ats_boards" in selected
            else [],
            routing_reason="explicit_sources_override",
        )

    intent = parse_query_intent(query)
    is_india = _is_india_location(location)
    emp_blob = " ".join(
        p for p in (employment_type or "", seniority or "", query) if p
    ).lower()
    is_intern = intent.is_intern or "intern" in emp_blob
    is_fresher = (
        is_intern
        or intent.seniority in ("entry", "intern", "graduate")
        or any(k in emp_blob for k in ("fresher", "new grad", "graduate", "entry"))
    )

    norm_skills = {canonicalize_skill(s) for s in (skills or []) if s}
    norm_skills.update(canonicalize_skill(s) for s in intent.skills if s)
    wants_python = "python" in norm_skills

    fallback: list[str] = []
    skipped: dict[str, str] = {}

    if is_india and is_fresher:
        candidates = ["hasjob", "freshersworld", "ats_boards"]
        if adzuna_configured:
            candidates.append("adzuna")
        else:
            skipped["adzuna"] = "credentials_not_configured"
        if wants_python:
            candidates.append("python_org_rss")
        else:
            skipped["python_org_rss"] = "not_python_query"
        candidates.append("hirist")
        if remote_only:
            candidates.extend(_GLOBAL_REMOTE_SOURCES)
        else:
            fallback.extend(_GLOBAL_REMOTE_SOURCES)
        reason = "india_intern_or_fresher"
    elif is_india:
        candidates = ["hirist", "hasjob", "ats_boards"]
        if adzuna_configured:
            candidates.append("adzuna")
        else:
            skipped["adzuna"] = "credentials_not_configured"
        if wants_python:
            candidates.append("python_org_rss")
        else:
            skipped["python_org_rss"] = "not_python_query"
        candidates.append("freshersworld")
        candidates.extend(_GLOBAL_REMOTE_SOURCES)
        reason = "india_experienced"
    else:
        candidates = list(_GLOBAL_REMOTE_SOURCES) + ["ats_boards"]
        if adzuna_configured:
            candidates.append("adzuna")
        else:
            skipped["adzuna"] = "credentials_not_configured"
        if wants_python:
            candidates.append("python_org_rss")
        else:
            skipped["python_org_rss"] = "not_python_query"
        fallback.extend(_INDIA_PORTAL_SOURCES)
        reason = "international_or_remote"

    states = sync_states or {}
    final_selected: list[str] = []
    for src in candidates:
        if src not in avail:
            continue
        if _in_backoff(states.get(src), current_time=now):
            skipped[src] = f"in_backoff_until_{states[src]['backoff_until']}"
            continue
        if src not in final_selected:
            final_selected.append(src)

    # Ensure we never return empty selected_sources if fallback has healthy sources
    if not final_selected:
        for src in fallback:
            if src in avail and not _in_backoff(states.get(src), current_time=now):
                final_selected.append(src)

    # Prioritize ATS boards matching candidate intent
    selected_boards: list[dict[str, Any]] = []
    if ats_boards and "ats_boards" in final_selected:

        def _board_score(b: dict[str, Any]) -> tuple[int, int, int]:
            cats = set(b.get("categories") or [])
            intern_match = (
                1
                if (
                    is_intern
                    and (
                        b.get("intern_jobs_count", 0) > 0
                        or "internship_friendly" in cats
                    )
                )
                else 0
            )
            india_match = (
                1
                if (
                    is_india
                    and (
                        b.get("india_jobs_count", 0) > 0
                        or bool(
                            cats
                            & {
                                "india_product",
                                "india_startup",
                                "mnc_india",
                                "remote_india",
                            }
                        )
                    )
                )
                else 0
            )
            stale_ts = b.get("last_fetched_at") or ""
            return (-intern_match, -india_match, 0 if not stale_ts else 1)

        active_boards = [
            b
            for b in ats_boards
            if not b.get("suspended") and not _in_backoff(b, current_time=now)
        ]
        selected_boards = sorted(active_boards, key=_board_score)[:max_ats_boards]

    return SourceRoutingPlan(
        selected_sources=final_selected,
        skipped_sources=skipped,
        fallback_sources=[s for s in fallback if s in avail],
        selected_ats_boards=selected_boards,
        routing_reason=reason,
    )
