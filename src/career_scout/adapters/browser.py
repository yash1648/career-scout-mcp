"""
Optional OpenCLI/Chromium browser adapter — degradable, never crashes the pipeline.

Renders client-side-only pages (e.g. Hirist job DETAIL pages) that have empty embedded data.
Everything else in the project works WITHOUT Chromium — this adapter degrades gracefully.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    SourceHealth,
    communicate_with_timeout,
)
from career_scout.models import JobPosting


@dataclass(frozen=True, slots=True)
class BrowserConfig:
    """Configuration for the browser adapter."""

    opencli_path: str | None = None  # Resolved automatically if None
    daemon_url: str = "http://127.0.0.1:19825"
    session_name: str = "career-scout"
    page_load_timeout: float = 30.0
    eval_timeout: float = 10.0
    probe_cache_ttl: float = 60.0  # Cache daemon availability for 60s


@dataclass
class _BrowserState:
    """Mutable state for daemon availability caching."""

    available: bool | None = None
    last_probe: float = 0.0
    profiles: list[dict] = field(default_factory=list)
    error_reason: str | None = None


class BrowserAdapter(PortalAdapter):
    """
    Browser-backed adapter for client-rendered pages.

    Reports fetch failures separately from a rendered page with no postings.
    """

    def __init__(
        self,
        config: BrowserConfig | None = None,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
    ):
        self._config = config or BrowserConfig()
        self._client = client
        self._retry = retry_policy or RetryPolicy()
        self._own_client = client is None
        self._state = _BrowserState()
        self._opencli_path = self._resolve_opencli()
        self._semaphore = asyncio.Semaphore(2)  # Very conservative - browser is heavy

    def _resolve_opencli(self) -> str | None:
        """Resolve opencli binary from config, env var, PATH, or standard locations."""
        return _resolve_opencli_binary(self._config.opencli_path)

    async def _probe_daemon(self, force: bool = False) -> bool:
        """Probe the OpenCLI daemon, cache result for probe_cache_ttl seconds."""
        now = time.time()
        if (
            not force
            and self._state.available is not None
            and (now - self._state.last_probe) < self._config.probe_cache_ttl
        ):
            return self._state.available

        if not self._opencli_path:
            self._state.available = False
            self._state.error_reason = "opencli binary not found"
            self._state.last_probe = now
            return False

        try:
            # Use opencli daemon status to check daemon (output is JSON by default)
            proc = await asyncio.create_subprocess_exec(
                self._opencli_path,
                "daemon",
                "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await communicate_with_timeout(proc, 5.0)
            if proc.returncode != 0:
                self._state.available = False
                self._state.error_reason = (
                    f"opencli daemon status exited with code {proc.returncode}"
                )
                self._state.last_probe = now
                return False

            data = json.loads(stdout.decode())
            if not data.get("ok") or not data.get("data", {}).get("running"):
                self._state.available = False
                self._state.error_reason = "daemon not running"
                self._state.last_probe = now
                return False

            daemon_data = data["data"]
            # Trap: top-level extensionConnected can be false while profiles[] are connected
            top_connected = daemon_data.get("extensionConnected", False)
            profiles = daemon_data.get("profiles", [])
            profile_connected = any(p.get("connected", False) for p in profiles)

            self._state.profiles = profiles
            self._state.available = top_connected or profile_connected
            if not self._state.available:
                self._state.error_reason = "no browser profile connected (daemon reachable but no Chromium with extension)"
            self._state.last_probe = now
            return self._state.available

        except TimeoutError:
            self._state.available = False
            self._state.error_reason = "daemon probe timed out"
            self._state.last_probe = now
            return False
        except (
            OSError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
            UnicodeDecodeError,
        ) as e:
            self._state.available = False
            self._state.error_reason = f"daemon probe error: {type(e).__name__}"
            self._state.last_probe = now
            return False

    async def health(self) -> SourceHealth:
        """Report precise availability — never raises."""
        await self._probe_daemon()

        if not self._opencli_path:
            return SourceHealth(
                source="browser",
                status="unavailable",
                reason="opencli binary not found in any standard location",
            )

        if not self._state.available:
            return SourceHealth(
                source="browser",
                status="unavailable",
                reason=self._state.error_reason
                or "daemon unreachable or no profile connected",
            )

        # Check for known gated portals
        # LinkedIn search requires auth; Indeed search DOM never exposes markers
        return SourceHealth(
            source="browser",
            status="ok",
            reason=f"daemon reachable, {len(self._state.profiles)} profile(s) connected",
        )

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        """Fetch via browser; return [] only with visible no-results evidence."""
        try:
            return await self._fetch_impl(query, filters or {})
        except PortalFetchError:
            raise
        except TimeoutError as exc:
            raise PortalFetchError(
                "unavailable", "Browser navigation or evaluation timed out"
            ) from exc
        except OSError as exc:
            raise PortalFetchError(
                "unavailable", "OpenCLI browser command could not run"
            ) from exc
        except Exception as exc:
            raise PortalFetchError(
                "error", f"Browser fetch failed: {type(exc).__name__}"
            ) from exc

    async def _fetch_impl(
        self, query: str, filters: dict[str, Any]
    ) -> list[JobPosting]:
        """Internal fetch implementation."""
        if not await self._probe_daemon():
            raise PortalFetchError(
                "unavailable",
                self._state.error_reason or "Browser daemon or profile unavailable",
            )

        # For Hirist, we navigate to the search page and extract the rendered job cards
        # The query is a search term; we build the search URL
        base_url = "https://www.hirist.tech/search/"
        search_url = f"{base_url}{query.replace(' ', '-')}-jobs"

        # Open the page
        await self._opencli_open(search_url)

        # Wait for content to render - try to find job cards
        # Hirist uses Next.js, jobs appear after hydration
        await asyncio.sleep(3.0)  # Give hydration time

        # Extract visible text and look for job cards
        text = await self._opencli_eval("document.body.innerText")
        jobs = self._parse_browser_text(text)
        if jobs:
            return jobs
        lines = {line.strip().casefold().rstrip(".!") for line in text.splitlines()}
        if lines & {"access denied", "verify you are human", "you have been blocked"}:
            raise PortalFetchError("blocked", "Browser found a block or challenge page")
        if lines & {
            "sign in to view jobs",
            "log in to view jobs",
            "authentication required",
        }:
            raise PortalFetchError("needs_login", "Browser found a sign-in requirement")
        if lines & {"no jobs found", "no matching jobs found", "0 jobs found"}:
            return []
        raise PortalFetchError(
            "error", "Browser found neither job links nor a no-results notice"
        )

    async def _opencli_open(self, url: str) -> None:
        """Open a URL in the browser session."""
        if not self._opencli_path:
            raise RuntimeError("opencli not available")
        proc = await asyncio.create_subprocess_exec(
            self._opencli_path,
            "browser",
            "--session",
            self._config.session_name,
            "open",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await communicate_with_timeout(proc, self._config.page_load_timeout)
        if proc.returncode != 0:
            raise PortalFetchError(
                "error", f"OpenCLI browser open exited with code {proc.returncode}"
            )

    async def _opencli_eval(self, js: str) -> str:
        """Evaluate JavaScript in the browser session."""
        if not self._opencli_path:
            raise RuntimeError("opencli not available")
        proc = await asyncio.create_subprocess_exec(
            self._opencli_path,
            "browser",
            "--session",
            self._config.session_name,
            "eval",
            js,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await communicate_with_timeout(proc, self._config.eval_timeout)
        if proc.returncode != 0:
            raise PortalFetchError(
                "error", f"OpenCLI browser eval exited with code {proc.returncode}"
            )
        return stdout.decode()

    def _parse_browser_text(self, text: str) -> list[JobPosting]:
        """Parse job listings from browser-extracted text — best effort."""
        jobs: list[JobPosting] = []
        lines = text.split("\n")
        current: dict[str, Any] = {}
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith(("https://", "http://")):
                url = urlsplit(line)
                if (
                    url.hostname in {"www.hirist.tech", "hirist.tech"}
                    and url.path.startswith("/j/")
                    and len(url.path) > 3
                    and not any(char.isspace() for char in line)
                ):
                    current["url"] = line
            elif any(
                kw in line.lower()
                for kw in ["year", "experience", "salary", "lakh", "ctc"]
            ):
                if current.get("title"):
                    if current.get("url"):
                        jobs.append(self._make_job(current))
                    current = {}
                current["experience"] = line
            elif len(line) > 5 and len(line) < 100 and not current.get("title"):
                current["title"] = line
            elif current.get("title") and not current.get("company"):
                current["company"] = line

        if current.get("title") and current.get("url"):
            jobs.append(self._make_job(current))

        return jobs

    def _make_job(self, data: dict[str, Any]) -> JobPosting:
        """Construct a JobPosting from parsed browser data."""
        return JobPosting(
            source="browser",
            title=data.get("title", "Unknown"),
            company=data.get("company"),
            url=data["url"],
            description=data.get("experience"),
            skill_hints=["browser-extracted"],
            raw_experience_text=data.get("experience"),
        )

    async def aclose(self) -> None:
        """Close owned client."""
        if self._own_client and self._client:
            await self._client.aclose()


def _resolve_opencli_binary(explicit_path: str | None = None) -> str | None:
    """Resolve opencli executable from explicit config, env var, PATH, or standard locations."""
    candidates = [
        explicit_path,
        os.environ.get("CAREER_SCOUT_OPENCLI_PATH"),
        shutil.which("opencli"),
        str(Path.home() / ".local/share/mise/installs/node/latest/bin/opencli"),
        "/usr/local/bin/opencli",
        "/opt/homebrew/bin/opencli",
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


# Convenience: probe browser availability without creating full adapter
async def probe_browser_availability(
    opencli_path: str | None = None,
    daemon_url: str = "http://127.0.0.1:19825",
) -> tuple[bool, str]:
    """Quick probe — returns (available, reason)."""
    opencli_path = _resolve_opencli_binary(opencli_path)

    if not opencli_path:
        return False, "opencli binary not found"

    try:
        proc = await asyncio.create_subprocess_exec(
            opencli_path,
            "daemon",
            "status",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await communicate_with_timeout(proc, 5.0)
        if proc.returncode != 0:
            return False, "opencli daemon status command failed"
        data = json.loads(stdout.decode())
        if not data.get("ok") or not data.get("data", {}).get("running"):
            return False, "daemon not running"
        daemon_data = data["data"]
        profiles = daemon_data.get("profiles", [])
        connected = any(p.get("connected", False) for p in profiles)
        if connected:
            return True, f"{len(profiles)} profile(s) connected"
        if daemon_data.get("extensionConnected"):
            return True, "extension connected (top-level)"
        return False, "daemon reachable but no profile connected"
    except (
        OSError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
        UnicodeDecodeError,
    ) as e:
        return False, f"probe error: {type(e).__name__}"
