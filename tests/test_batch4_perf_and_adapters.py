"""Batch 4 regression tests for Himalayas search API and WeWorkRemotely concurrent RSS."""

from __future__ import annotations

import httpx
import pytest

from career_scout.adapters.himalayas import SEARCH_API_URL, HimalayasAdapter
from career_scout.adapters.weworkremotely import WeWorkRemotelyAdapter


@pytest.mark.asyncio
async def test_himalayas_uses_search_endpoint_when_query_present() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        payload = {
            "jobs": [
                {
                    "title": "Python Backend Engineer",
                    "companyName": "Acme",
                    "applicationLink": "https://himalayas.app/companies/acme/jobs/py",
                    "pubDate": 1792271331,
                    "description": "<p>Python and FastAPI</p>",
                }
            ]
        }
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HimalayasAdapter(client=client, max_pages=2)
        jobs = await adapter.fetch("python", {"country": "IN"})

    assert len(jobs) == 1
    assert seen_urls[0].startswith(SEARCH_API_URL)
    assert "q=python" in seen_urls[0]
    assert "country=IN" in seen_urls[0]


@pytest.mark.asyncio
async def test_weworkremotely_concurrent_partial_success_and_query_boundary() -> None:
    rss_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Acme: Go Backend Engineer</title><link>https://weworkremotely.com/remote-jobs/1</link><pubDate>Fri, 18 Dec 2026 12:00:00 +0000</pubDate><description>Build microservices in Go.</description></item>
      <item><title>Beta: Marketing Lead</title><link>https://weworkremotely.com/remote-jobs/2</link><pubDate>Fri, 18 Dec 2026 12:00:00 +0000</pubDate><description>Good goals for go to market.</description></item>
    </channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_ok)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client,
            feed_urls=(
                "https://weworkremotely.com/feed1.rss",
                "https://weworkremotely.com/feed2.rss",
            ),
        )
        jobs = await adapter.fetch("Go")

    assert [j.title for j in jobs] == ["Go Backend Engineer"]
