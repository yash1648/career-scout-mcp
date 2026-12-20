"""v1.0.0 Batch 5 job discovery, fault-injection, and source reliability tests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from career_scout.adapters.ats_boards import ATSBoardConfig, parse_greenhouse_jobs
from career_scout.adapters.base import PortalFetchError, classify_fetch_error
from career_scout.adapters.python_org_rss import parse_python_rss_items
from career_scout.adapters.remotive import RemotiveAdapter
from career_scout.adapters.weworkremotely import parse_rss_items
from career_scout.models import JobPosting, now_utc
from career_scout.sqlite_store import SqliteStore


@pytest.mark.parametrize(
    ("status_code", "expected_statuses"),
    [
        (429, ("blocked", "rate_limited")),
        (403, ("blocked",)),
        (404, ("error", "unavailable")),
        (500, ("error", "unavailable")),
        (503, ("error", "unavailable")),
    ],
)
def test_classify_http_status_failures(
    status_code: int, expected_statuses: tuple[str, ...]
) -> None:
    req = httpx.Request("GET", "https://example.com/jobs")
    resp = httpx.Response(status_code, request=req)
    exc = httpx.HTTPStatusError("err", request=req, response=resp)
    err = classify_fetch_error(exc)
    assert err.status in expected_statuses
    assert err.reason


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("connect timeout"),
        httpx.ReadTimeout("read timeout"),
        httpx.ConnectError("dns failure"),
    ],
)
def test_classify_network_timeouts_and_dns(exc: Exception) -> None:
    err = classify_fetch_error(exc)
    assert err.status == "unavailable"
    assert err.reason


def test_malformed_json_xml_and_empty_responses() -> None:
    # Malformed / empty XML
    with pytest.raises(ValueError):
        parse_rss_items("<not-rss/>")
    with pytest.raises(ValueError):
        parse_rss_items("")
    with pytest.raises(PortalFetchError):
        parse_python_rss_items(b"<not-rss/>")

    # Empty / unexpected ATS JSON
    board = ATSBoardConfig(company="Acme", provider="greenhouse", token="acme")
    assert parse_greenhouse_jobs({"jobs": []}, board) == []
    with pytest.raises(PortalFetchError):
        parse_greenhouse_jobs({}, board)


@pytest.mark.asyncio
async def test_remotive_handles_malformed_json_and_429() -> None:
    from career_scout.adapters.base import ClientConfig, RetryPolicy

    def make_adapter(status_code: int, body: bytes) -> RemotiveAdapter:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, content=body, request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return RemotiveAdapter(
            client=client, retry_policy=RetryPolicy(ClientConfig(max_retries=0))
        )

    adapter_429 = make_adapter(429, b"rate limited")
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await adapter_429.fetch("python")
    assert classify_fetch_error(exc_info.value).status == "blocked"

    adapter_bad = make_adapter(200, b"{not json")
    with pytest.raises(PortalFetchError) as err_info:
        await adapter_bad.fetch("python")
    assert err_info.value.status == "error"


def test_transient_failure_does_not_close_live_job(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "db.sqlite", import_legacy=False)
    try:
        job = JobPosting(
            source="remotive",
            title="Backend Engineer",
            company="Acme",
            url="https://example.com/job/1",
        )
        key = "remotive|https://example.com/job/1"
        store.save_job(key, job, cached_at=now_utc())
        store.record_job_verification(key, status="timeout", checked_at=now_utc())
        lifecycle = store.get_job_lifecycle(key)
        assert lifecycle is not None
        assert lifecycle["closed_at"] is None
        assert lifecycle["verify_status"] != "confirmed_closed"
    finally:
        store.close()


def test_curated_ats_registry_has_valid_provenance() -> None:
    reg_path = Path("src/career_scout/data/curated_ats_registry.json")
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    entries = (
        data
        if isinstance(data, list)
        else data.get("boards", data.get("companies", []))
    )
    assert len(entries) >= 10
    for entry in entries:
        assert entry.get("provider")
        assert entry.get("board_token") or entry.get("token")
        assert entry.get("company_name") or entry.get("company")
