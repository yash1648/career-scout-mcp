"""Regression tests for AppContext DI, MCP tool annotations, and post-verify re-scoring."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from career_scout import server
from career_scout.models import (
    JobPosting,
    ResumeParseResult,
    ResumeProfile,
    VerificationReport,
    VerificationResult,
)


@pytest.mark.asyncio
async def test_mcp_list_tools_annotations_and_no_ctx_in_schema() -> None:
    tools = await server.mcp.list_tools()
    assert len(tools) == 16
    for tool in tools:
        props = (tool.input_schema or {}).get("properties", {})
        assert "ctx" not in props, f"{tool.name} leaked ctx into inputSchema"
        ann = tool.annotations
        assert ann is not None, f"{tool.name} missing annotations"
        assert isinstance(ann.read_only_hint, bool)
        assert isinstance(ann.destructive_hint, bool)
        assert isinstance(ann.idempotent_hint, bool)
        assert isinstance(ann.open_world_hint, bool)


@pytest.mark.asyncio
async def test_two_lifespans_have_isolated_app_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dir_a = tmp_path / "cache_a"
    dir_b = tmp_path / "cache_b"

    monkeypatch.setenv("XDG_CACHE_HOME", str(dir_a))
    async with server.app_lifespan(server.mcp) as ctx_a:
        assert ctx_a.cache_root == dir_a / "career-scout"
        assert ctx_a.scrapling_pool is None
        assert ctx_a.adapter_instances == {}

    monkeypatch.setenv("XDG_CACHE_HOME", str(dir_b))
    async with server.app_lifespan(server.mcp) as ctx_b:
        assert ctx_b.cache_root == dir_b / "career-scout"
        assert ctx_b is not ctx_a
        assert ctx_b.adapter_instances == {}


@pytest.mark.asyncio
async def test_find_jobs_for_resume_rescores_with_verified_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    fixed_now = datetime(2026, 12, 19, tzinfo=UTC)
    monkeypatch.setattr(server, "now_utc", lambda: fixed_now)

    profile = ResumeProfile(
        skills=["Python", "FastAPI", "PostgreSQL"],
        core_skills=["Python", "FastAPI"],
        years_experience=3.0,
        seniority_band="mid",
        locations=["Remote"],
        remote_preference="remote",
        content_sha256="c" * 64,
    )
    monkeypatch.setattr(
        server,
        "parse_resume",
        lambda *_a, **_kw: ResumeParseResult(
            success=True, resume_path="dummy.md", profile=profile
        ),
    )

    # Search-time candidate lacks description & skill hints
    search_job = JobPosting(
        source="remotive",
        title="Backend Engineer",
        company="Acme",
        url="https://jobs.example/backend-1",
        posted_at=fixed_now,
    )

    class FakeAdapter:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return [search_job]

        async def health(self):
            raise NotImplementedError

    registry = {
        name: (
            FakeAdapter()
            if name == "remotive"
            else AsyncMock(fetch=AsyncMock(return_value=[]))
        )
        for name in (*server.CORE_SOURCES, "exa", *server.OPTIONAL_SEARCH_SOURCES)
    }
    monkeypatch.setattr(
        server,
        "_create_app_context",
        lambda: server.AppContext(
            cache_root=tmp_path, adapters_factory=lambda: registry
        ),
    )

    # Verification enriches the job with full description & skill_hints
    enriched_job = search_job.model_copy(
        update={
            "description": "Looking for 2-4 years experience in Python, FastAPI, PostgreSQL.",
            "skill_hints": ["Python", "FastAPI", "PostgreSQL"],
            "apply_url": "https://jobs.example/apply/1",
        }
    )

    async def fake_verify_jobs(jobs, **_kwargs):
        return VerificationReport(
            results=[
                VerificationResult(
                    url=j.url,
                    is_live=True,
                    matched_tokens=["Backend", "Engineer"],
                    http_status=200,
                    outcome="live",
                    job=enriched_job,
                )
                for j in jobs
            ]
        )

    monkeypatch.setattr(server, "verify_jobs", fake_verify_jobs)

    result = await server.find_jobs_for_resume(
        resume_path="dummy.md",
        query="backend",
        min_score=0.0,
        limit=5,
        include_web_search=False,
    )

    assert result.success is True
    assert len(result.ranking.ranked) == 1
    ranked = result.ranking.ranked[0]
    # Score increased because post-verify re-scoring used enriched description/skill_hints
    assert "Python" in ranked.fit.matched_skills
    assert "FastAPI" in ranked.fit.matched_skills
    assert ranked.job.apply_url == "https://jobs.example/apply/1"
    assert any("post-verification" in note.lower() for note in result.notes)
