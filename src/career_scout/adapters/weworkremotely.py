"""WeWorkRemotely adapter: public RSS feeds for remote engineering roles.

Fetches programming, full-stack, back-end, and DevOps RSS feeds concurrently,
parses ``<item>`` entries with ``pubDate`` (RFC 2822 -> UTC ISO-8601), and
splits ``Company: Role`` titles cleanly.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from lxml import etree
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    batch_fetch_error,
    classify_fetch_error,
    create_http_client,
)
from career_scout.models import (
    JobPosting,
    SourceHealth,
    now_utc,
    to_utc,
)

SOURCE_ID = "weworkremotely"
FEED_URLS = (
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _parse_rss_date(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
        return to_utc(dt)
    except (TypeError, ValueError, OverflowError):
        return None


def _split_company_title(raw_title: str) -> tuple[str | None, str]:
    """WWR titles are typically ``Company: Job Title``."""
    if ":" in raw_title:
        comp, role = raw_title.split(":", 1)
        comp = comp.strip()
        role = role.strip()
        if comp and role:
            return comp, role
    return None, raw_title.strip()


def parse_rss_items(xml_text: str, *, source_id: str = SOURCE_ID) -> list[JobPosting]:
    """Parse a WeWorkRemotely RSS XML feed into validated JobPosting objects."""
    raw_bytes = xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text
    if b"<!DOCTYPE" in raw_bytes or b"<!ENTITY" in raw_bytes:
        raise ValueError("Rejected RSS XML containing DOCTYPE/ENTITY declaration")
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
    )
    try:
        root = etree.fromstring(raw_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError("Feed did not contain well-formed RSS XML") from exc
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise ValueError("Feed is missing its RSS channel")

    items = channel.findall("item")
    jobs: list[JobPosting] = []
    for item in items:
        raw_title = item.findtext("title", "").strip()
        url = item.findtext("link", "").strip()
        if not raw_title or not url or not url.startswith(("http://", "https://")):
            continue

        company, title = _split_company_title(raw_title)
        pub_raw = item.findtext("pubDate", "").strip() or None
        posted_at = _parse_rss_date(pub_raw)

        desc = item.find("description")
        desc_raw = " ".join(desc.itertext()) if desc is not None else ""
        desc_clean = _HTML_TAG_RE.sub(" ", desc_raw)
        desc_clean = " ".join(desc_clean.split())[:4096] or None

        region = item.findtext("region", "").strip()
        locations = [region] if region else ["Remote"]

        category = item.findtext("category", "").strip()
        categories = [category] if category else []

        try:
            jobs.append(
                JobPosting(
                    source=source_id,
                    title=title,
                    company=company,
                    url=url,
                    posted_at=posted_at,
                    posted_at_basis="source_reported" if posted_at else "unknown",
                    raw_posted_text=pub_raw,
                    description=desc_clean,
                    locations=locations,
                    categories=categories,
                    is_remote=True,
                )
            )
        except ValidationError:
            continue
    if items and not jobs:
        raise ValueError("Feed contains no valid job items")
    return jobs


class WeWorkRemotelyAdapter(PortalAdapter):
    """Fetch remote tech postings from WeWorkRemotely RSS feeds."""

    source_id = SOURCE_ID

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
        feed_urls: tuple[str, ...] = FEED_URLS,
    ) -> None:
        self._own_client = client is None
        self._client = client or create_http_client()
        self._retry_policy = retry_policy or RetryPolicy()
        self._feed_urls = feed_urls

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _fetch_feed(self, url: str) -> list[JobPosting]:
        resp = await self._retry_policy.execute_with_response(
            lambda: self._client.get(url)
        )
        resp.raise_for_status()
        return self._parse_feed_response(resp)

    def _parse_feed_response(self, response: httpx.Response) -> list[JobPosting]:
        try:
            return parse_rss_items(response.text, source_id=self.source_id)
        except ValueError as exc:
            raise PortalFetchError(
                "error", str(exc), http_status=response.status_code
            ) from exc

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        if not self._feed_urls:
            raise PortalFetchError("unavailable", "No WeWorkRemotely feeds configured")
        host_sem = asyncio.Semaphore(2)

        async def _bounded_fetch(u: str) -> list[JobPosting]:
            async with host_sem:
                return await self._fetch_feed(u)

        batches = await asyncio.gather(
            *[_bounded_fetch(u) for u in self._feed_urls],
            return_exceptions=True,
        )
        seen: set[str] = set()
        results: list[JobPosting] = []
        failures: list[Exception] = []
        for batch in batches:
            if isinstance(batch, BaseException):
                if not isinstance(batch, Exception):
                    raise batch
                failures.append(batch)
                continue
            for job in batch:
                if job.canonical_url in seen:
                    continue
                seen.add(job.canonical_url)
                results.append(job)
        if query and query.strip():
            from career_scout.skills import filter_jobs_by_query_structured

            results = filter_jobs_by_query_structured(results, query)
        if failures:
            raise batch_fetch_error(
                "WeWorkRemotely feeds", len(batches), failures, results
            ) from failures[0]
        return results

    async def health(self) -> SourceHealth:
        if not self._feed_urls:
            return SourceHealth(
                source=self.source_id,
                status="unavailable",
                reason="No WeWorkRemotely feeds configured",
            )
        endpoint = self._feed_urls[0]
        start = now_utc()
        try:
            resp = await self._retry_policy.execute_with_response(
                lambda: self._client.get(endpoint, follow_redirects=True)
            )
            resp.raise_for_status()
            items = self._parse_feed_response(resp)
            elapsed_ms = (now_utc() - start).total_seconds() * 1000
            return SourceHealth(
                source=self.source_id,
                status="ok" if items else "empty",
                reason=f"GET {endpoint} returned {len(items)} RSS item(s)",
                endpoint=endpoint,
                http_status=resp.status_code,
                posting_count=len(items),
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:  # noqa: BLE001  # convert any probe failure into SourceHealth
            failure = classify_fetch_error(exc)
            return SourceHealth(
                source=self.source_id,
                status=failure.status,
                reason=failure.reason,
                endpoint=endpoint,
                http_status=failure.http_status,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
