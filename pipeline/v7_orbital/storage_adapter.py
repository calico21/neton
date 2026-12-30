"""Unified storage adapter for Neton v7 bundles.

Supports:
  1. `local_snapshot`: writes atomically to `web_v7/public/data_snapshot/`
     (or any configured directory) for local dev, CI dry-runs, and Playwright.
  2. `cloudflare_r2`: S3-compatible upload via boto3 when `R2_ENDPOINT`,
     `R2_BUCKET`, `R2_ACCESS_KEY_ID`, and `R2_SECRET_ACCESS_KEY` are configured.

Never prints credential values. Always computes SHA-256 checksums and swaps
`manifest.json` LAST for atomic visibility.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class StorageAdapter(Protocol):
    @property
    def backend_name(self) -> str:
        """Name of active storage backend."""

    def put_bytes(self, rel_path: str, data: bytes, content_type: str | None = None) -> str:
        """Write bytes and return SHA-256 hex digest."""

    def exists(self, rel_path: str) -> bool:
        """Return True if object exists."""

    def get_bytes(self, rel_path: str) -> bytes:
        """Read bytes for rel_path."""


@dataclass(frozen=True)
class LocalSnapshotAdapter:
    root_dir: Path
    backend_name: str = "local_snapshot"

    def _safe_path(self, rel_path: str) -> Path:
        clean = rel_path.lstrip("/")
        if ".." in Path(clean).parts:
            raise ValueError(f"Path traversal blocked: {rel_path!r}")
        target = (self.root_dir / clean).resolve()
        root_resolved = self.root_dir.resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise ValueError(f"Path escapes storage root: {rel_path!r}")
        return target

    def put_bytes(self, rel_path: str, data: bytes, content_type: str | None = None) -> str:
        del content_type
        target = self._safe_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write via temp file in same directory + os.replace
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return sha256_bytes(data)

    def exists(self, rel_path: str) -> bool:
        return self._safe_path(rel_path).exists()

    def get_bytes(self, rel_path: str) -> bytes:
        return self._safe_path(rel_path).read_bytes()


class CloudflareR2Adapter:
    _backend_name: Final[str] = "cloudflare_r2"

    @property
    def backend_name(self) -> str:
        return self._backend_name

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        prefix: str = "",
    ) -> None:
        import boto3
        from botocore.config import Config

        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="auto",
            config=Config(retries={"max_attempts": 3, "mode": "standard"}),
        )

    def _key(self, rel_path: str) -> str:
        clean = rel_path.lstrip("/")
        if ".." in Path(clean).parts:
            raise ValueError(f"Path traversal blocked: {rel_path!r}")
        return f"{self._prefix}/{clean}" if self._prefix else clean

    def put_bytes(self, rel_path: str, data: bytes, content_type: str | None = None) -> str:
        digest = sha256_bytes(data)
        ctype = (
            content_type
            or mimetypes.guess_type(rel_path)[0]
            or "application/octet-stream"
        )
        cache_control = (
            "public, max-age=60, stale-while-revalidate=300"
            if rel_path.endswith("manifest.json")
            else "public, max-age=3600, stale-while-revalidate=86400"
        )
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._key(rel_path),
            Body=data,
            ContentType=ctype,
            CacheControl=cache_control,
            Metadata={"sha256": digest},
        )
        return digest

    def exists(self, rel_path: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=self._key(rel_path))
            return True
        except Exception:
            return False

    def get_bytes(self, rel_path: str) -> bytes:
        resp = self._client.get_object(Bucket=self._bucket, Key=self._key(rel_path))
        body: bytes = resp["Body"].read()
        return body


def r2_credentials_present() -> bool:
    return all(
        bool(os.environ.get(k, "").strip())
        for k in ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
    )


def build_storage_adapter(
    local_root: Path,
    *,
    prefer_r2: bool = False,
    prefix: str = "",
) -> StorageAdapter:
    """Return Cloudflare R2 adapter when requested & configured, else local snapshot."""
    if prefer_r2 and r2_credentials_present():
        return CloudflareR2Adapter(
            endpoint_url=os.environ["R2_ENDPOINT"].strip(),
            bucket=os.environ["R2_BUCKET"].strip(),
            access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
            secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
            prefix=prefix,
        )
    return LocalSnapshotAdapter(root_dir=local_root)
