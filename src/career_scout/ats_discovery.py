"""Explicit user-triggered, SSRF-safe ATS board discovery from public career pages."""

from __future__ import annotations

import json
import re
import socket
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from lxml import etree
from pydantic import ValidationError

from career_scout.adapters.ats_boards import (
    ATSProvider,
    build_board_url,
    validate_board_token,
)
from career_scout.adapters.base import ClientConfig, create_http_client
from career_scout.models import JobPosting, parse_posted_at
from career_scout.sqlite_store import SqliteStore, get_sqlite_store
from career_scout.store import resolve_cache_root
from career_scout.verify import (
    VerificationError,
    sanitize_external_text,
    validate_public_http_url,
)

MAX_DISCOVERY_PAGES = 3
MAX_SITEMAP_FETCHES = 3
MAX_SITEMAP_JOB_URLS = 10
MAX_DISCOVERY_BYTES = 2 * 1024 * 1024
_USER_AGENT = "career-scout-mcp/0.4 (+https://github.com/yash1648/career-scout-mcp)"
_HTML_TAG_RE = re.compile(r"<[^>]+>")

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
    (
        "rippling",
        re.compile(
            r"https?://(?:ats|jobs)\.rippling\.com/([A-Za-z0-9._-]+)", re.IGNORECASE
        ),
    ),
    (
        "breezy",
        re.compile(r"https?://([A-Za-z0-9-]+)\.breezy\.hr", re.IGNORECASE),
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
    return [
        p["url"] for p in _extract_json_ld_items(soup) if isinstance(p.get("url"), str)
    ]


def _extract_json_ld_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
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
                raw_type = item.get("@type")
                is_job = raw_type == "JobPosting" or (
                    isinstance(raw_type, list) and "JobPosting" in raw_type
                )
                if is_job:
                    items.append(item)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
    return items


def extract_json_ld_job_postings(
    html_text: str,
    *,
    base_url: str,
    source: str = "career_page",
) -> list[JobPosting]:
    """Extract schema.org JobPosting JSON-LD records safely without fabricating metadata."""
    soup = BeautifulSoup(html_text, "lxml")
    postings: list[JobPosting] = []
    seen_urls: set[str] = set()
    for item in _extract_json_ld_items(soup):
        title = str(item.get("title") or "").strip()
        raw_url = str(item.get("url") or base_url).strip()
        full_url = urljoin(base_url, raw_url)
        if not title or not full_url.startswith(("http://", "https://")):
            continue
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        org = item.get("hiringOrganization")
        company = (
            str(org.get("name") or "").strip()
            if isinstance(org, dict)
            else str(org or "").strip()
        ) or None

        locations: list[str] = []
        raw_locs = item.get("jobLocation")
        loc_list = (
            raw_locs if isinstance(raw_locs, list) else ([raw_locs] if raw_locs else [])
        )
        for loc in loc_list:
            if isinstance(loc, dict):
                addr = loc.get("address")
                if isinstance(addr, dict):
                    parts = [
                        str(addr.get(k) or "").strip()
                        for k in ("addressLocality", "addressRegion", "addressCountry")
                        if addr.get(k)
                    ]
                    if parts:
                        locations.append(", ".join(parts))
                elif isinstance(loc.get("name"), str) and loc["name"].strip():
                    locations.append(loc["name"].strip())

        is_remote = (
            True
            if str(item.get("jobLocationType") or "").upper() == "TELECOMMUTE"
            else None
        )
        raw_emp = item.get("employmentType")
        emp_types: list[str] = []
        if isinstance(raw_emp, str) and raw_emp.strip():
            emp_types = [raw_emp.strip()]
        elif isinstance(raw_emp, list):
            emp_types = [str(e).strip() for e in raw_emp if str(e).strip()]

        posted_at = parse_posted_at(item.get("datePosted"))
        raw_desc = item.get("description")
        description: str | None = None
        if isinstance(raw_desc, str) and raw_desc.strip():
            plain = unescape(_HTML_TAG_RE.sub(" ", raw_desc))
            description = sanitize_external_text(
                " ".join(plain.split()), max_chars=16384
            )

        salary_text: str | None = None
        base_sal = item.get("baseSalary")
        if isinstance(base_sal, dict):
            currency = str(base_sal.get("currency") or "").strip()
            val = base_sal.get("value")
            if isinstance(val, dict):
                lo = val.get("minValue")
                hi = val.get("maxValue")
                unit = str(val.get("unitText") or "").strip()
                if lo is not None or hi is not None:
                    salary_text = f"{currency} {lo or ''}-{hi or ''} {unit}".strip()
            elif val is not None:
                salary_text = f"{currency} {val}".strip()

        try:
            postings.append(
                JobPosting(
                    source=source,
                    title=sanitize_external_text(title, max_chars=300),
                    company=sanitize_external_text(company, max_chars=200)
                    if company
                    else None,
                    url=full_url,
                    locations=locations,
                    is_remote=is_remote,
                    employment_types=emp_types,
                    posted_at=posted_at,
                    posted_at_basis="source_reported" if posted_at else "unknown",
                    raw_posted_text=str(item.get("datePosted") or "") or None,
                    description=description,
                    salary_text=salary_text,
                )
            )
        except ValidationError:
            continue
    return postings


def parse_safe_sitemap_urls(
    xml_text: str,
    *,
    origin: str,
    max_urls: int = MAX_SITEMAP_JOB_URLS,
) -> tuple[list[str], list[str]]:
    """Parse sitemap XML safely (DTD/XXE/network disabled); returns (sub_sitemaps, career_urls)."""
    raw_bytes = xml_text.encode("utf-8", errors="replace")
    if len(raw_bytes) > MAX_DISCOVERY_BYTES:
        return [], []
    if b"<!DOCTYPE" in raw_bytes or b"<!ENTITY" in raw_bytes:
        return [], []
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
    )
    try:
        root = etree.fromstring(raw_bytes, parser=parser)
    except etree.XMLSyntaxError:
        return [], []

    origin_parts = urlsplit(origin)
    sub_sitemaps: list[str] = []
    career_urls: list[str] = []
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        tag = elem.tag.split("}")[-1].lower()
        if tag != "loc" or not elem.text:
            continue
        loc = elem.text.strip()
        parsed = urlsplit(loc)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        if (parsed.scheme.lower(), parsed.netloc.lower()) != (
            origin_parts.scheme.lower(),
            origin_parts.netloc.lower(),
        ):
            continue
        parent = elem.getparent()
        parent_tag = (
            parent.tag.split("}")[-1].lower()
            if parent is not None and isinstance(parent.tag, str)
            else ""
        )
        if parent_tag == "sitemap":
            if "job" in loc.lower() or "career" in loc.lower():
                sub_sitemaps.append(loc)
        elif parent_tag == "url" and any(
            k in loc.lower() for k in ("/job", "/career", "/opening", "/position")
        ):
            career_urls.append(loc)
            if len(career_urls) >= max_urls:
                break
    return sub_sitemaps[:2], career_urls[:max_urls]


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
        async with client.stream(
            "GET", current, follow_redirects=False, timeout=10.0
        ) as resp:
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

        # 3. Bounded sitemap fallback when initial pages yielded no ATS board
        if not discovered:
            sitemap_candidates: list[str] = []
            if robots_res and robots_res[0] == 200 and robots_res[2]:
                for line in robots_res[2].splitlines():
                    if line.lower().startswith("sitemap:"):
                        sm_url = line.split(":", 1)[1].strip()
                        sm_parts = urlsplit(sm_url)
                        if (sm_parts.scheme.lower(), sm_parts.netloc.lower()) == (
                            parsed.scheme.lower(),
                            parsed.netloc.lower(),
                        ):
                            sitemap_candidates.append(sm_url)
            if not sitemap_candidates:
                sitemap_candidates.append(urljoin(origin + "/", "sitemap.xml"))

            sitemaps_fetched = 0
            career_page_urls: list[str] = []
            for sm_url in sitemap_candidates[:MAX_SITEMAP_FETCHES]:
                if sitemaps_fetched >= MAX_SITEMAP_FETCHES:
                    break
                if not rp.can_fetch(_USER_AGENT, sm_url):
                    continue
                sm_res = await _safe_get_text(active_client, sm_url, robots=rp)
                sitemaps_fetched += 1
                if not sm_res or sm_res[0] >= 400:
                    continue
                sub_sms, urls = parse_safe_sitemap_urls(sm_res[2], origin=origin)
                career_page_urls.extend(urls)
                for sub_sm in sub_sms:
                    if sitemaps_fetched >= MAX_SITEMAP_FETCHES:
                        break
                    if not rp.can_fetch(_USER_AGENT, sub_sm):
                        continue
                    sub_res = await _safe_get_text(active_client, sub_sm, robots=rp)
                    sitemaps_fetched += 1
                    if sub_res and sub_res[0] < 400:
                        _, sub_urls = parse_safe_sitemap_urls(sub_res[2], origin=origin)
                        career_page_urls.extend(sub_urls)

            for cp_url in career_page_urls[:MAX_DISCOVERY_PAGES]:
                if not rp.can_fetch(_USER_AGENT, cp_url):
                    continue
                cp_res = await _safe_get_text(active_client, cp_url, robots=rp)
                if not cp_res or cp_res[0] >= 400:
                    continue
                _st, cp_final, cp_body = cp_res
                if hit := extract_ats_from_url(cp_final):
                    prov, tok = hit
                    discovered.setdefault(
                        (prov, tok),
                        {
                            "provider": prov,
                            "board_token": tok,
                            "provenance": "sitemap",
                        },
                    )
                cp_soup = BeautifulSoup(cp_body, "lxml")
                for tag_name, attr in (("a", "href"), ("iframe", "src")):
                    for el in cp_soup.find_all(tag_name):
                        val = el.get(attr)
                        if isinstance(val, str) and (
                            hit := extract_ats_from_url(urljoin(cp_final, val))
                        ):
                            prov, tok = hit
                            discovered.setdefault(
                                (prov, tok),
                                {
                                    "provider": prov,
                                    "board_token": tok,
                                    "provenance": "sitemap",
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
