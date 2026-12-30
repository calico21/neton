"""Exclusive GPU mutex for safe single-workstation execution on RTX 4060 (8 GB VRAM).

Prevents concurrent local quantized LLM runs and PyTorch/ONNX vision/embedding
batches. Optionally calls local Ollama with `keep_alive=0` to evict resident
models before claiming the GPU lock.
"""

from __future__ import annotations

import fcntl
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

DEFAULT_LOCK_PATH = Path("/tmp/neton_gpu.lock")


@dataclass(frozen=True)
class GpuSnapshot:
    available: bool
    name: str
    total_mib: int
    free_mib: int
    note: str = ""


def query_gpu_status() -> GpuSnapshot:
    """Query `nvidia-smi` without requiring PyTorch."""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return GpuSnapshot(False, "none", 0, 0, "nvidia-smi returned no GPU")
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return GpuSnapshot(
            available=True,
            name=parts[0],
            total_mib=int(float(parts[1])),
            free_mib=int(float(parts[2])),
            note="OK",
        )
    except Exception as exc:
        return GpuSnapshot(False, "none", 0, 0, f"nvidia-smi unavailable: {type(exc).__name__}")


def unload_ollama_models(base_url: str = "http://127.0.0.1:11434") -> list[str]:
    """Best-effort unload of resident Ollama models (`keep_alive=0`) to free VRAM."""
    unloaded: list[str] = []
    try:
        with httpx.Client(timeout=3.0) as client:
            ps = client.get(f"{base_url}/api/ps")
            if ps.status_code != 200:
                return unloaded
            models = ps.json().get("models") or []
            for m in models:
                mname = str(m.get("name") or "").strip()
                if not mname:
                    continue
                client.post(
                    f"{base_url}/api/generate",
                    json={"model": mname, "prompt": "", "keep_alive": 0, "stream": False},
                )
                unloaded.append(mname)
    except Exception:
        # Ollama not running locally — safe no-op
        pass
    return unloaded


@contextmanager
def acquire_gpu_mutex(
    *,
    min_free_mib: int = 2048,
    lock_path: Path = DEFAULT_LOCK_PATH,
    evict_ollama: bool = True,
    non_blocking: bool = False,
) -> Iterator[GpuSnapshot]:
    """Acquire exclusive file lock and verify free VRAM before GPU inference."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
    try:
        fcntl.flock(fh.fileno(), flags)
        if evict_ollama:
            unload_ollama_models()
        snap = query_gpu_status()
        if not snap.available:
            raise RuntimeError(f"GPU unavailable: {snap.note}")
        if snap.free_mib < min_free_mib:
            raise RuntimeError(
                f"Insufficient free VRAM on {snap.name}: "
                f"{snap.free_mib} MiB < {min_free_mib} MiB required"
            )
        yield snap
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
