"""v0.8.0 MCP and CLI integration without breaking v0.7.0 interfaces."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from career_scout.cli import main as cli_main
from career_scout.server import mcp

LEGACY_TOOLS = [
    "find_jobs_for_resume",
    "parse_resume_tool",
    "search_jobs",
    "rank_jobs_tool",
    "verify_jobs_tool",
    "get_job_details",
    "tailor_resume_for_job",
    "source_health",
    "track_application",
    "get_follow_ups",
    "get_application_status",
    "analyze_application_outcomes",
    "export_applications",
    "generate_application_bundle",
    "analyze_skill_gaps",
    "manage_ats_boards",
    "manage_saved_searches",
    "manage_notifications",
    "run_monitoring_check",
    "get_market_intelligence",
    "get_career_insights",
    "get_company_intelligence",
    "manage_market_snapshots",
    "search_semantic_jobs",
    "find_similar_jobs",
    "get_semantic_status",
    "build_semantic_index",
]
NEW_TOOLS = [
    "manage_resume_versions",
    "analyze_application_fit",
    "diagnose_and_plan_resume",
    "prepare_application_documents",
    "prepare_interview_kit",
    "summarize_application_outcomes",
]


def _tools():
    return {tool.name: tool for tool in asyncio.run(mcp.list_tools())}


def test_all_legacy_tools_are_preserved_and_six_added() -> None:
    tools = _tools()
    assert len(tools) == 33
    assert set(LEGACY_TOOLS) <= set(tools)
    assert set(NEW_TOOLS) <= set(tools)


def test_new_tool_annotations_are_explicit() -> None:
    tools = _tools()
    for name in (
        "analyze_application_fit",
        "diagnose_and_plan_resume",
        "prepare_interview_kit",
        "summarize_application_outcomes",
    ):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.open_world_hint is False
    manage = tools["manage_resume_versions"].annotations
    assert manage.read_only_hint is False
    assert manage.destructive_hint is True
    documents = tools["prepare_application_documents"].annotations
    assert documents.read_only_hint is False


def test_legacy_schemas_still_expose_inputs() -> None:
    tools = _tools()
    for name in ("search_jobs", "parse_resume_tool", "analyze_application_outcomes"):
        schema = tools[name].input_schema
        assert schema["type"] == "object"
        assert "properties" in schema


JD = """\
Senior Backend Engineer
Requirements:
- 3+ years of experience with Python
- FastAPI or Django required
- PostgreSQL required
"""


@pytest.fixture
def cache_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return tmp_path


def test_cli_resume_and_apply_round_trip(
    cache_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resume = cache_home / "resume.md"
    resume.write_text(
        "# Alex\n\n## Skills\nPython, FastAPI, PostgreSQL\n\n"
        "## Experience\nEngineer at X (Jan 2021 - Present)\n",
        encoding="utf-8",
    )
    jd = cache_home / "jd.txt"
    jd.write_text(JD, encoding="utf-8")

    assert cli_main(["resume", "import", str(resume), "--activate"]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["success"] and imported["duplicate"] is False

    assert cli_main(["resume", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 1

    assert cli_main(["resume", "inspect"]) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["success"]

    assert cli_main(["apply", "fit", "--job-file", str(jd)]) == 0
    fit = json.loads(capsys.readouterr().out)
    assert fit["success"]
    assert fit["readiness"]["priority"] in {"high", "medium", "low", "blocked"}

    out = cache_home / "bundle"
    assert (
        cli_main(["apply", "bundle", "--job-file", str(jd), "--output", str(out)]) == 0
    )
    bundled = json.loads(capsys.readouterr().out)
    assert bundled["bundle"]["files"]
    assert (out / "README.md").exists()

    assert cli_main(["apply", "outcomes"]) == 0
    outcomes = json.loads(capsys.readouterr().out)
    assert outcomes["success"]


def test_cli_rejects_unknown_resume(
    cache_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["resume", "select", "999"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert payload["error"]["code"] == "RESUME_NOT_FOUND"
