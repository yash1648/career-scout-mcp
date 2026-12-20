"""Browser resource ownership and health without launching a browser."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from career_scout import server
from career_scout.adapters import scrapling
from career_scout.adapters.browser import BrowserAdapter, BrowserConfig


async def test_lifespan_releases_actual_shared_resources_on_error(monkeypatch):
    class Pool:
        def __init__(self, config):
            self.close = AsyncMock()

    client = SimpleNamespace(aclose=AsyncMock())
    verification_client = SimpleNamespace(aclose=AsyncMock())
    clients = iter([client, verification_client])
    monkeypatch.setattr(server, "ScraplingSessionPool", Pool)
    monkeypatch.setattr(server, "create_http_client", lambda *args: next(clients))
    monkeypatch.setattr(server, "resolve_cache_root", lambda: None)

    with pytest.raises(RuntimeError, match="fixture failure"):
        async with server.app_lifespan(server.mcp) as app_ctx:
            adapters = app_ctx.ensure_adapters()
            pool = adapters["naukri"]._pool
            assert all(
                adapters[name]._pool is pool for name in ("foundit", "bayt", "linkedin")
            )
            assert app_ctx.scrapling_pool is pool
            raise RuntimeError("fixture failure")

    pool.close.assert_awaited_once()
    client.aclose.assert_awaited_once()
    verification_client.aclose.assert_awaited_once()
    assert app_ctx.adapter_instances == {}
    assert (
        app_ctx.scrapling_pool
        is app_ctx.http_client
        is app_ctx.verification_client
        is None
    )


@pytest.mark.parametrize(
    ("code", "status"),
    [(200, "ok"), (401, "needs_login"), (429, "blocked"), (503, "unavailable")],
)
async def test_scrapling_health_checks_the_named_portal_through_its_pool(code, status):
    pool = SimpleNamespace(
        fetch=AsyncMock(return_value=SimpleNamespace(status=code)),
        close=AsyncMock(),
    )
    adapter = scrapling.NaukriScraplingAdapter(pool=pool)
    health = await adapter.health()
    assert (health.source, health.status, health.http_status) == (
        "naukri",
        status,
        code,
    )
    assert pool.fetch.await_args.args == (adapter.homepage,)
    assert pool.fetch.await_args.kwargs["solve_cloudflare"] is False
    await adapter.aclose()
    pool.close.assert_not_awaited()


async def test_standalone_scrapling_adapter_closes_only_its_own_pool(monkeypatch):
    pool = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(scrapling, "ScraplingSessionPool", lambda config: pool)
    adapter = scrapling.FounditScraplingAdapter()
    assert await adapter._get_pool() is pool
    assert await adapter._get_pool() is pool
    await adapter.aclose()
    await adapter.aclose()
    pool.close.assert_awaited_once()


async def test_scrapling_does_not_report_success_for_challenge_or_unreadable_search(
    monkeypatch,
):
    pytest.importorskip("scrapling")
    from career_scout.adapters.base import PortalFetchError

    blocked = SimpleNamespace(status=200, get_all_text=lambda: "Just a moment...")
    pool = SimpleNamespace(fetch=AsyncMock(return_value=blocked))
    adapter = scrapling.NaukriScraplingAdapter(pool=pool)
    monkeypatch.setattr(adapter, "_parse_page", lambda *args: [])
    assert (await adapter.health()).status == "blocked"
    with pytest.raises(PortalFetchError) as caught:
        await adapter.fetch("python")
    assert caught.value.status == "blocked"

    pool.fetch.return_value = SimpleNamespace(
        status=200, get_all_text=lambda: "Loading"
    )
    with pytest.raises(PortalFetchError) as caught:
        await adapter.fetch("python")
    assert caught.value.status == "error"

    pool.fetch.return_value = SimpleNamespace(
        status=200, get_all_text=lambda: "No jobs found"
    )
    assert await adapter.fetch("python") == []


@pytest.mark.parametrize("cancel", [False, True])
async def test_opencli_interrupted_command_terminates_and_reaps_owned_child(
    monkeypatch, tmp_path, cancel
):
    started = asyncio.Event()

    async def communicate():
        started.set()
        await asyncio.Event().wait()

    fake_opencli = tmp_path / "opencli"
    fake_opencli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_opencli.chmod(0o755)

    proc = SimpleNamespace(
        returncode=None, communicate=communicate, kill=Mock(), wait=AsyncMock()
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    adapter = BrowserAdapter(
        BrowserConfig(opencli_path=str(fake_opencli), page_load_timeout=0.05)
    )
    task = asyncio.create_task(adapter._opencli_open("https://fixture.invalid"))
    await asyncio.wait_for(started.wait(), timeout=1)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await asyncio.wait_for(task, timeout=1)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
