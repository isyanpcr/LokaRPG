"""Shared bounded HTTP response helpers, SSRF IP checks, and DNS-pinned transport."""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import socket
import ssl
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx

from lokarpg.translators.base import TranslationBackendError

_CLOUD_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("169.254.169.254"),
    }
)
_AWS_IPV6_IMDS_NET = ipaddress.IPv6Network("fd00:ec2::/64")
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_IPV4_THIS_HOST_NET = ipaddress.IPv4Network("0.0.0.0/8")
_IPV6_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV6_COMPAT_V4_NET = ipaddress.IPv6Network("::/96")
_IPV6_V4_TRANSLATED_NET = ipaddress.IPv6Network("::ffff:0:0:0/96")


def is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP falls in cloud-metadata, CGNAT, link-local, or IPv6 tunnel ranges."""
    if isinstance(ip_obj, ipaddress.IPv6Address):
        ipv4_mapped = ip_obj.ipv4_mapped
        if ipv4_mapped is not None:
            return is_blocked_ip(ipv4_mapped)
        if ip_obj.sixtofour is not None or ip_obj.teredo is not None:
            return True
        if ip_obj in _AWS_IPV6_IMDS_NET:
            return True
        if ip_obj in _IPV6_NAT64_WELL_KNOWN_NET or ip_obj in _IPV6_NAT64_LOCAL_NET:
            return True
        if ip_obj in _IPV6_V4_TRANSLATED_NET:
            return True
        if ip_obj in _IPV6_COMPAT_V4_NET and not ip_obj.is_loopback:
            return True
        return ip_obj.is_link_local or ip_obj.is_unspecified
    return (
        ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj in _IPV4_THIS_HOST_NET
        or ip_obj in _CLOUD_METADATA_IPS
        or ip_obj in _CGNAT_NET
    )


def _parse_ip_address(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = raw.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(cleaned))
    except OSError:
        return None


class _RefcountAsyncByteStream(httpx.AsyncByteStream):
    """Wrap response stream so pooled entry refcount drops once the body stream closes."""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        release_fn: Callable[[], Awaitable[None]],
    ) -> None:
        self._inner = inner
        self._release_fn = release_fn
        self._released = False

    async def __aiter__(self) -> Any:
        async for chunk in self._inner:
            yield chunk

    async def aclose(self) -> None:
        try:
            await self._inner.aclose()
        finally:
            if not self._released:
                self._released = True
                await self._release_fn()


@dataclass
class _PoolEntry:
    transport: httpx.AsyncBaseTransport
    refcount: int = 0
    pending_close: bool = False
    closed: bool = False


class PinnedDNSTransport(httpx.AsyncBaseTransport):
    """Async transport with SSRF-validated DNS TTL cache, IP fallback, and refcounted pools."""

    def __init__(
        self,
        *,
        max_pool_entries: int = 32,
        verify: ssl.SSLContext | str | bool = True,
        http2: bool = False,
        dns_ttl_seconds: float = 300.0,
        dns_timeout: float = 5.0,
        keepalive_expiry: float = 60.0,
        shared: bool = False,
        clock: Callable[[], float] | None = None,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        resolver: Callable[[str, int], Awaitable[Sequence[Any]]] | None = None,
    ) -> None:
        self._max_pool_entries = max(1, max_pool_entries)
        self._verify = verify
        self._http2 = bool(http2 and importlib.util.find_spec("h2") is not None)
        self._dns_ttl_seconds = max(0.0, float(dns_ttl_seconds))
        self._dns_timeout = max(0.01, float(dns_timeout))
        self._keepalive_expiry = max(1.0, float(keepalive_expiry))
        self._shared = bool(shared)
        self._clock = clock or time.monotonic
        self._transport_factory = transport_factory
        self._resolver = resolver
        self._pool: OrderedDict[tuple[str, str, int, str], _PoolEntry] = OrderedDict()
        self._dns_cache: dict[tuple[str, int], tuple[float, tuple[str, ...]]] = {}
        self._pool_lock = asyncio.Lock()

    def _create_inner_transport(self) -> httpx.AsyncBaseTransport:
        if self._transport_factory is not None:
            return self._transport_factory()
        return httpx.AsyncHTTPTransport(
            verify=self._verify,
            http2=self._http2,
            limits=httpx.Limits(keepalive_expiry=self._keepalive_expiry),
        )

    async def _resolve_and_validate(self, host: str, port: int) -> tuple[str, ...]:
        clean_host = host.strip()
        if clean_host.startswith("[") and clean_host.endswith("]"):
            clean_host = clean_host[1:-1]
        if not clean_host:
            raise httpx.ConnectError("Empty hostname in request URL")

        direct_ip = _parse_ip_address(clean_host)
        if direct_ip is not None:
            if is_blocked_ip(direct_ip):
                raise httpx.ConnectError(f"Blocked IP address: {direct_ip}")
            return (str(direct_ip),)

        cache_key = (clean_host.lower(), port)
        now = self._clock()
        if self._dns_ttl_seconds > 0:
            cached = self._dns_cache.get(cache_key)
            if cached is not None and now < cached[0]:
                return cached[1]

        try:
            if self._resolver is not None:
                infos = await asyncio.wait_for(
                    self._resolver(clean_host, port),
                    timeout=self._dns_timeout,
                )
            else:
                loop = asyncio.get_running_loop()
                infos = await asyncio.wait_for(
                    loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM),
                    timeout=self._dns_timeout,
                )
        except TimeoutError as exc:
            raise httpx.ConnectTimeout(f"DNS resolution timed out for {clean_host}") from exc
        except OSError as exc:
            raise httpx.ConnectError(f"DNS resolution failed for {clean_host}: {exc}") from exc

        resolved_ips: list[str] = []
        seen: set[str] = set()
        for entry in infos:
            sockaddr = entry[4] if len(entry) >= 5 else None
            if not sockaddr:
                continue
            raw_addr = str(sockaddr[0])
            ip_obj = _parse_ip_address(raw_addr)
            if ip_obj is None:
                continue
            if is_blocked_ip(ip_obj):
                raise httpx.ConnectError(
                    f"DNS resolution for {clean_host} returned blocked IP address"
                )
            ip_str = str(ip_obj)
            if ip_str not in seen:
                seen.add(ip_str)
                resolved_ips.append(ip_str)

        if not resolved_ips:
            raise httpx.ConnectError(f"DNS resolution returned no usable addresses: {clean_host}")
        ip_tuple = tuple(resolved_ips)
        if self._dns_ttl_seconds > 0:
            self._dns_cache[cache_key] = (self._clock() + self._dns_ttl_seconds, ip_tuple)
        return ip_tuple

    async def _acquire_pooled_entry(
        self,
        key: tuple[str, str, int, str],
    ) -> _PoolEntry:
        evicted_idle: list[httpx.AsyncBaseTransport] = []
        async with self._pool_lock:
            existing = self._pool.get(key)
            if existing is not None:
                existing.refcount += 1
                self._pool.move_to_end(key)
                return existing
            entry = _PoolEntry(transport=self._create_inner_transport(), refcount=1)
            self._pool[key] = entry
            while len(self._pool) > self._max_pool_entries:
                _, old_entry = self._pool.popitem(last=False)
                old_entry.pending_close = True
                if old_entry.refcount == 0 and not old_entry.closed:
                    old_entry.closed = True
                    evicted_idle.append(old_entry.transport)
        for idx, old_tr in enumerate(evicted_idle):
            try:
                with suppress(Exception):
                    await old_tr.aclose()
            except BaseException:
                # Release entry synchronously because cancellation aborts before return.
                entry.refcount = max(0, entry.refcount - 1)
                if entry.pending_close and entry.refcount == 0 and not entry.closed:
                    entry.closed = True
                    evicted_idle.append(entry.transport)
                for rem_tr in evicted_idle[idx + 1 :]:
                    with suppress(Exception):
                        await rem_tr.aclose()
                raise
        return entry

    async def _release_pooled_entry(self, entry: _PoolEntry) -> None:
        # Decrement synchronously before any await so cancellation cannot drop the release.
        entry.refcount = max(0, entry.refcount - 1)
        to_close: httpx.AsyncBaseTransport | None = None
        if entry.pending_close and entry.refcount == 0 and not entry.closed:
            entry.closed = True
            to_close = entry.transport
        if to_close is not None:
            with suppress(Exception):
                await to_close.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        orig_host = request.url.host
        scheme = request.url.scheme.lower()
        default_port = 443 if scheme == "https" else 80
        port = request.url.port or default_port
        resolved_ips = await self._resolve_and_validate(orig_host, port)

        headers = request.headers.copy()
        if "host" not in headers:
            host_display = f"[{orig_host}]" if ":" in orig_host else orig_host
            headers["host"] = host_display if port == default_port else f"{host_display}:{port}"

        extensions = dict(request.extensions)
        if scheme == "https":
            extensions.setdefault("sni_hostname", str(orig_host))

        last_exc: Exception | None = None
        for idx, pinned_ip in enumerate(resolved_ips):
            pinned_url = request.url.copy_with(host=pinned_ip)
            pinned_request = httpx.Request(
                method=request.method,
                url=pinned_url,
                headers=headers,
                stream=request.stream,
                extensions=extensions,
            )
            pool_key = (scheme, orig_host.lower(), port, pinned_ip)
            entry = await self._acquire_pooled_entry(pool_key)
            handed_off = False
            try:
                resp = await entry.transport.handle_async_request(pinned_request)
                if idx > 0 and self._dns_ttl_seconds > 0:
                    clean_host = orig_host.strip()
                    if clean_host.startswith("[") and clean_host.endswith("]"):
                        clean_host = clean_host[1:-1]
                    cache_key = (clean_host.lower(), port)
                    cached = self._dns_cache.get(cache_key)
                    if cached is not None and pinned_ip in cached[1]:
                        promoted = (pinned_ip, *(ip for ip in cached[1] if ip != pinned_ip))
                        self._dns_cache[cache_key] = (cached[0], promoted)
                if isinstance(resp.stream, httpx.AsyncByteStream) and not resp.is_closed:

                    async def _release_entry(_entry: _PoolEntry = entry) -> None:
                        await self._release_pooled_entry(_entry)

                    resp.stream = _RefcountAsyncByteStream(resp.stream, _release_entry)
                    handed_off = True
                return resp
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if idx + 1 >= len(resolved_ips):
                    raise
            finally:
                if not handed_off:
                    await self._release_pooled_entry(entry)
        assert last_exc is not None
        raise last_exc

    async def _close_pool(self) -> None:
        to_close: list[httpx.AsyncBaseTransport] = []
        async with self._pool_lock:
            entries = list(self._pool.values())
            self._pool.clear()
            for entry in entries:
                entry.pending_close = True
                if entry.refcount == 0 and not entry.closed:
                    entry.closed = True
                    to_close.append(entry.transport)
        for tr in to_close:
            with suppress(Exception):
                await tr.aclose()

    async def aclose(self) -> None:
        if self._shared:
            return
        await self._close_pool()

    async def close_shared(self) -> None:
        """Close all pooled inner transports for a shared transport at owner teardown."""
        await self._close_pool()


def _resolve_response_deadline(
    client: httpx.AsyncClient,
    timeout_arg: Any,
) -> float | None:
    raw = timeout_arg if timeout_arg is not None else getattr(client, "timeout", None)
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if isinstance(raw, httpx.Timeout) and raw.read is not None and raw.read > 0:
        return float(raw.read)
    return None


async def read_capped_response(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    error_prefix: str = "HTTP response",
    **kwargs: Any,
) -> httpx.Response:
    """Stream an HTTP response and abort with TranslationBackendError if it exceeds max_bytes."""
    deadline = _resolve_response_deadline(client, kwargs.get("timeout"))
    try:
        async with asyncio.timeout(deadline):
            async with client.stream(method, url, **kwargs) as resp:
                content_len = resp.headers.get("content-length")
                if content_len is not None:
                    try:
                        if int(content_len) > max_bytes:
                            raise TranslationBackendError(
                                f"{error_prefix} exceeded {max_bytes} byte limit",
                                status_code=resp.status_code,
                                fail_fast=True,
                            )
                    except ValueError:
                        pass
                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise TranslationBackendError(
                            f"{error_prefix} exceeded {max_bytes} byte limit",
                            status_code=resp.status_code,
                            fail_fast=True,
                        )
                    chunks.append(chunk)
                headers = httpx.Headers(
                    [
                        (k, v)
                        for k, v in resp.headers.raw
                        if k.lower()
                        not in (b"content-encoding", b"transfer-encoding", b"content-length")
                    ]
                )
                return httpx.Response(
                    status_code=resp.status_code,
                    headers=headers,
                    content=b"".join(chunks),
                    request=resp.request,
                )
    except TimeoutError as exc:
        detail = (
            f"{error_prefix} exceeded {deadline:.2f}s deadline"
            if deadline is not None
            else f"{error_prefix} timed out"
        )
        raise httpx.ReadTimeout(detail) from exc
