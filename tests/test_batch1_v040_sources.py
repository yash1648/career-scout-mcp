"""Offline regression tests for v0.4.0 Batch 1 sources (Hasjob, Python.org RSS, Rippling, Breezy)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from career_scout.adapters.ats_boards import (
    ATSBoardConfig,
    ATSBoardsAdapter,
    build_board_url,
    parse_breezy_jobs,
    parse_rippling_jobs,
)
from career_scout.adapters.base import ClientConfig, PortalFetchError, RetryPolicy
from career_scout.adapters.hasjob import HasjobAdapter, parse_hasjob_payload
from career_scout.adapters.python_org_rss import (
    PythonOrgRssAdapter,
    parse_python_rss_items,
)

HASJOB_FIXTURE: dict[str, Any] = {
    "grouped": [
        {
            "posts": [
                {
                    "company_name": "Acme India",
                    "date": "2026-12-14T10:43:18.730521+00:00",
                    "headline": "Software Engineer Internship",
                    "location": "Bengaluru",
                    "url": "/acme.in/intern1",
                },
                {
                    "company_name": "RemoteCo",
                    "date": "2026-12-15T08:00:00+00:00",
                    "headline": "Python Backend Developer",
                    "location": "Remote, India",
                    "url": "/remoteco/py1",
                },
            ]
        }
    ],
    "posts": [
        {
            "company_name": "Acme India",
            "date": "2026-12-14T10:43:18.730521+00:00",
            "headline": "Software Engineer Internship",
            "location": "Bengaluru",
            "url": "/acme.in/intern1",
        }
    ],
}

PYTHON_RSS_FIXTURE = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Python.org Jobs Feed</title>
    <link>https://www.python.org/jobs/</link>
    <item>
      <title>Junior Python Developer, BetaLabs</title>
      <link>https://www.python.org/jobs/9001/</link>
      <pubDate>Sun, 20 Dec 2026 04:15:01 +0000</pubDate>
      <description>Remote, India\n&lt;p&gt;Build FastAPI and SQLite services.&lt;/p&gt;</description>
    </item>
    <item>
      <title>Senior Java Architect, OtherCo</title>
      <link>https://www.python.org/jobs/9002/</link>
      <pubDate>Sat, 19 Dec 2026 04:15:01 +0000</pubDate>
      <description>Austin, TX\n&lt;p&gt;Enterprise backend.&lt;/p&gt;</description>
    </item>
  </channel>
</rss>"""


def test_parse_hasjob_payload_dedups_and_marks_internship() -> None:
    jobs = parse_hasjob_payload(HASJOB_FIXTURE)
    assert len(jobs) == 2
    assert jobs[0].source == "hasjob"
    assert jobs[0].url == "https://hasjob.co/acme.in/intern1"
    assert jobs[0].employment_types == ["Internship"]
    assert jobs[1].is_remote is True


@pytest.mark.parametrize(
    "bad_payload",
    [
        [],
        {"unexpected": 1},
        {"grouped": "not-a-list"},
    ],
)
def test_parse_hasjob_payload_rejects_bad_shape(bad_payload: Any) -> None:
    with pytest.raises(PortalFetchError):
        parse_hasjob_payload(bad_payload)


async def test_hasjob_adapter_fetch_filter_and_health() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=HASJOB_FIXTURE, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HasjobAdapter(
            client=client, retry_policy=RetryPolicy(ClientConfig(max_retries=0))
        )
        health = await adapter.health()
        assert health.status == "ok"
        assert health.posting_count == 2

        py_jobs = await adapter.fetch("python", {"location": "India"})
        assert len(py_jobs) == 1
        assert py_jobs[0].company == "RemoteCo"

        intern_jobs = await adapter.fetch("software intern", {"location": "Bengaluru"})
        assert len(intern_jobs) == 1
        assert intern_jobs[0].title == "Software Engineer Internship"


async def test_hasjob_adapter_handles_empty_and_invalid_json() -> None:
    responses = [
        httpx.Response(200, json={"grouped": [], "posts": []}),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(429, text="rate limited"),
    ]
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return httpx.Response(
            resp.status_code,
            content=resp.content,
            headers=resp.headers,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HasjobAdapter(
            client=client, retry_policy=RetryPolicy(ClientConfig(max_retries=0))
        )
        h_empty = await adapter.health()
        assert h_empty.status == "empty"
        h_bad = await adapter.health()
        assert h_bad.status == "error"
        h_429 = await adapter.health()
        assert h_429.status == "blocked"
        assert h_429.http_status == 429


def test_parse_python_rss_items_and_rejects_doctype() -> None:
    jobs = parse_python_rss_items(PYTHON_RSS_FIXTURE)
    assert len(jobs) == 2
    assert jobs[0].title == "Junior Python Developer"
    assert jobs[0].company == "BetaLabs"
    assert jobs[0].locations == ["Remote, India"]
    assert jobs[0].is_remote is True
    assert "FastAPI" in (jobs[0].description or "")

    xxe = (
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><rss><channel/></rss>'
    )
    with pytest.raises(PortalFetchError):
        parse_python_rss_items(xxe)


async def test_python_rss_adapter_fetch_and_health() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=PYTHON_RSS_FIXTURE,
            headers={"content-type": "application/rss+xml"},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = PythonOrgRssAdapter(
            client=client, retry_policy=RetryPolicy(ClientConfig(max_retries=0))
        )
        health = await adapter.health()
        assert health.status == "ok"
        assert health.posting_count == 2

        india_py = await adapter.fetch("python", {"location": "India"})
        assert len(india_py) == 1
        assert india_py[0].company == "BetaLabs"


def test_rippling_and_breezy_urls_and_parsers() -> None:
    assert (
        build_board_url("rippling", "acme-corp")
        == "https://api.rippling.com/platform/api/ats/v1/board/acme-corp/jobs"
    )
    assert build_board_url("breezy", "acme-corp") == "https://acme-corp.breezy.hr/json"

    rippling_board = ATSBoardConfig(provider="rippling", token="acme", company="Acme")
    rippling_jobs = parse_rippling_jobs(
        [
            {
                "uuid": "u1",
                "name": "Software Engineer Intern",
                "url": "https://ats.rippling.com/acme/jobs/u1",
                "workLocation": {"label": "Remote - India"},
                "department": {"label": "Engineering"},
            }
        ],
        rippling_board,
    )
    assert len(rippling_jobs) == 1
    assert rippling_jobs[0].source == "rippling:acme"
    assert rippling_jobs[0].is_remote is True
    assert rippling_jobs[0].tags == ["Engineering"]

    breezy_board = ATSBoardConfig(provider="breezy", token="breezyco")
    breezy_jobs = parse_breezy_jobs(
        [
            {
                "id": "b1",
                "name": "Backend Python Intern",
                "url": "https://breezyco.breezy.hr/p/b1-backend-python-intern",
                "published_date": "2026-12-15T10:00:00Z",
                "type": {"name": "Internship"},
                "location": {"name": "Bengaluru, IN", "is_remote": False},
                "department": "Engineering",
                "salary": "30000 INR / month",
                "company": {"name": "BreezyCo"},
            }
        ],
        breezy_board,
    )
    assert len(breezy_jobs) == 1
    assert breezy_jobs[0].source == "breezy:breezyco"
    assert breezy_jobs[0].company == "BreezyCo"
    assert breezy_jobs[0].employment_types == ["Internship"]
    assert breezy_jobs[0].salary_text == "30000 INR / month"

    with pytest.raises(PortalFetchError):
        parse_rippling_jobs({"not": "a list"}, rippling_board)
    with pytest.raises(PortalFetchError):
        parse_breezy_jobs({"not": "a list"}, breezy_board)


async def test_ats_boards_adapter_fetches_rippling_and_breezy(tmp_path) -> None:
    cfg = tmp_path / "boards.json"
    cfg.write_text(
        json.dumps(
            [
                {"provider": "rippling", "token": "ripco", "company": "RipCo"},
                {"provider": "breezy", "token": "breezyco", "company": "BreezyCo"},
            ]
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.rippling.com" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "uuid": "r1",
                        "name": "Python Developer",
                        "url": "https://ats.rippling.com/ripco/jobs/r1",
                        "workLocation": {"label": "Bengaluru, India"},
                    }
                ],
                request=request,
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": "b1",
                    "name": "Python Intern",
                    "url": "https://breezyco.breezy.hr/p/b1",
                    "location": {"name": "Remote", "is_remote": True},
                }
            ],
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ATSBoardsAdapter(
            client=client,
            retry_policy=RetryPolicy(ClientConfig(max_retries=0)),
            config_path=cfg,
        )
        jobs = await adapter.fetch("python")
        assert len(jobs) == 2
        assert {j.source for j in jobs} == {"rippling:ripco", "breezy:breezyco"}
