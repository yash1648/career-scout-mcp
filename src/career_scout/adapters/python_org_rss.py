"""Python.org Jobs RSS adapter with safe XML parsing and skill-aware routing."""

from __future__ import annotations

import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any

import httpx
from lxml import etree
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    classify_fetch_error,
    create_http_client,
)
from career_scout.models import JobPosting, SourceHealth, now_utc, to_utc
from career_scout.skills import match_query_to_job, parse_query_intent
from career_scout.verify import sanitize_external_text

SOURCE_ID = "python_org_rss"
FEED_URL = "https://www.python.org/jobs/feed/rss/"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _parse_rss_date(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        return to_utc(parsedate_to_datetime(raw.strip()))
    except (TypeError, ValueError, OverflowError):
        return None


def _split_role_company(raw_title: str) -> tuple[str, str | None]:
    """Python.org RSS titles are typically ``Role Title, Company Name``."""
    cleaned = raw_title.strip()
    if "," in cleaned:
        role, comp = cleaned.rsplit(",", 1)
        role = role.strip()
        comp = comp.strip()
        if role and comp:
            return role, comp
    return cleaned, None


def parse_python_rss_items(xml_bytes: bytes | str) -> list[JobPosting]:
    """Parse Python.org RSS XML with DTD/entity/network resolution disabled."""
    raw_bytes = xml_bytes.encode("utf-8") if isinstance(xml_bytes, str) else xml_bytes
    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        raise PortalFetchError(
            "error", f"Python.org RSS exceeded {MAX_RESPONSE_BYTES} bytes"
        )
    if b"<!DOCTYPE" in raw_bytes or b"<!ENTITY" in raw_bytes:
        raise PortalFetchError(
            "error", "Rejected RSS XML containing DOCTYPE/ENTITY declaration"
        )

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
    )
    try:
        root = etree.fromstring(raw_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise PortalFetchError(
            "error", "Feed did not contain well-formed RSS XML"
        ) from exc

    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise PortalFetchError("error", "Feed is missing its RSS channel")

    jobs: list[JobPosting] = []
    for item in channel.findall("item"):
        raw_title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not raw_title or not url.startswith(("http://", "https://")):
            continue

        title, company = _split_role_company(raw_title)
        pub_raw = (item.findtext("pubDate") or "").strip() or None
        posted_at = _parse_rss_date(pub_raw)

        raw_desc = item.findtext("description") or ""
        first_line = raw_desc.splitlines()[0].strip() if raw_desc.splitlines() else ""
        locations: list[str] = []
        is_remote: bool | None = None
        if first_line and "<" not in first_line and len(first_line) <= 120:
            locations.append(sanitize_external_text(first_line, max_chars=120))
            if "remote" in first_line.lower():
                is_remote = True

        desc_plain = unescape(_HTML_TAG_RE.sub(" ", raw_desc))
        desc_clean = sanitize_external_text(
            " ".join(desc_plain.split()), max_chars=16384
        )
        if is_remote is None and "remote" in title.lower():
            is_remote = True

        try:
            jobs.append(
                JobPosting(
                    source=SOURCE_ID,
                    title=sanitize_external_text(title, max_chars=300),
                    company=sanitize_external_text(company, max_chars=200)
                    if company
                    else None,
                    url=url,
                    locations=locations,
                    is_remote=is_remote,
                    tags=["python"],
                    posted_at=posted_at,
                    posted_at_basis="source_reported" if posted_at else "unknown",
                    raw_posted_text=pub_raw,
                    description=desc_clean or None,
                )
            )
        except ValidationError:
            continue
    return jobs


class PythonOrgRssAdapter(PortalAdapter):
    """Fetch Python engineering jobs from the official Python.org RSS feed."""

    source_id = SOURCE_ID

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
        feed_url: str = FEED_URL,
    ) -> None:
        self._own_client = client is None
        self._client = client or create_http_client()
        self._retry = retry_policy or RetryPolicy()
        self._feed_url = feed_url

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _fetch_all(self) -> list[JobPosting]:
        async def _do_get() -> httpx.Response:
            async with self._client.stream(
                "GET", self._feed_url, follow_redirects=False
            ) as resp:
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise PortalFetchError(
                            "error",
                            f"Python.org RSS exceeded {MAX_RESPONSE_BYTES} bytes",
                        )
                    chunks.append(chunk)
                clean_headers = {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower() not in ("content-encoding", "content-length")
                }
                return httpx.Response(
                    resp.status_code,
                    content=b"".join(chunks),
                    headers=clean_headers,
                    request=resp.request,
                )

        response = await self._retry.execute_with_response(_do_get)
        return parse_python_rss_items(response.content)

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        jobs = await self._fetch_all()
        loc_filter = (
            str(filters.get("location")).strip().lower()
            if filters and filters.get("location")
            else None
        )
        remote_only = bool(filters and filters.get("remote_only"))
        cleaned_query = query.strip()
        intent = parse_query_intent(cleaned_query) if cleaned_query else None

        matched: list[JobPosting] = []
        for job in jobs:
            if remote_only and job.is_remote is not True:
                continue
            if loc_filter:
                loc_blob = " ".join(job.locations).lower()
                if loc_filter not in loc_blob and not (
                    loc_filter == "remote" and job.is_remote
                ):
                    continue
            if intent is not None and not match_query_to_job(intent, job):
                continue
            matched.append(job)
        return matched

    async def health(self) -> SourceHealth:
        start = now_utc()
        try:
            jobs = await self._fetch_all()
            elapsed_ms = (now_utc() - start).total_seconds() * 1000
            return SourceHealth(
                source=self.source_id,
                status="ok" if jobs else "empty",
                reason=f"Python.org RSS returned {len(jobs)} postings",
                endpoint=self._feed_url,
                posting_count=len(jobs),
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:  # noqa: BLE001
            failure = classify_fetch_error(exc)
            return SourceHealth(
                source=self.source_id,
                status=failure.status,
                reason=failure.reason,
                endpoint=self._feed_url,
                http_status=failure.http_status,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
