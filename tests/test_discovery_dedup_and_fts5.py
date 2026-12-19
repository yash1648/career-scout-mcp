"""Offline tests for cross-portal deduplication, incremental search, and FTS5 cache query."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout import server
from career_scout.dedup import deduplicate_jobs
from career_scout.models import JobPosting
from career_scout.store import load_job, save_job, search_jobs_fts


def test_dedup_exact_canonical_and_host_case() -> None:
    j1 = JobPosting(
        source="remoteok",
        title="Backend Engineer",
        company="Zoom",
        url="https://remoteok.com/remote-jobs/101?utm_source=x",
    )
    j2 = JobPosting(
        source="remoteok",
        title="Backend Engineer",
        company="Zoom",
        url="https://remoteOK.com/remote-jobs/101",
        posted_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    unique, collapsed = deduplicate_jobs([j1, j2])
    assert collapsed == 1
    assert len(unique) == 1
    assert unique[0].posted_at is not None


def test_dedup_cross_portal_prefers_direct_ats_and_records_alternates() -> None:
    agg = JobPosting(
        source="remotive",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://remotive.com/remote-jobs/acme-python-1",
        locations=["Remote"],
        is_remote=True,
    )
    ats = JobPosting(
        source="greenhouse:acme",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://boards.greenhouse.io/acme/jobs/999",
        apply_url="https://boards.greenhouse.io/acme/jobs/999#app",
        locations=["Remote - Global"],
        is_remote=True,
        posted_at=datetime(2026, 12, 18, tzinfo=UTC),
        description="Build Python APIs.",
    )
    unique, collapsed = deduplicate_jobs([agg, ats])
    assert collapsed == 1
    assert len(unique) == 1
    winner = unique[0]
    assert winner.source == "greenhouse:acme"
    assert winner.alternate_sources == ["remotive"]
    assert winner.duplicate_urls == ["https://remotive.com/remote-jobs/acme-python-1"]


def test_dedup_does_not_merge_distinct_cities_or_vague_titles() -> None:
    pune = JobPosting(
        source="hirist",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://hirist.com/j/1",
        locations=["Pune"],
    )
    blr = JobPosting(
        source="naukri",
        title="Senior Python Engineer",
        company="Acme Corp",
        url="https://naukri.com/j/2",
        locations=["Bengaluru"],
    )
    vague1 = JobPosting(
        source="remotive",
        title="Engineer",
        company="Acme Corp",
        url="https://remotive.com/j/3",
        locations=["Remote"],
    )
    vague2 = JobPosting(
        source="arbeitnow",
        title="Engineer",
        company="Acme Corp",
        url="https://arbeitnow.com/j/4",
        locations=["Remote"],
    )
    unique, collapsed = deduplicate_jobs([pune, blr, vague1, vague2])
    assert collapsed == 0
    assert len(unique) == 4


def test_fts5_handles_special_punctuation_and_pagination(tmp_path: Path) -> None:
    for i in range(5):
        save_job(
            JobPosting(
                source="remotive",
                title=f"C++ & Node.js Backend Engineer {i}",
                company="Acme",
                url=f"https://jobs.example/cpp/{i}",
                description="High-throughput C++ and Node.js services.",
                posted_at=datetime(2026, 12, 18, tzinfo=UTC),
            ),
            root=tmp_path,
        )

    # Special punctuation / FTS5 operators must not raise OperationalError
    for q in ("C++ Node.js", "OR NOT AND", "foo* bar:baz", '--- """'):
        res = search_jobs_fts(q, root=tmp_path)
        assert isinstance(res, list)

    page1 = search_jobs_fts("C++", root=tmp_path, limit=2, offset=0)
    page2 = search_jobs_fts("C++", root=tmp_path, limit=2, offset=2)
    assert len(page1) == 2
    assert len(page2) == 2
    assert {j.canonical_url for j in page1}.isdisjoint({j.canonical_url for j in page2})


@pytest.mark.asyncio
async def test_search_jobs_only_new_local_only_and_output_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    long_desc = "Python FastAPI " + ("x" * 6000)

    class FakeAdapter:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return [
                JobPosting(
                    source="remotive",
                    title="Python FastAPI Engineer",
                    company="Acme",
                    url="https://jobs.example/py/1",
                    description=long_desc,
                    posted_at=datetime(2026, 12, 18, tzinfo=UTC),
                )
            ]

    class EmptyAdapter:
        async def fetch(self, _q: str, _f: dict | None = None) -> list[JobPosting]:
            return []

    registry = {
        name: (FakeAdapter() if name == "remotive" else EmptyAdapter())
        for name in (*server.CORE_SOURCES, "exa", *server.OPTIONAL_SEARCH_SOURCES)
    }
    monkeypatch.setattr(
        server,
        "_create_app_context",
        lambda: server.AppContext(
            cache_root=tmp_path, adapters_factory=lambda: registry
        ),
    )

    first = await server.search_jobs(
        query="python", include_web_search=False, only_new=True
    )
    assert first.total_found == 1
    assert len(first.jobs[0].description or "") <= 4096

    # Stored in SQLite with >4096 chars (up to 16 KiB) for richer ranking/FTS5
    stored = load_job("remotive", "https://jobs.example/py/1", root=tmp_path)
    assert stored.value is not None
    assert len(stored.value.description or "") > 4096

    # Second run with only_new=True filters out already-seen URL
    second = await server.search_jobs(
        query="python", include_web_search=False, only_new=True
    )
    assert second.total_found == 0

    # local_only=True queries SQLite FTS5 without hitting adapters
    local = await server.search_jobs(
        query="FastAPI", local_only=True, limit=1, offset=0
    )
    assert local.total_found == 1
    assert local.source_health[0].source == "sqlite_fts5"
