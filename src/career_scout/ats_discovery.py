"""Explicit user-triggered, SSRF-safe ATS board discovery from public career pages."""

from __future__ import annotations

import json
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from career_scout.adapters.ats_boards import (
    ATSProvider,
    build_board_url,
    validate_board_token,
)
from career_scout.adapters.base import ClientConfig, create_http_client
from career_scout.sqlite_store import SqliteStore, get_sqlite_store
from career_scout.store import resolve_cache_root
from career_scout.verify import VerificationError, validate_public_http_url

MAX_DISCOVERY_PAGES = 3
MAX_DISCOVERY_BYTES = 2 * 1024 * 1024
_USER_AGENT = "career-scout-mcp/0.3 (+https://github.com/yash1648/career-scout-mcp)"

_ATS_URL_PATTERNS: tuple[tuple[ATSProvider, re.Pattern[str]], ...] = (
    (
        "greenhouse",
        re.compile(
            r"https?://(?:job-boards|boards)\.greenhouse\.io/([A-Za-z0-9._-]+)",
            re.IGNORECASE,
        ),
    ),
    ("lever", re.compile(r"https?://jobs\.lever\.co/([A-Za-z0-9._-]+)", re.IGNORECASE)),
    (
        "ashby",
        re.compile(r"https?://jobs\.ashbyhq\.com/([A-Za-z0-9._-]+)", re.IGNORECASE),
    ),
    (
        "workable",
        re.compile(r"https?://apply\.workable\.com/([A-Za-z0-9._-]+)", re.IGNORECASE),
    ),
    (
        "smartrecruiters",
        re.compile(
            r"https?://jobs\.smartrecruiters\.com/([A-Za-z0-9._-]+)", re.IGNORECASE
        ),
    ),
    (
        "recruitee",
        re.compile(r"https?://([A-Za-z0-9-]+)\.recruitee\.com", re.IGNORECASE),
    ),
    (
        "personio",
        re.compile(
            r"https?://([A-Za-z0-9-]+)\.jobs\.personio\.(?:com|de)", re.IGNORECASE
        ),
    ),
)


def extract_ats_from_url(url: str) -> tuple[ATSProvider, str] | None:
    """Extract ``(provider, validated_token)`` from a known ATS board/job URL."""
    for provider, pat in _ATS_URL_PATTERNS:
        if m := pat.search(url):
            raw_token = m.group(1)
            if raw_token.lower() in ("embed", "api", "v1", "v0", "j", "o"):
                continue
            try:
                token = validate_board_token(raw_token)
                return provider, token
            except ValueError:
                continue
    return None


def _extract_json_ld_urls(soup: BeautifulSoup) -> list[str]:
    urls: list[str] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        stack: list[Any] = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if item.get("@type") == "JobPosting" and isinstance(
                    item.get("url"), str
                ):
                    urls.append(item["url"])
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
    return urls


async def _safe_get_text(
    client: httpx.AsyncClient, url: str, *, robots: RobotFileParser | None = None
) -> tuple[int, str, str] | None:
    resolver = None
    if isinstance(getattr(client, "_transport", None), httpx.MockTransport):

        async def _mock_resolver(_host: str, _port: int) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        resolver = _mock_resolver

    current = url
    origin = urlsplit(url)
    for _ in range(4):
        try:
            await validate_public_http_url(current, resolver=resolver)
        except VerificationError:
            return None
        async with client.stream("GET", current, follow_redirects=False, timeout=10.0) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return None
                target = urljoin(current, loc)
                parsed = urlsplit(target)
                if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
                    if robots is not None and extract_ats_from_url(target):
                        return resp.status_code, target, ""
                    return None
                if robots is not None and not robots.can_fetch(_USER_AGENT, target):
                    return None
                current = target
                continue
            if resp.status_code >= 400:
                return resp.status_code, current, ""
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_DISCOVERY_BYTES:
                    return None
                chunks.append(chunk)
            return (
                resp.status_code,
                current,
                b"".join(chunks).decode("utf-8", errors="replace"),
            )
    return None


async def discover_ats_boards(
    company_url: str,
    *,
    company_name: str | None = None,
    store: SqliteStore | None = None,
    cache_root: Path | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Discover supported ATS boards on a company website/careers page (explicit, bounded, disabled by default)."""
    parsed = urlsplit(company_url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Provide a valid http(s) company website or careers URL.")
    origin = f"{parsed.scheme.lower()}://{parsed.netloc}"

    own_client = client is None
    active_client = client or create_http_client(ClientConfig(read_timeout=15.0))
    active_store = store or get_sqlite_store(resolve_cache_root(cache_root))

    try:
        # 1. Check robots.txt on origin
        rp = RobotFileParser()
        robots_res = await _safe_get_text(active_client, f"{origin}/robots.txt")
        if robots_res and robots_res[0] == 200 and robots_res[2]:
            rp.parse(robots_res[2].splitlines())
        elif robots_res and robots_res[0] in (404, 410):
            rp.parse([])
        else:
            return []

        # 2. Bounded candidate URLs (max 3 pages)
        candidates: list[str] = [company_url.strip()]
        for suffix in ("/careers", "/jobs"):
            cand = urljoin(origin + "/", suffix.lstrip("/"))
            if cand not in candidates:
                candidates.append(cand)
        candidates = candidates[:MAX_DISCOVERY_PAGES]

        discovered: dict[tuple[str, str], dict[str, Any]] = {}
        derived_company = (
            company_name
            or (parsed.hostname or "Company").removeprefix("www.").split(".")[0].title()
        )

        for page_url in candidates:
            if not rp.can_fetch(_USER_AGENT, page_url):
                continue
            res = await _safe_get_text(active_client, page_url, robots=rp)
            if not res or res[0] >= 400:
                continue
            _status, final_url, body = res

            # Check redirect destination itself
            if final_url != page_url and (hit := extract_ats_from_url(final_url)):
                prov, tok = hit
                discovered.setdefault(
                    (prov, tok),
                    {
                        "provider": prov,
                        "board_token": tok,
                        "provenance": "redirect",
                    },
                )

            soup = BeautifulSoup(body, "lxml")
            for tag_name, attr, prov_type in (
                ("a", "href", "career_link"),
                ("iframe", "src", "iframe"),
            ):
                for el in soup.find_all(tag_name):
                    val = el.get(attr)
                    if not isinstance(val, str):
                        continue
                    abs_u = urljoin(final_url, val)
                    if hit := extract_ats_from_url(abs_u):
                        prov, tok = hit
                        discovered.setdefault(
                            (prov, tok),
                            {
                                "provider": prov,
                                "board_token": tok,
                                "provenance": prov_type,
                            },
                        )

            for ld_url in _extract_json_ld_urls(soup):
                if hit := extract_ats_from_url(ld_url):
                    prov, tok = hit
                    discovered.setdefault(
                        (prov, tok),
                        {
                            "provider": prov,
                            "board_token": tok,
                            "provenance": "json_ld",
                        },
                    )

        saved_rows: list[dict[str, Any]] = []
        for (prov, tok), info in discovered.items():
            row = active_store.upsert_ats_registry_board(
                company_name=derived_company,
                company_website=origin,
                provider=prov,
                board_token=tok,
                board_url=build_board_url(prov, tok),
                discovery_provenance=info["provenance"],
                enabled=False,
            )
            saved_rows.append(row)
        return saved_rows
    finally:
        if own_client:
            await active_client.aclose()
