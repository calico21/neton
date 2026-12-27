"""Safe ZIP extraction helper defending against zip bombs, path traversal, and symlinks."""

from __future__ import annotations

import io
import stat
import zipfile
from pathlib import PurePosixPath

DEFAULT_MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB cap
_CHUNK_SIZE = 65536


class ZipSafetyError(ValueError):
    """Raised when a ZIP archive violates safety, size, path, or integrity invariants."""


def _is_unsafe_member_path(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    if name.startswith(("/", "\\")):
        return True
    if "\\" in name:
        return True
    path = PurePosixPath(name)
    if path.is_absolute():
        return True
    return ".." in path.parts


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def safe_extract_single_zip_member(
    raw_bytes: bytes,
    *,
    expected_suffix: str | None = None,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_members: int = 1,
) -> tuple[str, bytes]:
    """Safely extract exactly one regular member from an in-memory ZIP archive."""
    if max_uncompressed_bytes <= 0:
        raise ValueError("max_uncompressed_bytes must be > 0")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
        raise ZipSafetyError(f"Invalid or corrupt ZIP archive: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ZipSafetyError("ZIP archive contains zero members")
        if len(infos) > max_members:
            raise ZipSafetyError(
                f"ZIP archive has {len(infos)} members (exceeds max_members={max_members})"
            )

        info = infos[0]
        if info.is_dir():
            raise ZipSafetyError(f"ZIP member is a directory: {info.filename!r}")
        if _is_unsafe_member_path(info.filename):
            raise ZipSafetyError(f"Unsafe ZIP member path rejected: {info.filename!r}")
        if _is_symlink(info):
            raise ZipSafetyError(f"ZIP symlink member rejected: {info.filename!r}")
        if expected_suffix and not info.filename.lower().endswith(expected_suffix.lower()):
            raise ZipSafetyError(
                f"Unexpected ZIP member {info.filename!r} (expected suffix {expected_suffix!r})"
            )
        if info.file_size > max_uncompressed_bytes:
            raise ZipSafetyError(
                f"ZIP member {info.filename!r} declared size {info.file_size} "
                f"exceeds cap {max_uncompressed_bytes}"
            )

        chunks: list[bytes] = []
        total = 0
        try:
            with zf.open(info, mode="r") as member:
                while True:
                    chunk = member.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_uncompressed_bytes:
                        raise ZipSafetyError(
                            f"ZIP member {info.filename!r} decompressed past "
                            f"cap {max_uncompressed_bytes} (zip-bomb protection)"
                        )
                    chunks.append(chunk)
        except ZipSafetyError:
            raise
        except Exception as exc:
            raise ZipSafetyError(
                f"Failed decompressing ZIP member {info.filename!r}: {exc}"
            ) from exc

        return info.filename, b"".join(chunks)
