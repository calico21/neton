"""Live endpoint probe runner for ALL 53 Neton sources.

Usage:
    .venv/bin/python -m collectors.probe
Emits:
    docs/SOURCE_PROBE_REPORT.md
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets

from collectors.core.http import DEFAULT_USER_AGENT, validate_url_ssrf
from collectors.registry import SOURCE_CATALOG, SourceSpec

REPORT_PATH = Path("docs/SOURCE_PROBE_REPORT.md")
JSON_PATH = Path("data/source_probe_latest.json")


@dataclass(frozen=True, slots=True)
class ProbeResult:
    source_id: str
    domain: str
    status: str  # LIVE_OK|AUTH_GATED|RATE_LIMITED|BLOCKED|MAINTENANCE|SUNSET|UNCONFIRMED
    http_status: int | None
    latency_ms: int | None
    probe_url: str
    license_spdx: str
    non_commercial_only: bool
    expected_lag_sec: int
    auth_env_vars: tuple[str, ...]
    sample_schema: str
    notes: str


def _summarize_body(content: bytes, content_type: str) -> str:
    txt = content[:4096].decode("utf-8", errors="replace").strip()
    if not txt:
        return "empty"
    if "json" in content_type.lower() or txt.startswith(("{", "[")):
        try:
            obj = json.loads(content.decode("utf-8", errors="replace"))
            if isinstance(obj, dict):
                keys = list(obj.keys())[:8]
                return f"json_obj keys={keys}"
            if isinstance(obj, list):
                first = (
                    list(obj[0].keys())[:6]
                    if obj and isinstance(obj[0], dict)
                    else type(obj[0]).__name__
                    if obj
                    else "empty"
                )
                return f"json_arr len={len(obj)} item={first}"
        except Exception:
            pass
    if "xml" in content_type.lower() or txt.startswith("<"):
        return f"xml/html bytes={len(content)} head={txt[:45]!r}"
    first_line = txt.splitlines()[0][:60] if txt.splitlines() else ""
    return f"text head={first_line!r}"


def _probe_ws(url: str, timeout_s: float = 8.0) -> tuple[str, int | None, int, str]:
    t0 = time.monotonic()

    async def _run() -> tuple[str, int | None, str]:
        try:
            async with websockets.connect(
                url,
                open_timeout=timeout_s,
                additional_headers={"User-Agent": DEFAULT_USER_AGENT},
            ) as ws:
                return "LIVE_OK", 101, f"ws_open subproto={ws.subprotocol}"
        except websockets.InvalidStatus as exc:
            code = exc.response.status_code
            if code in (401, 403):
                return "AUTH_GATED" if code == 401 else "BLOCKED", code, f"ws_http_{code}"
            return "UNCONFIRMED", code, f"ws_http_{code}"
        except Exception as exc:
            return "UNCONFIRMED", None, f"ws_err={type(exc).__name__}: {str(exc)[:60]}"

    status, code, schema = asyncio.run(_run())
    return status, code, int((time.monotonic() - t0) * 1000), schema


def _probe_one(spec: SourceSpec) -> ProbeResult:
    url = spec.probe_url or spec.base_url
    if spec.probe_kind == "skip_sunset":
        return ProbeResult(
            spec.source_id,
            spec.domain,
            "SUNSET",
            None,
            None,
            url,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.expected_lag_sec,
            spec.auth_env_vars,
            "deprecated",
            spec.notes,
        )
    if spec.probe_kind == "skip_auth" and spec.missing_env_vars():
        return ProbeResult(
            spec.source_id,
            spec.domain,
            "AUTH_GATED",
            None,
            None,
            url,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.expected_lag_sec,
            spec.auth_env_vars,
            f"needs {','.join(spec.missing_env_vars())}",
            spec.notes,
        )
    if spec.probe_kind == "ws":
        st, code, ms, schema = _probe_ws(url)
        return ProbeResult(
            spec.source_id,
            spec.domain,
            st,
            code,
            ms,
            url,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.expected_lag_sec,
            spec.auth_env_vars,
            schema,
            spec.notes,
        )

    # HTTP GET with SSRF guard & bounded read (<= 256 KiB during probe)
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    for k, v in spec.probe_headers:
        headers[k] = v
    t0 = time.monotonic()
    try:
        validate_url_ssrf(url)
        with (
            httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client,
            client.stream("GET", url) as resp,
        ):
            code = resp.status_code
            ctype = resp.headers.get("content-type", "")
            chunks: list[bytes] = []
            total = 0
            for ch in resp.iter_bytes(chunk_size=16384):
                chunks.append(ch)
                total += len(ch)
                if total >= 196608:
                    break
            body = b"".join(chunks)
        ms = int((time.monotonic() - t0) * 1000)
        schema = _summarize_body(body, ctype)
        if 200 <= code < 300:
            st = "LIVE_OK"
        elif code == 401:
            st = "AUTH_GATED"
        elif code == 403:
            st = "AUTH_GATED" if spec.auth_env_vars else "BLOCKED"
        elif code == 429:
            st = "RATE_LIMITED"
        elif code in (502, 503, 504):
            st = "MAINTENANCE"
        else:
            st = "UNCONFIRMED"
        return ProbeResult(
            spec.source_id,
            spec.domain,
            st,
            code,
            ms,
            url,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.expected_lag_sec,
            spec.auth_env_vars,
            schema,
            spec.notes,
        )
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        host = urlparse(url).hostname or url
        fallback_status = (
            "MAINTENANCE"
            if spec.operational_status == "maintenance"
            else ("AUTH_GATED" if spec.missing_env_vars() else "UNCONFIRMED")
        )
        return ProbeResult(
            spec.source_id,
            spec.domain,
            fallback_status,
            None,
            ms,
            url,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.expected_lag_sec,
            spec.auth_env_vars,
            f"err={type(exc).__name__} ({host})",
            f"{spec.notes} | probe_err={str(exc)[:100]}",
        )


def run_probes(max_workers: int = 8) -> list[ProbeResult]:
    results_by_id: dict[str, ProbeResult] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_probe_one, s): s.source_id for s in SOURCE_CATALOG}
        for fut in as_completed(futs):
            sid = futs[fut]
            results_by_id[sid] = fut.result()
    return [results_by_id[s.source_id] for s in SOURCE_CATALOG]


def write_report(results: list[ProbeResult]) -> None:
    now = datetime.now(UTC).isoformat()
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1

    lines = [
        "# Neton Source Probe Report",
        "",
        f"- **Generated (UTC):** `{now}`",
        f"- **Total Sources Probed:** `{len(results)}`",
        "- **Status Counts:** " + ", ".join(f"`{k}={v}`" for k, v in sorted(counts.items())),
        "",
        "| # | source_id | domain | status | HTTP | latency_ms | license | NC | lag_s | auth_env_vars | probe_url | sample_schema |",
        "| - | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, r in enumerate(results, start=1):
        auth = ",".join(r.auth_env_vars) if r.auth_env_vars else "none"
        nc = "YES" if r.non_commercial_only else "no"
        http_s = str(r.http_status) if r.http_status is not None else "—"
        lat_s = str(r.latency_ms) if r.latency_ms is not None else "—"
        schema_clean = r.sample_schema.replace("|", "/").replace("\n", " ")[:72]
        lines.append(
            f"| {i} | `{r.source_id}` | {r.domain} | **{r.status}** | {http_s} | {lat_s} | "
            f"`{r.license_spdx}` | {nc} | {r.expected_lag_sec} | `{auth}` | `{r.probe_url[:70]}` | `{schema_clean}` |"
        )
    lines.append("")
    lines.append("## Notes & Operational Notices")
    lines.append("")
    for r in results:
        if r.notes:
            lines.append(f"- **`{r.source_id}`** ({r.status}): {r.notes}")

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload: list[dict[str, Any]] = [
        {
            "source_id": r.source_id,
            "domain": r.domain,
            "status": r.status,
            "http_status": r.http_status,
            "latency_ms": r.latency_ms,
            "probe_url": r.probe_url,
            "license_spdx": r.license_spdx,
            "non_commercial_only": r.non_commercial_only,
            "expected_lag_sec": r.expected_lag_sec,
            "auth_env_vars": list(r.auth_env_vars),
            "sample_schema": r.sample_schema,
            "notes": r.notes,
        }
        for r in results
    ]
    JSON_PATH.write_text(
        json.dumps({"generated_at": now, "results": payload}, indent=2), encoding="utf-8"
    )


def main() -> int:
    results = run_probes(max_workers=8)
    write_report(results)
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    print(f"Probed {len(results)} sources -> {REPORT_PATH}: {counts}")
    for r in results:
        print(
            f"  [{r.status:12s}] {r.source_id:20s} http={r.http_status!s:>4s} ms={r.latency_ms!s:>5s} {r.sample_schema[:60]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
