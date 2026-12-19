"""Instahyre adapter: ``GET https://www.instahyre.com/api/v1/job_search``.

Curated Indian product-company & startup job board. Returns structured JSON
``objects[]`` with ``id``, ``title``, ``employer.company_name``, ``locations``,
``keywords``, ``public_url``, and ``reviewed_at``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

import httpx

from career_scout.adapters.base import (
    JsonAdapterBase,
    PortalFetchError,
    RetryPolicy,
    check_source_health,
    create_http_client,
)
from career_scout.models import (
    SourceHealth,
    normalize_skills,
    parse_posted_at,
)

ENDPOINT = "https://www.instahyre.com/api/v1/job_search"
BASE_URL = "https://www.instahyre.com"
SOURCE_ID = "instahyre"


def map_job(
    job: Mapping[str, Any],
    *,
    source_id: str = SOURCE_ID,
) -> dict[str, Any]:
    """Map one Instahyre JSON object onto JobPosting's validated field names."""
    employer = job.get("employer")
    company = employer.get("company_name") if isinstance(employer, Mapping) else None

    raw_keywords = job.get("keywords")
    if isinstance(raw_keywords, list):
        tags = [str(k).strip() for k in raw_keywords if str(k).strip()]
    elif isinstance(raw_keywords, str):
        tags = [k.strip() for k in raw_keywords.split(",") if k.strip()]
    else:
        tags = []

    raw_locs = job.get("locations")
    if isinstance(raw_locs, list):
        locations = [str(loc).strip() for loc in raw_locs if str(loc).strip()]
    elif isinstance(raw_locs, str) and raw_locs.strip():
        locations = [loc.strip() for loc in raw_locs.split(",") if loc.strip()]
    else:
        locations = []

    public_url = job.get("public_url") or ""
    if public_url and not str(public_url).startswith("http"):
        public_url = urljoin(BASE_URL, str(public_url))

    is_remote = any(
        "work from home" in loc.lower() or "remote" in loc.lower() for loc in locations
    )
    reviewed_at = job.get("reviewed_at")
    date_reported = parse_posted_at(reviewed_at) is not None

    return {
        "source": source_id,
        "source_id": job.get("id"),
        "title": job.get("title"),
        "company": company,
        "url": public_url,
        "publication_date": reviewed_at,
        "posted_at_basis": "source_reported" if date_reported else "unknown",
        "description": ", ".join(tags) if tags else None,
        "locations": locations,
        "tags": tags,
        "skill_hints": normalize_skills(tags),
        "is_remote": True if is_remote else None,
    }


def extract_jobs(
    payload: Any,
    *,
    source_id: str = SOURCE_ID,
) -> list[dict[str, Any]]:
    """Extract ``objects[]`` from an Instahyre ``job_search`` JSON response."""
    if not isinstance(payload, Mapping):
        raise TypeError(
            f"Instahyre response must be a JSON object, got {type(payload).__name__}"
        )
    objects = payload.get("objects")
    if not isinstance(objects, list):
        raise TypeError(
            f"Instahyre response.objects must be a list, got {type(objects).__name__}"
        )
    jobs = [
        map_job(item, source_id=source_id)
        for item in objects
        if isinstance(item, Mapping)
    ]
    if objects and not jobs:
        raise TypeError("Instahyre response.objects contains no job objects")
    return jobs


class InstahyreAdapter(JsonAdapterBase):
    """Fetch curated Indian tech roles from Instahyre's public search API."""

    source_id = SOURCE_ID
    endpoint = ENDPOINT

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._own_client = client is None
        super().__init__(
            self.source_id,
            client=client or create_http_client(),
            retry_policy=retry_policy or RetryPolicy(),
        )

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    def _build_request(
        self, query: str, filters: dict[str, Any] | None
    ) -> httpx.Request:
        params: dict[str, Any] = {}
        if query and query.strip():
            params["search"] = query.strip()
        if filters and filters.get("location"):
            params["location"] = str(filters["location"]).strip()
        return self._client.build_request("GET", self.endpoint, params=params)

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        try:
            return extract_jobs(response.json(), source_id=self.source_id)
        except (TypeError, ValueError) as exc:
            raise PortalFetchError(
                "error",
                "Instahyre returned an invalid search response",
                http_status=response.status_code,
            ) from exc

    async def health(self) -> SourceHealth:
        return await check_source_health(
            self.source_id,
            self._client,
            self.endpoint,
            method="GET",
            retry_policy=self._retry,
            validate_response=self._extract_items,
        )
