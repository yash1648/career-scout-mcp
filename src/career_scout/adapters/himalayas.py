"""Himalayas.app portal adapter — a cursor-paged feed hard-capped at 20 items/page.

Measured 2026-10-18 (docs/PORTAL-RECON.md plus live re-probes for this subtask):

- Endpoint ``GET https://himalayas.app/jobs/api``: ``limit`` is **ignored above 20**
  (``limit=50`` returns 20 items and echoes ``limit: 20``), so every request asks for
  exactly :data:`MAX_PER_PAGE` — there is deliberately no "fetch 500 jobs" path.
- Paging uses the response's ``nextCursor`` passed back as ``?cursor=`` (the API's own
  ``comments`` field declares cursor paging preferred, ``offset`` deprecated). Offset is
  therefore only sent with the first request, mirroring the measured endpoint shape.
- No search parameter exists: ``query`` / ``search`` / ``q`` / ``keywords`` all return
  the identical unfiltered feed, so ``query`` is matched client-side over the fetched
  window; relevance ranking belongs to ``rank.py``.
- The feed is a firehose (``totalCount`` ≈ 126,998; fixture holds 20 entries), so a
  fetch is bounded to :data:`DEFAULT_MAX_PAGES` pages and stops when ``nextCursor``
  is absent or a page comes back short.
- ``pubDate`` is a unix timestamp; ``models.parse_posted_at`` turns it into an
  aware-UTC ``posted_at`` inside the model validator (``to_utc`` only accepts
  datetimes, so the unix-aware parser is the right helper here).
- ``applicationLink`` is the canonical apply URL (``guid`` mirrors it) and is preferred
  over any detail-page ``url`` the API may add later.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from career_scout.adapters.base import (
    JsonAdapterBase,
    PageConfig,
    RetryPolicy,
    check_source_health,
    create_http_client,
    fetch_paginated,
)
from career_scout.models import JobPosting, SourceHealth, parse_posted_at

SOURCE_ID = "himalayas"
API_URL = "https://himalayas.app/jobs/api"
SEARCH_API_URL = "https://himalayas.app/jobs/api/search"

MAX_PER_PAGE = 20
"""The server ignores any larger ``limit`` (measured: limit=50 → 20 items)."""

DEFAULT_MAX_PAGES = 2
"""≤ 40 newest postings per fetch: deep paging against a 20-item cap is poor yield."""

HARD_MAX_PAGES = 10
"""Ceiling on constructor input so pagination can never become unbounded."""


# --------------------------------------------------------------------------------------
# Pure helpers (no I/O — unit-testable without a client)
# --------------------------------------------------------------------------------------


def select_jobs(payload: Any) -> list[dict[str, Any]]:
    """Return ``payload["jobs"]``, validating the envelope first.

    A 200 whose body is not the documented ``{jobs: [...]}`` shape (an interstitial,
    an error object) is a portal failure, never a legitimate zero-job feed — so it
    raises instead of returning ``[]``, keeping "could not look" out of the list.
    """
    if not isinstance(payload, dict):
        raise TypeError(
            f"himalayas response is not a JSON object: {type(payload).__name__}"
        )
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise TypeError("himalayas response object has no jobs[] list")
    return [job for job in jobs if isinstance(job, dict)]


def prepare_item(job: dict[str, Any]) -> dict[str, Any]:
    """Pure per-item normalisation ahead of model validation.

    - ``source`` must exist *before* ``JobPosting.model_validate`` (the base injects
      it only after validation, where a missing required field would already skip
      the item).
    - ``applicationLink`` is forced into ``url`` so it wins the model's alias order
      over any future detail-page ``url``.
    - a usable ``pubDate`` is tagged as portal-reported date provenance.
    """
    prepared = dict(job)
    prepared["source"] = SOURCE_ID
    link = prepared.get("applicationLink")
    if isinstance(link, str) and link.lower().startswith(("http://", "https://")):
        prepared["url"] = link
    if parse_posted_at(prepared.get("pubDate")) is not None:
        prepared["posted_at_basis"] = "source_reported"
    return prepared


def prepare_items(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply :func:`prepare_item` across one page of raw entries."""
    return [prepare_item(job) for job in jobs]


def build_page_params(page: int, cursor: str | None) -> dict[str, Any]:
    """Query params for one page: measured ``limit``/``offset`` first, then cursor-only.

    ``fetch_paginated`` appends ``?cursor=`` itself once a cursor exists, so offsets
    are never sent alongside one (the API deprecates ``offset``).
    """
    if cursor:
        return {"limit": MAX_PER_PAGE}
    return {"limit": MAX_PER_PAGE, "offset": (page - 1) * MAX_PER_PAGE}


def matches_query(job: JobPosting, query: str) -> bool:
    """Recall-first client-side match — the feed exposes no search parameter (measured).

    Any query token appearing in title or company keeps the job; precision is
    ``rank.py``'s responsibility. An empty query keeps everything.
    """
    tokens = [token for token in query.casefold().split() if token]
    if not tokens:
        return True
    haystack = f"{job.title} {job.company or ''}".casefold()
    return any(token in haystack for token in tokens)


# --------------------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------------------


class HimalayasAdapter(JsonAdapterBase):
    """Cursor-paged Himalayas feed behind the shared portal protocol.

    The httpx client and retry policy are injected (no globals, no singleton). The
    no-arg form exists for offline :meth:`parse` only — callers that :meth:`fetch`
    must inject a client they own and close.
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._max_pages = max(1, min(max_pages, HARD_MAX_PAGES))
        self._page_config = PageConfig(
            max_per_page=MAX_PER_PAGE, max_pages=self._max_pages
        )
        super().__init__(
            SOURCE_ID,
            client or create_http_client(),
            retry_policy=retry_policy,
        )

    # -- required JsonAdapterBase hooks -------------------------------------------------

    def _build_request(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> httpx.Request:
        """First-page GET against the measured endpoint; later pages use ``nextCursor``.

        ``query``/``filters`` cannot shape the request: no search or filter parameter
        on this feed was measured, and inventing one would contradict the recon.
        """
        return self._client.build_request(
            "GET", API_URL, params=build_page_params(1, None)
        )

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        """``jobs[]`` from a response body; a non-JSON body raises, never yields []."""
        return prepare_items(select_jobs(response.json()))

    # -- offline entry point ------------------------------------------------------------

    def parse(self, payload: str | bytes | dict[str, Any]) -> list[JobPosting]:
        """Parse a saved feed body with no network (fixture tests use this)."""
        data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
        return self._normalise_items(prepare_items(select_jobs(data)))

    # -- portal protocol ----------------------------------------------------------------

    async def fetch(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
    ) -> list[JobPosting]:
        """Fetch bounded pages from Himalayas search API when ``query`` is given, else firehose."""
        cleaned_query = query.strip()
        if cleaned_query:
            raw_items: list[dict[str, Any]] = []
            for page in range(1, self._max_pages + 1):
                params: dict[str, Any] = {"q": cleaned_query, "page": page}
                if (
                    filters
                    and isinstance(filters.get("country"), str)
                    and filters["country"].strip()
                ):
                    params["country"] = filters["country"].strip()
                resp = await self._retry.execute_with_response(
                    lambda p=params: self._client.get(SEARCH_API_URL, params=p)
                )
                resp.raise_for_status()
                batch = self._extract_items(resp)
                raw_items.extend(batch)
                if len(batch) < MAX_PER_PAGE:
                    break
            return self._normalise_items(raw_items)

        raw_items = await fetch_paginated(
            self._client,
            API_URL,
            cursor_param="cursor",
            page_config=self._page_config,
            build_params=build_page_params,
            extract_items=self._extract_items,
            retry_policy=self._retry,
        )
        return self._normalise_items(raw_items)

    async def health(self) -> SourceHealth:
        """HEAD the feed endpoint; base maps failures to explicit status + reason."""
        return await check_source_health(
            SOURCE_ID, self._client, API_URL, retry_policy=self._retry
        )
