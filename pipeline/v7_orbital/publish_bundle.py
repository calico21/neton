"""Atomic bundle publisher & strict SHA-256 verifier for Neton v7.

Validates JSON payloads with Pydantic v2, writes every artifact via
`StorageAdapter`, computes SHA-256 + byte size for every file, and swaps
`manifest.json` LAST so readers never observe a half-written bundle.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

from pipeline.v7_orbital.contracts import (
    ArtifactEntry,
    BundleManifest,
    ChipManifestPayload,
    GraphCausalPayload,
    LiveLayersPayload,
    MarketShadowPayload,
    PassesPayload,
    RoiDetectionsPayload,
    RoisPayload,
    SensorHealthPayload,
    SurpriseEventsPayload,
    TlesPayload,
)
from pipeline.v7_orbital.storage_adapter import StorageAdapter, sha256_file
from pipeline.v7_orbital.vision.schemas import VisionSummaryPayload

_SCHEMA_BY_BASENAME: dict[str, type[BaseModel]] = {
    "rois.json": RoisPayload,
    "tles.json": TlesPayload,
    "passes.json": PassesPayload,
    "chip_manifest.json": ChipManifestPayload,
    "surprise_events.json": SurpriseEventsPayload,
    "graph_causal.json": GraphCausalPayload,
    "live_layers.json": LiveLayersPayload,
    "sensor_health.json": SensorHealthPayload,
    "market_shadow.json": MarketShadowPayload,
    "vision_summary.json": VisionSummaryPayload,
}


def _validate_and_encode(rel_path: str, payload: BaseModel | bytes | str) -> bytes:
    name = Path(rel_path).name
    schema_cls = _SCHEMA_BY_BASENAME.get(name)
    if schema_cls is None and name.startswith("detections_") and name.endswith(".json"):
        schema_cls = RoiDetectionsPayload

    if isinstance(payload, BaseModel):
        if schema_cls is not None and not isinstance(payload, schema_cls):
            raise TypeError(
                f"Artifact {rel_path!r} expected {schema_cls.__name__}, "
                f"got {type(payload).__name__}"
            )
        return payload.model_dump_json(indent=2).encode("utf-8")

    raw_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
    if schema_cls is not None:
        validated = schema_cls.model_validate_json(raw_bytes)
        return validated.model_dump_json(indent=2).encode("utf-8")
    return raw_bytes


def publish_bundle(
    adapter: StorageAdapter,
    artifacts: Mapping[str, BaseModel | bytes | str],
    *,
    bundle_id: str | None = None,
    freshness_summary: Mapping[str, str] | None = None,
    counts: Mapping[str, int] | None = None,
    generated_at_utc: str | None = None,
) -> BundleManifest:
    """Validate, write all artifacts, and atomically publish `manifest.json` LAST."""
    now_iso = generated_at_utc or datetime.now(UTC).isoformat()
    bid = bundle_id or f"v7-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"

    entries: dict[str, ArtifactEntry] = {}
    for rel_path in sorted(artifacts):
        clean_path = rel_path.lstrip("/")
        if clean_path == "manifest.json":
            raise ValueError("Do not pass manifest.json in artifacts; it is generated last.")
        data = _validate_and_encode(clean_path, artifacts[rel_path])
        digest = adapter.put_bytes(clean_path, data)
        entries[clean_path] = ArtifactEntry(
            path=clean_path,
            sha256=digest,
            bytes=len(data),
            updated_at_utc=now_iso,
        )

    backend: str = adapter.backend_name
    if backend not in ("local_snapshot", "cloudflare_r2"):
        raise ValueError(f"Unsupported storage backend: {backend!r}")

    manifest = BundleManifest(
        bundle_id=bid,
        generated_at_utc=now_iso,
        storage_backend=backend,  # type: ignore[arg-type]
        freshness_summary=dict(freshness_summary or {}),
        counts=dict(counts or {"artifacts": len(entries)}),
        artifacts=entries,
    )
    manifest_bytes = manifest.model_dump_json(indent=2).encode("utf-8")
    # Atomically swap manifest.json LAST.
    adapter.put_bytes("manifest.json", manifest_bytes, content_type="application/json")
    return manifest


def verify_bundle_local(root_dir: Path) -> dict[str, object]:
    """Strictly verify every SHA-256 and byte count listed in `manifest.json`."""
    manifest_path = root_dir / "manifest.json"
    if not manifest_path.exists():
        return {
            "ok": False,
            "error": f"manifest.json not found at {manifest_path}",
            "checked": 0,
            "mismatches": [],
            "missing": ["manifest.json"],
        }

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = BundleManifest.model_validate(raw)

    root_resolved = root_dir.resolve()
    missing: list[str] = []
    mismatches: list[dict[str, object]] = []
    checked = 0

    for key, entry in sorted(manifest.artifacts.items()):
        clean = entry.path.lstrip("/")
        if ".." in Path(clean).parts:
            mismatches.append({"artifact": key, "reason": "path_traversal"})
            continue
        target = (root_dir / clean).resolve()
        if target != root_resolved and root_resolved not in target.parents:
            mismatches.append({"artifact": key, "reason": "path_escape"})
            continue
        if not target.exists():
            missing.append(entry.path)
            continue
        actual_bytes = target.stat().st_size
        actual_sha = sha256_file(target)
        checked += 1
        if actual_bytes != entry.bytes or actual_sha != entry.sha256:
            mismatches.append(
                {
                    "artifact": key,
                    "path": entry.path,
                    "expected_bytes": entry.bytes,
                    "actual_bytes": actual_bytes,
                    "expected_sha256": entry.sha256,
                    "actual_sha256": actual_sha,
                }
            )

    return {
        "ok": len(missing) == 0 and len(mismatches) == 0,
        "bundle_id": manifest.bundle_id,
        "schema_version": manifest.schema_version,
        "checked": checked,
        "total_expected": len(manifest.artifacts),
        "missing": missing,
        "mismatches": mismatches,
    }
