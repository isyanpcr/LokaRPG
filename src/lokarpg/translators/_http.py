"""Shared bounded HTTP response helpers, SSRF IP checks, and DNS-pinned transport."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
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
_IPV6_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV6_COMPAT_V4_NET = ipaddress.IPv6Network("::/96")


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
        if ip_obj in _IPV6_COMPAT_V4_NET and not ip_obj.is_loopback:
            return True
        return ip_obj.is_link_local or ip_obj.is_unspecified
    return (
        ip_obj.is_link_local
        or ip_obj.is_unspecified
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


class PinnedDNSTransport(httpx.AsyncBaseTransport):
    """Async httpx transport that resolves DNS once, blocks SSRF IPs, and pins per-host pools."""

    def __init__(
        self,
        *,
        max_pool_entries: int = 32,
        verify: ssl.SSLContext | str | bool = True,
        http2: bool = False,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        resolver: Callable[[str, int], Awaitable[Sequence[Any]]] | None = None,
    ) -> None:
        self._max_pool_entries = max(1, max_pool_entries)
        self._verify = verify
        self._http2 = http2
        self._transport_factory = transport_factory
        self._resolver = resolver
        self._pool: OrderedDict[tuple[str, str, int, str], httpx.AsyncBaseTransport] = OrderedDict()
        self._pool_lock = asyncio.Lock()

    def _create_inner_transport(self) -> httpx.AsyncBaseTransport:
        if self._transport_factory is not None:
            return self._transport_factory()
        return httpx.AsyncHTTPTransport(verify=self._verify, http2=self._http2)

    async def _resolve_and_validate(self, host: str, port: int) -> str:
        clean_host = host.strip()
        if clean_host.startswith("[") and clean_host.endswith("]"):
            clean_host = clean_host[1:-1]
        if not clean_host:
            raise httpx.ConnectError("Empty hostname in request URL")

        direct_ip = _parse_ip_address(clean_host)
        if direct_ip is not None:
            if is_blocked_ip(direct_ip):
                raise httpx.ConnectError(f"Blocked IP address: {direct_ip}")
            return str(direct_ip)

        try:
            if self._resolver is not None:
                infos = await self._resolver(clean_host, port)
            else:
                loop = asyncio.get_running_loop()
                infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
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
        return resolved_ips[0]

    async def _get_pooled_transport(
        self,
        key: tuple[str, str, int, str],
    ) -> httpx.AsyncBaseTransport:
        evicted: list[httpx.AsyncBaseTransport] = []
        async with self._pool_lock:
            existing = self._pool.get(key)
            if existing is not None:
                self._pool.move_to_end(key)
                return existing
            transport = self._create_inner_transport()
            self._pool[key] = transport
            while len(self._pool) > self._max_pool_entries:
                _, old_tr = self._pool.popitem(last=False)
                evicted.append(old_tr)
        for old_tr in evicted:
            with suppress(Exception):
                await old_tr.aclose()
        return transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        orig_host = request.url.host
        scheme = request.url.scheme.lower()
        default_port = 443 if scheme == "https" else 80
        port = request.url.port or default_port
        pinned_ip = await self._resolve_and_validate(orig_host, port)

        pinned_url = request.url.copy_with(host=pinned_ip)
        headers = request.headers.copy()
        if "host" not in headers:
            host_display = f"[{orig_host}]" if ":" in orig_host else orig_host
            headers["host"] = host_display if port == default_port else f"{host_display}:{port}"

        extensions = dict(request.extensions)
        if scheme == "https":
            extensions.setdefault("sni_hostname", str(orig_host))

        pinned_request = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        pool_key = (scheme, orig_host.lower(), port, pinned_ip)
        inner = await self._get_pooled_transport(pool_key)
        return await inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        async with self._pool_lock:
            transports = list(self._pool.values())
            self._pool.clear()
        for tr in transports:
            with suppress(Exception):
                await tr.aclose()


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
                if k.lower() not in (b"content-encoding", b"transfer-encoding", b"content-length")
            ]
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=headers,
            content=b"".join(chunks),
            request=resp.request,
        )
