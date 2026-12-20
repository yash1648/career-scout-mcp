"""Offline stdio MCP lifecycle smoke test and Phase 8 security/perf regressions."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from career_scout import server
from career_scout.adapters.base import create_http_client
from career_scout.models import JobPosting, ResumeProfile
from career_scout.store import close_store_connections, save_job, save_profile
from career_scout.verify import VerificationError, validate_public_http_url


@pytest.mark.asyncio
async def test_real_stdio_mcp_lifecycle_and_roundtrip(tmp_path: Path) -> None:
    """Spawn career_scout over real stdio in isolated temp env and verify clean exit."""
    resume_md = tmp_path / "synthetic_resume.md"
    resume_md.write_text(
        "# Alex Dev\n\n## Summary\nBackend Engineer with 3 years experience.\n\n"
        "## Skills\nPython, FastAPI, PostgreSQL, Docker\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "stdio_test.db"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / ".cache"),
        "CAREER_SCOUT_DB_PATH": str(db_path),
        "CAREER_SCOUT_DISABLE_BROWSER": "1",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "career_scout"],
        env=env,
    )

    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        init_res = await session.initialize()
        assert init_res.server_info.name == "career-scout"

        tools_res = await session.list_tools()
        assert len(tools_res.tools) == 33
        for t in tools_res.tools:
            props = (t.input_schema or {}).get("properties", {})
            assert "ctx" not in props
            assert t.annotations is not None

        res_list = await session.list_resources()
        assert len(res_list.resources) == 3
        prompts_res = await session.list_prompts()
        assert len(prompts_res.prompts) == 4
        assert {
            "discover_and_shortlist",
            "application_followup_check",
            "skill_gap_review",
        } <= {p.name for p in prompts_res.prompts}

        # Safe offline round-trip
        parsed = await session.call_tool(
            "parse_resume_tool",
            {"resume_path": str(resume_md), "profile_name": "stdio-prof"},
        )
        assert not parsed.is_error

        tracked = await session.call_tool(
            "track_application",
            {
                "canonical_url": "https://jobs.example/stdio-1",
                "title": "Python Engineer",
                "source": "remotive",
                "company": "Acme",
                "status": "applied",
                "follow_up_at": "2026-12-01",
                "profile_name": "stdio-prof",
            },
        )
        assert not tracked.is_error

        semantic = await session.call_tool("search_semantic_jobs", {"query": "python"})
        assert not semantic.is_error
        assert semantic.structured_content["used_mode"] == "lexical"
        assert semantic.structured_content["fallback"]["code"] == "disabled"
        status = await session.call_tool(
            "get_semantic_status", {"component": "backend"}
        )
        assert status.structured_content["model_available"] is False

        fups = await session.call_tool("get_follow_ups", {})
        assert not fups.is_error

        outcomes = await session.call_tool("analyze_application_outcomes", {})
        assert not outcomes.is_error

        app_res = await session.read_resource("career://applications")
        app_data = json.loads(app_res.contents[0].text)
        assert app_data["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://127.1/",
        "http://[::ffff:169.254.169.254]/",
        "http://0.0.0.0/",
    ],
)
async def test_ssrf_blocks_non_canonical_ip_literals(bad_url: str) -> None:
    with pytest.raises(VerificationError) as exc_info:
        await validate_public_http_url(bad_url)
    assert exc_info.value.kind == "ssrf_blocked"


@pytest.mark.asyncio
async def test_http_client_ignores_proxy_env_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    async with create_http_client() as client:
        assert client._trust_env is False


@pytest.mark.asyncio
async def test_bundle_url_cap_perms_and_track_application_bounds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    try:
        too_many = await server.generate_application_bundle(
            canonical_urls=[f"https://jobs.example/{i}" for i in range(51)]
        )
        assert too_many["success"] is False
        assert "max 50" in too_many["error"]

        save_profile(
            ResumeProfile(
                skills=["Python"],
                core_skills=["Python"],
                years_experience=2.0,
                content_sha256="f" * 64,
            ),
            root=tmp_path,
        )
        job = JobPosting(
            source="remotive",
            title="Python Engineer",
            company="=1+1",
            url="https://jobs.example/bundle-1",
            posted_at=datetime(2026, 12, 18, tzinfo=UTC),
        )
        save_job(job, root=tmp_path)
        ok = await server.generate_application_bundle(
            canonical_urls=[job.canonical_url]
        )
        assert ok["success"] is True
        assert stat.S_IMODE(Path(ok["zip_path"]).stat().st_mode) == 0o600

        # track_application bounds title, company, notes
        res = await server.track_application(
            canonical_url="https://jobs.example/bounded",
            title="T" * 500,
            company="C" * 500,
            notes="N" * 3000,
        )
        assert res["success"] is True
        assert len(res["entry"]["title"]) == 300
        assert len(res["entry"]["company"]) == 300
        assert len(res["entry"]["notes"]) == 2000
    finally:
        close_store_connections()


@pytest.mark.asyncio
async def test_repeated_lifespan_cycles_leave_no_leaked_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    for _ in range(3):
        async with server.app_lifespan(server.mcp) as ctx:
            ctx.ensure_adapters()
            assert ctx.http_client is not None
        assert ctx.http_client is None
        assert ctx.verification_client is None
        assert ctx.scrapling_pool is None
        assert ctx.adapter_instances == {}
