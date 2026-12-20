"""Shared adapter contract and HTTP client for career-scout-mcp portals.

Defines the common PortalAdapter protocol, a configurable httpx client with
timeouts/retries/polite headers, and helpers for JSON and HTML adapters.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urljoin

import httpx
from pydantic import ValidationError

from career_scout.models import (
    JobPosting,
    SourceHealth,
    SourceStatus,
    now_utc,
)
from career_scout.net_security import SSRFSafeHTTPTransport

logger = logging.getLogger(__name__)


async def communicate_with_timeout(
    process: asyncio.subprocess.Process,
    timeout: float,
) -> tuple[bytes, bytes]:
    """Bound a CLI call and reap its owned child on timeout or cancellation."""
    try:
        return await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        with suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=1)
        raise


class PortalFetchError(RuntimeError):
    """A failed fetch, optionally with usable jobs from successful subrequests."""

    def __init__(
        self,
        status: SourceStatus,
        reason: str,
        *,
        http_status: int | None = None,
        jobs: list[JobPosting] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.http_status = http_status
        self.jobs = jobs if jobs is not None else []


def http_fetch_error(code: int) -> PortalFetchError:
    """Translate HTTP failure evidence without including URLs or remote bodies."""
    if code == 401:
        return PortalFetchError(
            "needs_login", f"Authentication required (HTTP {code})", http_status=code
        )
    if code in (403, 407, 429, 451):
        reason = "Rate limited" if code == 429 else "Access denied"
        return PortalFetchError("blocked", f"{reason} (HTTP {code})", http_status=code)
    if code in (404, 410) or code >= 500:
        return PortalFetchError(
            "unavailable", f"Endpoint unavailable (HTTP {code})", http_status=code
        )
    return PortalFetchError("error", f"Unexpected HTTP {code}", http_status=code)


def classify_fetch_error(exc: Exception) -> PortalFetchError:
    """Classify an adapter exception without exposing remote response data."""
    if isinstance(exc, PortalFetchError):
        return exc
    if isinstance(exc, httpx.HTTPStatusError):
        return http_fetch_error(exc.response.status_code)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return PortalFetchError("unavailable", "Request timed out")
    if isinstance(exc, httpx.RequestError):
        return PortalFetchError("unavailable", "Request transport failed")
    return PortalFetchError("error", f"Unexpected {type(exc).__name__}")


def batch_fetch_error(
    operation: str,
    total: int,
    failures: list[Exception],
    jobs: list[JobPosting],
) -> PortalFetchError:
    """Summarize a failed fan-out without losing the successfully fetched jobs."""
    details = [classify_fetch_error(exc) for exc in failures]
    detail = next(
        (
            item
            for item in details
            if item.status in ("needs_login", "blocked") and item.http_status
        ),
        details[0],
    )
    reason = f"{len(failures)} of {total} {operation} failed: {detail.reason}"
    return PortalFetchError(
        "partial" if jobs or len(failures) < total else detail.status,
        reason,
        http_status=detail.http_status,
        jobs=jobs,
    )


# --------------------------------------------------------------------------------------
# HTTP client configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClientConfig:
    """Immutable configuration for the shared HTTP client."""

    connect_timeout: float = 5.0
    """Seconds to establish a TCP connection."""

    read_timeout: float = 15.0
    """Seconds to wait for a response body."""

    max_retries: int = 3
    """Maximum retry attempts for idempotent failures."""

    base_backoff: float = 0.5
    """Initial backoff in seconds; doubled per retry."""

    max_backoff: float = 8.0
    """Cap for exponential backoff."""

    user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
    """Browser-like User-Agent string."""

    follow_redirects: bool = True
    """Follow HTTP redirects (default: True)."""

    default_headers: dict[str, str] | None = None
    """Additional headers merged into every request."""


DEFAULT_CLIENT_CONFIG = ClientConfig()


def create_http_client(
    config: ClientConfig = DEFAULT_CLIENT_CONFIG,
    *,
    limits: httpx.Limits | None = None,
    trust_env: bool = False,
) -> httpx.AsyncClient:
    """Create a shared AsyncClient with timeouts, retries, and polite headers.

    The client is **not a singleton** — callers create or inject it explicitly
    so there is no global mutable state. Use dependency injection in adapters.
    """
    timeout = httpx.Timeout(
        connect=config.connect_timeout,
        read=config.read_timeout,
        write=config.read_timeout,
        pool=config.connect_timeout,
    )
    headers = {
        "User-Agent": config.user_agent,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if config.default_headers:
        headers.update(config.default_headers)

    effective_limits = limits or httpx.Limits(
        max_connections=10, max_keepalive_connections=5
    )
    transport = SSRFSafeHTTPTransport(
        max_connections=effective_limits.max_connections or 10,
        max_keepalive_connections=effective_limits.max_keepalive_connections or 5,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=config.follow_redirects,
        headers=headers,
        trust_env=trust_env,
    )


# --------------------------------------------------------------------------------------
# Retry policy with Retry-After support
# --------------------------------------------------------------------------------------


class RetryPolicy:
    """Encapsulates bounded retry logic with exponential backoff and Retry-After."""

    def __init__(self, config: ClientConfig = DEFAULT_CLIENT_CONFIG) -> None:
        self._config = config

    async def execute(
        self,
        request_fn: Callable[[], Any],
        *,
        is_retryable: Callable[[Exception], bool] | None = None,
    ) -> Any:
        """Execute request_fn with retries; raise the last exception on exhaustion."""
        last_exc: Exception | None = None
        for attempt in range(self._config.max_retries + 1):
            try:
                return await request_fn()
            except Exception as exc:
                last_exc = exc
                if attempt >= self._config.max_retries:
                    break
                if is_retryable and not is_retryable(exc):
                    raise
                delay = min(
                    self._config.base_backoff * (2**attempt), self._config.max_backoff
                )
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def execute_with_response(
        self,
        request_fn: Callable[[], Awaitable[httpx.Response]],
    ) -> httpx.Response:
        """Execute and handle Retry-After header on 429/503 responses."""

        async def _do_request() -> httpx.Response:
            resp = await request_fn()
            if resp.status_code in (429, 503):
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    wait = min(int(retry_after), self._config.max_backoff)
                    await asyncio.sleep(wait)
                    # Re-raise to trigger a retry; the loop will call again
                    raise httpx.HTTPStatusError(
                        f"Retry-After: {wait}s",
                        request=resp.request,
                        response=resp,
                    )
            return resp

        return await self.execute(_do_request)


# --------------------------------------------------------------------------------------
# Portal adapter protocol
# --------------------------------------------------------------------------------------


@runtime_checkable
class PortalAdapter(Protocol):
    """Common contract every portal adapter must implement.

    fetch(query, filters) -> list[JobPosting]
        Search the portal and return normalised postings. Must never return an
        empty list to signal failure — use SourceHealth for that.

    health() -> SourceHealth
        Report whether the portal can be read and, if not, exactly why.
    """

    @abstractmethod
    async def fetch(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
    ) -> list[JobPosting]: ...

    @abstractmethod
    async def health(self) -> SourceHealth: ...


# --------------------------------------------------------------------------------------
# Base classes for JSON and HTML adapters
# --------------------------------------------------------------------------------------


class JsonAdapterBase(ABC):
    """Base for adapters that consume a JSON API.

    Subclasses implement `_build_request` and `_extract_items`; this base
    handles validation, normalisation (source, canonical_url, fetched_at),
    description capping, and dedup by canonical_url.
    """

    MAX_DESCRIPTION_LENGTH = 4096  # 4 KB cap

    def __init__(
        self,
        source_id: str,
        client: httpx.AsyncClient,
        *,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._source_id = source_id
        self._client = client
        self._retry = retry_policy or RetryPolicy()

    @property
    def source_id(self) -> str:
        return self._source_id

    @abstractmethod
    def _build_request(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> httpx.Request: ...

    @abstractmethod
    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]: ...

    async def fetch(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
    ) -> list[JobPosting]:
        request = self._build_request(query, filters)

        async def _do_request() -> httpx.Response:
            return await self._client.send(request)

        response = await self._retry.execute_with_response(_do_request)
        response.raise_for_status()

        try:
            raw_items = list(self._extract_items(response))
        except (TypeError, ValueError) as exc:
            raise PortalFetchError(
                "error", "Invalid job response shape", http_status=response.status_code
            ) from exc
        jobs = self._normalise_items(raw_items)
        if raw_items and not jobs:
            raise PortalFetchError(
                "error",
                "No valid job records in response",
                http_status=response.status_code,
            )
        return jobs

    def _normalise_items(self, raw_items: Iterable[dict[str, Any]]) -> list[JobPosting]:
        """Validate, cap description, inject metadata, dedup by canonical_url."""
        seen: set[str] = set()
        results: list[JobPosting] = []

        for raw in raw_items:
            try:
                job = JobPosting.model_validate(raw)
            except (ValidationError, ValueError, TypeError) as exc:
                # Skip items that don't conform to the schema
                logger.debug("Skipping invalid item: %s", type(exc).__name__)
                continue

            # Enforce absolute URL and dedup
            canonical = job.canonical_url
            if canonical in seen:
                continue
            seen.add(canonical)

            # Cap description to prevent structured-output explosion
            if job.description and len(job.description) > self.MAX_DESCRIPTION_LENGTH:
                job = job.model_copy(
                    update={
                        "description": job.description[: self.MAX_DESCRIPTION_LENGTH]
                    }
                )

            # Inject metadata via model_copy (frozen models)
            job = job.model_copy(
                update={
                    "source": self._source_id,
                    "url": canonical,
                }
            )
            # fetched_at is a computed property on JobPosting; it's derived from the model's
            # creation time. If the model doesn't have it, we can't set it. The model
            # currently has no fetched_at field — that's a design decision. We add it here
            # only if the model supports it. For now, we rely on SourceHealth.checked_at.

            results.append(job)

        return results


class HtmlAdapterBase(ABC):
    """Base for adapters that parse HTML card listings (Freshersworld, Hirist).

    Subclasses supply CSS selectors via `_selectors`; this base handles
    fetching, parsing, and normalising to JobPosting with the same metadata
    injection as JsonAdapterBase.
    """

    MAX_DESCRIPTION_LENGTH = 4096

    def __init__(
        self,
        source_id: str,
        client: httpx.AsyncClient,
        *,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._source_id = source_id
        self._client = client
        self._retry = retry_policy or RetryPolicy()

    @property
    @abstractmethod
    def _selectors(self) -> dict[str, str]:
        """CSS selectors for card fields.

        Required keys:
        - "card": container for each job card
        - "title": job title within the card
        - "company": company name (may be absent)
        - "url": anchor href for the job detail
        - "date": posted date text (e.g. "Posted: N days ago")
        - "location": location text
        - "skills": skill tags
        - "description": description snippet
        """

    @property
    @abstractmethod
    def _base_url(self) -> str:
        """Base URL for urljoin when resolving relative hrefs."""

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

        return self._parse_html_cards(response.text)

    @abstractmethod
    def _build_list_url(
        self,
        query: str,
        filters: dict[str, Any] | None,
    ) -> str: ...

    def _parse_html_cards(self, html: str) -> list[JobPosting]:
        """Parse HTML using the selectors provided by the subclass.

        This is a thin wrapper around BeautifulSoup — concrete adapters can
        override if they need more complex extraction logic.
        """
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        selectors = self._selectors
        cards = soup.select(selectors["card"])

        seen: set[str] = set()
        results: list[JobPosting] = []

        for card in cards:
            job = self._extract_from_card(card, selectors)
            if job is None:
                continue
            canonical = job.canonical_url
            if canonical in seen:
                continue
            seen.add(canonical)

            # Cap description
            if job.description and len(job.description) > self.MAX_DESCRIPTION_LENGTH:
                job = job.model_copy(
                    update={
                        "description": job.description[: self.MAX_DESCRIPTION_LENGTH]
                    }
                )

            job = job.model_copy(update={"source": self._source_id, "url": canonical})
            results.append(job)

        return results

    def _extract_from_card(self, card, selectors: dict[str, str]) -> JobPosting | None:
        """Extract fields from a single card element into a JobPosting."""
        try:
            title_el = card.select_one(selectors["title"])
            title = title_el.get_text(strip=True) if title_el else None
            if not title:
                return None

            company_el = card.select_one(selectors.get("company", ""))
            company = company_el.get_text(strip=True) if company_el else None

            url_el = card.select_one(selectors["url"])
            url = url_el.get("href") if url_el else None
            if not url:
                return None
            url = urljoin(self._base_url, url)

            date_el = card.select_one(selectors.get("date", ""))
            raw_date = date_el.get_text(strip=True) if date_el else None

            location_el = card.select_one(selectors.get("location", ""))
            location = location_el.get_text(strip=True) if location_el else None

            skills_el = card.select(selectors.get("skills", ""))
            skills = [
                s.get_text(strip=True) for s in skills_el if s.get_text(strip=True)
            ]

            desc_el = card.select_one(selectors.get("description", ""))
            description = desc_el.get_text(strip=True) if desc_el else None

            return JobPosting(
                source=self._source_id,
                title=title,
                company=company,
                url=url,
                raw_posted_text=raw_date,
                locations=[location] if location else [],
                skill_hints=skills,
                description=description,
            )
        except (ValidationError, ValueError, TypeError, AttributeError):
            return None


# --------------------------------------------------------------------------------------
# Paging helper (generic cursor/offset, respects portal caps)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PageConfig:
    """Pagination limits for a specific portal."""

    max_per_page: int
    """Hard cap the portal enforces (e.g., Himalayas = 20)."""

    max_pages: int = 1
    """Maximum pages to fetch (default: 1 page only)."""


async def fetch_paginated(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    page_param: str = "page",
    cursor_param: str | None = None,
    page_config: PageConfig | None = None,
    build_params: Callable[[int, str | None], dict[str, Any]] | None = None,
    extract_items: Callable[[httpx.Response], list[dict[str, Any]]],
    retry_policy: RetryPolicy | None = None,
) -> list[dict[str, Any]]:
    """Generic pagination helper with portal-specific caps.

    - For offset-based APIs: pass `page_param` (e.g., "page" or "offset").
    - For cursor-based APIs: pass `cursor_param` (e.g., "cursor" or "nextCursor").
    - `build_params(page, cursor)` returns the query params for a page.
    - `extract_items(response)` parses the JSON response into raw item dicts.
    - Stops when a page returns fewer than `max_per_page` items or `max_pages` reached.
    """
    config = page_config or PageConfig(max_per_page=20)
    retry = retry_policy or RetryPolicy()
    all_items: list[dict[str, Any]] = []
    cursor: str | None = None

    for page in range(1, config.max_pages + 1):
        params = build_params(page, cursor) if build_params else {page_param: page}
        if cursor and cursor_param:
            params[cursor_param] = cursor

        request = client.build_request("GET", base_url, params=params)

        async def _do_request(req: httpx.Request = request) -> httpx.Response:
            return await client.send(req)

        response = await retry.execute_with_response(_do_request)
        response.raise_for_status()

        items = extract_items(response)
        all_items.extend(items)

        if len(items) < config.max_per_page:
            break

        # Try to extract next cursor from response if cursor-based
        if cursor_param:
            try:
                data = response.json()
                cursor = data.get("nextCursor") or data.get("cursor")
                if not cursor:
                    break
            except (ValueError, KeyError, TypeError):
                break

    return all_items


# --------------------------------------------------------------------------------------
# Health check helpers
# --------------------------------------------------------------------------------------


async def check_source_health(
    source_id: str,
    client: httpx.AsyncClient,
    endpoint: str,
    *,
    method: str = "HEAD",
    retry_policy: RetryPolicy | None = None,
    expected_status: int = 200,
    validate_response: Callable[[httpx.Response], object] | None = None,
) -> SourceHealth:
    """Perform a lightweight health check against a portal endpoint.

    Returns a SourceHealth with an explicit status and non-empty reason.
    Never returns an empty list to signal "could not look".
    """
    retry = retry_policy or RetryPolicy()
    start = now_utc()

    async def _do_request() -> httpx.Response:
        return await client.request(method, endpoint, follow_redirects=True)

    try:
        response = await retry.execute_with_response(_do_request)
        elapsed_ms = (now_utc() - start).total_seconds() * 1000

        if response.status_code == expected_status:
            if validate_response is not None:
                validate_response(response)
            return SourceHealth(
                source=source_id,
                status="ok",
                reason=f"{method} {endpoint} returned {response.status_code}",
                endpoint=endpoint,
                http_status=response.status_code,
                elapsed_ms=elapsed_ms,
            )

        raise http_fetch_error(response.status_code)
    except (PortalFetchError, httpx.HTTPStatusError) as exc:
        failure = (
            exc
            if isinstance(exc, PortalFetchError)
            else http_fetch_error(exc.response.status_code)
        )
        return SourceHealth(
            source=source_id,
            status=failure.status,
            reason=failure.reason,
            endpoint=endpoint,
            http_status=failure.http_status,
            elapsed_ms=(now_utc() - start).total_seconds() * 1000,
        )
    except httpx.TimeoutException as exc:
        elapsed_ms = (now_utc() - start).total_seconds() * 1000
        return SourceHealth(
            source=source_id,
            status="unavailable",
            reason=f"Request timeout: {exc}",
            endpoint=endpoint,
            elapsed_ms=elapsed_ms,
        )
    except httpx.NetworkError as exc:
        elapsed_ms = (now_utc() - start).total_seconds() * 1000
        return SourceHealth(
            source=source_id,
            status="unavailable",
            reason=f"Network error: {exc}",
            endpoint=endpoint,
            elapsed_ms=elapsed_ms,
        )
    except Exception as exc:  # noqa: BLE001 — catch-all for unexpected errors
        elapsed_ms = (now_utc() - start).total_seconds() * 1000
        return SourceHealth(
            source=source_id,
            status="error",
            reason=f"Unexpected error: {exc}",
            endpoint=endpoint,
            elapsed_ms=elapsed_ms,
        )


# --------------------------------------------------------------------------------------
# Factory for creating clients (DI-friendly)
# --------------------------------------------------------------------------------------


def create_client_with_config(
    *,
    connect_timeout: float = 5.0,
    read_timeout: float = 15.0,
    max_retries: int = 3,
    user_agent: str | None = None,
) -> tuple[httpx.AsyncClient, RetryPolicy]:
    """Convenience factory returning a configured client and its retry policy.

    Use this in adapter __init__ or in tests to create fresh clients without
    global state. The caller owns the client lifecycle (must call aclose()).
    """
    config = ClientConfig(
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        max_retries=max_retries,
        user_agent=user_agent or DEFAULT_CLIENT_CONFIG.user_agent,
    )
    client = create_http_client(config)
    retry = RetryPolicy(config)
    return client, retry
