"""Hirist adapter — search-level cards only; detail pages are browser-only.

Measured 2026-10-18 against ``tests/fixtures/http/hirist_java_spring_boot.html`` and live
probes (httpx with Chrome/Googlebot/bingbot UAs, cookies and ``?page=`` variants, plus a
headless-Chromium render):

- Endpoint ``GET /search/<slug>-jobs`` (location form ``/search/<slug>-jobs-in-<city>``),
  paging via ``?page=N``, and a Chrome-like User-Agent because the host guards bots.
- **The saved fixture contains ZERO job cards.** ``__NEXT_DATA__`` carries ``"jobfeed":[]``
  and ``"totalJobs":0``, the ``ItemList`` has ``numberOfItems:0``, and the results area is 60
  skeletons plus ``You need to enable JavaScript to run this app.``. The recon doc's "252
  unique" is a rendered-DOM total across searches, never a per-page fixture count.
- Every raw HTTP response is that same pre-hydration shell — the listings hydrate in the
  browser from the companion feed ``gladiator.hirist.tech/job/search`` (measured: no auth,
  50 postings/page, ``totalPages``/``hasMore``). A rendered search page carries **20 cards**
  whose structure is ``div.joblist-card-v2`` with stable ``data-testid`` hooks:
  ``job_title``, ``job_experience`` ("4 - 8 yrs"), ``job_location`` ("Pune",
  "Noida/Gurgaon/Gurugram"), ``job_tag_N``, ``date_posted`` ("Posted 4 days ago") and
  occasionally ``job_salary`` ("65-80 LPA"). Those hooks are the selectors below.
- ``fetch`` therefore keeps the search page as the primary source and, only when the page is
  recognisably that pre-hydration shell, reads the same search's own feed — the data those
  cards render from. Detail pages (``/j/<slug>-<id>``) are never requested. Pass
  ``feed_fallback=False`` to disable the feed path.
- A healthy page legitimately contains the words ``captcha`` (botDetection flags) and
  ``enable JavaScript`` (noscript), so the challenge check is deliberately narrower than
  ``models.BLOCK_MARKERS`` and only runs when zero cards parsed. Jina Reader 403s this host,
  so there is no Jina fallback.

Server (task 19) contract: ``fetch`` returns ``[]`` only for a genuinely empty result;
``HiristBlockedError`` marks a challenge page; ``HiristRenderedOnlyError`` marks a shell when
the feed fallback is disabled; network/HTTP failures propagate as ``httpx`` errors. Map those
to ``SourceHealth(status="blocked" | "unavailable")`` — never present an exception as "no
jobs". ``health`` never reports ``ok``/``empty`` for a page it could not actually read.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from pydantic import ValidationError

from career_scout.adapters.base import (
    HtmlAdapterBase,
    PortalFetchError,
    RetryPolicy,
    batch_fetch_error,
    create_http_client,
)
from career_scout.models import (
    JobPosting,
    SourceHealth,
    SourceStatus,
    now_utc,
    parse_posted_at,
    to_utc,
)

SOURCE_ID = "hirist"

_BASE_URL = "https://www.hirist.tech"

_FEED_URL = "https://gladiator.hirist.tech/job/search"
"""Companion JSON feed the search page's own cards hydrate from (measured, no auth)."""

_HEALTH_PROBE_QUERY = "java"
"""Stable high-volume probe query; the portal reports 721 java postings."""

_DEFAULT_MAX_PAGES = 2
"""Bounded paging: the feed serves 50 postings per page, so two pages stay polite."""

_FEED_FILTER_PARAMS = ("minexp", "maxexp", "locations", "posting")
"""Only measured feed parameters are forwarded — ``location``/``loc`` return HTTP 500."""

_NON_SLUG_CHARS = re.compile(r"[^a-z0-9]+")

_AGO_RE = re.compile(r"(\d+)\s*(hour|day|week|month|year)s?\s*ago", re.IGNORECASE)

_UNIT_DELTAS: dict[str, timedelta] = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
    # Portal granularity is coarse ("1 month ago"); the approximations only need to be good
    # enough for the 14-day recency window, which they comfortably are.
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}

_EXPERIENCE_RANGE_RE = re.compile(
    r"(\d+)\s*(?:-|–|—|to)\s*(\d+)\s*(?:yrs?|years?)", re.IGNORECASE
)

_EXPERIENCE_SINGLE_RE = re.compile(r"(\d+)\s*\+?\s*yrs?", re.IGNORECASE)

_FRESHER_RE = re.compile(r"\bfreshers?\b", re.IGNORECASE)

_LOCATION_SPLIT_RE = re.compile(r"[/,]")

_CHALLENGE_MARKERS = (
    "you have been blocked",
    "cf-error",
    "just a moment",
    "attention required",
    "access denied",
)
"""Narrower than ``models.BLOCK_MARKERS`` on purpose: "captcha" (botDetection flags) and
"enable JavaScript" (noscript banner) occur on every healthy page — measured — so including
them would flag real pages as blocked. Only consulted when zero cards parsed."""

_JOB_LINK_SELECTOR = 'a[href*="/j/"]'

_EXPERIENCE_SELECTOR = '[data-testid="job_experience"]'

_SALARY_SELECTOR = '[data-testid="job_salary"]'


class HiristBlockedError(PortalFetchError):
    """Hirist served a block/challenge page instead of search results."""


class HiristRenderedOnlyError(PortalFetchError):
    """The search page is client-rendered and the feed fallback was disabled."""


# --------------------------------------------------------------------------------------
# Pure helpers (module-level, side-effect free, unit-testable in isolation)
# --------------------------------------------------------------------------------------


def slugify_query(text: str) -> str:
    """Turn free text into a Hirist slug ('Java Spring Boot' -> 'java-spring-boot')."""
    slug = _NON_SLUG_CHARS.sub("-", text.lower()).strip("-")
    if not slug:
        raise ValueError(f"text {text!r} contains no slug-safe characters")
    return slug


def build_search_url(
    query: str, *, location: str | None = None, page: int | None = None
) -> str:
    """Measured search URL; ``page`` is 1-based and omitted for the first page."""
    slug = f"{slugify_query(query)}-jobs"
    if location:
        slug = f"{slug}-in-{slugify_query(location)}"
    url = f"{_BASE_URL}/search/{slug}"
    return f"{url}?page={page}" if page and page > 1 else url


def build_feed_params(
    query: str, filters: dict[str, Any] | None, page: int
) -> dict[str, Any]:
    """Measured feed parameters for one page (the feed is 0-based and rejects extras)."""
    params: dict[str, Any] = {"query": query, "page": page}
    source = filters or {}
    for key in _FEED_FILTER_PARAMS:
        value = source.get(key)
        if value is None and key == "locations":
            value = source.get("location")
        if value is not None:
            params[key] = value
    return params


def parse_experience_range(text: str | None) -> tuple[float | None, float | None]:
    """Parse a card's band ("4 - 8 yrs") into ``(min, max)``; never invents a band.

    A malformed inverted band is normalised to ``(min, None)`` rather than dropped, so one
    bad portal row cannot cost a real posting (frozen ``model_copy`` updates skip the model's
    ordering validator).
    """
    if not text:
        return None, None
    normalised = " ".join(text.split())
    match = _EXPERIENCE_RANGE_RE.search(normalised)
    if match:
        low, high = float(match.group(1)), float(match.group(2))
        return (low, None) if high < low else (low, high)
    if _FRESHER_RE.search(normalised):
        return 0.0, 0.0
    single = _EXPERIENCE_SINGLE_RE.search(normalised)
    if single:
        return float(single.group(1)), None
    return None, None


def parse_relative_posted_at(text: str | None, *, now: datetime) -> datetime | None:
    """Convert ``"Posted N days/weeks/months ago"``-style text to an aware-UTC datetime.

    ``now`` is injected so tests are deterministic. Handles singular/plural units,
    ``"today"``, ``"yesterday"``, ``"just now"`` and ``"N hours ago"``. Returns ``None`` when
    the text cannot be parsed — an unparseable date stays undated rather than fabricated.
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
    """Card locations arrive slash/comma-joined ("Noida/Gurgaon/Gurugram") — split them."""
    if not text:
        return []
    return [part.strip() for part in _LOCATION_SPLIT_RE.split(text) if part.strip()]


def clean_job_url(href: str) -> str:
    """Absolutise a card href and drop the position/tracking query ("?ref=..&jobPos=2")."""
    parts = urlsplit(urljoin(_BASE_URL, href))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def looks_blocked(html: str) -> bool:
    """True when the body carries a genuine challenge marker (see ``_CHALLENGE_MARKERS``)."""
    lowered = html.lower()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


def is_client_rendered_shell(html: str) -> bool:
    """True for the pre-hydration shell every raw response carries (measured)."""
    return "__NEXT_DATA__" in html and '"jobfeed"' in html


def format_experience_band(low: float | None, high: float | None) -> str | None:
    """Render a parsed band as the portal phrases it ("4 - 8 yrs"); ``None`` when unknown."""
    if low is None and high is None:
        return None
    if low is None:
        return f"up to {high:g} yrs"
    if high is None or high == low:
        return f"{low:g} yrs"
    return f"{low:g} - {high:g} yrs"


def dedup_by_url(postings: list[JobPosting]) -> list[JobPosting]:
    """Keep the first posting per canonical URL (the pipeline's dedup key)."""
    seen: set[str] = set()
    unique: list[JobPosting] = []
    for job in postings:
        canonical = job.canonical_url
        if canonical in seen:
            continue
        seen.add(canonical)
        unique.append(job)
    return unique


def _card_text(card: Any, selector: str) -> str | None:
    """Read one card element's text, or ``None`` when it is not rendered on that card."""
    element = card.select_one(selector)
    return element.get_text(" ", strip=True) or None if element else None


def _as_float(value: Any) -> float | None:
    """Numeric portal value -> float; booleans and non-numbers become ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _named(items: Any) -> list[str]:
    """Collect ``name`` strings from a list of portal objects (locations, tags)."""
    if not isinstance(items, list):
        return []
    names = (item.get("name") for item in items if isinstance(item, dict))
    return [name for name in names if isinstance(name, str) and name.strip()]


def _feed_experience(raw: dict[str, Any]) -> tuple[float | None, float | None]:
    """Feed ``min``/``max`` years -> ordered band (never a band that would fail validation)."""
    low, high = _as_float(raw.get("min")), _as_float(raw.get("max"))
    if low is not None and high is not None and high < low:
        return low, None
    return low, high


def _feed_company(raw: dict[str, Any]) -> str | None:
    """Company name from ``companyData``; ``None`` when the portal hides it."""
    company = raw.get("companyData")
    name = company.get("companyName") if isinstance(company, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _feed_job_to_posting(raw: dict[str, Any]) -> JobPosting | None:
    """Map one feed entry to a JobPosting; ``source`` is set before validation.

    ``JobPosting.source`` is required and validation runs before any metadata injection, so a
    row built without it is silently dropped — the trap subtask 09 hit. A row that still does
    not validate (no title, relative URL, inverted band) is skipped, never faked.
    """
    title, url = raw.get("title"), raw.get("jobDetailUrl")
    if not isinstance(title, str) or not title.strip():
        return None
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return None
    low, high = _feed_experience(raw)
    posted_at = parse_posted_at(raw.get("createdTimeMs") or raw.get("createdTime"))
    try:
        return JobPosting(
            source=SOURCE_ID,
            source_id=str(raw.get("refJobId") or raw.get("id") or "").strip() or None,
            title=title,
            company=_feed_company(raw),
            url=url,
            posted_at=posted_at,
            posted_at_basis="source_reported" if posted_at else "unknown",
            locations=_named(raw.get("locations")),
            skill_hints=_named(raw.get("tags")),
            min_years_experience=low,
            max_years_experience=high,
            raw_experience_text=format_experience_band(low, high),
            is_remote=True if raw.get("workFromHome") == 1 else None,
        )
    except (ValidationError, ValueError):
        return None


def _with_relative_date(job: JobPosting, now: datetime) -> JobPosting:
    """Attach the card's relative date text as an aware-UTC ``posted_at`` (frozen: copy)."""
    posted_at = parse_relative_posted_at(job.raw_posted_text, now=now)
    return job.model_copy(
        update={
            "posted_at": posted_at,
            "posted_at_basis": (
                "derived_from_relative_text" if posted_at else "unknown"
            ),
        }
    )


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


def _elapsed_ms(started: datetime) -> float:
    return (now_utc() - started).total_seconds() * 1000


# --------------------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------------------


class HiristAdapter(HtmlAdapterBase):
    """Search-level Hirist adapter; the module docstring states the measured reality."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        max_pages: int = _DEFAULT_MAX_PAGES,
        feed_fallback: bool = True,
    ) -> None:
        # Constructor injection, no global singleton: tests pass a MockTransport client.
        # The per-instance default uses base's ClientConfig, whose User-Agent is already
        # Chrome-like — this host rejects a default library UA, so an injected client must
        # send a browser UA too.
        super().__init__(
            SOURCE_ID, client or create_http_client(), retry_policy=retry_policy
        )
        self._max_pages = max(1, max_pages)
        self._feed_fallback = feed_fallback

    @property
    def _selectors(self) -> dict[str, str]:
        # Measured on a rendered search page (20/20 cards for every hook below).
        # ``data-testid`` attributes are the portal's own test contract, hence the most
        # stable selectors available; the emotion class suffixes (mui-style-*) change per
        # build. Search cards never render a company name or description, so their selectors
        # are valid but match nothing and the base yields None — never an invented value.
        # Every key must be a syntactically valid selector: base calls card.select_one()
        # on each (and card.select() for skills), and soupsieve raises on an empty string,
        # which base's per-card try/except would turn into zero results.
        return {
            "card": "div.joblist-card-v2",
            "title": '[data-testid="job_title"]',
            "company": '[data-testid="company_name"]',
            "url": _JOB_LINK_SELECTOR,
            "date": '[data-testid="date_posted"]',
            "location": '[data-testid="job_location"]',
            "skills": '[data-testid^="job_tag_"]',
            "description": '[data-testid="job_description"]',
        }

    @property
    def _base_url(self) -> str:
        return _BASE_URL

    def _build_list_url(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> str:
        source = filters or {}
        location = source.get("location") or source.get("locations")
        page = source.get("page")
        return build_search_url(
            query,
            location=location if isinstance(location, str) else None,
            page=page if isinstance(page, int) else None,
        )

    def _extract_from_card(
        self, card: Any, selectors: dict[str, str]
    ) -> JobPosting | None:
        """Base card fields plus the two hooks base does not know: experience and salary."""
        job = super()._extract_from_card(card, selectors)
        if job is None:
            return None
        # base copies without validation, so the band is normalised in the pure helper.
        low, high = parse_experience_range(_card_text(card, _EXPERIENCE_SELECTOR))
        return job.model_copy(
            update={
                "url": clean_job_url(job.url),
                "locations": split_locations(
                    job.locations[0] if job.locations else None
                ),
                "min_years_experience": low,
                "max_years_experience": high,
                "raw_experience_text": _card_text(card, _EXPERIENCE_SELECTOR),
                "salary_text": _card_text(card, _SALARY_SELECTOR),
            }
        )

    def parse(self, html: str, *, now: datetime | None = None) -> list[JobPosting]:
        """Offline entry point: raw HTML in, normalised postings out.

        The saved fixture is the pre-hydration shell, so this yields **0** postings for it —
        the real measured count. ``now`` anchors the relative "Posted N days ago" text so
        tests are deterministic; it defaults to the real clock for live use.
        """
        anchor = to_utc(now) if now else now_utc()
        return [
            _with_relative_date(job, anchor) for job in self._parse_html_cards(html)
        ]

    async def fetch(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
    ) -> list[JobPosting]:
        """Search the portal; ``[]`` means genuinely nothing matched, never "could not look"."""
        url = self._build_list_url(query, filters)
        response = await self._get(url)
        postings = self.parse(response.text)
        if postings:
            return postings
        if looks_blocked(response.text):
            raise HiristBlockedError(
                "blocked",
                "Hirist served a block or challenge page",
                http_status=response.status_code,
            )
        if not self._feed_fallback:
            raise HiristRenderedOnlyError(
                "unavailable",
                "search page is a pre-hydration shell and feed fallback is disabled",
            )
        # The search page is the hydrated-only shell; read its own JSON feed instead.
        return await self._fetch_feed(query, filters)

    async def health(self) -> SourceHealth:
        """GET a stable query and report what actually came back (shells included)."""
        url = self._build_list_url(_HEALTH_PROBE_QUERY, None)
        started = now_utc()
        try:
            response = await self._get(url)
        except httpx.HTTPError as exc:
            return SourceHealth(
                source=SOURCE_ID,
                status="unavailable",
                reason=f"{type(exc).__name__}: {exc}",
                endpoint=url,
                elapsed_ms=_elapsed_ms(started),
            )
        if response.status_code != 200:
            status, reason = _status_for_http(response.status_code)
            return SourceHealth(
                source=SOURCE_ID,
                status=status,
                reason=reason,
                endpoint=url,
                http_status=response.status_code,
                elapsed_ms=_elapsed_ms(started),
            )
        return await self._health_from_body(url, response.text, started)

    async def _get(
        self, url: str, *, params: dict[str, Any] | None = None
    ) -> httpx.Response:
        """One retried GET through the injected client, raising on HTTP errors."""
        request = self._client.build_request("GET", url, params=params)
        response = await self._retry.execute_with_response(
            lambda: self._client.send(request)
        )
        response.raise_for_status()
        return response

    async def _fetch_feed(
        self, query: str, filters: dict[str, Any] | None
    ) -> list[JobPosting]:
        """Read the search's own companion feed (bounded pages), never a detail page."""
        collected: list[JobPosting] = []
        for page in range(self._max_pages):
            try:
                response = await self._get(
                    _FEED_URL, params=build_feed_params(query, filters, page)
                )
                payload = _feed_payload(response)
                items = payload["data"]
                jobs = _feed_postings(items)
                if items and not jobs:
                    raise PortalFetchError(
                        "error",
                        "Hirist companion feed contained no valid jobs",
                        http_status=response.status_code,
                    )
            except (PortalFetchError, httpx.HTTPError) as exc:
                if collected:
                    raise batch_fetch_error(
                        "Hirist feed pages", page + 1, [exc], dedup_by_url(collected)
                    ) from exc
                raise
            collected.extend(jobs)
            if not items or not payload.get("hasMore"):
                break
        return dedup_by_url(collected)

    async def _health_from_body(
        self, endpoint: str, html: str, started: datetime
    ) -> SourceHealth:
        """A 200 is only 'ok' when the body actually carries (or feeds) parseable postings."""
        count = len(self._parse_html_cards(html))
        if count:
            return self._health(
                endpoint,
                "ok",
                f"GET returned 200 with {count} job cards",
                count,
                started,
            )
        if looks_blocked(html):
            return self._health(
                endpoint,
                "blocked",
                "GET returned 200 but the body is a block/challenge page (0 job cards)",
                0,
                started,
            )
        if is_client_rendered_shell(html):
            return await self._health_for_shell(endpoint, started)
        return self._health(
            endpoint,
            "empty",
            "GET returned 200 and the page parsed cleanly but contained 0 job cards",
            0,
            started,
        )

    async def _health_for_shell(self, endpoint: str, started: datetime) -> SourceHealth:
        """The search HTML is pre-hydration; the companion feed decides the real status."""
        if not self._feed_fallback:
            return self._health(
                endpoint,
                "unavailable",
                (
                    "search page is client-rendered (jobfeed empty in embedded data); raw "
                    "HTML carries 0 job cards and the feed fallback is disabled"
                ),
                0,
                started,
            )
        try:
            postings = await self._fetch_feed(_HEALTH_PROBE_QUERY, None)
        except PortalFetchError as exc:
            return SourceHealth(
                source=SOURCE_ID,
                status=exc.status,
                reason=exc.reason,
                endpoint=_FEED_URL,
                http_status=exc.http_status,
                posting_count=len(exc.jobs),
                elapsed_ms=_elapsed_ms(started),
            )
        except httpx.HTTPError as exc:
            return SourceHealth(
                source=SOURCE_ID,
                status="unavailable",
                reason=(
                    "search page is client-rendered and the companion feed failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
                endpoint=_FEED_URL,
                elapsed_ms=_elapsed_ms(started),
            )
        if postings:
            reason = (
                "search page is client-rendered; the companion feed returned "
                f"{len(postings)} postings"
            )
            return self._health(_FEED_URL, "ok", reason, len(postings), started)
        return self._health(
            _FEED_URL,
            "empty",
            "search page is client-rendered; the companion feed returned 0 postings",
            0,
            started,
        )

    def _health(
        self,
        endpoint: str,
        status: SourceStatus,
        reason: str,
        posting_count: int,
        started: datetime,
    ) -> SourceHealth:
        return SourceHealth(
            source=SOURCE_ID,
            status=status,
            reason=reason,
            endpoint=endpoint,
            http_status=200,
            posting_count=posting_count,
            elapsed_ms=_elapsed_ms(started),
        )


def _feed_payload(response: httpx.Response) -> dict[str, Any]:
    """Decode the feed; require the data array even when it is empty."""
    try:
        payload = response.json()
    except ValueError:
        if looks_blocked(response.text):
            raise HiristBlockedError(
                "blocked",
                "Hirist companion feed served a block or challenge page",
                http_status=response.status_code,
            ) from None
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise PortalFetchError(
            "error",
            "Hirist companion feed is missing its data array",
            http_status=response.status_code,
        )
    return payload


def _feed_postings(items: list[Any]) -> list[JobPosting]:
    """Map feed entries to postings, discarding the ones that do not validate."""
    return [
        posting
        for posting in (
            _feed_job_to_posting(item) for item in items if isinstance(item, dict)
        )
        if posting is not None
    ]
