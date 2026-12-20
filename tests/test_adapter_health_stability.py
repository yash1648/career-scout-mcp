"""Offline regressions for adapters that previously returned false empty results."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from career_scout.adapters import base
from career_scout.adapters.browser import BrowserAdapter
from career_scout.adapters.exa import ExaAdapter
from career_scout.adapters.freshersworld import FreshersworldAdapter
from career_scout.adapters.hirist import HiristAdapter
from career_scout.adapters.instahyre import InstahyreAdapter
from career_scout.adapters.scrapling import ScraplingAdapter
from career_scout.adapters.weworkremotely import WeWorkRemotelyAdapter

_NO_RETRIES = base.RetryPolicy(base.ClientConfig(max_retries=0))
_EMPTY_RSS = "<rss><channel><title>Example jobs</title></channel></rss>"
_JOB_RSS = """<rss><channel><item>
<title>Example: Python Engineer</title>
<link>https://example.test/jobs/1</link>
</item></channel></rss>"""


def _assert_error(error: RuntimeError, status: str, code: int | None = None) -> None:
    assert isinstance(error, base.PortalFetchError)
    assert error.status == status
    assert error.reason.strip()
    assert error.http_status == code


async def test_instahyre_health_uses_get_and_existing_retry_policy() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            return httpx.Response(405)
        return httpx.Response(200, json={"objects": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = InstahyreAdapter(client=client, retry_policy=_NO_RETRIES)
        health = await adapter.health()
        assert (health.status, health.http_status) == ("ok", 200)
        assert "GET" in health.reason
        assert await adapter.fetch("python") == []


async def test_instahyre_nonempty_payload_of_invalid_rows_is_not_empty() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"objects": [None, {}]})
        )
    ) as client:
        adapter = InstahyreAdapter(client=client, retry_policy=_NO_RETRIES)
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        _assert_error(exc.value, "error", 200)


async def test_instahyre_health_rejects_unexpected_json_shape() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    ) as client:
        assert (
            await InstahyreAdapter(client=client, retry_policy=_NO_RETRIES).health()
        ).status == "error"


@pytest.mark.parametrize(
    "body", ["<html>Maintenance</html>", "<rss/>", "<rss><channel>"]
)
async def test_wwr_health_and_fetch_reject_non_feed_http_200(body: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client,
            retry_policy=_NO_RETRIES,
            feed_urls=("https://example.test/rss",),
        )
        health = await adapter.health()
        assert (health.status, health.http_status) == ("error", 200)
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        _assert_error(exc.value, "error", 200)


@pytest.mark.parametrize("good_body", [_JOB_RSS, _EMPTY_RSS, None])
async def test_wwr_failure_is_not_masked_by_another_feed(good_body: str | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/good" and good_body is not None:
            return httpx.Response(200, text=good_body)
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client,
            retry_policy=_NO_RETRIES,
            feed_urls=("https://example.test/bad", "https://example.test/good"),
        )
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        if good_body is not None:
            _assert_error(exc.value, "partial", 403)
            expected = ["https://example.test/jobs/1"] if good_body == _JOB_RSS else []
            assert [job.url for job in exc.value.jobs] == expected
        else:
            _assert_error(exc.value, "blocked", 403)


async def test_wwr_explicit_empty_feed_returns_empty() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=_EMPTY_RSS))
    ) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client,
            retry_policy=_NO_RETRIES,
            feed_urls=("https://example.test/rss",),
        )
        assert await adapter.fetch("python") == []


async def test_wwr_partial_prefers_rate_limit_evidence_to_shape_error() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/limited":
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200, text=_JOB_RSS if request.url.path == "/good" else "<html/>"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = WeWorkRemotelyAdapter(
            client=client,
            retry_policy=_NO_RETRIES,
            feed_urls=tuple(
                f"https://example.test/{path}" for path in ("bad", "limited", "good")
            ),
        )
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        _assert_error(exc.value, "partial", 429)
        assert "Rate limited" in exc.value.reason
        assert len(exc.value.jobs) == 1


@pytest.mark.parametrize(
    ("code", "status"), [(407, "blocked"), (451, "blocked"), (410, "unavailable")]
)
async def test_get_health_reports_specific_http_failures(
    code: int, status: str
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(code)),
    ) as client:
        health = await InstahyreAdapter(
            client=client, retry_policy=_NO_RETRIES
        ).health()
        assert (health.status, health.http_status) == (status, code)


def _exa_response(payload: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={"result": {"content": [{"type": "text", "text": json.dumps(payload)}]}},
    )


@pytest.fixture
def no_mcporter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ExaAdapter, "_resolve_mcporter", lambda _: None)


async def test_exa_explicit_empty_does_not_try_fallback(
    no_mcporter: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: _exa_response({"results": []})),
    ) as client:
        adapter = ExaAdapter(client=client)
        adapter._session_id = "test-session"
        monkeypatch.setattr(adapter, "_mcporter_path", "mock")
        fallback = AsyncMock(return_value=[])
        monkeypatch.setattr(adapter, "_call_via_mcporter", fallback)
        assert await adapter.fetch("python", {"multi_site": False}) == []
        fallback.assert_not_awaited()


@pytest.mark.parametrize("failure", ["status", "timeout", "jsonrpc", "tool", "shape"])
async def test_exa_failure_is_not_empty(no_mcporter: None, failure: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if failure == "status":
            return httpx.Response(429)
        if failure == "timeout":
            raise httpx.ReadTimeout("mock read timeout", request=request)
        if failure == "jsonrpc":
            return httpx.Response(200, json={"error": {"code": -32603}})
        if failure == "tool":
            return httpx.Response(
                200,
                json={
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "[]"}],
                    }
                },
            )
        return _exa_response({"results": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = ExaAdapter(client=client)
        with pytest.raises(RuntimeError) as exc:
            adapter._session_id = "test-session"
            await adapter.fetch("python", {"multi_site": False})
        expected = {"status": ("blocked", 429), "timeout": ("unavailable", None)}
        _assert_error(exc.value, *expected.get(failure, ("error", 200)))


@pytest.mark.parametrize("has_jobs", [True, False])
async def test_exa_fanout_keeps_successes_when_other_queries_fail(
    no_mcporter: None, monkeypatch: pytest.MonkeyPatch, has_jobs: bool
) -> None:
    async def search(query: str, num_results: int) -> list[dict[str, str]]:
        if query == "good" and has_jobs:
            return [{"title": "Python Engineer", "url": "https://example.test/jobs/1"}]
        if query == "bad":
            raise RuntimeError("mock internal failure")
        return []

    adapter = ExaAdapter()
    monkeypatch.setattr(
        adapter, "_build_platform_queries", lambda *_: ["bad", "good", "empty"]
    )
    monkeypatch.setattr(adapter, "_call_exa_tool", search)
    with pytest.raises(RuntimeError) as exc:
        await adapter.fetch("python")
    _assert_error(exc.value, "partial")
    expected = ["https://example.test/jobs/1"] if has_jobs else []
    assert [job.url for job in exc.value.jobs] == expected
    assert "1 of 3" in exc.value.reason


async def test_exa_successful_stateless_mcp_session_can_return_empty(
    no_mcporter: None,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            return httpx.Response(200, json={"result": {}})
        assert "mcp-session-id" not in request.headers
        return _exa_response([])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = ExaAdapter(client=client)
        assert await adapter.fetch("python", {"multi_site": False}) == []


@pytest.mark.parametrize(
    ("output", "succeeds"), [(b'{"results":[]}', True), (b"oops", False)]
)
async def test_exa_fallback_only_recovers_with_recognized_output(
    monkeypatch: pytest.MonkeyPatch, no_mcporter: None, output: bytes, succeeds: bool
) -> None:
    process = SimpleNamespace(
        returncode=0, communicate=AsyncMock(return_value=(output, b""))
    )
    execute = AsyncMock(return_value=process)
    monkeypatch.setattr(
        "career_scout.adapters.exa.asyncio.create_subprocess_exec", execute
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(503)),
    ) as client:
        adapter = ExaAdapter(client=client)
        monkeypatch.setattr(adapter, "_mcporter_path", "mock")
        if succeeds:
            assert await adapter.fetch("python", {"multi_site": False}) == []
        else:
            with pytest.raises(RuntimeError) as exc:
                await adapter.fetch("python", {"multi_site": False})
            _assert_error(exc.value, "unavailable", 503)
        execute.assert_awaited_once()


@pytest.mark.parametrize("code", [401, 403, 407, 429, 451])
async def test_exa_does_not_fallback_after_explicit_denial(
    monkeypatch: pytest.MonkeyPatch, no_mcporter: None, code: int
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(code)),
    ) as client:
        adapter = ExaAdapter(client=client)
        monkeypatch.setattr(adapter, "_mcporter_path", "mock")
        fallback = AsyncMock(return_value=[])
        monkeypatch.setattr(adapter, "_call_via_mcporter", fallback)
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python", {"multi_site": False})
        _assert_error(exc.value, "needs_login" if code == 401 else "blocked", code)
        fallback.assert_not_awaited()


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Search Python jobs\nExperience\nCompany\nSalary\nNavigation", "error"),
        ("Sign in to view jobs", "needs_login"),
        ("Verify you are human", "blocked"),
        ("No jobs found.", None),
        ("Python Engineer\nhttps://www.hirist.tech/j/python-engineer-123", None),
    ],
)
async def test_browser_reports_evidence_without_fabricated_search_urls(
    monkeypatch: pytest.MonkeyPatch, text: str, status: str | None
) -> None:
    adapter = BrowserAdapter()
    monkeypatch.setattr(adapter, "_probe_daemon", AsyncMock(return_value=True))
    monkeypatch.setattr(adapter, "_opencli_open", AsyncMock())
    monkeypatch.setattr(adapter, "_opencli_eval", AsyncMock(return_value=text))
    monkeypatch.setattr("career_scout.adapters.browser.asyncio.sleep", AsyncMock())
    if status is None:
        jobs = await adapter.fetch("python")
        expected = [text.splitlines()[-1]] if text.startswith("Python Engineer") else []
        assert [job.url for job in jobs] == expected
    else:
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        _assert_error(exc.value, status)


@pytest.mark.parametrize("daemon_available", [True, False])
async def test_browser_unavailable_or_timeout_is_not_empty(
    monkeypatch: pytest.MonkeyPatch, daemon_available: bool
) -> None:
    adapter = BrowserAdapter()
    monkeypatch.setattr(
        adapter, "_probe_daemon", AsyncMock(return_value=daemon_available)
    )
    monkeypatch.setattr(adapter, "_opencli_open", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(RuntimeError) as exc:
        await adapter.fetch("python")
    _assert_error(exc.value, "unavailable")


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (TimeoutError(), "unavailable", None),
        (RuntimeError("Scrapling returned status 403"), "blocked", 403),
        (SimpleNamespace(status=401), "needs_login", 401),
    ],
)
async def test_scrapling_fetch_keeps_status_at_adapter_boundary(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | SimpleNamespace,
    status: str,
    code: int | None,
) -> None:
    pytest.importorskip("scrapling")
    adapter = ScraplingAdapter()
    monkeypatch.setattr(adapter, "homepage", "https://example.test")
    fetch = AsyncMock()
    if isinstance(failure, Exception):
        fetch.side_effect = failure
    else:
        fetch.return_value = failure
    monkeypatch.setattr(
        adapter, "_get_pool", AsyncMock(return_value=SimpleNamespace(fetch=fetch))
    )
    with pytest.raises(RuntimeError) as exc:
        await adapter.fetch("python")
    _assert_error(exc.value, status, code)


@pytest.mark.parametrize("payload", [{}, {"data": [None]}, {"data": []}])
async def test_hirist_companion_feed_requires_explicit_valid_empty(
    payload: dict,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "/search/" in request.url.path:
            return httpx.Response(200, text="<html><body>Loading</body></html>")
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = HiristAdapter(client=client, retry_policy=_NO_RETRIES)
        if payload == {"data": []}:
            assert await adapter.fetch("python") == []
        else:
            with pytest.raises(RuntimeError) as exc:
                await adapter.fetch("python")
            _assert_error(exc.value, "error", 200)


@pytest.mark.parametrize("adapter_class", [HiristAdapter, FreshersworldAdapter])
async def test_html_adapters_report_block_instead_of_empty(
    adapter_class: type[HiristAdapter | FreshersworldAdapter],
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, text="<html><title>Access Denied</title></html>"
            )
        )
    ) as client:
        adapter = adapter_class(client=client, retry_policy=_NO_RETRIES)
        with pytest.raises(RuntimeError) as exc:
            await adapter.fetch("python")
        _assert_error(exc.value, "blocked", 200)
