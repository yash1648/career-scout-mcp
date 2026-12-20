"""v1.0.0 stabilization regression tests across architecture, security, DB, and reliability."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from career_scout import resume, server
from career_scout.adapters.weworkremotely import parse_rss_items


@pytest.mark.asyncio
async def test_prepare_application_documents_enforces_bundle_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    monkeypatch.delenv("CAREER_SCOUT_BUNDLE_DIR", raising=False)

    fake_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(cache_root=cache_root)
        )
    )
    res = await server.prepare_application_documents(
        job_description="Python Engineer with SQLite experience",
        output_dir=str(outside_dir),
        ctx=fake_ctx,
    )
    assert res["success"] is False
    assert "allowed bundle root" in res["error"]

    symlink_dir = cache_root / "link_out"
    symlink_dir.symlink_to(outside_dir)
    res_sym = await server.prepare_application_documents(
        job_description="Python Engineer with SQLite experience",
        output_dir=str(symlink_dir),
        ctx=fake_ctx,
    )
    assert res_sym["success"] is False
    assert "symlink" in res_sym["error"].lower()


def test_markitdown_command_checks_env_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "markitdown"
    fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setenv("CAREER_SCOUT_MARKITDOWN_PATH", str(fake_bin))
    cmd = resume._markitdown_command(
        tmp_path / "resume.pdf", tmp_path / "empty_home", None
    )
    assert cmd == [str(fake_bin), str(tmp_path / "resume.pdf")]

    monkeypatch.delenv("CAREER_SCOUT_MARKITDOWN_PATH", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    cmd_which = resume._markitdown_command(
        tmp_path / "resume.pdf", tmp_path / "empty_home", None
    )
    assert cmd_which == [str(fake_bin), str(tmp_path / "resume.pdf")]


def test_weworkremotely_rejects_xxe_doctype() -> None:
    xxe = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        "<rss><channel><item><title>A: B</title>"
        "<link>https://example.com</link></item></channel></rss>"
    )
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_rss_items(xxe)


def test_ambiguous_tech_names_and_hard_eligibility_exclusions() -> None:
    from career_scout.models import JobPosting, ResumeProfile, now_utc
    from career_scout.rank import score_job
    from career_scout.skills import extract_skills_from_text

    js_skills = extract_skills_from_text(
        "Senior JavaScript developer at Google working with CSS and C#."
    )
    assert "java" not in js_skills
    assert "go" not in js_skills
    assert "c" not in js_skills
    assert "c++" not in js_skills
    assert "javascript" in js_skills
    assert "c#" in js_skills

    fresher = ResumeProfile(
        skills=["python", "fastapi", "postgresql", "docker"],
        years_experience=0.0,
        locations=["Bengaluru, India"],
    )
    us_senior_job = JobPosting(
        source="remotive",
        title="Staff Python Engineer",
        company="Acme",
        location="United States only",
        url="https://example.com/jobs/us-senior",
        description=(
            "Requires 7+ years of Python FastAPI PostgreSQL Docker experience. "
            "Must be authorized to work in the US; US citizens only."
        ),
        remote=False,
    )
    fit = score_job(fresher, us_senior_job, now=now_utc())
    assert fit.eligibility == "incompatible"
    assert not fit.exp_band_ok


@pytest.mark.asyncio
async def test_scrapling_fails_closed_on_vulnerable_orjson(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.metadata

    from career_scout.adapters.base import PortalFetchError
    from career_scout.adapters.scrapling import NaukriScraplingAdapter

    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda pkg: "3.13.0" if pkg == "orjson" else "1.0.0",
    )
    adapter = NaukriScraplingAdapter()
    with pytest.raises(PortalFetchError) as exc_info:
        await adapter.fetch("python")
    assert exc_info.value.status == "unavailable"
    assert "PYSEC-2026-4403" in exc_info.value.reason

    health = await adapter.health()
    assert health.status == "unavailable"
    assert "PYSEC-2026-4403" in health.reason
