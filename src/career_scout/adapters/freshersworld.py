"""Freshersworld adapter — HTML-card portal with zero schema.org JobPosting JSON-LD.

Measured against ``tests/fixtures/http/freshersworld_java_developer.html`` (1.5 MB) and a
live probe on 2026-10-18:

- Endpoint ``GET /jobs/jobsearch/<slug>-jobs`` 301-redirects to ``/<slug>-jobs/<id>``; the
  shared client follows redirects, so we build the stable search form.
- The page contains **no JobPosting JSON-LD** (only an ``ItemList``) — the cards are the
  only source, which is the reason this adapter exists. Jina Reader returns 403 for this
  host, so there is deliberately no Jina fallback path; plain httpx + browser UA works.
- Fixture reality: **20 ``.job-container`` cards → 20 unique postings** (the recon doc's
  "387 unique" is the total across several searches, not one page; 97 ``/jobs/`` anchor
  occurrences / 92 unique hrefs on the page are mostly category-nav links).
- ``span.ago-text`` holds ``"N days ago"`` / ``"N months ago"``; the ``"Posted:"`` prefix
  lives in the sibling ``span.job_posted_on``. Relative text is converted to an aware-UTC
  ``posted_at`` anchored to the fetch time; when it cannot be parsed, ``posted_at`` stays
  ``None`` — a date is never invented.
- Every healthy page carries a ``captcha`` token (login modal) and GTM/comScore
  ``<noscript>`` boilerplate, so the challenge detector is deliberately narrower than
  ``models.BLOCK_MARKERS`` and only runs when zero cards parsed.

Server (task 19) contract: ``fetch`` returns ``[]`` only for a genuinely empty result
page; block/challenge pages raise :class:`FreshersworldBlockedError`; network and HTTP
failures raise ``httpx`` errors. Map those to ``SourceHealth(status="blocked" | "unavailable")``
— never present an exception as an empty result.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import httpx
from bs4 import BeautifulSoup

from career_scout.adapters.base import (
    HtmlAdapterBase,
    PortalFetchError,
    RetryPolicy,
    create_http_client,
)
from career_scout.models import (
    JobPosting,
    SourceHealth,
    SourceStatus,
    now_utc,
    to_utc,
)

SOURCE_ID = "freshersworld"

_BASE_URL = "https://www.freshersworld.com"

_HEALTH_PROBE_QUERY = "java"
"""Stable high-volume query for health() — the portal lists thousands of java jobs."""

_NON_SLUG_CHARS = re.compile(r"[^a-z0-9]+")

_AGO_RE = re.compile(r"(\d+)\s*(hour|day|week|month|year)s?\s*ago", re.IGNORECASE)

_UNIT_DELTAS: dict[str, timedelta] = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
    # Portal granularity is coarse ("2 months ago"); approximations only need to be
    # good enough for the 14-day recency window, which these comfortably satisfy.
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}

_TITLE_LESS_SUFFIX = "Less"

_CHALLENGE_MARKERS = (
    "you have been blocked",
    "cf-error",
    "just a moment",
    "attention required",
    "access denied",
)
"""Narrower than models.BLOCK_MARKERS on purpose: "captcha" (login-modal token), "enable
JavaScript" (GTM/comScore noscript) and "403" (CSS pixel values) occur on every healthy
page — measured in the fixture — so including them here would flag real pages as blocked.
Only consulted when a page parsed to zero cards."""


class FreshersworldBlockedError(PortalFetchError):
    """Freshersworld served a block/challenge page instead of job listings."""


# --------------------------------------------------------------------------------------
# Pure helpers (module-level, side-effect free, unit-testable in isolation)
# --------------------------------------------------------------------------------------


def slugify_query(query: str) -> str:
    """Turn a free-text query into the portal's URL slug ('Java Developer' -> 'java-developer')."""
    slug = _NON_SLUG_CHARS.sub("-", query.lower()).strip("-")
    if not slug:
        raise ValueError(f"query {query!r} contains no slug-safe characters")
    return slug


def build_search_url(query: str) -> str:
    """Stable list URL for a query; validated at the boundary (empty slug raises)."""
    return f"{_BASE_URL}/jobs/jobsearch/{slugify_query(query)}-jobs"


def parse_relative_posted_at(text: str | None, *, now: datetime) -> datetime | None:
    """Convert ``"Posted: N days/weeks/months ago"``-style text to an aware-UTC datetime.

    ``now`` is injected so tests are deterministic. Handles singular/plural units,
    ``"today"``, ``"yesterday"`` and ``"just now"``. Returns ``None`` when the text cannot
    be parsed — an unparseable date stays undated rather than becoming a fabrication.
    """
    if not text:
        return None
    normalised = " ".join(text.lower().split())
    anchor = to_utc(now)
    if "just now" in normalised or "today" in normalised:
        return anchor
    if "yesterday" in normalised:
        return anchor - timedelta(days=1)
    match = _AGO_RE.search(normalised)
    if match is None:
        return None
    return anchor - int(match.group(1)) * _UNIT_DELTAS[match.group(2).lower()]


def split_locations(text: str | None) -> list[str]:
    """Card locations arrive comma-joined ("Hyderabad,Bangalore,Chennai"); split them."""
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def clean_title(text: str) -> str:
    """Remove the hidden show-more toggle's label that get_text() appends to every title.

    The ``span.title_less`` toggle ("Less", ``display:none``) sits *inside*
    ``span.wrap-title``, so base's ``get_text(strip=True)`` yields "...HyderabadLess".
    """
    if len(text) <= len(_TITLE_LESS_SUFFIX):
        return text
    return text.removesuffix(_TITLE_LESS_SUFFIX)


def looks_blocked(html: str) -> bool:
    """True when the body carries a genuine block/challenge marker (see _CHALLENGE_MARKERS)."""
    lowered = html.lower()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


def has_results_shell(html: str) -> bool:
    """True when the page carries Freshersworld's ``.jobs-list`` container sentinel."""
    return BeautifulSoup(html, "lxml").select_one(".jobs-list") is not None


def is_fallback_recommendations(html: str) -> bool:
    """True when Freshersworld served its generic fallback page (``Your Search Result`` without pagination)."""
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.select_one("h1")
    h1_text = h1.get_text(" ", strip=True).casefold() if h1 else ""
    return "your search result" in h1_text and soup.select_one(".pagination") is None


def _with_derived_fields(
    postings: list[JobPosting], *, now: datetime
) -> list[JobPosting]:
    """Attach relative-text dates, split locations, clean titles (frozen models: copy)."""
    derived: list[JobPosting] = []
    for job in postings:
        posted_at = parse_relative_posted_at(job.raw_posted_text, now=now)
        derived.append(
            job.model_copy(
                update={
                    "posted_at": posted_at,
                    "posted_at_basis": (
                        "derived_from_relative_text" if posted_at else "unknown"
                    ),
                    "locations": split_locations(
                        job.locations[0] if job.locations else None
                    ),
                    "title": clean_title(job.title),
                }
            )
        )
    return derived


def _status_for_http(code: int) -> tuple[SourceStatus, str]:
    """Map a non-2xx status the same way base.check_source_health does (consistency)."""
    if code == 401:
        return "needs_login", f"Authentication required (HTTP {code})"
    if code == 403:
        return "blocked", f"Access forbidden (HTTP {code})"
    if code == 404:
        return "unavailable", f"Endpoint not found (HTTP {code})"
    if code >= 500:
        return "unavailable", f"Server error (HTTP {code})"
    return "error", f"Unexpected HTTP {code}"


# --------------------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------------------


class FreshersworldAdapter(HtmlAdapterBase):
    """Parses the measured search-page card structure; no JSON-LD exists to fall back to."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        # Constructor injection, no global singleton: tests pass a MockTransport client.
        # The per-instance default uses base's ClientConfig, whose User-Agent is already
        # Chrome-like — Freshersworld rejects the default python-httpx UA, so an injected
        # client must send a browser UA too.
        super().__init__(
            SOURCE_ID, client or create_http_client(), retry_policy=retry_policy
        )

    @property
    def _selectors(self) -> dict[str, str]:
        # Measured hit rates on the fixture: every selector below matched 20/20 cards.
        # All keys must be present AND syntactically valid — base calls card.select() on
        # each and bs4 raises SelectorSyntaxError on an empty string (which base's
        # per-card try/except would turn into zero results).
        return {
            "card": ".job-container",
            "title": ".wrap-title",
            "company": "h3.company-name",  # recon: "class containing comp" -> company-name
            "url": ".view-apply-button a",
            "date": ".ago-text",  # "N days ago"; "Posted:" lives in the sibling .job_posted_on
            "location": ".job-location",
            # The portal's own skills class; search cards carry none (0/20 in the fixture).
            "skills": ".eligibility-skills",
            "description": ".desc",  # the dated SEO blurb, e.g. "18 October 2026 - Apply..."
        }

    @property
    def _base_url(self) -> str:
        return _BASE_URL

    def _build_list_url(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> str:
        # filters: the measured search URL has no server-side filter parameters; accepted
        # for protocol compatibility and intentionally unused.
        return build_search_url(query)

    def parse(self, html: str, *, now: datetime | None = None) -> list[JobPosting]:
        """Offline entry point: raw HTML in, normalised postings out.

        ``now`` anchors the relative "Posted: N days ago" text so tests are deterministic;
        it defaults to the real clock for live use.
        """
        return _with_derived_fields(
            self._parse_html_cards(html), now=to_utc(now) if now else now_utc()
        )

    async def fetch(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
    ) -> list[JobPosting]:
        url = self._build_list_url(query, filters)
        request = self._client.build_request("GET", url)

        async def _do_request() -> httpx.Response:
            return await self._client.send(request)

        response = await self._retry.execute_with_response(_do_request)
        response.raise_for_status()

        postings = self.parse(response.text)
        if not postings:
            if looks_blocked(response.text):
                # Never let a challenge page masquerade as "no jobs found".
                raise FreshersworldBlockedError(
                    "blocked",
                    "Freshersworld served a block or challenge page",
                    http_status=response.status_code,
                )
            if not has_results_shell(response.text):
                raise PortalFetchError(
                    "error",
                    "Freshersworld page missing .jobs-list sentinel (layout drift)",
                    http_status=response.status_code,
                )
            return []
        if is_fallback_recommendations(response.text):
            return []
        return postings

    async def health(self) -> SourceHealth:
        """GET a stable query and report what actually came back (challenge pages included)."""
        url = self._build_list_url(_HEALTH_PROBE_QUERY, None)
        started = now_utc()
        request = self._client.build_request("GET", url)

        try:
            response = await self._retry.execute_with_response(
                lambda: self._client.send(request)
            )
        except httpx.HTTPError as exc:
            return SourceHealth(
                source=SOURCE_ID,
                status="unavailable",
                reason=f"{type(exc).__name__}: {exc}",
                endpoint=url,
                elapsed_ms=(now_utc() - started).total_seconds() * 1000,
            )

        elapsed_ms = (now_utc() - started).total_seconds() * 1000
        if response.status_code == 200:
            return self._health_from_body(url, response.text, elapsed_ms)
        status, reason = _status_for_http(response.status_code)
        return SourceHealth(
            source=SOURCE_ID,
            status=status,
            reason=reason,
            endpoint=url,
            http_status=response.status_code,
            elapsed_ms=elapsed_ms,
        )

    def _health_from_body(
        self, endpoint: str, html: str, elapsed_ms: float
    ) -> SourceHealth:
        """A 200 is only 'ok' when the page actually contains parseable job cards."""
        count = len(self._parse_html_cards(html))
        if count and not is_fallback_recommendations(html):
            status: SourceStatus = "ok"
            reason = f"GET returned 200 with {count} parseable job cards"
        elif count:
            status = "empty"
            count = 0
            reason = (
                "GET returned 200 with fallback recommendations only (no search match)"
            )
        elif looks_blocked(html):
            status = "blocked"
            reason = (
                "GET returned 200 but the body is a block/challenge page (0 job cards)"
            )
        elif not has_results_shell(html):
            status = "error"
            reason = (
                "GET returned 200 but is missing .jobs-list sentinel (layout drift)"
            )
        else:
            status = "empty"
            reason = (
                "GET returned 200 and the page parsed cleanly but contained 0 job cards"
            )
        return SourceHealth(
            source=SOURCE_ID,
            status=status,
            reason=reason,
            endpoint=endpoint,
            http_status=200,
            posting_count=count,
            elapsed_ms=elapsed_ms,
        )
