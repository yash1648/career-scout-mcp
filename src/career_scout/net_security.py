"""Connection-time SSRF network boundary using supported httpx + httpcore interfaces."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import typing
from collections.abc import Awaitable, Callable
from typing import Any

import httpcore
import httpx

Resolver = Callable[[str, int], Awaitable[list[Any]]]


class SSRFBlockedError(httpcore.ConnectError):
    """Raised when connection-time IP validation blocks a non-public destination."""


def is_public_ip(raw_ip: str) -> bool:
    """Return True only for globally routable unicast IPs (unwrapping IPv4-mapped IPv6)."""
    addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_global
        and not addr.is_loopback
        and not addr.is_private
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


async def resolve_and_validate_host(
    host: str,
    port: int,
    *,
    resolver: Resolver | None = None,
) -> str:
    """Resolve ``host`` once, validate every returned IP is public, and return a pinned IP."""
    raw_host = host.strip().split("%", 1)[0]
    if not raw_host:
        raise SSRFBlockedError("URL is missing a hostname")

    # 1. Canonical IP literal check
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        pass
    else:
        if not is_public_ip(raw_host):
            raise SSRFBlockedError(f"Blocked non-public IP literal: {host}")
        return raw_host

    # 2. Non-canonical IPv4 literal check (decimal, hex, octal, shortened)
    try:
        packed = socket.inet_aton(raw_host)
        canon_v4 = socket.inet_ntoa(packed)
    except OSError:
        canon_v4 = None
    if canon_v4 is not None:
        if not is_public_ip(canon_v4):
            raise SSRFBlockedError(f"Blocked non-public IP literal: {host}")
        return canon_v4

    # 3. Single DNS resolution — fail closed on error, empty result, or ANY non-public IP
    try:
        if resolver is not None:
            infos = await resolver(raw_host, port)
        else:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(raw_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpcore.ConnectError(
            f"DNS resolution failed for {host}: {type(exc).__name__}"
        ) from exc

    if not infos:
        raise httpcore.ConnectError(f"DNS resolution returned no addresses for {host}")

    validated_ips: list[str] = []
    for info in infos:
        ip_str = str(info[4][0]).split("%", 1)[0]
        if not is_public_ip(ip_str):
            raise SSRFBlockedError(f"Blocked non-public address for {host}")
        validated_ips.append(ip_str)

    return validated_ips[0]


class SSRFSafeNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore AsyncNetworkBackend that validates DNS at connect_tcp time and pins the IP."""

    def __init__(
        self,
        *,
        inner: httpcore.AsyncNetworkBackend | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._resolver = resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ip = await resolve_and_validate_host(host, port, resolver=self._resolver)
        return await self._inner.connect_tcp(
            pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SSRFBlockedError("Unix domain sockets are disabled")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _AsyncResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: typing.AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except httpcore.ReadTimeout as exc:
            raise httpx.ReadTimeout(str(exc)) from exc
        except httpcore.ReadError as exc:
            raise httpx.ReadError(str(exc)) from exc
        except httpcore.RemoteProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc)) from exc

    async def aclose(self) -> None:
        aclose = getattr(self._stream, "aclose", None)
        if callable(aclose):
            await aclose()


class SSRFSafeHTTPTransport(httpx.AsyncBaseTransport):
    """Supported httpx.AsyncBaseTransport backed by httpcore.AsyncConnectionPool + SSRFSafeNetworkBackend."""

    def __init__(
        self,
        *,
        verify: ssl.SSLContext | bool = True,
        http2: bool = False,
        max_connections: int = 20,
        max_keepalive_connections: int = 10,
        keepalive_expiry: float = 5.0,
        retries: int = 0,
        resolver: Resolver | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        ssl_context: ssl.SSLContext | None = None
        if isinstance(verify, ssl.SSLContext):
            ssl_context = verify
        elif verify is False:
            raise ValueError("Disabling TLS verification is prohibited")

        backend = network_backend or SSRFSafeNetworkBackend(resolver=resolver)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
            http1=True,
            http2=http2,
            retries=retries,
            network_backend=backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            resp = await self._pool.handle_async_request(req)
        except httpcore.ConnectTimeout as exc:
            raise httpx.ConnectTimeout(str(exc), request=request) from exc
        except httpcore.ConnectError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except httpcore.PoolTimeout as exc:
            raise httpx.PoolTimeout(str(exc), request=request) from exc
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except httpcore.NetworkError as exc:
            raise httpx.NetworkError(str(exc), request=request) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc), request=request) from exc

        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_AsyncResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def create_ssrf_safe_http_client(
    *,
    timeout: httpx.Timeout | float = 15.0,
    headers: dict[str, str] | None = None,
    max_connections: int = 20,
    max_keepalive_connections: int = 10,
    resolver: Resolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with trust_env=False and connection-time IP pinning."""
    transport = SSRFSafeHTTPTransport(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        resolver=resolver,
        network_backend=network_backend,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        headers=headers,
        follow_redirects=False,
        trust_env=False,
    )
