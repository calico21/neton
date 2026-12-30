"""Atomically upload a compiled Neton v7 bundle to Cloudflare R2.

When R2 credentials are absent, logs a clean dry-run summary instead of crashing
so CI and local verification remain green before R2 provisioning.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pipeline.v7_orbital.publish_bundle import verify_bundle_local
from pipeline.v7_orbital.storage_adapter import (
    CloudflareR2Adapter,
    r2_credentials_present,
)


def upload_bundle(bundle_dir: Path, *, prefix: str = "") -> dict[str, object]:
    check = verify_bundle_local(bundle_dir)
    if not check["ok"]:
        raise RuntimeError(f"Bundle integrity check failed before upload: {check}")

    manifest_path = bundle_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifacts: dict[str, dict[str, object]] = manifest.get("artifacts", {})

    if not r2_credentials_present():
        print(
            "[upload_r2] DRY_RUN: R2_ENDPOINT/R2_BUCKET/R2_ACCESS_KEY_ID/"
            "R2_SECRET_ACCESS_KEY not all set. Verified local bundle OK; skipping upload."
        )
        return {
            "mode": "DRY_RUN",
            "verified_files": len(artifacts),
            "bundle_id": manifest.get("bundle_id"),
        }

    import os

    adapter = CloudflareR2Adapter(
        endpoint_url=os.environ["R2_ENDPOINT"].strip(),
        bucket=os.environ["R2_BUCKET"].strip(),
        access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        prefix=prefix,
    )

    uploaded = 0
    for rel_path in sorted(artifacts.keys()):
        if rel_path == "manifest.json":
            continue
        file_path = bundle_dir / rel_path
        if not file_path.exists():
            continue
        adapter.put_bytes(rel_path, file_path.read_bytes())
        uploaded += 1

    # Swap manifest.json LAST for atomic visibility
    adapter.put_bytes("manifest.json", manifest_path.read_bytes(), content_type="application/json")
    uploaded += 1
    print(f"[upload_r2] Uploaded {uploaded} objects atomically (manifest.json last).")
    return {
        "mode": "UPLOADED",
        "uploaded_files": uploaded,
        "bundle_id": manifest.get("bundle_id"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload Neton v7 bundle to Cloudflare R2.")
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--prefix", type=str, default="")
    args = parser.parse_args()
    result = upload_bundle(args.bundle_dir, prefix=args.prefix)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
