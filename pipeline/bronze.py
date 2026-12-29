"""Content-addressed SHA-256 + Zstd Bronze lake store for Neton v4.

Layout:
    <root>/<sha[:2]>/<sha[2:4]>/<sha>.zst
    <root>/<sha[:2]>/<sha[2:4]>/<sha>.meta.json

Guarantees:
- Atomic immutable creation (tempfile + fsync + chmod 0o444 + hard-link).
- Identical payloads deduplicate cleanly without mutating original fetched_at.
- Every read cryptographically verifies SHA-256 on decompressed bytes.
- Quote verification normalizes Unicode NFC + whitespace and enforces exact
  substring membership with deterministic byte-offset span_hash.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import zstandard as zstd

from pipeline.contracts_v4 import BackfillMode, BronzeArtifactRef, require_utc

DEFAULT_BRONZE_V4_ROOT = Path("data/bronze/sha256")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WS_RE = re.compile(r"\s+")
_URL_KEY_RE = re.compile(r"(api_key|map_key|token|secret|password|key)=([^&\s]+)", re.IGNORECASE)


class BronzeV4IntegrityError(RuntimeError):
    """Raised when stored Bronze bytes or sidecars fail cryptographic verification."""


class BronzeV4NotFoundError(FileNotFoundError):
    """Raised when an artifact_id is absent from the v4 Bronze store."""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_sha256(artifact_id: str) -> str:
    low = artifact_id.strip().lower()
    if not _SHA256_RE.match(low):
        raise ValueError(f"Invalid SHA-256 artifact_id: {artifact_id!r}")
    return low


def sanitize_uri(uri: str) -> str:
    """Redact sensitive query parameters before persisting URIs in Bronze metadata."""
    return _URL_KEY_RE.sub(r"\1=[REDACTED]", uri)


def normalize_quote_text(text: str) -> str:
    """Unicode NFC + whitespace collapse for deterministic substring quote checks."""
    nfc = unicodedata.normalize("NFC", text)
    return _WS_RE.sub(" ", nfc).strip()


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BronzeV4Store:
    """Immutable SHA-256 Zstd Bronze store for Neton v4 provenance & quote checks."""

    def __init__(
        self,
        root: Path = DEFAULT_BRONZE_V4_ROOT,
        *,
        compression_level: int = 3,
    ) -> None:
        if not (1 <= compression_level <= 22):
            raise ValueError(f"compression_level must be 1..22, got {compression_level}")
        self.root = root.resolve()
        self.compression_level = compression_level
        self.root.mkdir(parents=True, exist_ok=True)

    def _stem(self, artifact_id: str) -> Path:
        sha = _validate_sha256(artifact_id)
        return Path(sha[:2]) / sha[2:4] / sha

    def blob_path(self, artifact_id: str) -> Path:
        return self.root / f"{self._stem(artifact_id)}.zst"

    def meta_path(self, artifact_id: str) -> Path:
        return self.root / f"{self._stem(artifact_id)}.meta.json"

    def _write_once(self, target: Path, data: bytes) -> bool:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-v4-", dir=target.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o444)
            try:
                os.link(tmp_path, target)
                created = True
            except FileExistsError:
                created = False
        finally:
            tmp_path.unlink(missing_ok=True)
        if created:
            _fsync_dir(target.parent)
        return created

    def put_bytes(
        self,
        raw_bytes: bytes,
        *,
        source_id: str,
        uri: str,
        content_type: str = "application/octet-stream",
        fetched_at_utc: datetime | None = None,
        headers_json: dict[str, str] | None = None,
        backfill_mode: BackfillMode = BackfillMode.LIVE,
    ) -> tuple[BronzeArtifactRef, bool]:
        """Store raw payload bytes atomically. Returns ``(ref, deduplicated)``."""
        eff_dt = require_utc(
            fetched_at_utc or datetime.now(UTC), field_name="fetched_at_utc"
        )
        assert eff_dt is not None
        artifact_id = _sha256_hex(raw_bytes)
        bpath = self.blob_path(artifact_id)
        mpath = self.meta_path(artifact_id)

        if bpath.exists() and mpath.exists():
            existing = self._read_meta(artifact_id)
            _ = self._read_and_verify(artifact_id)
            return existing, True

        compressed = zstd.ZstdCompressor(level=self.compression_level).compress(raw_bytes)
        safe_headers = {
            str(k).lower(): str(v)
            for k, v in (headers_json or {}).items()
            if str(k).lower() not in ("authorization", "cookie", "set-cookie", "x-api-key")
        }
        ref = BronzeArtifactRef(
            artifact_id=artifact_id,
            source_id=source_id,
            uri=sanitize_uri(uri),
            fetched_at_utc=eff_dt,
            content_type=content_type,
            zstd_path=str(bpath),
            byte_len=len(raw_bytes),
            headers_json=safe_headers,
            backfill_mode=backfill_mode,
        )
        meta_bytes = json.dumps(
            ref.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

        blob_created = self._write_once(bpath, compressed)
        meta_created = self._write_once(mpath, meta_bytes)
        if not blob_created and not meta_created:
            existing = self._read_meta(artifact_id)
            _ = self._read_and_verify(artifact_id)
            return existing, True
        _ = self._read_and_verify(artifact_id)
        return ref, not blob_created

    def _read_meta(self, artifact_id: str) -> BronzeArtifactRef:
        mpath = self.meta_path(artifact_id)
        if not mpath.exists():
            raise BronzeV4NotFoundError(f"Bronze v4 sidecar missing for {artifact_id}")
        try:
            ref = BronzeArtifactRef.model_validate_json(mpath.read_text(encoding="utf-8"))
        except Exception as exc:
            raise BronzeV4IntegrityError(f"Malformed sidecar for {artifact_id}: {exc}") from exc
        if ref.artifact_id != artifact_id:
            raise BronzeV4IntegrityError(
                f"Sidecar SHA mismatch: expected={artifact_id} actual={ref.artifact_id}"
            )
        return ref

    def _read_and_verify(self, artifact_id: str) -> bytes:
        bpath = self.blob_path(artifact_id)
        if not bpath.exists():
            raise BronzeV4NotFoundError(f"Bronze v4 blob missing for {artifact_id}")
        compressed = bpath.read_bytes()
        try:
            raw = zstd.ZstdDecompressor().decompress(compressed)
        except zstd.ZstdError as exc:
            raise BronzeV4IntegrityError(f"Zstd decode failed for {artifact_id}: {exc}") from exc
        actual_sha = _sha256_hex(raw)
        if actual_sha != artifact_id:
            raise BronzeV4IntegrityError(
                f"Decompressed SHA mismatch: expected={artifact_id} actual={actual_sha}"
            )
        return raw

    def get_bytes(self, artifact_id: str) -> tuple[bytes, BronzeArtifactRef]:
        """Read and cryptographically verify raw bytes + sidecar metadata."""
        sha = _validate_sha256(artifact_id)
        ref = self._read_meta(sha)
        raw = self._read_and_verify(sha)
        return raw, ref

    def get_text(
        self, artifact_id: str, *, encoding: str = "utf-8"
    ) -> tuple[str, BronzeArtifactRef]:
        """Read and verify raw artifact decoded as text."""
        raw, ref = self.get_bytes(artifact_id)
        return raw.decode(encoding, errors="replace"), ref

    def verify_quote_span(
        self,
        artifact_id: str,
        verbatim_quote: str,
        *,
        min_chars: int = 8,
    ) -> tuple[bool, dict[str, Any]]:
        """Verify that ``verbatim_quote`` is an exact normalized substring of artifact text.

        Returns ``(verified, span_meta)`` containing deterministic ``span_hash`` and offsets.
        Hard-rejects quotes shorter than ``min_chars`` or any altered token.
        """
        q_raw = verbatim_quote.strip()
        if len(q_raw) < min_chars:
            return False, {"reason": "QUOTE_TOO_SHORT", "min_chars": min_chars}
        try:
            source_text, _ = self.get_text(artifact_id)
        except (BronzeV4NotFoundError, BronzeV4IntegrityError, ValueError) as exc:
            return False, {"reason": f"ARTIFACT_UNAVAILABLE:{type(exc).__name__}"}

        if not source_text:
            return False, {"reason": "EMPTY_ARTIFACT"}

        # First attempt exact Unicode NFC match to preserve exact byte offsets
        src_nfc = unicodedata.normalize("NFC", source_text)
        q_nfc = unicodedata.normalize("NFC", q_raw)
        idx = src_nfc.find(q_nfc)
        mode = "exact"
        if idx >= 0:
            byte_start = len(src_nfc[:idx].encode("utf-8"))
            byte_end = byte_start + len(q_nfc.encode("utf-8"))
            span_hash = _sha256_hex(
                f"{artifact_id}|{byte_start}|{byte_end}|{q_nfc}".encode()
            )
            return True, {
                "mode": mode,
                "char_start": idx,
                "char_end": idx + len(q_nfc),
                "byte_start": byte_start,
                "byte_end": byte_end,
                "span_hash": span_hash,
            }

        # Fallback: whitespace-normalized exact case-sensitive substring check
        src_norm = normalize_quote_text(source_text)
        q_norm = normalize_quote_text(q_raw)
        n_idx = src_norm.find(q_norm)
        if n_idx >= 0:
            byte_start = len(src_norm[:n_idx].encode("utf-8"))
            byte_end = byte_start + len(q_norm.encode("utf-8"))
            span_hash = _sha256_hex(
                f"{artifact_id}|norm|{byte_start}|{byte_end}|{q_norm}".encode()
            )
            return True, {
                "mode": "normalized_ws",
                "char_start": n_idx,
                "char_end": n_idx + len(q_norm),
                "byte_start": byte_start,
                "byte_end": byte_end,
                "span_hash": span_hash,
            }

        return False, {"reason": "QUOTE_NOT_SUBSTRING"}

    def index_in_db(self, conn: psycopg.Connection[Any], ref: BronzeArtifactRef) -> None:
        """Persist immutable artifact index row into PostgreSQL ``v4_bronze_artifacts``."""
        conn.execute(
            """
            INSERT INTO v4_bronze_artifacts (
                artifact_id, source_id, uri, fetched_at_utc, content_type,
                zstd_path, byte_len, headers_json, backfill_mode
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
            )
            ON CONFLICT (artifact_id) DO NOTHING
            """,
            (
                ref.artifact_id,
                ref.source_id,
                ref.uri,
                ref.fetched_at_utc,
                ref.content_type,
                ref.zstd_path,
                ref.byte_len,
                json.dumps(ref.headers_json, sort_keys=True),
                ref.backfill_mode.value,
            ),
        )
