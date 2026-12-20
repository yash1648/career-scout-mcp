"""
Scrapling-based adapter for Cloudflare-protected job portals.

Uses Scrapling's StealthyFetcher/StealthySession to bypass anti-bot protections
(Cloudflare, etc.) that block standard HTTP clients.

Portals this enables:
- foundit.in (previously Cloudflare blocked)
- bayt.com (previously Cloudflare blocked)
- jobboard.co.in (previously Cloudflare blocked)
- linkedin.com (search requires auth, but job view pages work)
- naukri.com (previously 403)
- instahyre.com (JS-only)
- wellfound.com (JS-only)
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    SourceHealth,
    http_fetch_error,
)
from career_scout.adapters.scrapling_pool import (
    ScraplingPoolConfig,
    ScraplingSessionPool,
)
from career_scout.models import JobPosting, SourceStatus

logger = logging.getLogger(__name__)


def _rendered_text(page: Any) -> str:
    get_text = getattr(page, "get_all_text", None)
    return " ".join(get_text().casefold().split()) if callable(get_text) else ""


def _is_challenge(text: str) -> bool:
    return text.startswith(
        (
            "just a moment",
            "access denied",
            "you have been blocked",
            "verify you are human",
            "attention required",
        )
    )


def _parse_version_tuple(raw: str) -> tuple[int, int, int]:
    parts: list[int] = []
    for chunk in raw.split(".")[:3]:
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def _assert_browser_dependency_safe() -> None:
    """Fail closed when optional browser transitive ``orjson`` matches PYSEC-2026-4403..4406."""
    try:
        orjson_ver = importlib.metadata.version("orjson")
    except importlib.metadata.PackageNotFoundError:
        return
    ver = _parse_version_tuple(orjson_ver)
    if (3, 8, 4) <= ver <= (3, 13, 0):
        raise PortalFetchError(
            "unavailable",
            f"Optional [browser] execution disabled fail-closed: orjson=={orjson_ver} "
            "has unpatched advisories (PYSEC-2026-4403..4406). Upgrade orjson >3.13.0 when available.",
        )


@dataclass
class ScraplingConfig:
    """Configuration for the Scrapling adapter."""

    headless: bool = True
    solve_cloudflare: bool = True
    block_webrtc: bool = True
    hide_canvas: bool = True
    dns_over_https: bool = True
    google_search: bool = False
    real_chrome: bool = False  # Requires Chrome installed
    timeout: float = 60.0  # Cloudflare solving needs longer timeout
    proxy: str | dict | None = None


class ScraplingAdapter(PortalAdapter):
    """
    Adapter using Scrapling's StealthySession pool for anti-bot bypass.

    NEVER returns empty list for failure — failures become SourceHealth with exact reasons.
    """

    homepage: str = ""
    source_id = "scrapling"

    def __init__(
        self,
        config: ScraplingConfig | None = None,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
        pool: ScraplingSessionPool | None = None,
    ):
        self._config = config or ScraplingConfig()
        self._client = client
        self._retry = retry_policy or RetryPolicy()
        self._own_client = client is None
        self._pool = pool
        self._owns_pool = pool is None
        self._closed = False

    async def _get_pool(self) -> ScraplingSessionPool:
        """Reuse an injected pool or lazily create an adapter-owned pool."""
        if self._closed:
            raise RuntimeError("Scrapling adapter is closed")
        _assert_browser_dependency_safe()
        if self._pool is not None:
            return self._pool
        pool_config = ScraplingPoolConfig(
            headless=self._config.headless,
            solve_cloudflare=self._config.solve_cloudflare,
            block_webrtc=self._config.block_webrtc,
            hide_canvas=self._config.hide_canvas,
            dns_over_https=self._config.dns_over_https,
            google_search=self._config.google_search,
            real_chrome=self._config.real_chrome,
            timeout=self._config.timeout,
            proxy=self._config.proxy,
        )
        self._pool = ScraplingSessionPool(pool_config)
        return self._pool

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        """Fetch via Scrapling session pool — ``[]`` means genuinely nothing matched.

        Failures propagate so the caller can report them as ``error`` health instead of
        a false-green "ok, 0 postings".
        """
        return await self._fetch_impl(query, filters or {})

    async def _fetch_impl(
        self, query: str, filters: dict[str, Any]
    ) -> list[JobPosting]:
        """Internal fetch implementation using Scrapling session pool."""
        _assert_browser_dependency_safe()
        if importlib.util.find_spec("scrapling") is None:
            raise PortalFetchError(
                "unavailable",
                "Optional browser extra not installed; install 'career-scout-mcp[browser]'",
            )
        base_url = filters.get("base_url") if filters else None
        base_url = base_url or self.homepage

        search_url = self._build_search_url(base_url, query, filters)

        pool = await self._get_pool()

        try:
            page = await pool.fetch(
                search_url,
                solve_cloudflare=self._config.solve_cloudflare,
                block_webrtc=self._config.block_webrtc,
                hide_canvas=self._config.hide_canvas,
                dns_over_https=self._config.dns_over_https,
                google_search=self._config.google_search,
                real_chrome=self._config.real_chrome,
                proxy=self._config.proxy,
                timeout=self._config.timeout,
            )
        except TimeoutError as exc:
            raise PortalFetchError(
                "unavailable",
                f"Scrapling fetch timed out after {self._config.timeout}s",
            ) from exc
        except RuntimeError as exc:
            # The pool reports the response status as text rather than returning the page.
            match = re.fullmatch(r"Scrapling returned status ([1-5][0-9]{2})", str(exc))
            if match:
                raise http_fetch_error(int(match[1])) from exc
            raise

        if page.status != 200:
            raise http_fetch_error(page.status)

        text = _rendered_text(page)
        if _is_challenge(text):
            raise PortalFetchError(
                "blocked", "Browser received a challenge page", http_status=page.status
            )
        jobs = self._parse_page(page, search_url)
        if jobs or any(
            marker in text
            for marker in ("no jobs found", "no matching jobs", "no results found")
        ):
            return jobs
        raise PortalFetchError(
            "error",
            "Browser found neither valid job cards nor an empty-state marker",
            http_status=page.status,
        )

    async def fetch_page_text(self, url: str) -> str:
        """Load one concrete page and return its rendered text.

        Verification targets a detail page, not a search result list: parsing it with
        ``_parse_page`` finds no cards and yields an empty list that reads as "nothing
        matched". The browser's own text is what the token and marker checks need.

        Residual SSRF caveat: ``validate_public_http_url`` guards the initial URL, while
        any subsequent HTTP redirects followed internally by Chromium are not intercepted.
        """
        from career_scout.verify import validate_public_http_url

        _assert_browser_dependency_safe()
        await validate_public_http_url(url)
        pool = await self._get_pool()
        try:
            page = await pool.fetch(
                url,
                solve_cloudflare=self._config.solve_cloudflare,
                block_webrtc=self._config.block_webrtc,
                hide_canvas=self._config.hide_canvas,
                dns_over_https=self._config.dns_over_https,
                google_search=self._config.google_search,
                real_chrome=self._config.real_chrome,
                proxy=self._config.proxy,
                timeout=self._config.timeout,
            )
        except TimeoutError:
            raise RuntimeError(
                f"Scrapling fetch timed out after {self._config.timeout}s"
            )
        if page.status != 200:
            raise RuntimeError(f"Scrapling returned status {page.status}")
        get_text = getattr(page, "get_all_text", None)
        return get_text() if callable(get_text) else str(page)

    def _build_search_url(
        self, base_url: str, query: str, filters: dict[str, Any]
    ) -> str:
        """Build search URL for the portal. Override in subclasses."""
        # A concrete page (detail view, verification target) is already the URL to
        # load; appending "/<query>-jobs" produces a 404-style page that renders
        # another job's text. Only a bare host needs the query path.
        if query.strip():
            return f"{base_url.rstrip('/')}/{query.replace(' ', '-')}-jobs"
        return base_url

    def _parse_page(self, page, base_url: str) -> list[JobPosting]:
        """Parse job cards from the rendered page. Override in subclasses."""
        jobs: list[JobPosting] = []

        # Generic card extraction - looks for common job card patterns
        # This is a fallback; specific portals should override with precise selectors
        cards = page.css('[class*="job"], [class*="card"], [data-job-id], article')

        if not cards:
            # Try broader search
            cards = page.css('a[href*="/job/"], a[href*="/jobs/"]')

        for card in cards[:50]:  # Limit to 50 cards
            try:
                job = self._extract_job_from_card(card, base_url)
                if job:
                    jobs.append(job)
            except (AttributeError, TypeError, ValueError, ValidationError) as exc:
                logger.debug("Skipping malformed card: %s", type(exc).__name__)
                continue

        return jobs

    def _extract_job_from_card(self, card, base_url: str) -> JobPosting | None:
        """Extract job data from a card element. Override in subclasses."""
        # Try to find title
        title_elem = card.css('h1, h2, h3, h4, [class*="title"]').first
        title = title_elem.text.strip() if title_elem else None

        # Try to find company
        company_elem = card.css('[class*="company"], [class*="employer"]').first
        company = company_elem.text.strip() if company_elem else None

        # Try to find URL
        link_elem = card.css("a[href]").first
        url = link_elem.attrib.get("href") if link_elem else None
        if url and not url.startswith("http"):
            url = urljoin(base_url, url)

        # Try to find location
        location_elem = card.css('[class*="location"], [class*="place"]').first
        location = location_elem.text.strip() if location_elem else None

        # Try to find experience/salary
        exp_elem = card.css(
            '[class*="experience"], [class*="salary"], [class*="years"]'
        ).first
        exp_text = exp_elem.text.strip() if exp_elem else None

        if not title or not url:
            return None

        return JobPosting(
            source="scrapling",
            title=title,
            company=company,
            url=url,
            description=exp_text,
            locations=[location] if location else [],
            raw_experience_text=exp_text,
            skill_hints=["scrapling-extracted"],
        )

    async def health(self) -> SourceHealth:
        """Probe the portal homepage through the same pool as search."""
        if not self.homepage:
            return SourceHealth(
                source=self.source_id,
                status="unavailable",
                reason="No portal configured",
            )
        status: SourceStatus = "ok"
        http_status = None
        try:
            timeout = min(self._config.timeout, 15.0)
            async with asyncio.timeout(timeout):
                pool = await self._get_pool()
                page = await pool.fetch(
                    self.homepage,
                    timeout=timeout,
                    solve_cloudflare=False,
                )
            http_status = page.status
            if not 200 <= http_status < 300:
                raise http_fetch_error(http_status)
            if _is_challenge(_rendered_text(page)):
                raise PortalFetchError(
                    "blocked",
                    "Browser received a challenge page",
                    http_status=http_status,
                )
            reason = "Portal homepage responded; search was not probed"
        except PortalFetchError as error:
            status, reason, http_status = error.status, error.reason, error.http_status
        except TimeoutError:
            status, reason = "unavailable", "Browser health probe timed out"
        except Exception as error:  # noqa: BLE001  # Patchright/Scrapling browser driver boundary
            status, reason = (
                "unavailable",
                f"Browser health probe failed ({type(error).__name__})",
            )
        return SourceHealth(
            source=self.source_id,
            endpoint=self.homepage,
            status=status,
            reason=reason,
            http_status=http_status,
        )

    async def aclose(self) -> None:
        """Close only resources owned by this adapter."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._owns_pool and self._pool is not None:
                await self._pool.close()
        finally:
            if self._own_client and self._client:
                await self._client.aclose()


# Portal-specific Scrapling adapters
# These extend the base with portal-specific parsing


class FounditScraplingAdapter(ScraplingAdapter):
    """Scrapling adapter for foundit.in (previously Cloudflare-blocked)."""

    homepage = "https://www.foundit.in"
    source_id = "foundit"

    def _build_search_url(
        self, base_url: str, query: str, filters: dict[str, Any]
    ) -> str:
        # foundit search URL pattern
        return f"https://www.foundit.in/search/{query.replace(' ', '-')}-jobs"

    def _parse_page(self, page, base_url: str) -> list[JobPosting]:
        jobs: list[JobPosting] = []

        # foundit job cards
        cards = page.css("div[data-job-id], .srp-job-card, .job-card")

        for card in cards[:50]:
            try:
                title_elem = card.css("h2 a, h3 a, .job-title a").first
                title = title_elem.text.strip() if title_elem else None
                url = title_elem.attrib.get("href") if title_elem else None

                company_elem = card.css(".company-name, .company a").first
                company = company_elem.text.strip() if company_elem else None

                location_elem = card.css('.location, [class*="location"]').first
                location = location_elem.text.strip() if location_elem else None

                exp_elem = card.css('.experience, [class*="exp"]').first
                exp_text = exp_elem.text.strip() if exp_elem else None

                if not title or not url:
                    continue

                if not url.startswith("http"):
                    url = urljoin(base_url, url)

                jobs.append(
                    JobPosting(
                        source="foundit",
                        title=title,
                        company=company,
                        url=url,
                        description=exp_text,
                        locations=[location] if location else [],
                        raw_experience_text=exp_text,
                        skill_hints=["scrapling-extracted"],
                    )
                )
            except (AttributeError, TypeError, ValueError, ValidationError) as exc:
                logger.debug("Skipping malformed card: %s", type(exc).__name__)
                continue

        return jobs


class BaytScraplingAdapter(ScraplingAdapter):
    """Scrapling adapter for bayt.com (previously Cloudflare-blocked)."""

    homepage = "https://www.bayt.com"
    source_id = "bayt"

    def _build_search_url(
        self, base_url: str, query: str, filters: dict[str, Any]
    ) -> str:
        return f"https://www.bayt.com/en/jobs/search/?q={query.replace(' ', '%20')}"

    def _parse_page(self, page, base_url: str) -> list[JobPosting]:
        jobs: list[JobPosting] = []

        cards = page.css(".job-card, .jb-row, [data-job-id]")

        for card in cards[:50]:
            try:
                title_elem = card.css("h2 a, .jb-title a").first
                title = title_elem.text.strip() if title_elem else None
                url = title_elem.attrib.get("href") if title_elem else None

                company_elem = card.css(".jb-company, .company-name").first
                company = company_elem.text.strip() if company_elem else None

                location_elem = card.css(".jb-location, .location").first
                location = location_elem.text.strip() if location_elem else None

                if not title or not url:
                    continue

                if not url.startswith("http"):
                    url = urljoin(base_url, url)

                jobs.append(
                    JobPosting(
                        source="bayt",
                        title=title,
                        company=company,
                        url=url,
                        locations=[location] if location else [],
                        skill_hints=["scrapling-extracted"],
                    )
                )
            except (AttributeError, TypeError, ValueError, ValidationError) as exc:
                logger.debug("Skipping malformed card: %s", type(exc).__name__)
                continue

        return jobs


class LinkedInViewAdapter(ScraplingAdapter):
    """Scrapling adapter for LinkedIn job VIEW pages (search requires auth, but view pages work)."""

    homepage = "https://www.linkedin.com"
    source_id = "linkedin"

    def _build_search_url(
        self, base_url: str, query: str, filters: dict[str, Any]
    ) -> str:
        # This adapter is for individual job view URLs, not search
        # The query is expected to be a full job URL
        if query.startswith("http"):
            return query
        return f"https://www.linkedin.com/jobs/search/?keywords={query.replace(' ', '%20')}"

    def _parse_page(self, page, base_url: str) -> list[JobPosting]:
        jobs: list[JobPosting] = []

        # LinkedIn job view page selectors
        title_elem = page.css("h1.top-card-layout__title, h1.job-title").first
        title = title_elem.text.strip() if title_elem else None

        company_elem = page.css(
            ".top-card-layout__company-info a, .company-name a"
        ).first
        company = company_elem.text.strip() if company_elem else None

        location_elem = page.css(".top-card-layout__location, .job-location").first
        location = location_elem.text.strip() if location_elem else None

        # Description
        desc_elem = page.css(".description__text, .jobs-description__content").first
        description = desc_elem.text.strip() if desc_elem else None

        if not title:
            return jobs

        jobs.append(
            JobPosting(
                source="linkedin",
                title=title,
                company=company,
                url=base_url,
                description=description,
                locations=[location] if location else [],
                skill_hints=["scrapling-extracted"],
            )
        )

        return jobs


class NaukriScraplingAdapter(ScraplingAdapter):
    """Scrapling adapter for naukri.com (previously 403)."""

    homepage = "https://www.naukri.com"
    source_id = "naukri"

    def _build_search_url(
        self, base_url: str, query: str, filters: dict[str, Any]
    ) -> str:
        url = f"https://www.naukri.com/{query.replace(' ', '-')}-jobs"
        # Naukri's own experience facet: 0 = fresher, then 1..N years.
        experience = filters.get("experience") if filters else None
        if experience is not None and experience != "":
            url += f"?experience={experience}"
        return url

    def _parse_page(self, page, base_url: str) -> list[JobPosting]:
        jobs: list[JobPosting] = []

        cards = page.css("div.srp-jobtuple-wrapper, [data-job-id]")

        for card in cards[:50]:
            try:
                title_elem = card.css("a.title, .job-title a, h2 a").first
                title = title_elem.text.strip() if title_elem else None
                url = title_elem.attrib.get("href") if title_elem else None

                company_elem = card.css(
                    "a.comp-name, .company-name, .comp-name a"
                ).first
                company = company_elem.text.strip() if company_elem else None

                # Naukri renders location inside span.locWdth[title]; fall back to
                # the whole loc-wrap text when the title attribute is absent.
                location_elem = card.css("span.locWdth").first
                if location_elem is None:
                    location_elem = card.css(".loc").first
                location = None
                if location_elem is not None:
                    location = (
                        location_elem.attrib.get("title") or location_elem.text or ""
                    ).strip() or None

                exp_elem = card.css("span.expwdth").first or card.css(".exp").first
                exp_text = None
                if exp_elem is not None:
                    exp_text = (
                        exp_elem.attrib.get("title") or exp_elem.text or ""
                    ).strip() or None

                tags = [
                    t.text.strip()
                    for t in card.css("ul.tags-gt li.tag-li, li.tag-li")
                    if t.text and t.text.strip()
                ]

                desc_elem = card.css("span.job-desc").first
                description = desc_elem.text.strip() if desc_elem else None

                posted_elem = card.css("span.job-post-day").first
                posted_text = posted_elem.text.strip() if posted_elem else None

                if not title or not url:
                    continue

                if not url.startswith("http"):
                    url = urljoin(base_url, url)

                jobs.append(
                    JobPosting(
                        source="naukri",
                        title=title,
                        company=company,
                        url=url,
                        locations=[location] if location else [],
                        raw_experience_text=exp_text,
                        description=description,
                        tags=tags,
                        raw_posted_text=posted_text,
                        skill_hints=["scrapling-extracted"],
                    )
                )
            except (AttributeError, TypeError, ValueError, ValidationError) as exc:
                logger.debug("Skipping malformed card: %s", type(exc).__name__)
                continue

        return jobs


# Factory function to get the right adapter
def create_scrapling_adapter(
    portal: str,
    config: ScraplingConfig | None = None,
    client: httpx.AsyncClient | None = None,
    retry_policy: RetryPolicy | None = None,
) -> ScraplingAdapter:
    """Create a portal-specific Scrapling adapter."""
    adapters = {
        "foundit": FounditScraplingAdapter,
        "bayt": BaytScraplingAdapter,
        "linkedin": LinkedInViewAdapter,
        "naukri": NaukriScraplingAdapter,
    }
    adapter_class = adapters.get(portal.lower(), ScraplingAdapter)
    return adapter_class(config=config, client=client, retry_policy=retry_policy)
