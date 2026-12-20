"""Hasjob adapter: public JSON feed for Indian tech startup jobs and internships."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

import httpx
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    classify_fetch_error,
    create_http_client,
)
from career_scout.models import JobPosting, SourceHealth, now_utc, parse_posted_at
from career_scout.skills import match_query_to_job, parse_query_intent
from career_scout.verify import sanitize_external_text

SOURCE_ID = "hasjob"
BASE_URL = "https://hasjob.co"
FEED_URL = f"{BASE_URL}/"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_INTERN_RE = re.compile(r"\bintern(?:ship)?\b", re.IGNORECASE)


def parse_hasjob_payload(payload: Any) -> list[JobPosting]:
    """Parse Hasjob's grouped JSON feed into validated JobPosting objects."""
    if not isinstance(payload, Mapping):
        raise PortalFetchError("error", "Hasjob returned non-object JSON payload")
    grouped = payload.get("grouped")
    top_posts = payload.get("posts")
    if not isinstance(grouped, list) and not isinstance(top_posts, list):
        raise PortalFetchError(
            "error", "Hasjob JSON payload missing 'grouped' and 'posts' lists"
        )

    raw_posts: list[Mapping[str, Any]] = []
    if isinstance(grouped, list):
        for group in grouped:
            if isinstance(group, Mapping) and isinstance(group.get("posts"), list):
                for item in group["posts"]:
                    if isinstance(item, Mapping):
                        raw_posts.append(item)
    if isinstance(top_posts, list):
        for item in top_posts:
            if isinstance(item, Mapping):
                raw_posts.append(item)

    jobs: list[JobPosting] = []
    seen_urls: set[str] = set()
    for item in raw_posts:
        title = str(item.get("headline") or item.get("title") or "").strip()
        raw_url = str(item.get("url") or "").strip()
        if not title or not raw_url:
            continue
        full_url = urljoin(f"{BASE_URL}/", raw_url)
        if not full_url.startswith(("http://", "https://")) or full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        company = str(item.get("company_name") or "").strip() or None
        loc = str(item.get("location") or "").strip()
        locations = [loc] if loc else []
        is_remote = True if loc and "remote" in loc.lower() else None
        posted_at = parse_posted_at(item.get("date"))
        emp_types = ["Internship"] if _INTERN_RE.search(title) else []
        desc_raw = item.get("description")
        description = (
            sanitize_external_text(str(desc_raw), max_chars=16384)
            if isinstance(desc_raw, str) and desc_raw.strip()
            else None
        )

        try:
            jobs.append(
                JobPosting(
                    source=SOURCE_ID,
                    source_id=raw_url.strip("/") or None,
                    title=sanitize_external_text(title, max_chars=300),
                    company=sanitize_external_text(company, max_chars=200)
                    if company
                    else None,
                    url=full_url,
                    locations=locations,
                    is_remote=is_remote,
                    employment_types=emp_types,
                    posted_at=posted_at,
                    posted_at_basis="source_reported" if posted_at else "unknown",
                    raw_posted_text=str(item.get("date") or "") or None,
                    description=description,
                )
            )
        except ValidationError:
            continue
    return jobs


class HasjobAdapter(PortalAdapter):
    """Fetch Indian startup engineering jobs and internships from Hasjob's JSON feed."""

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
                "GET",
                self._feed_url,
                headers={"Accept": "application/json"},
                follow_redirects=False,
            ) as resp:
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise PortalFetchError(
                            "error",
                            f"Hasjob response exceeded {MAX_RESPONSE_BYTES} bytes",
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
        try:
            payload = response.json()
        except ValueError as exc:
            raise PortalFetchError(
                "error",
                "Hasjob returned invalid JSON",
                http_status=response.status_code,
            ) from exc
        return parse_hasjob_payload(payload)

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
                if (
                    loc_filter != "india"
                    and loc_filter not in loc_blob
                    and not (loc_filter == "remote" and job.is_remote)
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
                reason=f"Hasjob returned {len(jobs)} postings",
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
