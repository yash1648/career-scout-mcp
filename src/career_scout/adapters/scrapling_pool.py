"""Bounded async access to Scrapling browser sessions via isolated subprocess workers."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_CLOSED_SESSION_ERRORS = (
    "context manager closed",
    "context manager has been closed",
    "browser closed",
    "context closed",
    "target closed",
    "browser process",
    "target page, context or browser has been closed",
    "worker exited",
    "worker stream closed",
)


class ScraplingWorkerError(RuntimeError):
    """Error raised by an isolated Scrapling subprocess worker."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


@dataclass
class ScraplingPage:
    """Lightweight page wrapper returned by a subprocess Scrapling worker."""

    status: int
    html: str = ""
    text: str = ""
    url: str = ""

    def get_all_text(self) -> str:
        return self.text or self.html

    def css(self, selector: str) -> Any:
        try:
            from scrapling.parser import Selector
        except ImportError as exc:
            raise ImportError(
                "Optional browser extra is not installed. Install with: pip install 'career-scout-mcp[browser]'"
            ) from exc
        return Selector(self.html, url=self.url).css(selector)


@dataclass
class ScraplingPoolConfig:
    """Pool settings. Timeouts and request intervals are in seconds."""

    max_concurrent: int = 3
    headless: bool = True
    solve_cloudflare: bool = True
    block_webrtc: bool = True
    hide_canvas: bool = True
    dns_over_https: bool = True
    google_search: bool = False
    real_chrome: bool = False
    timeout: float = 60.0
    proxy: str | dict[str, str] | None = None
    min_request_interval: float = 1.0
    shutdown_timeout: float = 5.0
    kill_grace_seconds: float = 0.5
    worker_cmd: tuple[str, ...] | None = None


@dataclass(eq=False)
class _WorkerSlot:
    process: asyncio.subprocess.Process | None = None
    initialized: bool = False
    in_use: bool = True
    last_used: float = 0.0
    last_error: str | None = None
    closing: asyncio.Future[None] | None = None


class ScraplingSessionPool:
    """Manage isolated subprocess workers for Scrapling StealthySession."""

    def __init__(self, config: ScraplingPoolConfig | None = None) -> None:
        self._config = config or ScraplingPoolConfig()
        if self._config.max_concurrent < 1:
            raise ValueError("max_concurrent must be positive")
        for seconds in (
            self._config.timeout,
            self._config.shutdown_timeout,
            self._config.kill_grace_seconds,
        ):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("Pool timeouts must be finite and positive")
        self._slots: list[_WorkerSlot] = []
        self._changed = asyncio.Event()
        self._domain_ready_at: dict[str, float] = {}
        self._shutdown = False

    def _worker_command(self) -> tuple[str, ...]:
        if self._config.worker_cmd:
            return self._config.worker_cmd
        return (sys.executable, "-m", "career_scout.adapters.scrapling_worker")

    def _session_init_payload(self) -> dict[str, Any]:
        return {
            "cmd": "init",
            "config": {
                "headless": self._config.headless,
                "solve_cloudflare": self._config.solve_cloudflare,
                "block_webrtc": self._config.block_webrtc,
                "hide_canvas": self._config.hide_canvas,
                "dns_over_https": self._config.dns_over_https,
                "google_search": self._config.google_search,
                "real_chrome": self._config.real_chrome,
                "proxy": self._config.proxy,
            },
        }

    async def _acquire(self, url: str) -> _WorkerSlot:
        domain = urlparse(url).netloc
        while not self._shutdown:
            now = time.monotonic()
            delay = self._domain_ready_at.get(domain, now) - now
            if delay <= 0:
                slot = next(
                    (s for s in self._slots if not s.in_use and s.closing is None),
                    None,
                )
                if slot is None and len(self._slots) < self._config.max_concurrent:
                    slot = _WorkerSlot()
                    self._slots.append(slot)
                if slot is not None:
                    slot.in_use = True
                    slot.last_used = now
                    self._domain_ready_at[domain] = (
                        now + self._config.min_request_interval
                    )
                    return slot

            self._changed.clear()
            try:
                async with asyncio.timeout(delay if delay > 0 else None):
                    await self._changed.wait()
            except TimeoutError:
                continue
        raise RuntimeError("Session pool is shut down")

    async def _send_command(
        self, proc: asyncio.subprocess.Process, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Worker stdio pipes unavailable")
        if proc.returncode is not None:
            raise RuntimeError(f"Worker exited with code {proc.returncode}")

        line = json.dumps(payload) + "\n"
        proc.stdin.write(line.encode("utf-8"))
        await proc.stdin.drain()

        raw = await proc.stdout.readline()
        if not raw:
            rc = proc.returncode
            raise RuntimeError(f"Worker stream closed (returncode={rc})")
        return json.loads(raw.decode("utf-8"))

    async def _ensure_worker(self, slot: _WorkerSlot) -> asyncio.subprocess.Process:
        if slot.process is None or slot.process.returncode is not None:
            cmd = self._worker_command()
            kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.DEVNULL,
                "limit": 16 * 1024 * 1024,
            }
            if os.name == "posix":
                kwargs["start_new_session"] = True
            slot.process = await asyncio.create_subprocess_exec(*cmd, **kwargs)
            slot.initialized = False

        if not slot.initialized:
            resp = await self._send_command(slot.process, self._session_init_payload())
            if not resp.get("ok"):
                raise ScraplingWorkerError(
                    str(resp.get("error_type", "RuntimeError")),
                    str(resp.get("error", "Worker init failed")),
                )
            slot.initialized = True
        return slot.process

    async def _terminate_slot(
        self, slot: _WorkerSlot, *, graceful: bool = True
    ) -> None:
        proc = slot.process
        try:
            if proc is not None and proc.returncode is None:
                if graceful and proc.stdin is not None:
                    with suppress(Exception):
                        await asyncio.wait_for(
                            self._send_command(proc, {"cmd": "close"}),
                            timeout=self._config.kill_grace_seconds,
                        )
                if proc.returncode is None:
                    self._signal_process_group(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(
                            proc.wait(), timeout=self._config.kill_grace_seconds
                        )
                    except TimeoutError:
                        self._signal_process_group(proc, signal.SIGKILL)
                        with suppress(TimeoutError):
                            await asyncio.wait_for(proc.wait(), timeout=1.0)
        finally:
            slot.process = None
            slot.initialized = False
            if slot in self._slots:
                self._slots.remove(slot)
            self._changed.set()

    @staticmethod
    def _signal_process_group(
        proc: asyncio.subprocess.Process, sig: signal.Signals
    ) -> None:
        if os.name == "posix" and proc.pid:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, sig)
                return
        with suppress(ProcessLookupError):
            proc.send_signal(sig)

    def _retire(
        self, slot: _WorkerSlot, error: str | None = None, *, graceful: bool = False
    ) -> asyncio.Future[None]:
        if slot.closing is not None:
            return slot.closing

        slot.last_error = error
        task = asyncio.create_task(self._terminate_slot(slot, graceful=graceful))
        slot.closing = task
        return task

    async def _fetch_once(self, url: str, kwargs: dict[str, Any]) -> ScraplingPage:
        slot = await self._acquire(url)
        try:
            proc = await self._ensure_worker(slot)
            resp = await self._send_command(
                proc, {"cmd": "fetch", "url": url, "kwargs": kwargs}
            )
            if not resp.get("ok"):
                raise ScraplingWorkerError(
                    str(resp.get("error_type", "RuntimeError")),
                    str(resp.get("error", "Worker fetch failed")),
                )
            return ScraplingPage(
                status=int(resp.get("status", 0)),
                html=str(resp.get("html", "")),
                text=str(resp.get("text", "")),
                url=url,
            )
        except (Exception, asyncio.CancelledError) as exc:
            self._retire(slot, type(exc).__name__, graceful=False)
            raise
        finally:
            slot.last_used = time.monotonic()
            slot.in_use = False
            self._changed.set()

    async def fetch(self, url: str, **kwargs: Any) -> ScraplingPage:
        """Return a page from an isolated subprocess worker."""
        if os.environ.get("CAREER_SCOUT_DISABLE_BROWSER") == "1":
            raise RuntimeError(
                "Browser sources are disabled (CAREER_SCOUT_DISABLE_BROWSER=1)"
            )

        budget = self._config.timeout
        if kwargs.get("timeout") is not None:
            seconds = float(kwargs["timeout"])
            kwargs["timeout"] = int(seconds * 1000)
            if seconds > 0:
                budget = min(budget, seconds)

        async with asyncio.timeout(budget):
            try:
                return await self._fetch_once(url, kwargs)
            except Exception as exc:
                msg = str(exc).lower()
                if self._shutdown or not any(m in msg for m in _CLOSED_SESSION_ERRORS):
                    raise
                return await self._fetch_once(url, kwargs)

    async def health_check(self) -> dict[str, Any]:
        """Return pool counts without spawning or touching any browser subprocess."""
        return {
            "disabled": os.environ.get("CAREER_SCOUT_DISABLE_BROWSER") == "1",
            "total": len(self._slots),
            "available": sum(not s.in_use and s.closing is None for s in self._slots),
            "busy": sum(s.in_use and s.closing is None for s in self._slots),
            "failed": sum(s.last_error is not None for s in self._slots),
            "retiring": sum(s.closing is not None for s in self._slots),
            "sessions": [
                {
                    "in_use": s.in_use,
                    "error_count": int(s.last_error is not None),
                    "last_error": s.last_error,
                    "last_used": s.last_used,
                }
                for s in self._slots
            ],
        }

    async def close(self) -> None:
        """Idempotently shut down all worker process groups within shutdown_timeout."""
        self._shutdown = True
        self._changed.set()
        closing = [self._retire(slot, graceful=True) for slot in list(self._slots)]
        if closing:
            _, pending = await asyncio.wait(
                closing, timeout=self._config.shutdown_timeout
            )
            if pending:
                for slot in list(self._slots):
                    if slot.process is not None and slot.process.returncode is None:
                        self._signal_process_group(slot.process, signal.SIGKILL)
                logger.warning(
                    "Scrapling shutdown force-killed %d worker(s)", len(pending)
                )


_scrapling_pool: ScraplingSessionPool | None = None


async def get_scrapling_pool(
    config: ScraplingPoolConfig | None = None,
) -> ScraplingSessionPool:
    """Get or create the global Scrapling session pool."""
    global _scrapling_pool
    if _scrapling_pool is None:
        _scrapling_pool = ScraplingSessionPool(config)
    return _scrapling_pool


async def close_scrapling_pool() -> None:
    """Close the global Scrapling session pool."""
    global _scrapling_pool
    if _scrapling_pool:
        await _scrapling_pool.close()
        _scrapling_pool = None
