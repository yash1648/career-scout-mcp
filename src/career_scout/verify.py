"""Verify listing and application URLs using HTTP status and job content evidence."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from career_scout.adapters.scrapling import ScraplingConfig
from career_scout.models import (
    BLOCK_MARKERS,
    DEAD_JOB_MARKERS,
    JobPosting,
    PostedAtBasis,
    VerificationFailure,
    VerificationReport,
    VerificationResult,
    canonicalize_url,
    now_utc,
    parse_posted_at,
    require_http_url,
)
from career_scout.net_security import (
    SSRFBlockedError,
    create_ssrf_safe_http_client,
)
from career_scout.store import save_jobs

_ERROR_KIND_MAP: dict[str, VerificationFailure] = {
    "timeout": "unreachable",
    "redirect_loop": "unreachable",
    "network_error": "unreachable",
    "ssrf_blocked": "unreachable",
    "response_too_large": "unreachable",
    "block_marker_present": "block_marker",
    "expected_tokens_missing": "missing_tokens",
    "dead_job_marker_present": "dead_job_marker",
    "apply_page_failed": "apply_page_failed",
    "apply_page_dead_job": "apply_page_dead_job",
}
_BLOCKED_STATUSES = {401, 403, 407, 429, 451}
_MISSING_STATUSES = {404, 410}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_BROWSER_TIMEOUT_S = 15.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECT_HOPS = 5
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NON_CONTENT = re.compile(
    r"<!--.*?-->|<(script|style|noscript|template)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)


class Fetcher(Protocol):
    """Inject a read-only fetch that returns the observed (status, final URL, body)."""

    async def __call__(self, url: str) -> tuple[int, str, str]: ...


class VerificationError(Exception):
    """A fetch failure with a stable reason and safe diagnostic."""

    def __init__(self, kind: str, detail: str):
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}")


Resolver = Callable[[str, int], Awaitable[list[Any]]]


def _is_public_ip(raw_ip: str) -> bool:
    """Return True only for globally routable unicast IPs (unwrapping IPv4-mapped IPv6)."""
    addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_global
        and not addr.is_loopback
        and not addr.is_private
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


async def validate_public_http_url(
    url: str,
    *,
    resolver: Resolver | None = None,
) -> str:
    """Validate an HTTP(S) URL against SSRF (scheme, credentials, and resolved IPs).

    Residual limitation: DNS resolution is checked prior to ``httpx`` opening its TCP
    socket, leaving a narrow DNS-rebinding TOCTOU window for ultra-short-TTL records.
    """
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise VerificationError(
            "ssrf_blocked", f"Unsupported URL scheme: {scheme or 'none'}"
        )
    if parsed.username or parsed.password:
        raise VerificationError(
            "ssrf_blocked", "Embedded URL credentials are not allowed"
        )
    host = parsed.hostname
    if not host:
        raise VerificationError("ssrf_blocked", "URL is missing a hostname")

    port = parsed.port or (443 if scheme == "https" else 80)
    raw_host = host.split("%", 1)[0]
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        # Also block non-canonical IPv4 literals (decimal 2130706433, hex 0x7f000001, octal 0177.0.0.1).
        try:
            packed = socket.inet_aton(raw_host)
            canon_v4 = socket.inet_ntoa(packed)
        except OSError:
            canon_v4 = None
        if canon_v4 is not None:
            if not _is_public_ip(canon_v4):
                raise VerificationError(
                    "ssrf_blocked", f"Blocked non-public IP literal: {host}"
                )
            return url

        try:
            if resolver is not None:
                infos = await resolver(host, port)
            else:
                loop = asyncio.get_running_loop()
                infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise VerificationError(
                "network_error", f"DNS resolution failed: {type(exc).__name__}"
            ) from exc
        if not infos:
            raise VerificationError(
                "network_error", "DNS resolution returned no addresses"
            )
        for info in infos:
            ip_str = info[4][0]
            if not _is_public_ip(ip_str):
                raise VerificationError(
                    "ssrf_blocked", f"Blocked non-public address for {host}"
                )
    else:
        if not _is_public_ip(raw_host):
            raise VerificationError(
                "ssrf_blocked", f"Blocked non-public IP literal: {host}"
            )

    return url


def sanitize_external_text(text: str | None, *, max_chars: int = 4096) -> str | None:
    """Strip control characters and bound untrusted external text length."""
    if text is None:
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", text).strip()
    if not cleaned:
        return None
    return cleaned[:max_chars]


@dataclass(frozen=True, slots=True)
class _DefaultFetcher:
    client: httpx.AsyncClient
    timeout: float
    max_bytes: int = MAX_RESPONSE_BYTES
    max_redirects: int = MAX_REDIRECT_HOPS
    resolver: Resolver | None = None

    async def __call__(self, url: str) -> tuple[int, str, str]:
        current_url = url
        for _ in range(self.max_redirects + 1):
            resolver = self.resolver
            if resolver is None and isinstance(
                getattr(self.client, "_transport", None), httpx.MockTransport
            ):

                async def _noop_resolver(_host: str, _port: int) -> list[Any]:
                    return [
                        (
                            socket.AF_INET,
                            socket.SOCK_STREAM,
                            6,
                            "",
                            ("93.184.216.34", 80),
                        )
                    ]

                resolver = _noop_resolver
            await validate_public_http_url(current_url, resolver=resolver)
            try:
                async with self.client.stream(
                    "GET", current_url, follow_redirects=False, timeout=self.timeout
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if location:
                            current_url = urljoin(current_url, location)
                            continue
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise VerificationError(
                                "response_too_large",
                                f"Response exceeded {self.max_bytes} bytes",
                            )
                        chunks.append(chunk)
                    encoding = response.charset_encoding or "utf-8"
                    body = b"".join(chunks).decode(encoding, errors="replace")
                    return response.status_code, str(response.url), body
            except httpx.ConnectError as exc:
                if isinstance(
                    exc.__cause__, SSRFBlockedError
                ) or "Blocked non-public" in str(exc):
                    raise VerificationError("ssrf_blocked", str(exc)) from exc
                raise
        raise VerificationError(
            "redirect_loop", f"Exceeded {self.max_redirects} redirects"
        )


def create_fetcher(
    client: httpx.AsyncClient,
    timeout: float = 30.0,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
    max_redirects: int = MAX_REDIRECT_HOPS,
    resolver: Resolver | None = None,
) -> Fetcher:
    """Adapt a caller-owned HTTP client with SSRF, redirect, and byte-cap guards."""
    return _DefaultFetcher(
        client,
        timeout,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
        resolver=resolver,
    )


def _extract_visible_text(html_or_text: str) -> str:
    text = _NON_CONTENT.sub(" ", html_or_text)
    text = re.sub(r"(?s)</?[a-zA-Z][^>]*>", " ", text)
    return " ".join(unescape(text).split())


def _token_present(text: str, token: str) -> bool:
    return (
        bool(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text, re.IGNORECASE))
        if token
        else False
    )


def _check_block_markers(text: str) -> str | None:
    for marker in BLOCK_MARKERS:
        if marker == "403":
            if re.search(
                r"^(?:error\s+)?403[.!]?$|\b403\s+forbidden\b", text, re.IGNORECASE
            ):
                return marker
        elif marker == "captcha":
            if re.search(
                r"\b(?:complete|solve|enter)\b[^.!?]{0,30}\bcaptcha\b|^captcha[.!]?$",
                text,
                re.IGNORECASE,
            ):
                return marker
        elif _token_present(text, marker):
            return marker
    return None


def _check_dead_job_markers(text: str) -> str | None:
    return next(
        (marker for marker in DEAD_JOB_MARKERS if _token_present(text, marker)), None
    )


def _tokens(label: str) -> list[str]:
    return [token for token in re.findall(r"[\w+#]+", label) if len(token) >= 3]


def _expected_tokens_present(text: str, job: JobPosting) -> tuple[list[str], list[str]]:
    tokens = dict.fromkeys(_tokens(job.title) + _tokens(job.company or ""))
    matched, missing = [], []
    for token in tokens:
        (matched if _token_present(text, token) else missing).append(token)
    return matched, missing


_APPLY_KEYS = {
    "applyurl",
    "applicationurl",
    "externalapplyurl",
    "companyapplyurl",
    "applylink",
    "applicationlink",
}
_ATS_DOMAINS = {
    "ashbyhq.com",
    "bamboohr.com",
    "greenhouse.io",
    "hireology.com",
    "icims.com",
    "jobvite.com",
    "lever.co",
    "personio.de",
    "recruitee.com",
    "smartrecruiters.com",
    "taleo.net",
    "teamailer.com",
    "workday.com",
    "myworkdayjobs.com",
}
_APPLY_ATTRIBUTES = (
    "data-apply-url",
    "data-apply-link",
    "href",
    "data-url",
    "data-href",
)
_APPLY_TEXT = re.compile(
    r"\b(?:apply(?: now)?|submit (?:an? |your )?application)\b", re.IGNORECASE
)
_ANCHOR = re.compile(
    r"<a\b(?P<attrs>[^>]*)>(?P<text>.*?)</a\s*>", re.IGNORECASE | re.DOTALL
)
_RAW_URL_ATTRIBUTE = re.compile(
    r"""(?:^|\s)(?:data-apply-(?:url|link)|href)\s*=\s*(?P<quote>["'])(?P<url>.*?)(?P=quote)""",
    re.IGNORECASE,
)


def _json_objects(value: object) -> Iterator[dict[str, object]]:
    # An explicit stack also handles deeply nested hydration payloads without recursion.
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            yield item
            pending.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            pending.extend(reversed(item))


def _apply_urls_in_json(value: object) -> Iterator[str]:
    for item in _json_objects(value):
        for key, candidate in item.items():
            if key.casefold().replace("_", "") in _APPLY_KEYS and isinstance(
                candidate, str
            ):
                yield candidate


def _find_apply_url_in_json(obj: object) -> str | None:
    return next(_apply_urls_in_json(obj), None)


def _json_payload(text: str) -> object:
    try:
        return json.JSONDecoder().raw_decode(text.lstrip())[0]
    except (ValueError, RecursionError):
        return None


def _resolve_apply_url(value: object, base_url: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.startswith("#"):
        return None
    try:
        if urlsplit(value).scheme:
            require_http_url(value)
        absolute = require_http_url(urljoin(base_url, value))
    except ValueError:
        return None
    return None if urldefrag(absolute).url == urldefrag(base_url).url else absolute


def _structured_apply_candidates(soup: BeautifulSoup) -> Iterator[str]:
    for script in soup.select('script[type="application/ld+json"]'):
        for item in _json_objects(_json_payload(script.string or "")):
            if item.get("@type") != "JobPosting":
                continue
            yield from _apply_urls_in_json(item)
            organization = item.get("hiringOrganization")
            if isinstance(organization, dict):
                same_as = organization.get("sameAs")
                if isinstance(same_as, str) and re.search(
                    r"/careers(?:[/?#]|$)", same_as
                ):
                    yield same_as


def _dom_apply_candidates(soup: BeautifulSoup) -> Iterator[object]:
    for element in soup.select(
        "a[href], [data-apply-url], [data-apply-link], button[data-url], button[data-href]"
    ):
        href = element.get("href")
        if (
            element.has_attr("data-apply-url")
            or element.has_attr("data-apply-link")
            or _APPLY_TEXT.search(element.get_text(" "))
        ):
            yield from (element.get(attribute) for attribute in _APPLY_ATTRIBUTES)
        elif isinstance(href, str):
            try:
                parts = urlsplit(href)
            except ValueError:
                continue
            host = parts.hostname or ""
            if "/" in parts.path.strip("/") and any(
                host == domain or host.endswith("." + domain) for domain in _ATS_DOMAINS
            ):
                yield href


def _regex_apply_candidates(html: str) -> Iterator[str]:
    # Keep the backstop limited to anchor text or an explicit apply attribute.
    for anchor in _ANCHOR.finditer(_NON_CONTENT.sub(" ", html)):
        if _APPLY_TEXT.search(_extract_visible_text(anchor["text"])):
            for match in _RAW_URL_ATTRIBUTE.finditer(anchor["attrs"]):
                yield unescape(match["url"])


def _extract_apply_url(html: str, base_url: str) -> str | None:
    """Find distinct application links, from structured data to markup fallbacks."""
    soup = BeautifulSoup(html, "lxml")
    next_data = soup.select_one("script#__NEXT_DATA__")
    initial_json = ""
    for script in soup.select("script"):
        payloads = re.split(
            r"window\.__INITIAL_STATE__\s*=", script.string or "", maxsplit=1
        )
        if len(payloads) == 2:
            initial_json = payloads[-1]
            break
    tiers = (
        _structured_apply_candidates(soup),
        _apply_urls_in_json(_json_payload(next_data.string or "")) if next_data else (),
        _apply_urls_in_json(_json_payload(initial_json)),
        _dom_apply_candidates(soup),
        _regex_apply_candidates(html),
    )
    for candidates in tiers:
        for candidate in candidates:
            apply_url = _resolve_apply_url(candidate, base_url)
            if apply_url is not None:
                return apply_url
    return None


_REL_POSTED_RE = re.compile(
    r"\b(?:posted\s+)?(\d{1,6})\+?\s+(hour|hr|day|week|month)s?\s+ago\b", re.IGNORECASE
)
_TODAY_POSTED_RE = re.compile(r"\b(?:posted\s+today|just\s+posted)\b", re.IGNORECASE)
_HOURS_PER_UNIT = {"hour": 1, "hr": 1, "day": 24, "week": 168, "month": 720}
_DATE_PATTERNS = (
    re.compile(r'"datePosted"\s*:\s*"([^"]+)"'),
    re.compile(r"""<time\b[^>]+datetime=["']([^"']+)["']""", re.IGNORECASE),
)


def _extract_posted_at_from_page(
    raw_html: str, visible_text: str
) -> tuple[datetime | None, PostedAtBasis, str | None]:
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(raw_html):
            raw_date = unescape(match[1])
            if (posted_at := parse_posted_at(raw_date)) is not None:
                return posted_at, "source_reported", raw_date

    if match := _REL_POSTED_RE.search(visible_text):
        hours = int(match[1]) * _HOURS_PER_UNIT[match[2].lower()]
        try:
            posted_at = now_utc() - timedelta(hours=hours)
        except OverflowError:
            pass
        else:
            if posted_at.year >= 1980:
                return posted_at, "derived_from_relative_text", match[0]
    if match := _TODAY_POSTED_RE.search(visible_text):
        return now_utc(), "derived_from_relative_text", match[0]
    return None, "unknown", None


def _enrich_job_from_page(
    job: JobPosting,
    raw_html: str,
    visible_text: str,
    *,
    apply_url: str | None = None,
) -> JobPosting:
    """Fill missing evidence on a validated copy, never on the caller's listing."""
    updates: dict[str, object] = {}
    if job.posted_at is None:
        date, basis, raw_date = _extract_posted_at_from_page(raw_html, visible_text)
        if date is not None:
            updates.update(
                posted_at=date, posted_at_basis=basis, raw_posted_text=raw_date
            )
    if len(job.description or "") < 200 < len(visible_text):
        updates["description"] = visible_text[:4096]
    if apply_url is not None:
        updates["apply_url"] = apply_url
    return JobPosting.model_validate({**job.model_dump(), **updates})


@dataclass(frozen=True, slots=True)
class _Page:
    result: VerificationResult
    raw: str = ""
    visible: str = ""


def _classify_page(
    url: str,
    status: int,
    final_url: str,
    visible: str,
    job: JobPosting | None,
) -> tuple[VerificationFailure, str | None, str | None]:
    if marker := _check_block_markers(visible):
        return "block_marker", marker, None
    if status in _BLOCKED_STATUSES:
        return "blocked_status", None, None
    if (200 <= status < 300 or status in _MISSING_STATUSES) and (
        marker := _check_dead_job_markers(visible)
    ):
        return "dead_job_marker", None, marker
    if status in _MISSING_STATUSES and urldefrag(url).url == urldefrag(final_url).url:
        return "http_not_found", None, None
    if not 200 <= status < 300:
        return "unreachable", None, None
    if job is None:
        return "insufficient_evidence", None, None
    title_tokens = _tokens(job.title)
    if not title_tokens or not all(
        _token_present(visible, token) for token in title_tokens
    ):
        return "missing_tokens", None, None
    return "none", None, None


_SPA_SHELL_RE = re.compile(
    r'<div\s+id=["\'](?:root|app|__next)["\']\s*>\s*</div>',
    re.IGNORECASE,
)
_LOGIN_REDIRECT_RE = re.compile(
    r"(?:/account/register|/login|/signin|/sign-in|/auth/|job-seekers/account)",
    re.IGNORECASE,
)
_LOGIN_CONTENT_RE = re.compile(
    r"(?:create\s+an?\s+account\s+to\s+view|sign\s+in\s+to\s+(?:view|apply)|log\s*in\s+to\s+(?:view|apply)|login\s+required)",
    re.IGNORECASE,
)


def _is_spa_shell(url: str, raw: str, visible: str) -> bool:
    """True when a 200 response is an unrendered JS SPA shell with negligible visible text."""
    if len(visible.strip()) >= 200:
        return False
    if _SPA_SHELL_RE.search(raw):
        return True
    host = (urlsplit(url).hostname or "").lower()
    return ("hirist.com" in host or "hirist.tech" in host) and len(
        visible.strip()
    ) < 100


def _is_login_required_apply(final_url: str, visible: str) -> bool:
    """True when both destination URL and visible text indicate a legitimate login/account wall."""
    return bool(
        _LOGIN_REDIRECT_RE.search(final_url) and _LOGIN_CONTENT_RE.search(visible)
    )


def _listing_status_for_result(res: VerificationResult, raw: str, visible: str) -> str:
    if res.is_live:
        return "confirmed_live"
    if res.failure_kind in ("dead_job_marker", "apply_page_dead_job"):
        return "confirmed_closed"
    if res.failure_kind in ("block_marker", "blocked_status"):
        return "blocked"
    if res.failure_kind in ("http_not_found", "unreachable", "error", "invalid_url"):
        return "unreachable"
    if res.failure_kind == "missing_tokens" and _is_spa_shell(
        res.final_url or res.url, raw, visible
    ):
        return "spa_content_unavailable"
    return "insufficient_evidence"


def _application_status_for_failure(res: VerificationResult) -> str:
    if res.failure_kind in ("dead_job_marker", "apply_page_dead_job"):
        return "closed"
    if res.failure_kind in ("block_marker", "blocked_status"):
        return "blocked"
    if res.failure_kind in ("http_not_found", "unreachable", "error", "invalid_url"):
        return "unreachable"
    return "unknown"


async def _verify_page_content(
    fetcher: Fetcher,
    url: str,
    job: JobPosting | None,
    *,
    browser: bool = False,
) -> _Page:
    method = "scrapling" if browser else "content_markers"
    try:
        status, final_url, raw = await fetcher(url)
    except VerificationError as error:
        kind = (
            "unreachable"
            if _ERROR_KIND_MAP.get(error.kind) == "unreachable"
            else "error"
        )
    except (httpx.RequestError, OSError):
        kind = "unreachable"
    except Exception:  # noqa: BLE001  # injected fetcher/browser driver boundary
        # An injected fetcher or browser driver can fail independently of HTTP.
        kind = "error"
    else:
        if not isinstance(status, int) or not 100 <= status <= 599:
            return _Page(
                VerificationResult(
                    url=url,
                    is_live=False,
                    method=method,
                    failure_kind="error",
                    listing_status="unreachable",
                    application_status="unknown",
                )
            )
        visible = _extract_visible_text(raw)
        kind, block, dead = _classify_page(url, status, final_url, visible, job)
        matched, missing = _expected_tokens_present(visible, job) if job else ([], [])
        res = VerificationResult(
            url=url,
            is_live=kind == "none",
            method=method,
            failure_kind=kind,
            matched_tokens=matched,
            expected_tokens=matched + missing,
            block_marker=block,
            dead_job_marker=dead,
            http_status=status,
            text_length=len(visible),
            final_url=final_url if final_url != url else None,
            note="A job title is required to verify liveness."
            if kind == "insufficient_evidence"
            else None,
        )
        l_status = _listing_status_for_result(res, raw, visible)
        if l_status == "spa_content_unavailable" and not res.note:
            res = res.model_copy(
                update={
                    "listing_status": l_status,
                    "application_status": "unknown",
                    "note": "SPA shell returned empty content without browser rendering.",
                }
            )
        else:
            res = res.model_copy(
                update={
                    "listing_status": l_status,
                    "application_status": "unknown",
                }
            )
        return _Page(res, raw, visible)
    return _Page(
        VerificationResult(
            url=url,
            is_live=False,
            method=method,
            failure_kind=kind,
            listing_status="unreachable",
            application_status="unknown",
        )
    )


async def _fetch_browser_page(
    url: str, *, headless: bool, timeout: float
) -> tuple[int, str, str]:
    from scrapling.fetchers import StealthyFetcher

    page = await StealthyFetcher.async_fetch(
        url,
        headless=headless,
        timeout=int(timeout * 1000),
        retries=1,
        solve_cloudflare=False,
        google_search=False,
        hide_canvas=False,
        dns_over_https=False,
    )
    return page.status, page.url, page.body.decode("utf-8", errors="replace")


def _browser_fallback(
    enabled: bool,
    injected: Fetcher | None,
    config: ScraplingConfig | None,
) -> Fetcher | None:
    if not enabled:
        return None
    if injected is None and os.environ.get(
        "CAREER_SCOUT_DISABLE_BROWSER", ""
    ).lower() in {"1", "true", "yes"}:
        return None
    timeout = (
        min(_BROWSER_TIMEOUT_S, config.timeout)
        if config is not None
        else _BROWSER_TIMEOUT_S
    )

    async def fetch(url: str) -> tuple[int, str, str]:
        async with asyncio.timeout(timeout):
            if injected is not None:
                return await injected(url)
            return await _fetch_browser_page(
                url, headless=config is None or config.headless, timeout=timeout
            )

    return fetch


async def _verify_page(
    fetcher: Fetcher,
    url: str,
    job: JobPosting | None,
    fallback: Fetcher | None,
) -> _Page:
    page = await _verify_page_content(fetcher, url, job)
    # A successful response without title evidence may be a JavaScript shell. Do not retry
    # block pages, removed pages, or network failures in a browser.
    if fallback is not None and page.result.failure_kind == "missing_tokens":
        rendered = await _verify_page_content(fallback, url, job, browser=True)
        if rendered.result.http_status is not None:
            return rendered
    return page


async def _verify_job(
    job: JobPosting, fetcher: Fetcher, fallback: Fetcher | None
) -> VerificationResult:
    page = await _verify_page(fetcher, job.url, job, fallback)
    listing = page.result
    if not listing.is_live:
        return listing

    base_url = listing.final_url or job.url
    listing_urls = {canonicalize_url(url) for url in (job.url, base_url)}
    apply_url = job.apply_url
    if not apply_url or canonicalize_url(apply_url) in listing_urls:
        apply_url = _extract_apply_url(page.raw, base_url)
    result = listing
    app_status: str = "not_provided"
    if apply_url and canonicalize_url(apply_url) not in listing_urls:
        app_page = await _verify_page(fetcher, apply_url, job, fallback)
        application = app_page.result
        if not application.is_live:
            dest_url = application.final_url or apply_url
            if _is_login_required_apply(dest_url, app_page.visible):
                app_status = "login_required"
                result = VerificationResult.model_validate(
                    {
                        **listing.model_dump(),
                        "listing_status": "confirmed_live",
                        "application_status": "login_required",
                        "apply_url": apply_url,
                        "note": "Listing is live, but application requires account/login.",
                    }
                )
            else:
                return VerificationResult.model_validate(
                    {
                        **application.model_dump(),
                        "url": job.url,
                        "checked_page": "application",
                        "final_url": dest_url,
                        "apply_url": apply_url,
                        "listing_status": listing.listing_status or "confirmed_live",
                        "application_status": _application_status_for_failure(
                            application
                        ),
                        "note": f"Application page: {application.outcome.replace('_', ' ')}.",
                    }
                )
        else:
            app_status = "accessible"
            result = VerificationResult.model_validate(
                {
                    **listing.model_dump(),
                    "listing_status": "confirmed_live",
                    "application_status": "accessible",
                    "method": "content_markers + scrapling_apply"
                    if application.method == "scrapling"
                    else "content_markers + apply_page",
                }
            )
    else:
        app_status = "accessible" if apply_url else "not_provided"

    updated = _enrich_job_from_page(job, page.raw, page.visible, apply_url=apply_url)
    return VerificationResult.model_validate(
        {
            **result.model_dump(),
            "job": updated,
            "apply_url": apply_url,
            "listing_status": result.listing_status or "confirmed_live",
            "application_status": result.application_status
            if result.application_status and result.application_status != "unknown"
            else app_status,
        }
    )


def _http_client() -> httpx.AsyncClient:
    return create_ssrf_safe_http_client(
        timeout=httpx.Timeout(15, connect=5),
    )


async def verify_job(
    job: JobPosting,
    *,
    fetcher: Fetcher | None = None,
    semaphore: asyncio.Semaphore | None = None,
    use_scrapling_for_apply: bool = True,
    scrapling_config: ScraplingConfig | None = None,
    browser_fetcher: Fetcher | None = None,
    cache_root: Path | str | None = None,
) -> VerificationResult:
    """Verify a listing and any separate application page; keep enrichment off the input."""
    fallback = _browser_fallback(
        use_scrapling_for_apply, browser_fetcher, scrapling_config
    )

    async def run() -> VerificationResult:
        if fetcher is not None:
            return await _verify_job(job, fetcher, fallback)
        async with _http_client() as client:
            return await _verify_job(job, create_fetcher(client, timeout=15), fallback)

    if semaphore is None:
        result = await run()
    else:
        async with semaphore:
            result = await run()
    if cache_root is not None and result.is_live and result.job is not None:
        save_jobs([result.job], root=Path(cache_root))
    return result


async def verify_jobs(
    jobs: list[JobPosting],
    *,
    urls: list[str] | None = None,
    fetcher: Fetcher | None = None,
    concurrency: int = 5,
    use_scrapling_for_apply: bool = True,
    scrapling_config: ScraplingConfig | None = None,
    browser_fetcher: Fetcher | None = None,
    cache_root: Path | str | None = None,
) -> VerificationReport:
    """Verify bounded, ordered inputs and cache only successfully verified copies."""
    if concurrency < 1:
        raise ValueError("verification concurrency must be positive")
    semaphore = asyncio.Semaphore(concurrency)
    fallback = _browser_fallback(
        use_scrapling_for_apply, browser_fetcher, scrapling_config
    )

    async def run(active: Fetcher) -> list[VerificationResult]:
        async def check(item: JobPosting | str) -> VerificationResult:
            async with semaphore:
                if isinstance(item, JobPosting):
                    return await _verify_job(item, active, fallback)
                try:
                    url = require_http_url(item.strip())
                except ValueError:
                    return VerificationResult(
                        url=item.strip() or "(blank URL)",
                        is_live=False,
                        failure_kind="invalid_url",
                        note="Provide an absolute HTTP(S) URL.",
                    )
                return (await _verify_page_content(active, url, None)).result

        return await asyncio.gather(*(check(item) for item in [*jobs, *(urls or [])]))

    if fetcher is None:
        async with _http_client() as client:
            results = await run(create_fetcher(client, timeout=15))
    else:
        results = await run(fetcher)
    if cache_root is not None:
        save_jobs(
            (
                result.job
                for result in results
                if result.is_live and result.job is not None
            ),
            root=Path(cache_root),
        )
    return VerificationReport(results=results)
