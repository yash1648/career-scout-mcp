"""Configurable public ATS board adapter (Greenhouse, Lever, Ashby)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    batch_fetch_error,
    create_http_client,
)
from career_scout.models import JobPosting, SourceHealth, now_utc, parse_posted_at
from career_scout.store import resolve_cache_root
from career_scout.verify import (
    VerificationError,
    sanitize_external_text,
    validate_public_http_url,
)

SOURCE_ID = "ats_boards"
ATSProvider = Literal["greenhouse", "lever", "ashby"]
ATS_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class ATSBoardConfig:
    """Validated ATS board entry."""

    provider: ATSProvider
    token: str
    company: str | None = None


def validate_board_token(token: str) -> str:
    """Enforce a safe identifier charset (prevents path/query/SSRF injection)."""
    cleaned = token.strip()
    if not _SAFE_TOKEN_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid ATS board token: {token!r}")
    return cleaned


def build_board_url(provider: ATSProvider, token: str) -> str:
    """Build the fixed public JSON endpoint URL for a validated board token."""
    safe_token = validate_board_token(token)
    if provider == "greenhouse":
        return (
            f"https://boards-api.greenhouse.io/v1/boards/{safe_token}/jobs?content=true"
        )
    if provider == "lever":
        return f"https://api.lever.co/v0/postings/{safe_token}?mode=json"
    if provider == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{safe_token}"
    raise ValueError(f"Unsupported ATS provider: {provider!r}")


def resolve_ats_config_path(config_path: Path | str | None = None) -> Path:
    """Resolve ATS boards config path (honours ``CAREER_SCOUT_ATS_BOARDS_PATH``)."""
    if config_path is not None:
        return Path(config_path).expanduser()
    env_path = os.environ.get("CAREER_SCOUT_ATS_BOARDS_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return resolve_cache_root() / "ats_boards.json"


def load_ats_boards(config_path: Path | str | None = None) -> list[ATSBoardConfig]:
    """Load and validate ATS board definitions; returns [] when config file is absent."""
    path = resolve_ats_config_path(config_path)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PortalFetchError(
            "error", f"Failed to read ATS boards config: {type(exc).__name__}"
        ) from exc

    if isinstance(raw, Mapping):
        entries = raw.get("boards", [])
    elif isinstance(raw, list):
        entries = raw
    else:
        raise PortalFetchError(
            "error", "ATS boards config must be a JSON object or list"
        )

    if not isinstance(entries, list):
        raise PortalFetchError("error", "ATS boards config 'boards' must be a list")

    boards: list[ATSBoardConfig] = []
    for item in entries:
        if not isinstance(item, Mapping):
            raise PortalFetchError("error", "Each ATS board entry must be an object")
        provider = str(item.get("provider", "")).strip().lower()
        if provider not in ("greenhouse", "lever", "ashby"):
            raise PortalFetchError("error", f"Unsupported ATS provider: {provider!r}")
        token_raw = str(item.get("token", ""))
        try:
            token = validate_board_token(token_raw)
        except ValueError as exc:
            raise PortalFetchError("error", str(exc)) from exc
        company_raw = item.get("company")
        company = (
            str(company_raw).strip()
            if isinstance(company_raw, str) and company_raw.strip()
            else None
        )
        boards.append(ATSBoardConfig(provider=provider, token=token, company=company))  # type: ignore[arg-type]
    return boards


def _clean_html_text(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    stripped = _HTML_TAG_RE.sub(" ", unescape(raw))
    collapsed = " ".join(stripped.split())
    return sanitize_external_text(collapsed, max_chars=4096)


def parse_greenhouse_jobs(payload: Any, board: ATSBoardConfig) -> list[JobPosting]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("jobs"), list):
        raise PortalFetchError("error", f"Invalid Greenhouse payload for {board.token}")
    company = board.company or board.token.replace("-", " ").title()
    jobs: list[JobPosting] = []
    for item in payload["jobs"]:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("absolute_url") or "").strip()
        if not title or not url:
            continue
        loc_obj = item.get("location")
        loc_name = (
            str(loc_obj.get("name") or "").strip()
            if isinstance(loc_obj, Mapping)
            else ""
        )
        locations = [loc_name] if loc_name else []
        posted = parse_posted_at(item.get("updated_at") or item.get("first_published"))
        desc = _clean_html_text(
            item.get("content") if isinstance(item.get("content"), str) else None
        )
        is_remote = (
            any("remote" in loc.lower() for loc in locations)
            or "remote" in title.lower()
        )
        try:
            jobs.append(
                JobPosting(
                    source=f"greenhouse:{board.token}",
                    source_id=str(item.get("id") or ""),
                    title=title,
                    company=company,
                    url=url,
                    apply_url=None,
                    posted_at=posted,
                    posted_at_basis="source_reported" if posted else "unknown",
                    description=desc,
                    locations=locations,
                    is_remote=True if is_remote else None,
                )
            )
        except ValidationError:
            continue
    return jobs


def parse_lever_jobs(payload: Any, board: ATSBoardConfig) -> list[JobPosting]:
    if not isinstance(payload, list):
        raise PortalFetchError("error", f"Invalid Lever payload for {board.token}")
    company = board.company or board.token.replace("-", " ").title()
    jobs: list[JobPosting] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("text") or "").strip()
        url = str(item.get("hostedUrl") or "").strip()
        if not title or not url:
            continue
        apply_url = str(item.get("applyUrl") or url).strip()
        cats = (
            item.get("categories")
            if isinstance(item.get("categories"), Mapping)
            else {}
        )
        locs: list[str] = []
        if isinstance(cats.get("location"), str) and cats["location"].strip():
            locs.append(cats["location"].strip())
        if isinstance(cats.get("allLocations"), list):
            for extra in cats["allLocations"]:
                if (
                    isinstance(extra, str)
                    and extra.strip()
                    and extra.strip() not in locs
                ):
                    locs.append(extra.strip())
        posted = parse_posted_at(item.get("createdAt"))
        raw_desc = item.get("descriptionPlain") or item.get("description")
        desc = _clean_html_text(raw_desc if isinstance(raw_desc, str) else None)
        workplace = str(item.get("workplaceType") or "").lower()
        is_remote = workplace == "remote" or any(
            "remote" in loc.lower() for loc in locs
        )
        try:
            jobs.append(
                JobPosting(
                    source=f"lever:{board.token}",
                    source_id=str(item.get("id") or ""),
                    title=title,
                    company=company,
                    url=url,
                    apply_url=apply_url,
                    posted_at=posted,
                    posted_at_basis="source_reported" if posted else "unknown",
                    description=desc,
                    locations=locs,
                    is_remote=True if is_remote else None,
                )
            )
        except ValidationError:
            continue
    return jobs


def parse_ashby_jobs(payload: Any, board: ATSBoardConfig) -> list[JobPosting]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("jobs"), list):
        raise PortalFetchError("error", f"Invalid Ashby payload for {board.token}")
    company = board.company or board.token.replace("-", " ").title()
    jobs: list[JobPosting] = []
    for item in payload["jobs"]:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("jobUrl") or "").strip()
        if not title or not url:
            continue
        apply_url = str(item.get("applyUrl") or url).strip()
        locs: list[str] = []
        if isinstance(item.get("location"), str) and item["location"].strip():
            locs.append(item["location"].strip())
        if isinstance(item.get("secondaryLocations"), list):
            for sec in item["secondaryLocations"]:
                if isinstance(sec, Mapping) and isinstance(sec.get("location"), str):
                    loc_s = sec["location"].strip()
                    if loc_s and loc_s not in locs:
                        locs.append(loc_s)
        posted = parse_posted_at(item.get("publishedAt"))
        raw_desc = item.get("descriptionPlain") or item.get("descriptionHtml")
        desc = _clean_html_text(raw_desc if isinstance(raw_desc, str) else None)
        is_remote_raw = item.get("isRemote")
        is_remote = (
            is_remote_raw
            if isinstance(is_remote_raw, bool)
            else (True if any("remote" in loc.lower() for loc in locs) else None)
        )
        try:
            jobs.append(
                JobPosting(
                    source=f"ashby:{board.token}",
                    source_id=str(item.get("id") or ""),
                    title=title,
                    company=company,
                    url=url,
                    apply_url=apply_url,
                    posted_at=posted,
                    posted_at_basis="source_reported" if posted else "unknown",
                    description=desc,
                    locations=locs,
                    is_remote=is_remote,
                )
            )
        except ValidationError:
            continue
    return jobs


class ATSBoardsAdapter(PortalAdapter):
    """Fetch jobs from user-configured public Greenhouse, Lever, and Ashby boards."""

    source_id = SOURCE_ID

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self._own_client = client is None
        self._client = client or create_http_client()
        self._retry = retry_policy or RetryPolicy()
        self._config_path = config_path

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _get_bounded_json(self, url: str) -> Any:
        resolver = None
        if isinstance(getattr(self._client, "_transport", None), httpx.MockTransport):

            async def _mock_resolver(_host: str, _port: int) -> list[Any]:
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
                ]

            resolver = _mock_resolver

        try:
            await validate_public_http_url(url, resolver=resolver)
        except VerificationError as exc:
            raise PortalFetchError("unavailable", str(exc)) from exc

        async def _do_stream() -> httpx.Response:
            async with self._client.stream("GET", url, follow_redirects=False) as resp:
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > ATS_MAX_RESPONSE_BYTES:
                        raise PortalFetchError(
                            "error",
                            f"ATS response exceeded {ATS_MAX_RESPONSE_BYTES} bytes",
                        )
                    chunks.append(chunk)
                # Strip content-encoding/length because aiter_bytes() already yields decoded bytes.
                clean_headers = {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower() not in ("content-encoding", "content-length")
                }
                return httpx.Response(
                    resp.status_code,
                    content=b"".join(chunks),
                    headers=clean_headers,
                    request=resp.request,
                )

        response = await self._retry.execute_with_response(_do_stream)
        try:
            return response.json()
        except ValueError as exc:
            raise PortalFetchError(
                "error",
                "ATS board returned invalid JSON",
                http_status=response.status_code,
            ) from exc

    async def _fetch_board(self, board: ATSBoardConfig) -> list[JobPosting]:
        url = build_board_url(board.provider, board.token)
        payload = await self._get_bounded_json(url)
        if board.provider == "greenhouse":
            return parse_greenhouse_jobs(payload, board)
        if board.provider == "lever":
            return parse_lever_jobs(payload, board)
        return parse_ashby_jobs(payload, board)

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        boards = load_ats_boards(self._config_path)
        if not boards:
            return []

        batches = await asyncio.gather(
            *(self._fetch_board(b) for b in boards),
            return_exceptions=True,
        )
        terms = [t.lower() for t in query.split() if len(t) >= 2]
        loc_filter = (
            str(filters.get("location")).strip().lower()
            if filters and filters.get("location")
            else None
        )

        results: list[JobPosting] = []
        failures: list[Exception] = []
        seen: set[str] = set()
        for batch in batches:
            if isinstance(batch, BaseException):
                if not isinstance(batch, Exception):
                    raise batch
                failures.append(batch)
                continue
            for job in batch:
                if job.canonical_url in seen:
                    continue
                seen.add(job.canonical_url)
                if terms:
                    haystack = f"{job.title} {job.company or ''} {job.description or ''}".lower()
                    if not any(t in haystack for t in terms):
                        continue
                if loc_filter:
                    loc_hay = " ".join(job.locations).lower()
                    if loc_filter == "remote":
                        if not job.is_remote and "remote" not in loc_hay:
                            continue
                    elif loc_filter not in loc_hay:
                        continue
                results.append(job)

        if failures:
            raise batch_fetch_error(
                "ATS boards", len(boards), failures, results
            ) from failures[0]
        return results

    async def health(self) -> SourceHealth:
        start = now_utc()
        try:
            boards = load_ats_boards(self._config_path)
        except PortalFetchError as exc:
            return SourceHealth(
                source=self.source_id,
                status=exc.status,
                reason=exc.reason,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )

        if not boards:
            return SourceHealth(
                source=self.source_id,
                status="empty",
                reason="No ATS boards configured (set CAREER_SCOUT_ATS_BOARDS_PATH)",
                posting_count=0,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )

        try:
            first = await self._fetch_board(boards[0])
            return SourceHealth(
                source=self.source_id,
                status="ok" if first else "empty",
                reason=f"Configured {len(boards)} ATS board(s); first board returned {len(first)} posting(s)",
                posting_count=len(first),
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
        except PortalFetchError as exc:
            return SourceHealth(
                source=self.source_id,
                status=exc.status,
                reason=exc.reason,
                http_status=exc.http_status,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
