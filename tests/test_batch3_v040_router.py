"""Offline regression tests for Batch 3: intelligent deterministic source routing."""

from __future__ import annotations

from datetime import timedelta

from career_scout.models import now_utc
from career_scout.source_router import select_sources


def test_india_intern_routing_prioritizes_hasjob_freshersworld_and_ats() -> None:
    plan = select_sources(
        query="software engineer intern",
        location="Bengaluru, India",
        adzuna_configured=True,
    )
    assert plan.routing_reason == "india_intern_or_fresher"
    assert plan.selected_sources[:4] == [
        "hasjob",
        "freshersworld",
        "ats_boards",
        "adzuna",
    ]
    assert "remotive" in plan.fallback_sources
    assert plan.skipped_sources["python_org_rss"] == "not_python_query"


def test_india_experienced_python_routing_includes_hirist_and_python_rss() -> None:
    plan = select_sources(
        query="senior python backend developer",
        location="Hyderabad, India",
        skills=["python", "fastapi"],
        adzuna_configured=False,
    )
    assert plan.routing_reason == "india_experienced"
    assert plan.selected_sources[0] == "hirist"
    assert "hasjob" in plan.selected_sources
    assert "python_org_rss" in plan.selected_sources
    assert plan.skipped_sources["adzuna"] == "credentials_not_configured"


def test_international_remote_routing_puts_india_portals_in_fallback() -> None:
    plan = select_sources(
        query="backend engineer",
        location="Remote",
        remote_only=True,
    )
    assert plan.routing_reason == "international_or_remote"
    assert "remotive" in plan.selected_sources
    assert "hasjob" in plan.fallback_sources
    assert "freshersworld" in plan.fallback_sources


def test_explicit_sources_override_is_preserved() -> None:
    plan = select_sources(
        query="java developer",
        location="India",
        explicit_sources=["remotive", "hasjob"],
    )
    assert plan.routing_reason == "explicit_sources_override"
    assert plan.selected_sources == ["remotive", "hasjob"]


def test_backoff_skips_unavailable_source_and_ats_board_prioritization() -> None:
    future = (now_utc() + timedelta(minutes=10)).isoformat()
    boards = [
        {
            "provider": "greenhouse",
            "board_token": "usco",
            "categories": ["global_remote"],
            "india_jobs_count": 0,
            "intern_jobs_count": 0,
            "suspended": False,
        },
        {
            "provider": "greenhouse",
            "board_token": "indiaco",
            "categories": ["india_product", "internship_friendly"],
            "india_jobs_count": 15,
            "intern_jobs_count": 3,
            "suspended": False,
        },
        {
            "provider": "greenhouse",
            "board_token": "deadco",
            "categories": ["india_product"],
            "india_jobs_count": 5,
            "intern_jobs_count": 0,
            "suspended": True,
        },
    ]
    plan = select_sources(
        query="software intern",
        location="India",
        sync_states={"freshersworld": {"backoff_until": future}},
        ats_boards=boards,
        max_ats_boards=1,
    )
    assert "freshersworld" not in plan.selected_sources
    assert "freshersworld" in plan.skipped_sources
    assert len(plan.selected_ats_boards) == 1
    assert plan.selected_ats_boards[0]["board_token"] == "indiaco"
