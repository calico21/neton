"""Phase 1A tests for SSRF guard, redirects, max-body cap, and circuit breaker."""

from __future__ import annotations

import httpx
import pytest

from collectors.core.http import (
    CircuitOpenError,
    ResponseTooLargeError,
    SafeHttpClient,
    SSRFBlockedError,
    validate_url_ssrf,
)


def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/secret",
        "http://10.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "file:///etc/passwd",
        "ftp://example.com/data",
    ],
)
def test_ssrf_blocks_forbidden_ips_and_schemes(url: str) -> None:
    with pytest.raises(SSRFBlockedError):
        validate_url_ssrf(url, resolver=_public_dns)


def test_ssrf_blocks_redirect_to_private_ip() -> None:
    def resolver(host: str, _port: int) -> list[str]:
        if host == "public.example":
            return ["93.184.216.34"]
        return ["10.1.2.3"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://internal.example/meta"})

    with (
        SafeHttpClient(
            resolver=resolver, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None
        ) as client,
        pytest.raises(SSRFBlockedError),
    ):
        client.request("GET", "https://public.example/start")


def test_max_body_size_abort() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 4096)

    with (
        SafeHttpClient(
            max_bytes=1024,
            resolver=_public_dns,
            transport=httpx.MockTransport(handler),
            sleep_fn=lambda _: None,
        ) as client,
        pytest.raises(ResponseTooLargeError),
    ):
        client.request("GET", "https://public.example/big")


def test_circuit_breaker_opens_after_repeated_5xx() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, content=b"down")

    with SafeHttpClient(
        resolver=_public_dns,
        transport=httpx.MockTransport(handler),
        max_retries=1,
        failure_threshold=2,
        recovery_timeout_s=60.0,
        rate_per_sec=100.0,
        burst=10.0,
        sleep_fn=lambda _: None,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            client.request("GET", "https://flaky.example/api")
        assert client.get_breaker_state("flaky.example") == "open"
        calls_after_open = calls
        with pytest.raises(CircuitOpenError):
            client.request("GET", "https://flaky.example/api")
        assert calls == calls_after_open
