"""Remotive adapter: ``GET https://remotive.com/api/remote-jobs`` (public JSON, no auth).

Built from docs/PORTAL-RECON.md row 1 and tests/fixtures/api/remotive.json:

- items live in ``jobs[]`` with title, company_name, candidate_required_location,
  url, category, tags[] and an ISO-8601 ``publication_date`` (13/13 fixture entries
  carry every field, including a date);
- entry ``description`` is unbounded HTML (2.6-36 KB measured) — sliced here to
  ``JsonAdapterBase.MAX_DESCRIPTION_LENGTH`` so nothing defeats the base 4 KB cap;
- measured 2026-10-18: ``HEAD`` answers 200 (used by health), while ``search=`` is
  echoed but ignored (a gibberish term returned all 13 jobs) — callers must rank and
  filter client-side until the API honours it again;
- Remotive lists remote roles only, so every posting carries ``is_remote=True``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import httpx

from career_scout.adapters.base import (
    JsonAdapterBase,
    RetryPolicy,
    check_source_health,
    create_http_client,
)
from career_scout.models import (
    JobPosting,
    SourceHealth,
    normalize_skills,
    parse_posted_at,
)

ENDPOINT = "https://remotive.com/api/remote-jobs"
SOURCE_ID = "remotive"


def map_job(
    job: Mapping[str, Any],
    *,
    source_id: str,
    max_description: int = JsonAdapterBase.MAX_DESCRIPTION_LENGTH,
) -> dict[str, Any]:
    """Map one measured Remotive entry onto JobPosting's validated field names.

    Measured portal keys are kept where the model declares an alias for them, so a
    payload typo fails validation in ``JsonAdapterBase._normalise_items`` (skip) rather
    than silently producing a half-populated posting.
    """
    raw_tags = job.get("tags")
    tags = (
        [tag for tag in raw_tags if isinstance(tag, str)]
        if isinstance(raw_tags, list)
        else []
    )
    description = job.get("description")
    if isinstance(description, str) and len(description) > max_description:
        description = description[:max_description]
    date_reported = parse_posted_at(job.get("publication_date")) is not None
    return {
        "source": source_id,
        "source_id": job.get("id"),
        "title": job.get("title"),
        "company": job.get("company_name"),
        "url": job.get("url"),
        "publication_date": job.get("publication_date"),
        "posted_at_basis": "source_reported" if date_reported else "unknown",
        "description": description,
        "locations": job.get("candidate_required_location"),
        "categories": job.get("category"),
        "employment_types": job.get("job_type"),
        "tags": tags,
        "skill_hints": normalize_skills(tags),
        "is_remote": True,  # remote-only board: remote preference applies globally
    }


def extract_jobs(
    payload: Any,
    *,
    source_id: str,
    max_description: int = JsonAdapterBase.MAX_DESCRIPTION_LENGTH,
) -> list[dict[str, Any]]:
    """Pull ``jobs[]`` out of a Remotive response as raw JobPosting dictionaries.

    A 200 body without a ``jobs`` list is a malformed/error payload, not an empty
    result: raising keeps "could not look" from masquerading as "no jobs found".
    """
    if not isinstance(payload, Mapping):
        raise TypeError(
            f"Remotive response must be a JSON object, got {type(payload).__name__}"
        )
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise TypeError(
            f"Remotive response.jobs must be a list, got {type(jobs).__name__}"
        )
    return [
        map_job(job, source_id=source_id, max_description=max_description)
        for job in jobs
        if isinstance(job, Mapping)
    ]


def build_params(query: str) -> dict[str, str]:
    """Remotive's documented ``search`` filter; a blank query fetches the full feed."""
    term = query.strip()
    return {"search": term} if term else {}


class RemotiveAdapter(JsonAdapterBase):
    """Remotive portal behind the shared fetch/health contract."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        source_id: str = SOURCE_ID,
    ) -> None:
        """Inject the shared client and retry policy; ``None`` builds a default client.

        No globals and no singleton: the adapter owns a client it creates itself, a
        caller that injects one owns that instead, and timeouts/retries always come
        from base.py's ``ClientConfig``.
        """
        super().__init__(
            source_id,
            create_http_client() if client is None else client,
            retry_policy=retry_policy,
        )

    def _build_request(
        self, query: str, filters: dict[str, Any] | None
    ) -> httpx.Request:
        # `search` is Remotive's only documented filter; age/skill filters belong to
        # rank/server (measured 2026-10-18: the API echoes but ignores search= anyway).
        return self._client.build_request("GET", ENDPOINT, params=build_params(query))

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        # Raises on non-JSON or malformed bodies instead of yielding a fake zero-match.
        return extract_jobs(response.json(), source_id=self._source_id)

    def parse(self, payload: str | bytes | Mapping[str, Any]) -> list[JobPosting]:
        """Parse a saved Remotive body offline — fixture tests never touch the network."""
        data: Any = json.loads(payload) if isinstance(payload, str | bytes) else payload
        return self._normalise_items(extract_jobs(data, source_id=self._source_id))

    async def health(self) -> SourceHealth:
        """HEAD the endpoint via the shared client: ok / blocked / unavailable + reason."""
        return await check_source_health(
            self._source_id, self._client, ENDPOINT, retry_policy=self._retry
        )
