"""Offline regressions for job verification and the rank/verify MCP contracts."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError

from career_scout import server, verify
from career_scout.models import JobPosting, ResumeProfile, VerificationResult
from career_scout.store import load_job

LISTING = "https://jobs.example/job/1"
APPLY = "https://apply.example/form/1"
LIVE_HTML = "<h1>Platform Engineer</h1><p>Join Example Labs.</p>"


@pytest.fixture(autouse=True)
def no_browser_process(monkeypatch):
    monkeypatch.setenv("CAREER_SCOUT_DISABLE_BROWSER", "1")
    if hasattr(verify, "create_scrapling_adapter"):
        monkeypatch.setattr(
            verify,
            "create_scrapling_adapter",
            Mock(side_effect=RuntimeError("browser disabled")),
        )


def posting(**fields):
    return JobPosting(source="test", title="Platform Engineer", url=LISTING, **fields)


def test_listing_and_application_urls_are_independent():
    job = posting(applyUrl=APPLY)
    assert (job.url, job.apply_url) == (LISTING, APPLY)
    assert posting().apply_url is None
    assert JobPosting.model_validate(job.model_dump()) == job
    legacy = JobPosting(
        source="test", title="Platform Engineer", applicationLink=LISTING
    )
    assert legacy.url == LISTING
    assert legacy.apply_url is None
    assert "applicationLink" not in legacy.model_dump(by_alias=True)
    assert posting(applicationLink=APPLY).apply_url == APPLY
    assert posting(application_link=APPLY).apply_url == APPLY


@pytest.mark.parametrize("value", ["https://", "/relative", "javascript:alert(1)"])
def test_job_urls_require_an_absolute_http_destination(value):
    with pytest.raises(ValidationError):
        JobPosting(source="test", title="Platform Engineer", url=value)
    with pytest.raises(ValidationError):
        posting(apply_url=value)


def test_live_verdict_cannot_carry_non_success_http_status():
    with pytest.raises(ValidationError):
        VerificationResult(
            url=LISTING, is_live=True, matched_tokens=["Platform"], http_status=503
        )


@pytest.mark.parametrize(
    ("status", "html", "outcome"),
    [
        (200, LIVE_HTML, "live"),
        (
            200,
            LIVE_HTML + "<p>Archived builds, issue 403, and captcha tooling.</p>",
            "live",
        ),
        (200, "<p>This position has been filled.</p>", "dead"),
        (200, "<p>Position closed</p>", "dead"),
        (200, "<h1>Just a moment</h1><p>This position has been filled.</p>", "blocked"),
        (401, LIVE_HTML, "blocked"),
        (403, LIVE_HTML, "blocked"),
        (429, LIVE_HTML, "blocked"),
        (404, LIVE_HTML, "unreachable"),
        (410, LIVE_HTML, "unreachable"),
        (410, "<p>This listing has expired.</p>", "dead"),
        (404, "<p>Access denied</p>", "blocked"),
        (503, LIVE_HTML, "unreachable"),
        (307, LIVE_HTML, "unreachable"),
        (
            200,
            "<main>Marketing Manager at Example Labs</main>",
            "insufficient_evidence",
        ),
    ],
)
async def test_verdict_uses_status_and_specific_content(status, html, outcome):
    job = posting(company="Example Labs")
    fetch = AsyncMock(return_value=(status, LISTING, html))
    result = await verify.verify_job(job, fetcher=fetch, use_scrapling_for_apply=False)
    assert (result.http_status, result.outcome) == (status, outcome)
    assert result.is_live is (outcome == "live")
    fetch.assert_awaited_once_with(LISTING)


async def test_redirected_not_found_is_not_evidence_the_listing_is_dead():
    fetch = AsyncMock(return_value=(404, "https://jobs.example/error", "Not found"))
    verdict = await verify.verify_job(posting(), fetcher=fetch)
    assert verdict.outcome == "unreachable"
    assert verdict.final_url == "https://jobs.example/error"


async def test_cached_same_url_does_not_mask_a_distinct_application_page():
    fetch = AsyncMock(
        side_effect=[
            (200, LISTING, f'{LIVE_HTML}<a href="{APPLY}">Apply now</a>'),
            (200, APPLY, "<p>This position has been filled.</p>"),
        ]
    )
    result = await verify.verify_job(
        posting(apply_url=LISTING), fetcher=fetch, use_scrapling_for_apply=False
    )
    assert (result.outcome, result.checked_page, result.apply_url) == (
        "dead",
        "application",
        APPLY,
    )
    assert fetch.await_count == 2


async def test_default_http_client_stays_open_and_closes_after_verifying(monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=LIVE_HTML))
    client = httpx.AsyncClient(transport=transport)
    factory = Mock(return_value=client)
    monkeypatch.setattr(verify.httpx, "AsyncClient", factory)

    result = await verify.verify_job(posting(), use_scrapling_for_apply=False)

    assert result.is_live
    assert result.http_status == 200
    assert client.is_closed
    factory.assert_called_once()


async def test_batch_counts_distinct_outcomes_and_keeps_order():
    jobs = [
        JobPosting(source="test", title="Platform Engineer", url=f"{LISTING}/{i}")
        for i in range(4)
    ]

    async def fetch(url):
        index = int(url.rsplit("/", 1)[1])
        if index == 0:
            raise httpx.ConnectError("not available")
        status = (0, 403, 404, 200)[index]
        body = "This listing has expired." if index == 2 else "Unrelated page"
        return status, url, body

    report = await verify.verify_jobs(
        jobs, fetcher=fetch, use_scrapling_for_apply=False
    )

    assert [item.outcome for item in report.results] == [
        "unreachable",
        "blocked",
        "dead",
        "insufficient_evidence",
    ]
    assert [item.url for item in report.results] == [job.url for job in jobs]
    assert report.total_checked == report.not_live_count == 4
    assert report.live_count == 0
    assert report.dead_count == report.blocked_count == 1
    assert report.unreachable_count == report.insufficient_evidence_count == 1
    assert report.results[0].http_status is None


async def test_application_failure_preserves_evidence_from_application_response():
    job = posting(apply_url=APPLY)
    final = "https://apply.example/closed"
    fetch = AsyncMock(
        side_effect=[(200, LISTING, LIVE_HTML), (410, final, "Applications closed")]
    )
    result = await verify.verify_job(job, fetcher=fetch, use_scrapling_for_apply=False)
    assert fetch.await_count == 2
    assert result.outcome == "dead"
    assert result.url == LISTING and result.final_url == final
    assert result.apply_url == APPLY
    assert result.http_status == 410
    assert result.dead_job_marker == "applications closed"
    assert result.checked_page == "application"


async def test_enriches_and_caches_only_live_copies(tmp_path):
    job = posting()
    closed = JobPosting(source="test", title="Closed role", url=LISTING + "0")
    listing_final = "https://jobs.example/redirected/1"
    body = (
        LIVE_HTML + '<time datetime="2026-12-18T09:00:00Z"></time>'
        '<button data-apply-url="../forms/1?x=1&amp;y=2">Apply</button>'
        "<p>Design &amp; build reliable services.&nbsp;" + "x" * 250 + "</p>"
    )
    apply_url = "https://jobs.example/forms/1?x=1&y=2"

    async def get(url):
        if url == job.url:
            return 200, listing_final, body
        if url == closed.url:
            return 404, url, "Job not found"
        assert url == apply_url
        return 200, url, LIVE_HTML

    fetch = AsyncMock(side_effect=get)
    report = await verify.verify_jobs(
        [job, closed], fetcher=fetch, use_scrapling_for_apply=False, cache_root=tmp_path
    )

    live = report.results[0]
    assert live.is_live and live.job is not None and live.job is not job
    assert live.job.posted_at == datetime(2026, 12, 18, 9, tzinfo=UTC)
    assert live.job.posted_at_basis == "source_reported"
    assert "Design & build reliable services." in live.job.description
    assert live.job.apply_url == live.apply_url == apply_url
    assert job.apply_url is job.posted_at is job.description is None
    assert load_job(job.source, job.url, root=tmp_path).value == live.job
    assert load_job(closed.source, closed.url, root=tmp_path).value is None
    assert [call.args[0] for call in fetch.await_args_list].count(LISTING) == 1
    assert "job" not in report.model_dump(mode="json")["results"][0]


def test_regex_backstop_resolves_and_decodes_href_without_dom_match(monkeypatch):
    monkeypatch.setattr(verify, "_dom_apply_candidates", lambda soup: iter(()))
    markup = '<a href="/forms/1?x=1&amp;y=2"><span>Apply now</span></a>'
    assert (
        verify._extract_apply_url(markup, LISTING)
        == "https://jobs.example/forms/1?x=1&y=2"
    )


def test_invalid_apply_candidate_does_not_hide_a_valid_lower_tier():
    markup = """
    <script type="application/ld+json">
    {"@type":"JobPosting","applyUrl":"javascript:void(0)"}
    </script>
    <button data-apply-url="/forms/1"></button>
    """
    assert verify._extract_apply_url(markup, LISTING) == "https://jobs.example/forms/1"


def test_legacy_ats_link_and_invalid_absolute_url():
    markup = """
    <script id="__NEXT_DATA__" type="application/json">
    {"job":{"applyUrl":"https:/not-an-absolute-url"}}
    </script>
    <a href="https://jobs.lever.co.example/jobs/other">Other jobs</a>
    <a href="https://jobs.lever.co/company/jobs/1">Continue</a>
    """
    assert (
        verify._extract_apply_url(markup, LISTING)
        == "https://jobs.lever.co/company/jobs/1"
    )


async def test_disabled_process_still_allows_http_without_fetching_browser(monkeypatch):
    monkeypatch.setenv("CAREER_SCOUT_DISABLE_BROWSER", "1")
    browser = AsyncMock(side_effect=AssertionError("unexpected browser launch"))
    monkeypatch.setattr(verify, "_fetch_browser_page", browser)
    fetch = AsyncMock(return_value=(200, LISTING, "Loading"))
    result = await verify.verify_job(posting(), fetcher=fetch)
    assert result.outcome == "insufficient_evidence"
    browser.assert_not_awaited()


async def test_browser_fallback_uses_actual_status_and_never_retries_blocks():
    browser = AsyncMock(return_value=(429, LISTING, LIVE_HTML))
    fetch = AsyncMock(return_value=(200, LISTING, "<main>Loading</main>"))
    verdict = await verify.verify_job(posting(), fetcher=fetch, browser_fetcher=browser)
    assert (verdict.http_status, verdict.outcome) == (429, "blocked")
    browser.assert_awaited_once_with(LISTING)
    browser.reset_mock()
    fetch.return_value = (403, LISTING, LIVE_HTML)
    assert (
        await verify.verify_job(posting(), fetcher=fetch, browser_fetcher=browser)
    ).outcome == "blocked"
    browser.assert_not_awaited()


async def test_browser_fallback_timeout_preserves_initial_evidence():
    fetch = AsyncMock(return_value=(200, LISTING, "<main>Loading</main>"))
    browser = AsyncMock(side_effect=TimeoutError)
    result = await verify.verify_job(posting(), fetcher=fetch, browser_fetcher=browser)
    assert (result.http_status, result.outcome) == (200, "insufficient_evidence")
    browser.assert_awaited_once_with(LISTING)


async def test_rank_and_verify_mcp_return_structured_results(monkeypatch, tmp_path):
    job = posting(description="Python")
    fixed_now = datetime(2026, 12, 19, tzinfo=UTC)
    monkeypatch.setattr(server, "now_utc", lambda: fixed_now)
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    fetch = AsyncMock(return_value=(200, LISTING, "<h1>Unknown</h1>" + LIVE_HTML))
    monkeypatch.setattr(
        server.AppContext, "ensure_verification_fetcher", lambda _self: fetch
    )

    direct = await server.rank_jobs_tool(
        profile=ResumeProfile(skills=["Python"]), jobs=[job]
    )
    assert direct.generated_at == fixed_now and direct.success
    rank = await server.mcp.call_tool(
        "rank_jobs_tool",
        {"profile": {"skills": ["Python"]}, "jobs": [job.model_dump(mode="json")]},
    )
    assert rank.structured_content["success"] is True
    assert rank.structured_content["generated_at"] == "2026-12-19T00:00:00Z"

    direct = await server.verify_jobs_tool(urls=[LISTING])
    assert direct.results[0].outcome == "insufficient_evidence"
    url_only = await server.mcp.call_tool("verify_jobs_tool", {"urls": [LISTING]})
    assert (
        url_only.structured_content["results"][0]["outcome"] == "insufficient_evidence"
    )
    assert url_only.structured_content["results"][0]["http_status"] == 200
    assert url_only.structured_content["results"][0]["matched_tokens"] == []
    full = await server.mcp.call_tool(
        "verify_jobs_tool", {"jobs": [job.model_dump(mode="json")]}
    )
    assert full.structured_content["live_count"] == 1
    assert "job" not in full.structured_content["results"][0]
