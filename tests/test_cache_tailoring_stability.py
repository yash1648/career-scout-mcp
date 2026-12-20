"""Offline regressions for cache, tailoring and MCP contract stabilization."""

import json
import os
import stat
from datetime import UTC, datetime

import pytest

from career_scout import server, store
from career_scout.models import JobPosting, ResumeProfile
from career_scout.resume import _read_cache, _write_cache
from career_scout.store import (
    ApplicationEntry,
    ApplicationStatus,
    load_application,
    load_profile,
    save_application,
    save_job,
    save_profile,
)


def _job(**kwargs):
    fields = {
        "source": "remotive",
        "title": "Platform Engineer",
        "company": "Example Labs",
        "url": "https://jobs.example/job/1",
        "description": "We build reliable systems.",
        "skill_hints": ["Python"],
        "posted_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    fields.update(kwargs)
    return JobPosting(**fields)


def _profile(**kwargs):
    fields = {
        "skills": ["Python", "Go"],
        "core_skills": ["Go"],
        "years_experience": 3.0,
        "content_sha256": "a" * 64,
    }
    fields.update(kwargs)
    return ResumeProfile(**fields)


# -- store ---------------------------------------------------------------------


def test_invalid_profile_key_is_a_miss_not_an_exception(tmp_path):
    assert load_profile("not-a-hash", root=tmp_path).status == "miss"
    assert store.delete_profile("not-a-hash", root=tmp_path) is False
    assert (
        store.load_job("remotive", "https://jobs.example/job/1", root=tmp_path).status
        == "miss"
    )


def test_bool_schema_version_is_rejected(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True)
    key = store._job_key("remotive", _job().url)
    path = jobs_dir / f"{key}.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": True,
                "kind": "job",
                "cached_at": "2026-01-01T00:00:00+00:00",
                "payload": _job().model_dump(mode="json"),
            }
        )
    )
    assert store.load_job("remotive", _job().url, root=tmp_path).status == "miss"


def test_stale_application_is_still_listed(tmp_path):
    entry = ApplicationEntry(
        canonical_url="https://jobs.example/job/1",
        source="remotive",
        title="Platform Engineer",
        company="Example Labs",
        status=ApplicationStatus.APPLIED,
    )
    save_application(entry, root=tmp_path, now=datetime(2020, 1, 1, tzinfo=UTC))
    listed = store.list_applications(
        root=tmp_path, now=datetime(2026, 1, 1, tzinfo=UTC)
    )
    assert [item.canonical_url for item in listed] == ["https://jobs.example/job/1"]


def test_application_lookup_canonicalizes_url(tmp_path):
    entry = ApplicationEntry(
        canonical_url="https://jobs.example/job/1",
        source="remotive",
        title="Platform Engineer",
    )
    save_application(entry, root=tmp_path)
    messy = "https://jobs.example/job/1?utm_source=newsletter#apply"
    assert load_application(messy, root=tmp_path).is_hit
    assert store.delete_application(messy, root=tmp_path) is True
    assert load_application(entry.canonical_url, root=tmp_path).status == "miss"


def test_application_entry_fields_are_declared_once_with_defaults():
    fields = ApplicationEntry.model_fields
    entry = ApplicationEntry(canonical_url="https://jobs.example/1", source="x")
    assert entry.title == "" and entry.company == ""
    # Duplicate declarations collapse in the class namespace; the effective
    # field set must contain exactly one title/company entry each.
    assert list(fields).count("title") == 1
    assert list(fields).count("company") == 1


def test_find_job_by_url_and_latest_profile(tmp_path):
    older = _profile(content_sha256="a" * 64)
    newer = _profile(content_sha256="b" * 64, skills=["Rust"])
    save_profile(older, root=tmp_path, now=datetime(2026, 1, 1, tzinfo=UTC))
    save_profile(newer, root=tmp_path, now=datetime(2026, 2, 1, tzinfo=UTC))
    save_job(_job(), root=tmp_path)
    assert store.find_job_by_url(_job().url, root=tmp_path) == _job()
    assert store.find_job_by_url("https://jobs.example/absent", root=tmp_path) is None
    latest = store.load_latest_profile(
        root=tmp_path, now=datetime(2026, 2, 2, tzinfo=UTC)
    )
    assert latest.value == newer


# -- resume cache ---------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "null",
        "[]",
        "42",
        '{"profile": null}',
        '{"profile": {}, "markdown_chars": null}',
    ],
)
def test_malformed_resume_cache_is_a_miss(tmp_path, payload):
    path = tmp_path / "resume-x.json"
    path.write_text(payload)
    assert _read_cache(path) is None


def test_resume_cache_write_is_atomic_and_private(tmp_path):
    path = tmp_path / "resume-x.json"
    _write_cache(path, _profile(), 123)
    assert _read_cache(path) == (_profile(), 123)
    assert not list(tmp_path.glob("*.tmp"))
    if os.name == "posix":
        assert (
            stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
            or stat.S_IMODE(path.stat().st_mode) == 0o600
        )


def test_resume_cache_write_does_not_follow_fixed_tmp_symlink(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    path = tmp_path / "resume-x.json"
    (tmp_path / "resume-x.tmp").symlink_to(victim)
    _write_cache(path, _profile(), 7)
    assert victim.read_text() == "keep me"
    assert _read_cache(path) == (_profile(), 7)


# -- server tools ---------------------------------------------------------------


async def test_get_job_details_uses_server_cache_root(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    save_job(_job(description="x" * 500), root=tmp_path)
    found = await server.get_job_details(_job().canonical_url)
    assert found == _job(description="x" * 500)


async def test_tailor_uses_normalized_matching_not_substrings(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    save_profile(_profile(), root=tmp_path)
    # Description contains "Go" only inside "Google"/"going"; hints carry the real signal.
    google_job = _job(description="Google-scale going places", skill_hints=[])
    save_job(google_job, root=tmp_path)
    report = await server.tailor_resume_for_job(google_job.canonical_url)
    assert report.success, report.error
    assert report.matched_must_have == []
    assert report.missing_must_have == ["Go"]

    golang_job = _job(
        url="https://jobs.example/job/2",
        description="Build services",
        skill_hints=["Golang"],
    )
    save_job(golang_job, root=tmp_path)
    report2 = await server.tailor_resume_for_job(golang_job.canonical_url)
    assert report2.success, report2.error
    assert report2.matched_must_have == ["Go"]


async def test_tailor_without_cached_job_is_structured_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    report = await server.tailor_resume_for_job("https://jobs.example/absent")
    assert report.success is False
    assert report.error and "not found" in report.error.lower()


async def test_track_application_invalid_status_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    result = await server.track_application(
        canonical_url="https://jobs.example/job/1",
        title="Platform Engineer",
        status="  Banana ",
    )
    assert result["success"] is False
    assert "status" in result["error"].lower()
    assert store.list_applications(root=tmp_path) == []

    ok = await server.track_application(
        canonical_url="https://jobs.example/job/1",
        title="Platform Engineer",
        status=" Applied ",
    )
    assert ok["success"] is True
    assert ok["entry"]["status"] == "applied"


async def test_get_application_status_invalid_status_is_structured(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    result = await server.get_application_status(status="banana")
    assert result["success"] is False
    assert "status" in result["error"].lower()


async def test_seen_urls_write_does_not_follow_symlink(monkeypatch, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    path = tmp_path / "seen_urls.json"
    path.symlink_to(victim)
    server._save_seen_urls({"https://jobs.example/1"}, tmp_path)
    assert victim.read_text() == "keep me"
    assert "https://jobs.example/1" in server._load_seen_urls(tmp_path)


async def test_tool_annotations_match_write_behavior():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert len(tools) == 33
    for name in (
        "parse_resume_tool",
        "search_jobs",
        "find_jobs_for_resume",
        "verify_jobs_tool",
    ):
        assert tools[name].annotations.read_only_hint is False, name
    assert tools["rank_jobs_tool"].annotations.read_only_hint is True
    assert tools["track_application"].annotations.read_only_hint is False
    for read_only in (
        "analyze_application_fit",
        "diagnose_and_plan_resume",
        "prepare_interview_kit",
        "summarize_application_outcomes",
    ):
        assert tools[read_only].annotations.read_only_hint is True, read_only
    for mutating in ("manage_resume_versions", "prepare_application_documents"):
        assert tools[mutating].annotations.read_only_hint is False, mutating
