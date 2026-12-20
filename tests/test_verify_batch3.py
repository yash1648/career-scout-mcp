"""Batch 3 regression tests for listing vs application verification, WWR login redirect, Hirist SPA, and SSRF."""

from __future__ import annotations

import pytest

from career_scout.models import JobPosting
from career_scout.verify import (
    MAX_RESPONSE_BYTES,
    VerificationError,
    validate_public_http_url,
    verify_jobs,
)


def _job(
    url: str,
    *,
    title: str = "Backend Engineer",
    company: str = "Acme",
    source: str = "weworkremotely",
    apply_url: str | None = None,
) -> JobPosting:
    return JobPosting(
        title=title,
        company=company,
        url=url,
        apply_url=apply_url,
        source=source,
    )


@pytest.mark.asyncio
async def test_wwr_live_listing_with_register_redirect_403_separates_statuses() -> None:
    listing_url = "https://weworkremotely.com/remote-jobs/acme-backend-engineer"
    apply_url = "https://weworkremotely.com/job-seekers/account/register?alert=Create+an+account+to+view+full+job+details."

    async def fake_fetch(url: str) -> tuple[int, str, str]:
        if url == listing_url:
            return (
                200,
                listing_url,
                f"<html><body><h1>Backend Engineer</h1><p>Acme is hiring.</p><a href='{apply_url}'>Apply</a></body></html>",
            )
        if url == apply_url:
            return (
                403,
                apply_url,
                "<html><body>Create an account to view full job details.</body></html>",
            )
        raise AssertionError(f"Unexpected URL: {url}")

    report = await verify_jobs(
        [_job(listing_url)], fetcher=fake_fetch, use_scrapling_for_apply=False
    )
    res = report.results[0]
    assert res.is_live is True
    assert res.listing_status == "confirmed_live"
    assert res.application_status == "login_required"
    assert "login" in (res.note or "").lower() or "account" in (res.note or "").lower()


@pytest.mark.asyncio
async def test_arbitrary_403_without_login_evidence_is_still_blocked() -> None:
    listing_url = "https://example.com/jobs/1"
    apply_url = "https://example.com/jobs/1/apply"

    async def fake_fetch(url: str) -> tuple[int, str, str]:
        if url == listing_url:
            return (
                200,
                listing_url,
                f"<html><body><h1>Backend Engineer</h1><p>Acme</p><a href='{apply_url}'>Apply</a></body></html>",
            )
        return (
            403,
            apply_url,
            "<html><body>Attention Required! Cloudflare blocked you.</body></html>",
        )

    report = await verify_jobs(
        [_job(listing_url, source="remotive")],
        fetcher=fake_fetch,
        use_scrapling_for_apply=False,
    )
    res = report.results[0]
    assert res.is_live is False
    assert res.outcome == "blocked"
    assert res.application_status == "blocked"


@pytest.mark.asyncio
async def test_hirist_empty_spa_shell_classified_as_spa_content_unavailable() -> None:
    hirist_url = "https://www.hirist.com/j/acme-backend-engineer-123"

    async def fake_fetch(url: str) -> tuple[int, str, str]:
        return (
            200,
            url,
            '<!doctype html><html><head><title>Hirist</title></head><body><div id="root"></div><script src="/app.js"></script></body></html>',
        )

    report = await verify_jobs(
        [_job(hirist_url, source="hirist")],
        fetcher=fake_fetch,
        use_scrapling_for_apply=False,
    )
    res = report.results[0]
    assert res.is_live is False
    assert res.listing_status == "spa_content_unavailable"
    assert res.application_status == "unknown"


@pytest.mark.asyncio
async def test_ssrf_blocks_private_and_non_canonical_ips() -> None:
    for bad in (
        "http://127.0.0.1/job",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/job",
        "http://2130706433/job",
        "ftp://example.com/job",
    ):
        with pytest.raises(VerificationError) as exc_info:
            await validate_public_http_url(bad)
        assert exc_info.value.kind == "ssrf_blocked"
    assert MAX_RESPONSE_BYTES > 0
