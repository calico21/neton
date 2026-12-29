"""GPU-mutex-guarded Ollama client for Neton v4 neuro-symbolic workflows.

Enforces:
1. Exclusive file lock ``/tmp/neton_gpu.lock`` (``fcntl.flock``) shared with PyTorch
   training jobs so local LLMs and deep-learning models never contend for the 8 GB
   RTX 4060 VRAM.
2. Strict zero-tool-calling payload (``think: false``, ``format: "json"``,
   ``stream: false``, ``keep_alive: 0``, ``num_ctx: 4096``, ``num_predict: 380``,
   ``temperature: 0.0``).
3. Untrusted-text delimiter framing that strips spoofed boundary markers to neutralize
   prompt-injection delimiter escapes.
4. Explicit ``fallback_reason`` reporting on every failure path (never silent).
"""

from __future__ import annotations

import fcntl
import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ValidationError

GPU_LOCK_PATH = Path("/tmp/neton_gpu.lock")
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
DEFAULT_MODEL = "qwen3.5:9b-q4_K_M"
MAX_PROMPT_CHARS = 2600

UNTRUSTED_START = "<<<UNTRUSTED_ARTIFACT_START>>>"
UNTRUSTED_END = "<<<UNTRUSTED_ARTIFACT_END>>>"

_SPOOF_MARKER_RE = re.compile(
    r"<<<\s*UNTRUSTED_ARTIFACT_(?:START|END)\s*>>>",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OllamaCallResult:
    """Structured result from a bounded JSON Ollama generation call."""

    ok: bool
    parsed: BaseModel | None
    raw_text: str
    model_id: str
    fallback_reason: str | None
    latency_ms: float


@contextmanager
def acquire_gpu_lock(
    timeout_s: float = 0.0,
    *,
    lock_path: Path = GPU_LOCK_PATH,
) -> Iterator[bool]:
    """Acquire an exclusive ``fcntl.flock`` GPU mutex on ``/tmp/neton_gpu.lock``.

    Yields ``True`` if the lock was acquired within ``timeout_s`` seconds, else
    ``False``. Safe for cross-process sharing between Ollama LLM calls and PyTorch
    Arm D training runs.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, timeout_s)
    acquired = False
    with lock_path.open("a+", encoding="utf-8") as fh:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    acquired = False
                    break
                time.sleep(min(0.05, remaining))
        try:
            yield acquired
        finally:
            if acquired:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def wrap_untrusted_text(text: str, *, max_chars: int = 1600) -> str:
    """Neutralize spoofed delimiter markers and wrap untrusted artifact text.

    Repeatedly strips ``<<<UNTRUSTED_ARTIFACT_START>>>`` and
    ``<<<UNTRUSTED_ARTIFACT_END>>>`` (case-insensitive, whitespace-tolerant) until a
    fixed point is reached so nested constructions cannot reconstitute a boundary.
    """
    cleaned = text
    while True:
        stripped = _SPOOF_MARKER_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    limit = max(0, max_chars)
    body = cleaned[:limit].strip() if limit > 0 else ""
    return f"{UNTRUSTED_START}\n{body}\n{UNTRUSTED_END}"


def _derive_tags_url(generate_url: str) -> str:
    parts = urlsplit(generate_url)
    return urlunsplit((parts.scheme, parts.netloc, "/api/tags", "", ""))


def unload_ollama_model(
    model: str = DEFAULT_MODEL,
    *,
    url: str = DEFAULT_OLLAMA_URL,
    timeout_s: float = 10.0,
) -> bool:
    """Request immediate VRAM release for ``model`` by sending ``keep_alive: 0``."""
    payload: dict[str, Any] = {
        "model": model,
        "prompt": "",
        "stream": False,
        "keep_alive": 0,
    }
    try:
        resp = httpx.post(url, json=payload, timeout=timeout_s)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


class OllamaV4Client:
    """Strict, tool-free Ollama JSON client with GPU mutex and Pydantic validation."""

    def __init__(
        self,
        *,
        url: str = DEFAULT_OLLAMA_URL,
        model: str = DEFAULT_MODEL,
        timeout_s: float = 90.0,
        lock_timeout_s: float = 0.0,
        max_prompt_chars: int = MAX_PROMPT_CHARS,
    ) -> None:
        if max_prompt_chars <= 0 or max_prompt_chars > MAX_PROMPT_CHARS:
            raise ValueError(f"max_prompt_chars must be in 1..{MAX_PROMPT_CHARS}")
        self.url = url
        self.model = model
        self.timeout_s = float(timeout_s)
        self.lock_timeout_s = float(lock_timeout_s)
        self.max_prompt_chars = int(max_prompt_chars)

    def build_payload(
        self,
        prompt: str,
        *,
        num_ctx: int = 4096,
        num_predict: int = 380,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Construct the locked zero-tool Ollama request body."""
        return {
            "model": self.model,
            "prompt": prompt,
            "think": False,
            "format": "json",
            "stream": False,
            "keep_alive": 0,
            "options": {
                "num_ctx": int(num_ctx),
                "num_predict": int(num_predict),
                "temperature": float(temperature),
            },
        }

    def is_available(self, *, timeout_s: float = 1.5) -> bool:
        """Return True iff the local Ollama endpoint responds HTTP 200 on ``/api/tags``."""
        try:
            resp = httpx.get(_derive_tags_url(self.url), timeout=timeout_s)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def generate_json(
        self,
        prompt: str,
        response_model: type[BaseModel],
        *,
        num_ctx: int = 4096,
        num_predict: int = 380,
        temperature: float = 0.0,
    ) -> OllamaCallResult:
        """Generate a schema-validated JSON object under the exclusive GPU mutex."""
        t0 = time.monotonic()

        def _elapsed_ms() -> float:
            return (time.monotonic() - t0) * 1000.0

        if len(prompt) > self.max_prompt_chars:
            return OllamaCallResult(
                ok=False,
                parsed=None,
                raw_text="",
                model_id=self.model,
                fallback_reason="PROMPT_TOO_LONG",
                latency_ms=_elapsed_ms(),
            )

        with acquire_gpu_lock(timeout_s=self.lock_timeout_s) as got_lock:
            if not got_lock:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text="",
                    model_id=self.model,
                    fallback_reason="GPU_LOCK_BUSY",
                    latency_ms=_elapsed_ms(),
                )

            payload = self.build_payload(
                prompt,
                num_ctx=num_ctx,
                num_predict=num_predict,
                temperature=temperature,
            )
            try:
                resp = httpx.post(self.url, json=payload, timeout=self.timeout_s)
            except httpx.TimeoutException:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text="",
                    model_id=self.model,
                    fallback_reason="TIMEOUT",
                    latency_ms=_elapsed_ms(),
                )
            except httpx.HTTPError:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text="",
                    model_id=self.model,
                    fallback_reason="OLLAMA_UNAVAILABLE",
                    latency_ms=_elapsed_ms(),
                )

            if resp.status_code != 200:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text=resp.text[:500],
                    model_id=self.model,
                    fallback_reason=f"OLLAMA_HTTP_{resp.status_code}",
                    latency_ms=_elapsed_ms(),
                )

            try:
                envelope = resp.json()
            except ValueError:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text=resp.text[:500],
                    model_id=self.model,
                    fallback_reason="JSON_PARSE_ERROR",
                    latency_ms=_elapsed_ms(),
                )

            if not isinstance(envelope, dict) or not isinstance(envelope.get("response"), str):
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text=str(envelope)[:500],
                    model_id=self.model,
                    fallback_reason="JSON_PARSE_ERROR",
                    latency_ms=_elapsed_ms(),
                )

            raw_text = envelope["response"]
            try:
                parsed_json = json.loads(raw_text)
            except json.JSONDecodeError:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text=raw_text,
                    model_id=self.model,
                    fallback_reason="JSON_PARSE_ERROR",
                    latency_ms=_elapsed_ms(),
                )

            try:
                validated = response_model.model_validate(parsed_json)
            except ValidationError:
                return OllamaCallResult(
                    ok=False,
                    parsed=None,
                    raw_text=raw_text,
                    model_id=self.model,
                    fallback_reason="SCHEMA_VALIDATION_ERROR",
                    latency_ms=_elapsed_ms(),
                )

            return OllamaCallResult(
                ok=True,
                parsed=validated,
                raw_text=raw_text,
                model_id=self.model,
                fallback_reason=None,
                latency_ms=_elapsed_ms(),
            )
