"""Offline regression tests for Phase 6 Step 0 fixes."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from career_scout import server
from career_scout.adapters.ats_boards import ATSBoardsAdapter
from career_scout.adapters.base import RetryPolicy
from career_scout.models import JobPosting
from career_scout.store import save_job, save_seen_urls, search_jobs_fts


@pytest.mark.asyncio
async def test_only_new_excludes_dedup_cluster_when_duplicate_url_was_seen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    # Previously seen on Remotive
    save_seen_urls({"https://remotive.com/remote-jobs/acme-py-1"}, root=tmp_path)

    agg = JobPosting(
        source="remotive",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://remotive.com/remote-jobs/acme-py-1",
        locations=["Remote"],
        is_remote=True,
        posted_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    ats = JobPosting(
        source="greenhouse:acme",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://boards.greenhouse.io/acme/jobs/999",
        apply_url="https://boards.greenhouse.io/acme/jobs/999#app",
        locations=["Remote"],
        is_remote=True,
        posted_at=datetime(2026, 12, 18, tzinfo=UTC),
        description="Build Python APIs.",
    )

    class RemotiveFake:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return [agg]

    class ATSFake:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return [ats]

    class EmptyFake:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return []

    registry = {
        name: (
            RemotiveFake()
            if name == "remotive"
            else ATSFake()
            if name == "ats_boards"
            else EmptyFake()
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

    res = await server.search_jobs(
        query="python", include_web_search=False, only_new=True
    )
    assert res.duplicates_collapsed == 1
    assert res.total_found == 0


def test_fts5_punctuation_skill_postfilter(tmp_path: Path) -> None:
    cpp = JobPosting(
        source="remotive",
        title="Systems Engineer",
        company="Acme",
        url="https://jobs.example/cpp",
        description="Must know C++ and Linux.",
    )
    c_only = JobPosting(
        source="remotive",
        title="Embedded Engineer",
        company="Acme",
        url="https://jobs.example/c",
        description="Must know C and RTOS.",
    )
    dotnet = JobPosting(
        source="remotive",
        title="Platform Engineer",
        company="Acme",
        url="https://jobs.example/dotnet",
        description="Experience with .NET Core services.",
    )
    network_only = JobPosting(
        source="remotive",
        title="Network Engineer",
        company="Acme",
        url="https://jobs.example/net",
        description="Manage corporate network switches.",
    )
    for j in (cpp, c_only, dotnet, network_only):
        save_job(j, root=tmp_path)

    assert [j.canonical_url for j in search_jobs_fts("C++", root=tmp_path)] == [
        cpp.canonical_url
    ]
    assert [j.canonical_url for j in search_jobs_fts(".NET", root=tmp_path)] == [
        dotnet.canonical_url
    ]


def test_fts5_punctuation_postfilter_has_no_under_recall(tmp_path: Path) -> None:
    for i in range(10):
        save_job(
            JobPosting(
                source="remotive",
                title="C Embedded Systems",
                company="Acme",
                url=f"https://jobs.example/c-only/{i}",
                description="Pure C firmware.",
            ),
            root=tmp_path,
        )
    cpp = JobPosting(
        source="remotive",
        title="C++ Engine",
        company="Acme",
        url="https://jobs.example/cpp-target",
        description="Modern C++20.",
    )
    save_job(cpp, root=tmp_path)

    hits = search_jobs_fts("C++", root=tmp_path, limit=1, offset=0)
    assert [j.canonical_url for j in hits] == [cpp.canonical_url]


@pytest.mark.asyncio
async def test_ats_boards_handles_gzip_response_without_decoding_error(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "ats.json"
    cfg.write_text(
        json.dumps({"boards": [{"provider": "ashby", "token": "linear"}]}),
        encoding="utf-8",
    )
    body = gzip.compress(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "1",
                        "title": "Python Engineer",
                        "jobUrl": "https://jobs.ashbyhq.com/linear/1",
                        "applyUrl": "https://jobs.ashbyhq.com/linear/1/application",
                    }
                ]
            }
        ).encode("utf-8")
    )

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ATSBoardsAdapter(
            client=client, retry_policy=RetryPolicy(), config_path=cfg
        )
        jobs = await adapter.fetch("python")
    assert len(jobs) == 1
    assert jobs[0].title == "Python Engineer"
