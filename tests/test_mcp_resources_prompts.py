"""Offline MCP SDK tests for read-only resources and workflow prompts."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout import server
from career_scout.models import JobPosting
from career_scout.store import (
    ApplicationEntry,
    ApplicationStatus,
    _job_key,
    save_application,
    save_job,
)


@pytest.mark.asyncio
async def test_mcp_resources_and_templates_through_lifespan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    monkeypatch.setenv(
        "CAREER_SCOUT_ATS_BOARDS_PATH", str(tmp_path / "missing_ats.json")
    )

    job = JobPosting(
        source="remotive",
        title="Backend Engineer",
        company="Acme",
        url="https://jobs.example/1",
        description="Python\x00 " + ("a" * 5000),
        posted_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    save_job(job, root=tmp_path)
    job_key = _job_key(job.source, job.url)

    save_application(
        ApplicationEntry(
            canonical_url=job.canonical_url,
            source="remotive",
            title="Backend Engineer",
            company="Acme",
            status=ApplicationStatus.APPLIED,
            notes="applied",
        ),
        root=tmp_path,
    )

    resources = await server.mcp.list_resources()
    templates = await server.mcp.list_resource_templates()
    assert {str(r.uri) for r in resources} == {
        "career://sources",
        "career://applications",
        "career://profiles",
    }
    assert {t.uri_template for t in templates} == {"career://jobs/{job_id}"}

    sources_res = await server.mcp.read_resource("career://sources")
    sources_data = json.loads(sources_res[0].content)
    assert "ats_boards" in sources_data["core_sources"]
    assert sources_data["ats_boards_status"] == "unconfigured"

    apps_res = await server.mcp.read_resource("career://applications")
    apps_data = json.loads(apps_res[0].content)
    assert apps_data["total"] == 1
    assert apps_data["counts_by_status"]["applied"] == 1

    job_res = await asyncio.wait_for(
        server.mcp.read_resource(f"career://jobs/{job_key}"), 5
    )
    job_data = json.loads(job_res[0].content)
    assert "\x00" not in job_data["description"]
    assert len(job_data["description"]) <= 4096

    with pytest.raises(Exception, match="Error creating resource|Job not found"):
        await asyncio.wait_for(
            server.mcp.read_resource("career://jobs/not-a-valid-id"), 5
        )
    with pytest.raises(Exception, match="Error creating resource|Job not found"):
        await asyncio.wait_for(server.mcp.read_resource(f"career://jobs/{'f' * 64}"), 5)


@pytest.mark.asyncio
async def test_mcp_prompts_and_tools_unchanged() -> None:
    prompts = await server.mcp.list_prompts()
    prompt_names = {p.name for p in prompts}
    assert {
        "discover_and_shortlist",
        "application_followup_check",
        "skill_gap_review",
    } <= prompt_names
    assert "application_writing_review" in prompt_names
    p1 = await asyncio.wait_for(
        server.mcp.get_prompt(
            "discover_and_shortlist",
            {"resume_path": "resume.md", "query": "python", "location": "remote"},
        ),
        5,
    )
    assert "find_jobs_for_resume" in p1.messages[0].content.text
    p2 = await asyncio.wait_for(
        server.mcp.get_prompt("application_followup_check", {}), 5
    )
    assert "get_follow_ups" in p2.messages[0].content.text

    tools = await server.mcp.list_tools()
    assert len(tools) == 33
    for t in tools:
        assert "ctx" not in ((t.input_schema or {}).get("properties") or {})
