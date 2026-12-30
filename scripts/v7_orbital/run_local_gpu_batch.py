"""Optional local WSL2 RTX 4060 GPU batch enrichment for Neton v7.

Acquires exclusive `/tmp/neton_gpu.lock` so local quantized LLMs never contend
with PyTorch/training jobs. Runs `qwen3.5:9b-q4_K_M` with:
  - `keep_alive=0`
  - `think=False`
  - `num_ctx=4096`
  - ZERO tool calling
  - strict verbatim substring quote grounding (`grounding_rejection_rate` logged)

Degrades cleanly to deterministic templates when Ollama is unreachable or GPU busy.
"""

from __future__ import annotations

import argparse
import fcntl
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from pipeline.v7_orbital.dossier_engine import (
    verify_quote_grounded,
    wrap_untrusted_evidence,
)

LOCK_PATH = Path("/tmp/neton_gpu.lock")
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
DEFAULT_MODEL = "qwen3.5:9b-q4_K_M"


def _call_ollama(
    prompt: str,
    *,
    model: str = DEFAULT_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
) -> dict[str, Any] | None:
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "keep_alive": 0,
        "format": "json",
        "options": {"num_ctx": 4096, "temperature": 0.1},
    }
    try:
        resp = httpx.post(ollama_url, json=payload, timeout=120.0)
        if resp.status_code != 200:
            return None
        body = resp.json()
        raw_text = str(body.get("response", "")).strip()
        if not raw_text:
            return None
        parsed: dict[str, Any] = json.loads(raw_text)
        return parsed
    except Exception:
        return None


def enrich_surprise_dossiers(
    surprise_path: Path,
    *,
    use_ollama: bool = False,
    model: str = DEFAULT_MODEL,
    max_events: int = 12,
) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(surprise_path.read_text(encoding="utf-8"))
    events: list[dict[str, Any]] = data.get("events", [])
    if not use_ollama:
        print("[gpu_batch] --use-ollama not set; keeping deterministic dossiers.")
        return {"enriched": 0, "rejected_quotes": 0, "mode": "DETERMINISTIC_SKIPPED"}

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    enriched = 0
    total_quotes = 0
    rejected_quotes = 0

    with LOCK_PATH.open("w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[gpu_batch] GPU lock busy (/tmp/neton_gpu.lock); aborting cleanly.")
            return {"enriched": 0, "rejected_quotes": 0, "mode": "LOCK_BUSY"}
        try:
            for ev in events[:max_events]:
                ev_citations: list[dict[str, Any]] = ev.get("evidence", [])
                if not ev_citations:
                    continue
                corpus = "\n".join(str(c.get("verbatim_quote", "")) for c in ev_citations)
                wrapped = wrap_untrusted_evidence(corpus)
                prompt = (
                    "You are an intelligence analyst summarizing orbital surprise data. "
                    "Return strict JSON with keys: summary (string), key_findings (list[str]), "
                    "cited_quotes (list[str]). Every cited_quote MUST be an exact verbatim "
                    "substring copied from the evidence block below. No tools, no advice.\n\n"
                    f"ROI: {ev.get('roi_id')} | max_abs_surprise: {ev.get('max_abs_surprise')}\n"
                    f"{wrapped}\n"
                )
                result = _call_ollama(prompt, model=model)
                if not result:
                    continue
                raw_quotes = result.get("cited_quotes", [])
                if not isinstance(raw_quotes, list):
                    continue
                verified_quotes: list[str] = []
                for q in raw_quotes:
                    total_quotes += 1
                    q_str = str(q)
                    if verify_quote_grounded(q_str, corpus):
                        verified_quotes.append(q_str)
                    else:
                        rejected_quotes += 1
                if verified_quotes:
                    dossier = ev.get("dossier", {})
                    dossier["badge"] = "LLM_VERIFIED"
                    dossier["model_name"] = model
                    dossier["summary"] = str(result.get("summary", dossier.get("summary", "")))
                    if isinstance(result.get("key_findings"), list):
                        dossier["key_findings"] = [str(x) for x in result["key_findings"][:6]]
                    rej_rate = rejected_quotes / max(1, total_quotes)
                    dossier["grounding_rejection_rate"] = round(rej_rate, 4)
                    dossier["generated_at_utc"] = datetime.now(UTC).isoformat()
                    ev["dossier"] = dossier
                    enriched += 1
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    rej_final = round(rejected_quotes / max(1, total_quotes), 4) if total_quotes else 0.0
    data["grounding_rejection_rate"] = rej_final
    surprise_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {
        "enriched": enriched,
        "total_quotes": total_quotes,
        "rejected_quotes": rejected_quotes,
        "grounding_rejection_rate": rej_final,
        "mode": "OLLAMA_ENRICHED" if enriched > 0 else "NO_UPDATES",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Optional local GPU dossier enrichment.")
    parser.add_argument(
        "--surprise-path",
        type=Path,
        default=Path("web_v7/public/data_snapshot/surprise_events.json"),
    )
    parser.add_argument("--use-ollama", action="store_true")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument("--max-events", type=int, default=12)
    args = parser.parse_args()
    out = enrich_surprise_dossiers(
        args.surprise_path,
        use_ollama=args.use_ollama,
        model=args.model,
        max_events=args.max_events,
    )
    print(json.dumps(out))


if __name__ == "__main__":
    main()
