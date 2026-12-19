"""
Optional Exa web-search adapter — keyless hosted MCP at https://mcp.exa.ai/mcp.

Surfaces reposted aggregator pages that ARE directly readable:
jobfound.org, tymblhub.com, riseflake.com, myinternships.in, internshala.com/job/detail/*

NO date-filter parameter — recency usually unknown. Use `published` when present, else None.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from career_scout.adapters.base import (
    JsonAdapterBase,
    PortalFetchError,
    RetryPolicy,
    SourceHealth,
    batch_fetch_error,
    classify_fetch_error,
    communicate_with_timeout,
)
from career_scout.models import JobPosting, parse_posted_at


@dataclass
class ExaConfig:
    """Configuration for the Exa adapter."""

    mcp_url: str = "https://mcp.exa.ai/mcp"
    mcporter_path: str | None = None  # Resolved automatically if None
    default_results: int = 10
    max_results: int = 50
    request_timeout: float = 30.0


class ExaAdapter(JsonAdapterBase):
    """
    Exa web-search adapter via MCP streamable-HTTP or mcporter fallback.

    Never returns [] for failure — failures become SourceHealth with exact reasons.
    """

    def __init__(
        self,
        config: ExaConfig | None = None,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
    ):
        self._config = config or ExaConfig()
        self._client = client
        self._retry = retry_policy or RetryPolicy()
        self._own_client = client is None
        self._mcporter_path = self._resolve_mcporter()
        self._session_id: str | None = None
        self._initialized = False

    def _resolve_mcporter(self) -> str | None:
        """Resolve mcporter binary from config, env var, PATH, or standard locations."""
        env_path = os.environ.get("CAREER_SCOUT_MCPORTER_PATH")
        candidates = [
            self._config.mcporter_path,
            env_path,
            shutil.which("mcporter"),
            str(Path.home() / ".local/bin/mcporter"),
            "/usr/local/bin/mcporter",
        ]
        for c in candidates:
            if c and os.path.isfile(c) and os.access(c, os.X_OK):
                return c
        return None

    async def _ensure_mcp_session(self) -> str | None:
        """Initialize MCP session and return session ID."""
        if self._session_id or self._initialized:
            return self._session_id

        if not self._client:
            raise PortalFetchError("unavailable", "Exa MCP client is not configured")

        init_payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "career-scout", "version": "0.1.0"},
            },
        }
        resp = await self._client.post(
            self._config.mcp_url,
            json=init_payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            timeout=self._config.request_timeout,
        )
        self._parse_mcp_response(resp)
        self._session_id = resp.headers.get("mcp-session-id")

        notif_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            notif_headers["Mcp-Session-Id"] = self._session_id
        notif_resp = await self._client.post(
            self._config.mcp_url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=notif_headers,
            timeout=self._config.request_timeout,
        )
        notif_resp.raise_for_status()
        self._initialized = True
        return self._session_id

    def _parse_mcp_response(self, resp: httpx.Response) -> dict[str, Any]:
        """Read the result of a successful MCP response or raise with evidence."""
        resp.raise_for_status()
        ct = (resp.headers.get("content-type") or "").lower()
        text = resp.text.strip()
        if "text/event-stream" in ct or text.startswith(("event:", "data:")):
            # Return the last valid JSON-RPC payload from SSE data lines
            last_obj: dict[str, Any] = {}
            for line in text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        parsed = json.loads(payload)
                        if isinstance(parsed, dict):
                            last_obj = parsed
                    except json.JSONDecodeError:
                        continue
            data = last_obj
        else:
            try:
                data = resp.json()
            except ValueError as exc:
                raise PortalFetchError(
                    "error",
                    "Exa MCP returned invalid JSON",
                    http_status=resp.status_code,
                ) from exc
        result = data.get("result") if isinstance(data, dict) else None
        if (
            not isinstance(result, dict)
            or data.get("error") is not None
            or result.get("isError")
        ):
            raise PortalFetchError(
                "error",
                "Exa MCP returned an error or invalid result",
                http_status=resp.status_code,
            )
        return result

    async def _call_exa_tool(
        self, query: str, num_results: int
    ) -> list[dict[str, Any]]:
        """Call web_search_exa via MCP (supports both JSON and SSE responses)."""
        session_id = await self._ensure_mcp_session()
        if not self._client:
            raise PortalFetchError("unavailable", "Exa MCP client is not configured")

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        call_payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {
                "name": "web_search_exa",
                "arguments": {
                    "query": query,
                    "numResults": min(num_results, self._config.max_results),
                },
            },
        }
        resp = await self._client.post(
            self._config.mcp_url,
            json=call_payload,
            headers=headers,
            timeout=self._config.request_timeout,
        )
        result = self._parse_mcp_response(resp)
        items = self._result_items(result.get("structuredContent"))
        if items is not None:
            return items
        content = result.get("content")
        if isinstance(content, list):
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    items = self._search_text_items(part["text"])
                    if items is not None:
                        return items
        raise PortalFetchError(
            "error",
            "Exa MCP returned no recognizable search results",
            http_status=resp.status_code,
        )

    @staticmethod
    def _result_items(payload: Any) -> list[dict[str, Any]] | None:
        if isinstance(payload, dict) and payload.get("error") is not None:
            return None
        items = payload.get("results") if isinstance(payload, dict) else payload
        if isinstance(items, list) and all(isinstance(item, dict) for item in items):
            return items
        return None

    def _search_text_items(self, text: str) -> list[dict[str, Any]] | None:
        try:
            return self._result_items(json.loads(text))
        except ValueError:
            normalized = text.strip().casefold().rstrip(".")
            if normalized in ("no results found", "no results", "0 results"):
                return []
            parsed = self._parse_mcporter_text(text)
            if parsed:
                return parsed
            if any(marker in text for marker in ("Title:", "URL:", "\n---")):
                return []
            return None

    async def _call_via_mcporter(
        self, query: str, num_results: int
    ) -> list[dict[str, Any]]:
        """Fallback: call exa.web_search_exa via mcporter CLI."""
        if not self._mcporter_path:
            raise PortalFetchError(
                "unavailable", "Exa mcporter fallback is not configured"
            )

        try:
            proc = await asyncio.create_subprocess_exec(
                self._mcporter_path,
                "call",
                "exa.web_search_exa",
                f"query={query}",
                f"numResults={min(num_results, self._config.max_results)}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await communicate_with_timeout(
                proc, self._config.request_timeout
            )
        except TimeoutError as exc:
            raise PortalFetchError(
                "unavailable", "Exa mcporter fallback timed out"
            ) from exc
        except OSError as exc:
            raise PortalFetchError(
                "unavailable", "Exa mcporter fallback could not run"
            ) from exc
        if proc.returncode != 0:
            raise PortalFetchError(
                "error", f"Exa mcporter fallback exited with code {proc.returncode}"
            )
        items = self._search_text_items(stdout.decode(errors="replace"))
        if items is None:
            raise PortalFetchError(
                "error", "Exa mcporter returned no recognizable search results"
            )
        return items

    def _parse_mcporter_text(self, text: str) -> list[dict[str, Any]]:
        """Parse Exa/mcporter formatted text output into structured items."""
        items: list[dict[str, Any]] = []
        current: dict[str, Any] = {}
        in_highlights = False

        for raw_line in text.split("\n"):
            line = raw_line.strip()
            if line == "---":
                if current.get("title") and current.get("url"):
                    items.append(current)
                    current = {}
                in_highlights = False
                continue

            if line.startswith("Title: "):
                if current.get("title") and current.get("url"):
                    items.append(current)
                current = {"title": line[7:].strip()}
                in_highlights = False
            elif line.startswith("URL: "):
                current["url"] = line[5:].strip()
                in_highlights = False
            elif line.startswith("Published: "):
                pub = line[11:].strip()
                if pub and pub != "N/A":
                    current["published"] = pub
                in_highlights = False
            elif line.startswith("Author: "):
                author = line[8:].strip()
                if author and author != "N/A":
                    current["author"] = author
                in_highlights = False
            elif line.startswith("Highlights:"):
                in_highlights = True
                if "highlights" not in current:
                    current["highlights"] = []
                tail = line[11:].strip()
                if tail:
                    current["highlights"].append(tail)
            elif in_highlights and line:
                current.setdefault("highlights", []).append(line)

        if current.get("title") and current.get("url"):
            items.append(current)

        return items

    def _build_request(
        self, query: str, filters: dict[str, Any] | None
    ) -> httpx.Request:
        """Not used for Exa - we use MCP protocol directly."""
        # JsonAdapterBase expects this but we override fetch()
        return httpx.Request("GET", self._config.mcp_url)

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        """Not used for Exa - we use MCP protocol directly."""
        return []

    def _build_platform_queries(
        self, query: str, filters: dict[str, Any] | None
    ) -> list[str]:
        """Build targeted site: queries across Indian, startup, remote & ATS boards."""
        if "site:" in query or (filters and filters.get("multi_site") is False):
            return [query]

        location = (filters or {}).get("location") or ""
        loc_clause = f" {location}" if location else ""
        base = f"{query}{loc_clause}".strip()

        return [
            f"site:linkedin.com/jobs/view {base}",
            f"(site:instahyre.com/job- OR site:cutshort.io) {base}",
            f"(site:naukri.com/job-listings OR site:in.indeed.com) {base}",
            f"(site:wellfound.com OR site:glassdoor.co.in/job OR site:shine.com OR site:timesjobs.com) {base}",
            f"(site:boards.greenhouse.io OR site:jobs.lever.co OR site:jobs.ashbyhq.com) {base}",
            f"{base} careers job posting",
        ]

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        """Fetch via MCP (primary) or mcporter (fallback), with multi-platform fan-out."""
        num_results = (filters or {}).get("num_results", self._config.default_results)
        queries = self._build_platform_queries(query, filters)
        per_query = max(5, min(num_results, 10)) if len(queries) > 1 else num_results

        async def _run_one(q: str) -> list[JobPosting]:
            try:
                items = await self._call_exa_tool(q, per_query)
            except (httpx.HTTPError, PortalFetchError) as primary:
                if not self._mcporter_path or classify_fetch_error(primary).status in (
                    "needs_login",
                    "blocked",
                ):
                    raise
                try:
                    items = await self._call_via_mcporter(q, per_query)
                except PortalFetchError as fallback:
                    raise batch_fetch_error(
                        f"Exa transports (fallback: {fallback.reason})",
                        2,
                        [primary, fallback],
                        [],
                    ) from fallback
            jobs = self._normalize_items(items, query)
            if items and not jobs:
                raise PortalFetchError(
                    "error", "Exa search returned no valid job records"
                )
            return jobs

        batches = await asyncio.gather(
            *(_run_one(q) for q in queries), return_exceptions=True
        )
        merged: dict[str, JobPosting] = {}
        failures: list[Exception] = []
        for batch in batches:
            if isinstance(batch, BaseException):
                if not isinstance(batch, Exception):
                    raise batch
                failures.append(batch)
            else:
                for job in batch:
                    merged.setdefault(job.canonical_url, job)
        jobs = list(merged.values())
        if failures:
            raise batch_fetch_error(
                "Exa queries", len(queries), failures, jobs
            ) from failures[0]
        return jobs

    @staticmethod
    def _infer_source_from_url(url: str) -> str:
        """Map a discovered job URL to its true portal name when recognizable."""
        host = urlsplit(url).netloc.lower()
        domain_map = (
            ("linkedin.com", "linkedin"),
            ("naukri.com", "naukri"),
            ("instahyre.com", "instahyre"),
            ("cutshort.io", "cutshort"),
            ("indeed.com", "indeed"),
            ("glassdoor.", "glassdoor"),
            ("wellfound.com", "wellfound"),
            ("angel.co", "wellfound"),
            ("shine.com", "shine"),
            ("timesjobs.com", "timesjobs"),
            ("foundit.in", "foundit"),
            ("hirist.tech", "hirist"),
            ("freshersworld.com", "freshersworld"),
            ("weworkremotely.com", "weworkremotely"),
            ("greenhouse.io", "greenhouse"),
            ("lever.co", "lever"),
            ("ashbyhq.com", "ashby"),
        )
        for needle, name in domain_map:
            if needle in host:
                return name
        return "exa"

    @staticmethod
    def _extract_job_id_from_url(url: str) -> str | None:
        """Extract platform-specific job ID from common job URLs."""
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if qs.get("jk"):
            return qs["jk"][0]
        if qs.get("currentJobId"):
            return qs["currentJobId"][0]

        patterns = (
            r"linkedin\.com/jobs/view/(?:[^/]*-)?(\d+)",
            r"instahyre\.com/job-(\d+)-",
            r"naukri\.com/job-listings-.*-(\d{6,})",
            r"hirist\.tech/j/.*-(\d+)",
            r"greenhouse\.io/[^/]+/jobs/(\d+)",
        )
        for pat in patterns:
            m = re.search(pat, url, re.IGNORECASE)
            if m:
                return m.group(1)
        return None

    @staticmethod
    def _extract_company(title: str, highlights: list[str]) -> str | None:
        """Extract company name when explicitly stated in title or highlights."""
        m = re.search(r"\bjob\s+at\s+([^|\-–—]+)", title, re.IGNORECASE)
        if m:
            comp = m.group(1).strip()
            if comp and len(comp) <= 80:
                return comp
        m_li = re.match(r"^([^|\-–—]+?)\s+hiring\s+", title, re.IGNORECASE)
        if m_li:
            comp = m_li.group(1).strip()
            if comp and len(comp) <= 80:
                return comp
        for line in highlights[:6]:
            m2 = re.match(r"^#{1,3}\s*at\s+(.+)$", line.strip(), re.IGNORECASE)
            if m2:
                comp = m2.group(1).strip()
                if comp and len(comp) <= 80:
                    return comp
        return None

    def _normalize_items(
        self, items: list[dict[str, Any]], query: str
    ) -> list[JobPosting]:
        """Normalize Exa results to JobPosting."""
        jobs: list[JobPosting] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("name") or "Untitled"
            url = item.get("url") or item.get("link")
            if not url:
                continue

            posted_at = None
            if "published" in item:
                posted_at = parse_posted_at(str(item["published"]))

            highlights = item.get("highlights") or []
            if isinstance(highlights, str):
                highlights = [highlights]
            desc_parts = [title] + [str(h) for h in highlights]
            description = "\n".join(desc_parts)[:4096]
            source = self._infer_source_from_url(url)
            source_id = self._extract_job_id_from_url(url)
            company = self._extract_company(title, [str(h) for h in highlights])

            jobs.append(
                JobPosting(
                    source=source,
                    source_id=source_id,
                    title=title,
                    company=company,
                    url=url,
                    description=description,
                    posted_at=posted_at,
                    skill_hints=["web-search", query],
                    raw_experience_text=None,
                )
            )
        return jobs

    async def health(self) -> SourceHealth:
        """Check both MCP endpoint and mcporter availability."""
        try:
            await self._ensure_mcp_session()
        except (httpx.HTTPError, PortalFetchError) as exc:
            failure = classify_fetch_error(exc)
        else:
            return SourceHealth(
                source="exa", status="ok", reason="MCP initialization succeeded"
            )

        if self._mcporter_path and failure.status not in ("needs_login", "blocked"):
            try:
                await asyncio.wait_for(self._call_via_mcporter("test", 1), timeout=10)
            except (PortalFetchError, TimeoutError) as exc:
                failure = batch_fetch_error("Exa transports", 2, [failure, exc], [])
            else:
                return SourceHealth(
                    source="exa", status="ok", reason="mcporter fallback available"
                )

        return SourceHealth(
            source="exa",
            status=failure.status,
            reason=failure.reason,
            http_status=failure.http_status,
        )

    async def aclose(self) -> None:
        if self._own_client and self._client:
            await self._client.aclose()
