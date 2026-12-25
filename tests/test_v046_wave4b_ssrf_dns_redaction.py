"""Wave 4B TDD tests: PinnedDNSTransport, SSRF IPv6/CGNAT hardening, oracle removal & redaction."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

import httpx
import pytest

from lokarpg.core.cache import CacheSecurityError, assert_no_secrets
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    sanitize_error_text,
)
from lokarpg.translators.ai_client import (
    test_provider_api_key as probe_provider_api_key,
)
from lokarpg.translators.base import PaymentRequiredError
from lokarpg.translators.free_google import FreeGoogleTranslator


@pytest.mark.parametrize(
    ("raw_ip", "expected_blocked"),
    [
        # CGNAT 100.64.0.0/10
        ("100.64.0.1", True),
        ("100.127.255.254", True),
        ("100.100.100.200", True),
        # Link-local / unspecified / AWS IMDS
        ("169.254.169.254", True),
        ("0.0.0.0", True),
        ("fd00:ec2::254", True),
        # IPv6 transition ranges: NAT64, 6to4, Teredo, IPv4-compatible ::/96
        ("64:ff9b::a9fe:a9fe", True),
        ("64:ff9b:1::1", True),
        ("2002:a9fe:a9fe::1", True),
        ("2001:0000:4136:e378:8000:63bf:3fff:fdd2", True),
        ("::a9fe:a9fe", True),
        ("::", True),
        ("::ffff:100.64.0.1", True),
        ("::ffff:169.254.169.254", True),
        # Loopback MUST stay allowed so local Ollama http://[::1]:11434 and 127.0.0.1 work
        ("::1", False),
        ("127.0.0.1", False),
        # Public & RFC1918 LAN remain allowed
        ("93.184.216.34", False),
        ("2606:2800:220:1:248:1893:25c8:1946", False),
        ("192.168.1.25", False),
    ],
)
def test_w4b_is_blocked_ip_cgnat_and_ipv6_transitions(
    raw_ip: str,
    expected_blocked: bool,
) -> None:
    from lokarpg.translators._http import is_blocked_ip

    ip_obj = ipaddress.ip_address(raw_ip)
    assert is_blocked_ip(ip_obj) is expected_blocked


@pytest.mark.anyio
async def test_w4b_pinned_dns_transport_pins_once_pools_per_host_and_closes() -> None:
    from lokarpg.translators._http import PinnedDNSTransport

    dns_calls: list[tuple[str, int]] = []
    seen_requests: list[httpx.Request] = []
    created_transports: list[Any] = []
    closed_count = 0

    class _RecordingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        async def aclose(self) -> None:
            nonlocal closed_count
            if not self.closed:
                self.closed = True
                closed_count += 1

    def factory() -> httpx.AsyncBaseTransport:
        tr = _RecordingTransport()
        created_transports.append(tr)
        return tr

    async def resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        dns_calls.append((host, port))
        if host == "api.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        if host == "dual-bad.example.test":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.5", port)),
            ]
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]

    transport = PinnedDNSTransport(transport_factory=factory, resolver=resolver)
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        r1 = await client.get("https://api.example.test/v1/models")
        r2 = await client.get("https://api.example.test/v1/models")
        assert r1.status_code == 200
        assert r2.status_code == 200
        # Pooled per (scheme, host, port, pinned_ip) -> only 1 inner transport created for same host
        assert len(created_transports) == 1
        assert len(dns_calls) == 2

        req = seen_requests[0]
        assert req.url.host == "93.184.216.34"
        assert req.headers["host"] == "api.example.test"
        assert req.extensions.get("sni_hostname") == "api.example.test"
        assert isinstance(req.extensions.get("sni_hostname"), str)

        # Reject if ANY resolved IP is blocked (multi-record split-horizon SSRF protection)
        with pytest.raises(httpx.ConnectError, match="blocked|Blocked"):
            await client.get("https://dual-bad.example.test/v1/models")

        # Local IPv6 loopback Ollama stays allowed
        r_v6 = await client.get("http://localhost-v6.test:11434/api/tags")
        assert r_v6.status_code == 200
        assert seen_requests[-1].url.host == "::1"

    assert closed_count == len(created_transports)
    assert closed_count == 2


@pytest.mark.anyio
async def test_w4b_clients_disable_redirects_and_preserve_mock_transport() -> None:
    from lokarpg.translators._http import PinnedDNSTransport

    cfg = AIProviderConfig(
        provider="gemini", model_id="gemini-2.5-flash", api_key="AIzaTestKey1234"  # gitleaks:allow
    )
    # Default transport -> PinnedDNSTransport + follow_redirects=False
    async with AIClient(cfg) as default_ai:
        assert default_ai._client.follow_redirects is False
        assert isinstance(default_ai._client._transport, PinnedDNSTransport)

    # Injected MockTransport must NOT be wrapped in PinnedDNSTransport
    mock_tr = httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    async with AIClient(cfg, transport=mock_tr) as mocked_ai:
        assert mocked_ai._client.follow_redirects is False
        assert mocked_ai._client._transport is mock_tr

    # FreeGoogleTranslator must also disable redirects
    async with FreeGoogleTranslator(transport=mock_tr) as free_tr:
        assert free_tr._client.follow_redirects is False


@pytest.mark.anyio
async def test_w4b_no_160_byte_response_body_oracle_leak() -> None:
    internal_canary = "INTERNAL_UPSTREAM_ORACLE_SECRET_BODY_MARKER_7741"

    def probe_handler(request: httpx.Request) -> httpx.Response:
        if "invalid-400" in request.headers.get("x-goog-api-key", ""):
            return httpx.Response(
                400,
                json={"error": {"status": "INVALID_ARGUMENT", "message": "API_KEY_INVALID"}},
            )
        return httpx.Response(502, text=f"<html>{internal_canary}</html>")

    probe_tr = httpx.MockTransport(probe_handler)
    res_err = await probe_provider_api_key("gemini", "AIzaSomeKey99999", transport=probe_tr)
    assert res_err["valid"] is False
    assert res_err["status"] == "error"
    assert res_err["status_code"] == 502
    assert internal_canary not in res_err["detail"]
    assert "502" in res_err["detail"]

    # Auth classification for 400 API_KEY_INVALID still works accurately
    res_400 = await probe_provider_api_key("gemini", "invalid-400-key", transport=probe_tr)
    assert res_400["valid"] is False
    assert res_400["status"] == "invalid"
    assert res_400["status_code"] == 400

    # PaymentRequiredError must not echo raw upstream body snippet
    pay_canary = "BILLING_INTERNAL_ACCOUNT_ID_998877"
    cfg = AIProviderConfig(
        provider="deepseek", model_id="deepseek-chat", api_key="sk-testpay123456"  # gitleaks:allow
    )
    pay_tr = httpx.MockTransport(
        lambda req: httpx.Response(402, text=f"Insufficient balance for {pay_canary}")
    )
    async with AIClient(cfg, transport=pay_tr, max_retries=0) as client:
        with pytest.raises(PaymentRequiredError) as exc_info:
            await client.complete(system_prompt="sys", user_prompt="hi", stage="translator")
    assert pay_canary not in str(exc_info.value)
    assert "402" in str(exc_info.value)


def test_w4b_sanitize_error_text_closes_redacted_adjacent_bypasses_and_cli_extra_secrets() -> None:
    from lokarpg.cli import _format_cli_error, _sanitize_cli_text

    # 1. Adjacent [REDACTED] bypasses
    s1 = sanitize_error_text("Authorization: Bearer [REDACTED]sk-realkey123456")
    assert "sk-realkey123456" not in s1
    assert sanitize_error_text(s1) == s1

    s1b = sanitize_error_text("Bearer [REDACTED]opaqueSecret987654")
    assert "opaqueSecret987654" not in s1b
    assert sanitize_error_text(s1b) == s1b

    s2 = sanitize_error_text("https://realuser:[REDACTED]leakpass@proxy.local/v1")
    assert "leakpass" not in s2
    assert sanitize_error_text(s2) == s2

    s2b = sanitize_error_text(
        "https://realuser:[REDACTED]@proxy.local/v1", extra_secrets=["realuser"]
    )
    assert "realuser" not in s2b
    assert sanitize_error_text(s2b, extra_secrets=["realuser"]) == s2b

    s3 = sanitize_error_text("x-api-key: [REDACTED]leak")
    assert "leak" not in s3
    assert s3 == "x-api-key: [REDACTED]"
    assert sanitize_error_text(s3) == s3

    # 2. Partial secret inside header/Bearer must not leave unredacted tail via [REDACTED] prefix
    s4 = sanitize_error_text("Bearer mypartTailSecret999", secret_value="mypart")
    assert "TailSecret999" not in s4
    assert "mypart" not in s4
    assert sanitize_error_text(s4, secret_value="mypart") == s4

    # 3. cache.py assert_no_secrets also rejects [REDACTED]-adjacent bypasses
    with pytest.raises(CacheSecurityError):
        assert_no_secrets({"msg": "Bearer [REDACTED]opaqueSecret987654"})
    with pytest.raises(CacheSecurityError):
        assert_no_secrets({"url": "https://[REDACTED]leak@proxy.local/v1"})

    # 4. CLI _sanitize_cli_text and _format_cli_error support extra_secrets
    custom_key = "custom-local-opaque-secret-4242"
    cleaned_cli = _sanitize_cli_text(f"Provider rejected {custom_key}", extra_secrets=[custom_key])
    assert custom_key not in cleaned_cli

    _title, cause, _sol = _format_cli_error(
        RuntimeError(f"Upstream failed with {custom_key}"),
        extra_secrets=[custom_key],
    )
    assert custom_key not in cause
