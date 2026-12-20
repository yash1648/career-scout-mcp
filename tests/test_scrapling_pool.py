"""Offline lifecycle and process-group isolation tests for ScraplingSessionPool."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from career_scout.adapters.scrapling_pool import (
    ScraplingPoolConfig,
    ScraplingSessionPool,
    ScraplingWorkerError,
)

URL = "https://example.test"

FAKE_WORKER_CODE = """
import json
import os
import signal
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
if mode == "ignore_sigterm":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

pid = os.getpid()
pgid = os.getpgrp()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    cmd = req.get("cmd")
    if cmd == "init":
        sys.stdout.write(json.dumps({"ok": True}) + "\\n")
        sys.stdout.flush()
    elif cmd == "fetch":
        url = req["url"]
        if url.endswith("/hang"):
            while True:
                time.sleep(0.5)
        if url.endswith("/crash_once"):
            marker = os.environ.get("CRASH_MARKER_FILE")
            if marker and not os.path.exists(marker):
                with open(marker, "w") as f:
                    f.write("crashed")
                sys.exit(2)
        if url.endswith("/failure"):
            sys.stdout.write(
                json.dumps({"ok": False, "error_type": "ValueError", "error": "bad page"}) + "\\n"
            )
            sys.stdout.flush()
            continue
        status = 403 if url.endswith("/blocked") else 200
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "status": status,
                    "html": f"<p>pid={pid} pgid={pgid}</p>",
                    "text": f"pid={pid} pgid={pgid}",
                }
            )
            + "\\n"
        )
        sys.stdout.flush()
    elif cmd == "close":
        if mode == "hang_close":
            while True:
                time.sleep(0.5)
        sys.stdout.write(json.dumps({"ok": True}) + "\\n")
        sys.stdout.flush()
        sys.exit(0)
"""


@pytest.fixture
def fake_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("CAREER_SCOUT_DISABLE_BROWSER", raising=False)
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER_CODE, encoding="utf-8")
    return script


def make_pool(
    worker_script: Path,
    *,
    mode: str = "normal",
    max_concurrent: int = 2,
    timeout: float = 1.5,
    shutdown_timeout: float = 1.0,
    kill_grace_seconds: float = 0.2,
) -> ScraplingSessionPool:
    return ScraplingSessionPool(
        ScraplingPoolConfig(
            max_concurrent=max_concurrent,
            timeout=timeout,
            min_request_interval=0,
            shutdown_timeout=shutdown_timeout,
            kill_grace_seconds=kill_grace_seconds,
            worker_cmd=(sys.executable, str(worker_script), mode),
        )
    )


async def test_http_error_keeps_healthy_worker_and_close_is_idempotent(
    fake_worker: Path,
) -> None:
    pytest.importorskip("scrapling")
    pool = make_pool(fake_worker)
    try:
        p1 = await pool.fetch(f"{URL}/blocked")
        p2 = await pool.fetch(f"{URL}/ok")
        assert p1.status == 403
        assert p2.status == 200
        # Same healthy subprocess worker served both requests
        assert p1.get_all_text() == p2.get_all_text()
        assert p1.css("p").first.text == p2.css("p").first.text
    finally:
        await pool.close()
        await pool.close()

    with pytest.raises(RuntimeError, match="shut down"):
        await pool.fetch(URL)


async def test_crashed_worker_triggers_single_bounded_respawn(
    fake_worker: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "crashed.flag"
    monkeypatch.setenv("CRASH_MARKER_FILE", str(marker))
    pool = make_pool(fake_worker)
    try:
        page = await pool.fetch(f"{URL}/crash_once")
        assert page.status == 200
        assert marker.exists()
    finally:
        await pool.close()


async def test_worker_error_propagates_and_retires_slot_without_exhaustion(
    fake_worker: Path,
) -> None:
    pool = make_pool(fake_worker, max_concurrent=1, timeout=1.0)
    try:
        for _ in range(3):
            with pytest.raises(ScraplingWorkerError, match="bad page"):
                await pool.fetch(f"{URL}/failure")
        page = await pool.fetch(f"{URL}/ok")
        assert page.status == 200
    finally:
        await pool.close()


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
async def test_timeout_or_cancel_kills_process_group_and_frees_capacity(
    fake_worker: Path, cancel: bool
) -> None:
    pool = make_pool(
        fake_worker,
        mode="ignore_sigterm",
        max_concurrent=1,
        timeout=1.5,
        kill_grace_seconds=0.15,
    )
    try:
        task = asyncio.create_task(
            pool.fetch(f"{URL}/hang", timeout=1.5 if cancel else 0.1)
        )
        await asyncio.sleep(0.15)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        # Slot recovers after SIGKILL cleanup
        page = await asyncio.wait_for(pool.fetch(f"{URL}/ok"), timeout=2.0)
        assert page.status == 200
    finally:
        await pool.close()


async def test_shutdown_with_hanging_worker_is_bounded(fake_worker: Path) -> None:
    pool = make_pool(
        fake_worker,
        mode="ignore_sigterm",
        max_concurrent=1,
        timeout=5.0,
        shutdown_timeout=0.5,
        kill_grace_seconds=0.1,
    )
    page = await pool.fetch(f"{URL}/ok")
    assert page.status == 200
    task = asyncio.create_task(pool.fetch(f"{URL}/hang"))
    await asyncio.sleep(0.1)
    async with asyncio.timeout(2.0):
        await pool.close()
    task.cancel()
    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        await task


async def test_disable_browser_env_prevents_worker_spawn(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREER_SCOUT_DISABLE_BROWSER", "1")
    pool = make_pool(fake_worker)
    health = await pool.health_check()
    assert health["disabled"] is True
    assert health["total"] == 0
    with pytest.raises(RuntimeError, match="CAREER_SCOUT_DISABLE_BROWSER=1"):
        await pool.fetch(f"{URL}/ok")


def test_parent_process_exits_zero_after_blocked_worker(fake_worker: Path) -> None:
    """Regression test for Phase 2 exit-124 hang: parent exits 0 cleanly."""
    parent_code = f"""
import asyncio, sys
from pathlib import Path
from career_scout.adapters.scrapling_pool import ScraplingPoolConfig, ScraplingSessionPool

async def main():
    pool = ScraplingSessionPool(
        ScraplingPoolConfig(
            max_concurrent=1,
            timeout=0.15,
            min_request_interval=0,
            shutdown_timeout=0.4,
            kill_grace_seconds=0.1,
            worker_cmd=(sys.executable, {str(fake_worker)!r}, "ignore_sigterm"),
        )
    )
    try:
        await pool.fetch("https://example.test/hang")
    except TimeoutError:
        pass
    await pool.close()

asyncio.run(main())
"""
    env = dict(os.environ)
    env.pop("CAREER_SCOUT_DISABLE_BROWSER", None)
    proc = subprocess.run(
        [sys.executable, "-c", parent_code],
        env=env,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
