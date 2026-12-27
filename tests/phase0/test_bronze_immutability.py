"""Phase 0 tests for immutable SHA-256 + Zstd Bronze storage and core contracts."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from contracts.core import (
    EventLink,
    ReplayQuery,
    WorldEvent,
    compute_h3_cells,
    load_aoi_configs,
)
from lake.bronze import BronzeIntegrityError, BronzeNotFoundError, BronzeStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_bronze_roundtrip_and_dedup_preserves_original_fetched_at(tmp_path: Path) -> None:
    store = BronzeStore(tmp_path / "bronze")
    payload = b'{"source":"usgs","mag":4.2,"region":"gibraltar"}\n' * 100
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=15)

    first = store.write(
        payload,
        source_id="usgs_eq",
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query",
        content_type="application/json",
        fetched_at=t0,
        fetch_headers={"ETag": '"abc123"'},
    )
    assert not first.deduplicated
    assert first.artifact.artifact_id == hashlib.sha256(payload).hexdigest()
    assert first.artifact.raw_size_bytes == len(payload)
    assert first.artifact.stored_size_bytes < len(payload)
    assert first.artifact.fetched_at == t0
    assert first.artifact.fetch_headers == {"etag": '"abc123"'}

    second = store.write(
        payload,
        source_id="usgs_eq",
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query?retry=1",
        content_type="application/json",
        fetched_at=t1,
    )
    assert second.deduplicated
    assert second.artifact.artifact_id == first.artifact.artifact_id
    # Original immutable UTC fetched_at must never be overwritten.
    assert second.artifact.fetched_at == t0

    raw, ref = store.read(first.artifact.artifact_id)
    assert raw == payload
    assert ref.fetched_at == t0


def test_bronze_rejects_tampered_blob_bytes(tmp_path: Path) -> None:
    store = BronzeStore(tmp_path / "bronze")
    payload = b"sentinel-1-metadata-verbatim-payload"
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    res = store.write(
        payload,
        source_id="cdse_s1",
        uri="https://catalogue.dataspace.copernicus.eu/odata/v1/Products",
        content_type="application/json",
        fetched_at=t0,
    )
    blob_path = store.root / res.artifact.storage_relpath
    os.chmod(blob_path, 0o644)
    tampered = bytearray(blob_path.read_bytes())
    tampered[-1] ^= 0xFF
    blob_path.write_bytes(bytes(tampered))

    with pytest.raises(BronzeIntegrityError):
        store.read(res.artifact.artifact_id)

    # Re-writing the same payload must also detect corruption rather than silently dedup.
    with pytest.raises(BronzeIntegrityError):
        store.write(
            payload,
            source_id="cdse_s1",
            uri="https://catalogue.dataspace.copernicus.eu/odata/v1/Products",
            content_type="application/json",
            fetched_at=t0 + timedelta(seconds=5),
        )


def test_bronze_rejects_tampered_sidecar_and_missing_artifact(tmp_path: Path) -> None:
    store = BronzeStore(tmp_path / "bronze")
    res = store.write(
        b"firms-csv-line",
        source_id="nasa_firms",
        uri="https://firms.modaps.eosdis.nasa.gov/api/area/csv",
        content_type="text/csv",
        fetched_at=datetime(2026, 6, 2, 0, 0, 0, tzinfo=UTC),
    )
    meta_path = store.root / res.artifact.storage_relpath.replace(".zst", ".meta.json")
    os.chmod(meta_path, 0o644)
    corrupted = meta_path.read_text(encoding="utf-8").replace(res.artifact.artifact_id, "0" * 64, 1)
    meta_path.write_text(corrupted, encoding="utf-8")

    with pytest.raises(BronzeIntegrityError):
        store.read(res.artifact.artifact_id)

    with pytest.raises(BronzeNotFoundError):
        store.read("f" * 64)


def test_bronze_rejects_naive_fetched_at(tmp_path: Path) -> None:
    store = BronzeStore(tmp_path / "bronze")
    with pytest.raises(ValueError, match="timezone-aware"):
        store.write(
            b"abc",
            source_id="usgs_eq",
            uri="https://example.invalid",
            content_type="text/plain",
            fetched_at=datetime(2026, 6, 1, 12, 0, 0),
        )


def test_contracts_enforce_utc_h3_and_typed_links() -> None:
    cells = compute_h3_cells(35.95, -5.60)
    assert cells.h3_r3 > 0 and cells.h3_r7 > 0

    with pytest.raises(ValidationError):
        ReplayQuery(t_v=datetime(2026, 6, 1, 12, 0, 0), t_k=datetime(2026, 6, 1, 12, 0, tzinfo=UTC))

    with pytest.raises(ValidationError):
        EventLink(
            logical_key="link-1",
            src_event_id=uuid4(),
            dst_event_id=uuid4(),
            relation_type="RELATED_TO",  # type: ignore[arg-type]
            score=0.5,
            method_version="v1",
            valid_from=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            ingested_at=datetime(2026, 6, 1, 12, 1, tzinfo=UTC),
            artifact_id="a" * 64,
            evidence={"rule": "test"},
        )

    with pytest.raises(ValidationError):
        WorldEvent(
            logical_key="ev-1",
            source_id="usgs_eq",
            source_record_id="us1",
            event_type="earthquake",
            event_time=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            valid_from=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            ingested_at=datetime(2026, 6, 1, 12, 1, tzinfo=UTC),
            h3=cells,  # Forbidden when lat/lon are None.
            artifact_id="a" * 64,
            provenance_locator={"json_path": "$.features[0]"},
        )


def test_gibraltar_aois_yaml_loads_and_validates() -> None:
    aois = load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
    by_id = {a.aoi_id: a for a in aois}
    assert "gibraltar_wmed" in by_id
    gib = by_id["gibraltar_wmed"]
    assert gib.status == "active"
    assert gib.sar_enabled is True
    assert gib.bbox == (-6.4, 35.4, -4.6, 36.6)
