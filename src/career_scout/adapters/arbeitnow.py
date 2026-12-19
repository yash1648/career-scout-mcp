"""Arbeitnow adapter — the free, keyless JSON feed measured in docs/PORTAL-RECON.md.

Endpoint: ``GET https://www.arbeitnow.com/api/job-board-api`` (no auth). Rows live in
``data[]`` with ``{title, company_name, location, url, job_types[], tags[]}`` plus a
UNIX ``created_at`` epoch, which is converted to an aware UTC datetime before it ever
reaches ``JobPosting.posted_at``.

The feed exposes no server-side search parameter (measured), so ``query`` is accepted
for protocol compatibility only: relevance filtering belongs to rank.py, not the
transport.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from typing import Any

import httpx

from career_scout.models import (
    JobPosting,
    SourceHealth,
    SourceStatus,
    coerce_str_list,
    normalize_skills,
    now_utc,
    parse_posted_at,
)

from .base import JsonAdapterBase, RetryPolicy, create_http_client

SOURCE_ID = "arbeitnow"
ENDPOINT = "https://www.arbeitnow.com/api/job-board-api"

_TAG_PATTERN = re.compile(r"<[^>]+>")
_WS_PATTERN = re.compile(r"\s+")


# --------------------------------------------------------------------------------------
# Pure helpers (module level, side-effect free, unit-testable in isolation)
# --------------------------------------------------------------------------------------


def clean_description(raw: Any) -> str | None:
    """Turn the feed's HTML-escaped markup into plain text, or ``None`` when empty.

    Arbeitnow ships ``description`` as escaped HTML; the base class caps descriptions
    at 4 KB, and that budget is far more useful spent on readable prose than on
    ``<span>`` attributes.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = _TAG_PATTERN.sub(" ", html.unescape(raw))
    return _WS_PATTERN.sub(" ", text).strip() or None


def extract_data_items(payload: Any) -> list[dict[str, Any]]:
    """Pull ``data[]`` out of the payload; raise on an unexpected shape so a malformed
    200 can never masquerade as "no jobs found" (the empty-vs-failed distinction lives
    in ``SourceHealth``, never in a silent empty list)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise TypeError(
            "arbeitnow payload has no data[] list; refusing to report 0 jobs"
        )
    return [item for item in payload["data"] if isinstance(item, dict)]


def map_item(item: dict[str, Any]) -> dict[str, Any]:
    """Map one raw feed row onto ``JobPosting`` field names (base class validates next).

    - ``created_at`` (unix epoch) → aware-UTC ``posted_at``; basis is ``source_reported``.
    - ``tags[]`` → ``skill_hints`` through ``models.normalize_skills`` (raw ``tags`` are
      kept verbatim for provenance; ``job_types[]`` stays separate as employment type).
    - ``source`` must be injected here: ``JobPosting.source`` is required and the feed
      does not carry it, so without this the base class would drop every row.
    """
    posted_at = parse_posted_at(item.get("created_at"))
    return {
        **item,
        "source": SOURCE_ID,
        "description": clean_description(item.get("description")),
        "posted_at": posted_at,
        "posted_at_basis": "source_reported" if posted_at else "unknown",
        "skill_hints": normalize_skills(coerce_str_list(item.get("tags"))),
    }


def select_page(filters: dict[str, Any] | None) -> int | None:
    """Validate the single measured pagination knob (``?page=N``); ``None`` when absent.

    Invalid input raises instead of silently fetching page 1 — a typo'd filter must not
    quietly widen the fetch.
    """
    if not filters or filters.get("page") is None:
        return None
    raw = filters["page"]
    try:
        page = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"arbeitnow filters['page'] must be a positive int, got {raw!r}"
        ) from exc
    if isinstance(raw, bool) or page < 1:
        raise ValueError(
            f"arbeitnow filters['page'] must be a positive int, got {raw!r}"
        )
    return page


def classify_http_status(code: int) -> tuple[SourceStatus, str]:
    """Map a non-2xx status onto the SourceHealth vocabulary with the exact reason."""
    if code == 401:
        return "needs_login", f"Authentication required (HTTP {code})"
    if code == 403:
        return "blocked", f"Access forbidden (HTTP {code})"
    if code == 404:
        return "unavailable", f"Endpoint not found (HTTP {code})"
    if code >= 500:
        return "unavailable", f"Server error (HTTP {code})"
    return "error", f"Unexpected HTTP {code}"


def classify_exception(exc: Exception) -> tuple[SourceStatus, str]:
    """Map a transport failure onto SourceHealth with the exact error text preserved."""
    if isinstance(exc, httpx.TimeoutException):
        return "unavailable", f"Request timeout: {exc}"
    if isinstance(exc, httpx.HTTPError):
        return "unavailable", f"Network error: {exc}"
    return "error", f"Unexpected error: {exc}"


def posting_count(response: httpx.Response) -> int | None:
    """Rows in ``data[]``, or ``None`` when a 200 body is not the feed (never a silent 0)."""
    try:
        return len(extract_data_items(response.json()))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------------------


class ArbeitnowAdapter(JsonAdapterBase):
    """Adapter for the keyless arbeitnow job-board JSON API (one page per fetch)."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        """Explicit DI: inject the shared client and retry policy when you own them.

        With no client injected, a fresh per-instance one is created from the base
        ``ClientConfig`` defaults (no globals, no singleton) so offline ``parse`` use
        needs no plumbing; injected clients stay caller-owned, created ones are closed
        by ``aclose()``.
        """
        self._owns_client = client is None
        resolved = client if client is not None else create_http_client()
        super().__init__(SOURCE_ID, resolved, retry_policy=retry_policy)

    async def aclose(self) -> None:
        """Close the client only when this adapter created it."""
        if self._owns_client:
            await self._client.aclose()

    def _build_request(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> httpx.Request:
        """GET the feed — one bounded request per fetch, shared client timeouts.

        ``query`` is deliberately unused (the portal has no search parameter, measured);
        ``filters={"page": N}`` selects the portal's own ``?page=`` pagination.
        """
        page = select_page(filters)
        params = {"page": page} if page is not None else None
        return self._client.build_request("GET", ENDPOINT, params=params)

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        """``data[]`` rows mapped onto JobPosting names; raises on a shape mismatch."""
        return [map_item(item) for item in extract_data_items(response.json())]

    def parse(self, body: str | bytes) -> list[JobPosting]:
        """Offline parse of a saved fixture body — no network, same mapping as fetch()."""
        text = (
            body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
        )
        return self._normalise_items(
            map_item(item) for item in extract_data_items(json.loads(text))
        )

    async def health(self) -> SourceHealth:
        """GET the feed once and report honestly: ``ok`` with the posting count,
        ``empty`` when ``data[]`` is genuinely vacant, ``unavailable``/``error`` with
        the exact cause. Never raises — health is the channel failures surface on."""
        start = now_utc()
        try:
            response = await self._retry.execute_with_response(
                lambda: self._client.get(ENDPOINT)
            )
        except Exception as exc:  # noqa: BLE001 — health reports errors, never raises
            status, reason = classify_exception(exc)
            return self._health(status, reason, start=start)
        return self._health_from_response(response, start)

    def _health_from_response(
        self, response: httpx.Response, start: datetime
    ) -> SourceHealth:
        """Classify a completed response: HTTP failure, wrong body, empty feed, or ok."""
        code = response.status_code
        if code >= 400:
            status, reason = classify_http_status(code)
            return self._health(status, reason, start=start, http_status=code)
        count = posting_count(response)
        if count is None:
            reason = (
                f"HTTP {code} but the body was not the expected arbeitnow JSON feed"
            )
            return self._health("error", reason, start=start, http_status=code)
        if count == 0:
            reason = "endpoint answered but data[] held zero postings"
            return self._health("empty", reason, start=start, http_status=code)
        return self._health(
            "ok",
            f"GET {ENDPOINT} returned {count} postings",
            start=start,
            http_status=code,
            posting_count=count,
        )

    def _health(
        self,
        status: SourceStatus,
        reason: str,
        *,
        start: datetime,
        http_status: int | None = None,
        posting_count: int = 0,
    ) -> SourceHealth:
        """Assemble SourceHealth with elapsed time measured from ``start``."""
        elapsed_ms = (now_utc() - start).total_seconds() * 1000
        return SourceHealth(
            source=self.source_id,
            status=status,
            reason=reason,
            endpoint=ENDPOINT,
            http_status=http_status,
            posting_count=posting_count,
            elapsed_ms=elapsed_ms,
        )
