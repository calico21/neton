"""Hardened HTTP client with SSRF guard, token-bucket rate limit, backoff, and circuit breaker."""

from __future__ import annotations

import ipaddress
import random
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

DEFAULT_USER_AGENT = "NetonGeoResearch/0.1"
DEFAULT_MAX_BYTES = 16 * 1024 * 1024  # 16 MiB cap for Phase 1A text/JSON/CSV feeds.
DEFAULT_MAX_REDIRECTS = 5

ResolverFn = Callable[[str, int], list[str]]
SleepFn = Callable[[float], None]
ClockFn = Callable[[], float]


class SSRFBlockedError(PermissionError):
    """Raised when a URL resolves to a forbidden network/IP or uses a non-HTTP scheme."""


class CircuitOpenError(RuntimeError):
    """Raised when a host's circuit breaker is open after repeated failures."""


class ResponseTooLargeError(ValueError):
    """Raised when a streaming response exceeds the configured hard byte cap."""


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            ips.append(sockaddr[0])
    return ips


def _is_forbidden_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url_ssrf(url: str, *, resolver: ResolverFn = _default_dns_resolver) -> str:
    """Validate URL scheme and resolved IP addresses; fail closed on DNS failure."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Blocked non-HTTP(S) scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise SSRFBlockedError(f"URL missing hostname: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # Check literal IPs directly before DNS resolution.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(str(literal_ip)):
            raise SSRFBlockedError(f"Blocked forbidden IP literal: {host}")
        return url

    try:
        resolved_ips = resolver(host, port)
    except OSError as exc:
        raise SSRFBlockedError(f"DNS resolution failed for {host}: {exc}") from exc

    if not resolved_ips:
        raise SSRFBlockedError(f"DNS returned no addresses for {host}")

    for raw_ip in resolved_ips:
        try:
            if _is_forbidden_ip(raw_ip):
                raise SSRFBlockedError(f"Host {host} resolved to forbidden IP {raw_ip}")
        except ValueError as exc:
            raise SSRFBlockedError(f"Invalid resolved IP {raw_ip!r} for {host}") from exc

    return url


class TokenBucket:
    """Thread-safe per-host token bucket rate limiter."""

    def __init__(
        self, rate_per_sec: float, burst: float = 1.0, *, clock: ClockFn = time.monotonic
    ) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be > 0")
        if burst < 1.0:
            raise ValueError("burst must be >= 1.0")
        self.rate = rate_per_sec
        self.capacity = burst
        self._tokens = burst
        self._clock = clock
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self, sleep_fn: SleepFn = time.sleep) -> None:
        while True:
            with self._lock:
                now = self._clock()
                elapsed = max(0.0, now - self._last)
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait_s = (1.0 - self._tokens) / self.rate
            sleep_fn(wait_s)


class CircuitBreaker:
    """Simple closed / open / half-open circuit breaker per host."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock: ClockFn = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self.state = "closed"

    def allow_request(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            assert self._opened_at is not None
            if (self._clock() - self._opened_at) >= self.recovery_timeout_s:
                self.state = "half_open"
                return True
            return False
        # half_open allows a single probe.
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self.state = "closed"

    def record_failure(self) -> None:
        self._failures += 1
        if self.state == "half_open" or self._failures >= self.failure_threshold:
            self.state = "open"
            self._opened_at = self._clock()


@dataclass(frozen=True, slots=True)
class HttpResult:
    """Completed safe HTTP response payload."""

    url: str
    status_code: int
    content: bytes
    content_type: str
    headers: dict[str, str]


class SafeHttpClient:
    """Sync httpx client enforcing SSRF checks (including redirects), rate limits, and caps."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_s: float = 30.0,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_retries: int = 3,
        rate_per_sec: float = 1.0,
        burst: float = 2.0,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        resolver: ResolverFn = _default_dns_resolver,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: SleepFn = time.sleep,
        clock_fn: ClockFn = time.monotonic,
    ) -> None:
        self.user_agent = user_agent
        self.max_bytes = max_bytes
        self.max_retries = max_retries
        self.max_redirects = max_redirects
        self.resolver = resolver
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self._rate_per_sec = rate_per_sec
        self._burst = burst
        self._failure_threshold = failure_threshold
        self._recovery_timeout_s = recovery_timeout_s
        self._buckets: dict[str, TokenBucket] = {}
        self._breakers: dict[str, CircuitBreaker] = {}
        self._client = httpx.Client(
            timeout=timeout_s,
            follow_redirects=False,
            headers={"User-Agent": user_agent},
            transport=transport,
        )

    def _bucket(self, host: str) -> TokenBucket:
        if host not in self._buckets:
            self._buckets[host] = TokenBucket(self._rate_per_sec, self._burst, clock=self.clock_fn)
        return self._buckets[host]

    def _breaker(self, host: str) -> CircuitBreaker:
        if host not in self._breakers:
            self._breakers[host] = CircuitBreaker(
                failure_threshold=self._failure_threshold,
                recovery_timeout_s=self._recovery_timeout_s,
                clock=self.clock_fn,
            )
        return self._breakers[host]

    def get_breaker_state(self, host: str) -> str:
        return self._breaker(host).state

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> SafeHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResult:
        """Execute HTTP request with per-hop SSRF validation and bounded streaming read."""
        current_url = url
        current_method = method.upper()
        current_params = params
        current_data = data
        last_exc: Exception | None = None

        for _redirect_hop in range(self.max_redirects + 1):
            validate_url_ssrf(current_url, resolver=self.resolver)
            host = urlparse(current_url).hostname or ""
            breaker = self._breaker(host)
            bucket = self._bucket(host)

            redirect_target: str | None = None
            for attempt in range(self.max_retries + 1):
                if not breaker.allow_request():
                    raise CircuitOpenError(f"Circuit breaker open for host {host!r}")
                bucket.acquire(sleep_fn=self.sleep_fn)
                try:
                    with self._client.stream(
                        current_method,
                        current_url,
                        params=current_params,
                        data=current_data,
                        headers=headers,
                    ) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location")
                            if not location:
                                raise httpx.HTTPError("Redirect response missing Location header")
                            redirect_target = urljoin(str(resp.url), location)
                            validate_url_ssrf(redirect_target, resolver=self.resolver)
                            breaker.record_success()
                            break

                        if resp.status_code == 429 or resp.status_code >= 500:
                            breaker.record_failure()
                            last_exc = httpx.HTTPStatusError(
                                f"Transient HTTP {resp.status_code} from {resp.url}",
                                request=resp.request,
                                response=resp,
                            )
                            if attempt < self.max_retries:
                                backoff = min(10.0, (2.0**attempt) * 0.5)
                                jitter = random.uniform(0.0, backoff * 0.25)
                                self.sleep_fn(backoff + jitter)
                                continue
                            raise last_exc

                        content_len = resp.headers.get("content-length")
                        if content_len is not None:
                            try:
                                if int(content_len) > self.max_bytes:
                                    raise ResponseTooLargeError(
                                        f"Content-Length {content_len} exceeds cap {self.max_bytes}"
                                    )
                            except ValueError:
                                pass

                        chunks: list[bytes] = []
                        total = 0
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            total += len(chunk)
                            if total > self.max_bytes:
                                raise ResponseTooLargeError(
                                    f"Response exceeded max_bytes={self.max_bytes}"
                                )
                            chunks.append(chunk)

                        breaker.record_success()
                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        if resp.status_code >= 400:
                            body_preview = b"".join(chunks)[:256].decode("utf-8", errors="replace")
                            raise httpx.HTTPStatusError(
                                f"HTTP {resp.status_code} from {resp.url}: {body_preview}",
                                request=resp.request,
                                response=resp,
                            )
                        return HttpResult(
                            url=str(resp.url),
                            status_code=resp.status_code,
                            content=b"".join(chunks),
                            content_type=resp_headers.get(
                                "content-type", "application/octet-stream"
                            ),
                            headers=resp_headers,
                        )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    breaker.record_failure()
                    last_exc = exc
                    if attempt < self.max_retries:
                        backoff = min(10.0, (2.0**attempt) * 0.5)
                        self.sleep_fn(backoff + random.uniform(0.0, backoff * 0.25))
                        continue
                    raise

            if redirect_target is not None:
                current_url = redirect_target
                current_params = None
                current_data = None
                if current_method not in ("GET", "HEAD"):
                    current_method = "GET"
                continue

        raise httpx.TooManyRedirects(f"Exceeded max_redirects={self.max_redirects}")
