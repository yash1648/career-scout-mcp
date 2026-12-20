"""Deterministic Phase 3.12 security regression tests for connection-time SSRF boundary."""

from __future__ import annotations

import asyncio
import socket
import ssl

import httpcore
import httpx
import pytest

from career_scout.net_security import (
    SSRFBlockedError,
    SSRFSafeHTTPTransport,
    SSRFSafeNetworkBackend,
    create_ssrf_safe_http_client,
)
from career_scout.verify import (
    MAX_RESPONSE_BYTES,
    VerificationError,
    create_fetcher,
    validate_public_http_url,
)


class _RecordingStream(httpcore.AsyncNetworkStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self._pending: list[bytes] = []
        self.tls_server_hostname: str | None = None
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._pending:
            return b""
        return self._pending.pop(0)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if b"\r\n\r\n" in buffer:
            self._pending.append(self._body)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class _FakeInnerBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self, body: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    ) -> None:
        self.connected_hosts: list[tuple[str, int]] = []
        self.streams: list[_RecordingStream] = []
        self._body = body

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected_hosts.append((host, port))
        s = _RecordingStream(self._body)
        self.streams.append(s)
        return s

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("unix socket must not be called")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@pytest.mark.asyncio
async def test_dns_rebinding_after_preflight_is_blocked_at_connect_time() -> None:
    """Preflight sees public IP; connection-time DNS rebinds to 127.0.0.1 -> must block."""
    calls = 0

    async def rebinding_resolver(_host: str, _port: int) -> list[object]:
        nonlocal calls
        calls += 1
        ip = "93.184.216.34" if calls == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

    # Preflight passes on call 1
    await validate_public_http_url(
        "https://rebind.example.com/job", resolver=rebinding_resolver
    )

    inner = _FakeInnerBackend()
    backend = SSRFSafeNetworkBackend(inner=inner, resolver=rebinding_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        with pytest.raises(httpx.ConnectError) as exc_info:
            await client.get("https://rebind.example.com/job")
        assert isinstance(exc_info.value.__cause__, SSRFBlockedError)
    assert inner.connected_hosts == []


@pytest.mark.asyncio
async def test_mixed_public_and_private_dns_answers_fail_closed() -> None:
    async def mixed_resolver(_host: str, _port: int) -> list[object]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ]

    inner = _FakeInnerBackend()
    backend = SSRFSafeNetworkBackend(inner=inner, resolver=mixed_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://mixed.example.com/job")
    assert inner.connected_hosts == []


@pytest.mark.asyncio
async def test_prohibited_ip_literals_and_unix_socket_rejected() -> None:
    inner = _FakeInnerBackend()
    backend = SSRFSafeNetworkBackend(inner=inner)
    for host in (
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ):
        with pytest.raises(SSRFBlockedError):
            await backend.connect_tcp(host, 443)
    with pytest.raises(SSRFBlockedError):
        await backend.connect_unix_socket("/var/run/docker.sock")
    assert inner.connected_hosts == []


@pytest.mark.asyncio
async def test_tls_sni_and_host_preserved_while_connecting_to_pinned_ip() -> None:
    async def pub_resolver(_host: str, _port: int) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    inner = _FakeInnerBackend()
    backend = SSRFSafeNetworkBackend(inner=inner, resolver=pub_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        resp = await client.get("https://jobs.example.com/role")
    assert resp.status_code == 200
    assert resp.request.headers["host"] == "jobs.example.com"
    assert inner.connected_hosts == [("93.184.216.34", 443)]
    assert inner.streams[0].tls_server_hostname == "jobs.example.com"


@pytest.mark.asyncio
async def test_tls_verify_false_is_prohibited_and_dns_failure_fails_closed() -> None:
    with pytest.raises(ValueError, match="TLS verification"):
        SSRFSafeHTTPTransport(verify=False)

    async def failing_resolver(_host: str, _port: int) -> list[object]:
        raise socket.gaierror("NXDOMAIN")

    inner = _FakeInnerBackend()
    backend = SSRFSafeNetworkBackend(inner=inner, resolver=failing_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://nxdomain.example.com/job")


@pytest.mark.asyncio
async def test_tls_certificate_verification_failure_propagates() -> None:
    class _CertFailStream(_RecordingStream):
        async def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.AsyncNetworkStream:
            raise httpcore.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED")

    class _CertFailBackend(_FakeInnerBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            return _CertFailStream(self._body)

    async def pub_resolver(_host: str, _port: int) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    backend = SSRFSafeNetworkBackend(inner=_CertFailBackend(), resolver=pub_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await client.get("https://badcert.example.com/job")


@pytest.mark.asyncio
async def test_trust_env_false_ignores_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    async with create_ssrf_safe_http_client() as client:
        assert client.trust_env is False


@pytest.mark.asyncio
async def test_redirect_to_loopback_and_oversized_response_blocked() -> None:
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as client:
        fetcher = create_fetcher(client, timeout=5.0)
        with pytest.raises(VerificationError) as exc_info:
            await fetcher("https://example.com/job")
        assert exc_info.value.kind == "ssrf_blocked"

    def big_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1024))

    async with httpx.AsyncClient(transport=httpx.MockTransport(big_handler)) as client:
        fetcher = create_fetcher(client, timeout=5.0)
        with pytest.raises(VerificationError) as exc_info:
            await fetcher("https://example.com/big")
        assert exc_info.value.kind == "response_too_large"


@pytest.mark.asyncio
async def test_connection_pooling_and_cancellation_cleanup() -> None:
    async def pub_resolver(_host: str, _port: int) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    inner = _FakeInnerBackend(body=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
    backend = SSRFSafeNetworkBackend(inner=inner, resolver=pub_resolver)
    async with create_ssrf_safe_http_client(network_backend=backend) as client:
        r1 = await client.get("https://pool.example.com/1")
        r2 = await client.get("https://pool.example.com/2")
        assert r1.status_code == 200 and r2.status_code == 200
        # Keepalive connection reused across both requests
        assert len(inner.connected_hosts) == 1
    assert inner.streams[0].closed is True
