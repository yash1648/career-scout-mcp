"""Offline regression tests for Wave 4A adapter reliability fixes."""

from __future__ import annotations

import json

import httpx
import pytest

from career_scout import server
from career_scout.adapters.base import PortalFetchError, RetryPolicy
from career_scout.adapters.exa import ExaAdapter
from career_scout.adapters.freshersworld import FreshersworldAdapter
from career_scout.adapters.weworkremotely import WeWorkRemotelyAdapter
from career_scout.models import JobPosting, has_distinct_apply_url


@pytest.mark.asyncio
async def test_exa_sends_initialized_notification_and_handles_empty_results() -> None:
    seen_methods: list[str] = []
    seen_session_ids: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        method = payload.get("method")
        seen_methods.append(method)
        seen_session_ids.append(request.headers.get("mcp-session-id"))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-123"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "content": [{"type": "text", "text": "No results found."}]
                    },
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ExaAdapter(client=client, retry_policy=RetryPolicy())
        items = await adapter._call_exa_tool("python", 5)

    assert items == []
    assert seen_methods == ["initialize", "notifications/initialized", "tools/call"]
    assert seen_session_ids == [None, "sess-123", "sess-123"]


def test_exa_search_text_items_zero_valid_vs_unrecognized() -> None:
    adapter = ExaAdapter()
    assert adapter._search_text_items("0 results") == []
    assert adapter._search_text_items("Title: Incomplete item without URL\n---") == []
    assert adapter._search_text_items("<html>502 Bad Gateway</html>") is None


@pytest.mark.asyncio
async def test_freshersworld_sentinel_and_fallback_detection() -> None:
    # 1. Missing .jobs-list with 0 cards -> layout-drift error
    def drift_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><div>Changed</div></body></html>")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(drift_handler)
    ) as client:
        adapter = FreshersworldAdapter(client=client)
        with pytest.raises(PortalFetchError) as exc_info:
            await adapter.fetch("python")
        assert exc_info.value.status == "error"
        health = await adapter.health()
        assert health.status == "error"
        assert ".jobs-list" in health.reason

    # 2. Valid .jobs-list with 0 cards -> empty []
    def empty_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html><body><div class='jobs-list'></div></body></html>"
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(empty_handler)
    ) as client:
        adapter = FreshersworldAdapter(client=client)
        assert await adapter.fetch("python") == []
        health = await adapter.health()
        assert health.status == "empty"

    # 3. Fallback recommendations page ("Your Search Result" without .pagination) -> empty []
    fallback_html = """
    <html><body>
      <h1>Your Search Result</h1>
      <div class="jobs-list">
        <div class="job-container">
          <span class="wrap-title">Random Fallback Job</span>
          <h3 class="company-name">FallbackCo</h3>
          <div class="view-apply-button"><a href="/jobs/fallback-1">Apply</a></div>
        </div>
      </div>
    </body></html>
    """

    def fallback_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=fallback_html)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fallback_handler)
    ) as client:
        adapter = FreshersworldAdapter(client=client)
        assert await adapter.fetch("xyznonexistent99999") == []
        health = await adapter.health()
        assert health.status == "empty"
        assert health.posting_count == 0


@pytest.mark.asyncio
async def test_weworkremotely_health_reports_nonzero_posting_count() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Acme: Python Backend Engineer</title>
        <link>https://weworkremotely.com/remote-jobs/acme-python</link>
        <pubDate>Fri, 18 Dec 2026 12:00:00 +0000</pubDate>
      </item>
      <item>
        <title>Beta: Platform Engineer</title>
        <link>https://weworkremotely.com/remote-jobs/beta-platform</link>
        <pubDate>Fri, 18 Dec 2026 11:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""

    def rss_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_xml)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rss_handler)) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client, feed_urls=("https://weworkremotely.com/feed.rss",)
        )
        health = await adapter.health()
    assert health.status == "ok"
    assert health.posting_count == 2


def test_instahyre_demoted_to_optional_sources() -> None:
    assert "instahyre" not in server.CORE_SOURCES
    assert "instahyre" in server.OPTIONAL_SEARCH_SOURCES


def test_has_distinct_apply_url_normalizes_hostname_case() -> None:
    same_host_diff_case = JobPosting(
        source="remoteok",
        title="Backend Engineer",
        company="Zoom",
        url="https://remoteok.com/remote-jobs/1139241",
        apply_url="https://remoteOK.com/remote-jobs/1139241",
    )
    assert has_distinct_apply_url(same_host_diff_case) is False

    distinct = JobPosting(
        source="remoteok",
        title="Backend Engineer",
        company="Zoom",
        url="https://remoteok.com/remote-jobs/1139241",
        apply_url="https://boards.greenhouse.io/zoom/jobs/123",
    )
    assert has_distinct_apply_url(distinct) is True
