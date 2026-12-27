"""Immutable SHA-256 + Zstd content-addressed Bronze lake writer/reader.

Layout under <root>:
    <sha[:2]>/<sha[2:4]>/<sha>.zst        # Zstd-compressed verbatim raw payload
    <sha[:2]>/<sha[2:4]>/<sha>.meta.json  # Immutable metadata sidecar (UTC fetched_at)

Guarantees:
- Identical raw bytes deduplicate to the same artifact_id without overwriting the
  original blob or its initial UTC fetched_at metadata.
- Every read verifies both compressed-file SHA-256 and decompressed SHA-256.
- Writes use fsync + hard-link/exclusive creation to avoid partial files and races.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import zstandard as zstd

from contracts.core import ArtifactKnowledgeMode, ArtifactRef

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class BronzeIntegrityError(RuntimeError):
    """Raised when a stored Bronze artifact fails hash, format, or sidecar checks."""


class BronzeNotFoundError(FileNotFoundError):
    """Raised when a requested artifact_id does not exist in the Bronze store."""


@dataclass(frozen=True, slots=True)
class BronzeWriteResult:
    """Outcome of writing a payload to the Bronze lake."""

    artifact: ArtifactRef
    deduplicated: bool


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_sha256(artifact_id: str) -> str:
    if not _SHA256_RE.match(artifact_id):
        raise ValueError(f"Invalid SHA-256 artifact_id: {artifact_id!r}")
    return artifact_id


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware (UTC required)")
    return dt.astimezone(UTC)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BronzeStore:
    """Content-addressed immutable Bronze payload store."""

    def __init__(self, root: Path, *, compression_level: int = 3) -> None:
        if not (1 <= compression_level <= 22):
            raise ValueError(f"Zstd compression_level must be in 1..22, got {compression_level}")
        self.root = root.resolve()
        self.compression_level = compression_level
        self.root.mkdir(parents=True, exist_ok=True)

    def _rel_stem(self, artifact_id: str) -> Path:
        _validate_sha256(artifact_id)
        return Path(artifact_id[:2]) / artifact_id[2:4] / artifact_id

    def _blob_path(self, artifact_id: str) -> Path:
        return self.root / f"{self._rel_stem(artifact_id)}.zst"

    def _meta_path(self, artifact_id: str) -> Path:
        return self.root / f"{self._rel_stem(artifact_id)}.meta.json"

    def _write_immutable_bytes(self, target: Path, data: bytes) -> bool:
        """Atomically persist bytes without ever overwriting an existing target.

        Returns True if this call created the target, False if it already existed.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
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

    def write(
        self,
        raw_bytes: bytes,
        *,
        source_id: str,
        uri: str,
        content_type: str,
        fetched_at: datetime,
        fetch_headers: dict[str, str] | None = None,
        knowledge_mode: ArtifactKnowledgeMode = "live",
    ) -> BronzeWriteResult:
        """Store raw payload bytes immutably; deduplicate identical content."""
        fetched_utc = _ensure_utc(fetched_at)
        artifact_id = _sha256_hex(raw_bytes)
        blob_path = self._blob_path(artifact_id)
        meta_path = self._meta_path(artifact_id)
        relpath = f"{self._rel_stem(artifact_id)}.zst"

        # Fast-path dedup check: verify integrity before claiming deduplicated.
        if blob_path.exists() and meta_path.exists():
            existing_ref = self._read_meta(artifact_id)
            _ = self._read_and_verify_blob(artifact_id, existing_ref)
            return BronzeWriteResult(artifact=existing_ref, deduplicated=True)

        compressor = zstd.ZstdCompressor(level=self.compression_level)
        compressed = compressor.compress(raw_bytes)
        stored_sha256 = _sha256_hex(compressed)

        artifact_ref = ArtifactRef(
            artifact_id=artifact_id,
            source_id=source_id,
            uri=uri,
            storage_relpath=relpath,
            compression="zstd",
            content_type=content_type,
            raw_size_bytes=len(raw_bytes),
            stored_size_bytes=len(compressed),
            stored_sha256=stored_sha256,
            fetch_headers={str(k).lower(): str(v) for k, v in (fetch_headers or {}).items()},
            fetched_at=fetched_utc,
            knowledge_mode=knowledge_mode,
        )
        meta_bytes = json.dumps(
            artifact_ref.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

        # Write blob first so a sidecar never points to a missing blob.
        blob_created = self._write_immutable_bytes(blob_path, compressed)
        meta_created = self._write_immutable_bytes(meta_path, meta_bytes)

        if not blob_created and not meta_created:
            existing_ref = self._read_meta(artifact_id)
            _ = self._read_and_verify_blob(artifact_id, existing_ref)
            return BronzeWriteResult(artifact=existing_ref, deduplicated=True)

        if not blob_created and meta_created:
            # Sidecar was missing while blob existed — verify recovered blob integrity.
            _ = self._read_and_verify_blob(artifact_id, artifact_ref)
            return BronzeWriteResult(artifact=artifact_ref, deduplicated=True)

        return BronzeWriteResult(artifact=artifact_ref, deduplicated=False)

    def _read_meta(self, artifact_id: str) -> ArtifactRef:
        meta_path = self._meta_path(artifact_id)
        if not meta_path.exists():
            raise BronzeNotFoundError(f"Bronze sidecar missing for {artifact_id}")
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            ref = ArtifactRef.model_validate(data)
        except Exception as exc:
            raise BronzeIntegrityError(
                f"Malformed Bronze sidecar for {artifact_id}: {exc}"
            ) from exc
        if ref.artifact_id != artifact_id:
            raise BronzeIntegrityError(
                f"Sidecar artifact_id mismatch: expected {artifact_id}, got {ref.artifact_id}"
            )
        return ref

    def _read_and_verify_blob(self, artifact_id: str, ref: ArtifactRef) -> bytes:
        blob_path = self._blob_path(artifact_id)
        if not blob_path.exists():
            raise BronzeNotFoundError(f"Bronze blob missing for {artifact_id}")
        compressed = blob_path.read_bytes()
        if len(compressed) != ref.stored_size_bytes:
            raise BronzeIntegrityError(
                f"Compressed size mismatch for {artifact_id}: "
                f"expected {ref.stored_size_bytes}, got {len(compressed)}"
            )
        actual_stored_sha = _sha256_hex(compressed)
        if actual_stored_sha != ref.stored_sha256:
            raise BronzeIntegrityError(
                f"Compressed SHA-256 mismatch for {artifact_id}: "
                f"expected {ref.stored_sha256}, got {actual_stored_sha}"
            )
        if ref.compression == "zstd":
            decompressor = zstd.ZstdDecompressor()
            try:
                raw = decompressor.decompress(compressed, max_output_size=ref.raw_size_bytes)
            except zstd.ZstdError as exc:
                raise BronzeIntegrityError(
                    f"Zstd decompression failed for {artifact_id}: {exc}"
                ) from exc
        elif ref.compression == "none":
            raw = compressed
        else:
            raise BronzeIntegrityError(f"Unsupported compression {ref.compression!r}")

        if len(raw) != ref.raw_size_bytes:
            raise BronzeIntegrityError(
                f"Raw size mismatch for {artifact_id}: "
                f"expected {ref.raw_size_bytes}, got {len(raw)}"
            )
        actual_raw_sha = _sha256_hex(raw)
        if actual_raw_sha != artifact_id:
            raise BronzeIntegrityError(
                f"Decompressed SHA-256 mismatch: expected {artifact_id}, got {actual_raw_sha}"
            )
        return raw

    def read(self, artifact_id: str) -> tuple[bytes, ArtifactRef]:
        """Read and cryptographically verify both compressed and uncompressed payload bytes."""
        _validate_sha256(artifact_id)
        ref = self._read_meta(artifact_id)
        raw = self._read_and_verify_blob(artifact_id, ref)
        return raw, ref
