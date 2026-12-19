"""Offline tests for Greenhouse, Lever, and Ashby ATS boards adapter."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from career_scout.adapters.ats_boards import (
    ATSBoardsAdapter,
    build_board_url,
    load_ats_boards,
    validate_board_token,
)
from career_scout.adapters.base import PortalFetchError, RetryPolicy
from career_scout.models import has_distinct_apply_url


@pytest.mark.parametrize(
    "bad_token",
    ["", "../secret", "acme/jobs", "acme?x=1", "acme#frag", "a..b", "bad token"],
)
def test_validate_board_token_rejects_unsafe_inputs(bad_token: str) -> None:
    with pytest.raises(ValueError, match="Invalid ATS board token"):
        validate_board_token(bad_token)


def test_build_board_url_uses_fixed_provider_templates() -> None:
    assert (
        build_board_url("greenhouse", "acme")
        == "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    )
    assert (
        build_board_url("lever", "example-co")
        == "https://api.lever.co/v0/postings/example-co?mode=json"
    )
    assert (
        build_board_url("ashby", "startup.io")
        == "https://api.ashbyhq.com/posting-api/job-board/startup.io"
    )


@pytest.mark.asyncio
async def test_unconfigured_ats_boards_is_idle_and_hits_no_network(
    tmp_path: Path,
) -> None:
    def fail_if_called(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not make network calls when unconfigured")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fail_if_called)
    ) as client:
        adapter = ATSBoardsAdapter(
            client=client, config_path=tmp_path / "missing_ats.json"
        )
        assert await adapter.fetch("python") == []
        health = await adapter.health()
        assert health.status == "empty"
        assert "No ATS boards configured" in health.reason


def test_malformed_or_invalid_ats_config_raises_portal_fetch_error(
    tmp_path: Path,
) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(PortalFetchError):
        load_ats_boards(bad_json)

    bad_token = tmp_path / "bad_token.json"
    bad_token.write_text(
        json.dumps({"boards": [{"provider": "greenhouse", "token": "../etc/passwd"}]}),
        encoding="utf-8",
    )
    with pytest.raises(PortalFetchError, match="Invalid ATS board token"):
        load_ats_boards(bad_token)


@pytest.mark.asyncio
async def test_ats_boards_fetches_all_three_providers_and_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "ats_boards.json"
    cfg.write_text(
        json.dumps(
            {
                "boards": [
                    {"provider": "greenhouse", "token": "acme", "company": "Acme Corp"},
                    {"provider": "lever", "token": "beta", "company": "Beta Inc"},
                    {"provider": "ashby", "token": "gamma", "company": "Gamma AI"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CAREER_SCOUT_ATS_BOARDS_PATH", str(cfg))

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "boards-api.greenhouse.io" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 101,
                            "title": "Senior Python Engineer",
                            "absolute_url": "https://boards.greenhouse.io/acme/jobs/101",
                            "location": {"name": "Remote - India"},
                            "updated_at": "2026-12-18T10:00:00Z",
                            "content": "<p>Build &amp; scale <b>Python</b> APIs.</p>",
                        }
                    ]
                },
            )
        if "api.lever.co" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "lev-1",
                        "text": "Python Platform Engineer",
                        "hostedUrl": "https://jobs.lever.co/beta/lev-1",
                        "applyUrl": "https://jobs.lever.co/beta/lev-1/apply",
                        "createdAt": 1766052000000,
                        "workplaceType": "remote",
                        "categories": {"location": "Bengaluru, India"},
                        "descriptionPlain": "Python and FastAPI backend services.",
                    }
                ],
            )
        if "api.ashbyhq.com" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": "ash-1",
                            "title": "Product Designer",
                            "jobUrl": "https://jobs.ashbyhq.com/gamma/ash-1",
                            "applyUrl": "https://jobs.ashbyhq.com/gamma/ash-1/application",
                            "publishedAt": "2026-12-17T09:00:00Z",
                            "location": "San Francisco",
                            "isRemote": False,
                            "descriptionPlain": "Figma design systems.",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ATSBoardsAdapter(client=client, retry_policy=RetryPolicy())
        jobs = await adapter.fetch("python", {"location": "india"})

    assert len(jobs) == 2
    by_source = {j.source: j for j in jobs}
    assert "greenhouse:acme" in by_source
    assert "lever:beta" in by_source
    assert "ashby:gamma" not in by_source
    assert by_source["greenhouse:acme"].description == "Build & scale Python APIs."
    assert by_source["greenhouse:acme"].is_remote is True
    assert has_distinct_apply_url(by_source["lever:beta"]) is True


@pytest.mark.asyncio
async def test_single_board_404_preserves_healthy_boards_as_partial(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "ats.json"
    cfg.write_text(
        json.dumps(
            {
                "boards": [
                    {"provider": "greenhouse", "token": "goodboard"},
                    {"provider": "lever", "token": "missingboard"},
                ]
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "goodboard" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 1,
                            "title": "Python Backend",
                            "absolute_url": "https://boards.greenhouse.io/goodboard/jobs/1",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ATSBoardsAdapter(
            client=client, retry_policy=RetryPolicy(), config_path=cfg
        )
        with pytest.raises(PortalFetchError) as exc_info:
            await adapter.fetch("python")
        assert exc_info.value.status == "partial"
        assert len(exc_info.value.jobs) == 1
