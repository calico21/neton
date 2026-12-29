"""Neuro-symbolic quote-verified LLM layer for Neton v4 — OMNISCIENCE."""

from pipeline.llm.gpu_client import (
    DEFAULT_MODEL,
    DEFAULT_OLLAMA_URL,
    GPU_LOCK_PATH,
    MAX_PROMPT_CHARS,
    UNTRUSTED_END,
    UNTRUSTED_START,
    OllamaCallResult,
    OllamaV4Client,
    acquire_gpu_lock,
    unload_ollama_model,
    wrap_untrusted_text,
)
from pipeline.llm.quote_extractor import (
    ExtractionBatchResult,
    VerifiedClaim,
    extract_verified_claims,
    verify_and_filter_claims,
)
from pipeline.llm.redteam_ach import (
    generate_ach_dossier,
    should_invoke_redteam,
)

__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_OLLAMA_URL",
    "GPU_LOCK_PATH",
    "MAX_PROMPT_CHARS",
    "UNTRUSTED_END",
    "UNTRUSTED_START",
    "ExtractionBatchResult",
    "OllamaCallResult",
    "OllamaV4Client",
    "VerifiedClaim",
    "acquire_gpu_lock",
    "extract_verified_claims",
    "generate_ach_dossier",
    "should_invoke_redteam",
    "unload_ollama_model",
    "verify_and_filter_claims",
    "wrap_untrusted_text",
]
