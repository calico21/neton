"""Bronze lake integrity auditor: cross-checks PostgreSQL `artifacts` against disk.

Usage:
    .venv/bin/python -m lake.verify [--bronze-dir ./data/bronze] [--dsn ...] [--strict]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from lake.bronze import BronzeIntegrityError, BronzeNotFoundError, BronzeStore

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(slots=True)
class AuditReport:
    """Result of cross-checking PostgreSQL artifact & silver_partitions rows against disk."""

    checked_db_rows: int = 0
    verified_ok: int = 0
    missing_on_disk: list[str] = field(default_factory=list)
    corrupt_on_disk: list[str] = field(default_factory=list)
    mismatched_db_meta: list[str] = field(default_factory=list)
    orphan_blobs_no_meta: list[str] = field(default_factory=list)
    unregistered_blobs_in_db: list[str] = field(default_factory=list)
    silver_checked: int = 0
    silver_verified_ok: int = 0
    silver_missing: list[str] = field(default_factory=list)
    silver_corrupt: list[str] = field(default_factory=list)
    silver_orphans: list[str] = field(default_factory=list)

    @property
    def has_integrity_failure(self) -> bool:
        return bool(
            self.missing_on_disk
            or self.corrupt_on_disk
            or self.mismatched_db_meta
            or self.orphan_blobs_no_meta
            or self.silver_missing
            or self.silver_corrupt
        )

    @property
    def has_any_issue(self) -> bool:
        return (
            self.has_integrity_failure
            or bool(self.unregistered_blobs_in_db)
            or bool(self.silver_orphans)
        )


def audit_bronze(
    store: BronzeStore,
    conn: psycopg.Connection[object],
    *,
    artifact_ids: set[str] | None = None,
) -> AuditReport:
    """Verify `artifacts` DB rows against disk and detect orphan/unregistered blobs."""
    report = AuditReport()
    db_relpaths: set[str] = set()

    with conn.cursor(row_factory=dict_row) as cur:
        if artifact_ids is not None:
            cur.execute(
                """
                SELECT artifact_id, storage_relpath, raw_size_bytes,
                       stored_size_bytes, stored_sha256
                FROM artifacts
                WHERE artifact_id = ANY(%s)
                ORDER BY ingested_at ASC, artifact_id ASC
                """,
                (sorted(artifact_ids),),
            )
        else:
            cur.execute(
                """
                SELECT artifact_id, storage_relpath, raw_size_bytes,
                       stored_size_bytes, stored_sha256
                FROM artifacts
                ORDER BY ingested_at ASC, artifact_id ASC
                """
            )
        rows = cur.fetchall()

    for row in rows:
        report.checked_db_rows += 1
        artifact_id = str(row["artifact_id"]).strip()
        relpath = str(row["storage_relpath"])
        db_relpaths.add(relpath)

        try:
            _, ref = store.read(artifact_id)
        except BronzeNotFoundError as exc:
            report.missing_on_disk.append(f"{artifact_id}: {exc}")
            continue
        except (BronzeIntegrityError, ValueError) as exc:
            report.corrupt_on_disk.append(f"{artifact_id}: {exc}")
            continue

        if (
            ref.storage_relpath != relpath
            or ref.raw_size_bytes != int(row["raw_size_bytes"])
            or ref.stored_size_bytes != int(row["stored_size_bytes"])
            or ref.stored_sha256 != str(row["stored_sha256"]).strip()
        ):
            report.mismatched_db_meta.append(
                f"{artifact_id}: sidecar metadata diverges from PostgreSQL artifacts row"
            )
            continue

        report.verified_ok += 1

    # Scan disk for orphan blobs missing sidecar or absent from DB ledger.
    for blob in sorted(store.root.rglob("*.zst")):
        rel = blob.relative_to(store.root).as_posix()
        meta = blob.with_suffix("").with_suffix(".meta.json")
        if not meta.exists():
            report.orphan_blobs_no_meta.append(rel)
        elif rel not in db_relpaths:
            report.unregistered_blobs_in_db.append(rel)

    return report


def audit_silver(
    silver_root: Path,
    conn: psycopg.Connection[object],
    report: AuditReport | None = None,
    *,
    relpaths_filter: set[str] | None = None,
) -> AuditReport:
    """Verify committed `silver_partitions` rows against Parquet files on disk."""
    out = report if report is not None else AuditReport()
    root = silver_root.resolve()
    db_relpaths: set[str] = set()

    with conn.cursor(row_factory=dict_row) as cur:
        if relpaths_filter is not None:
            cur.execute(
                """
                SELECT relpath, sha256, byte_size
                FROM silver_partitions
                WHERE relpath = ANY(%s)
                ORDER BY relpath ASC
                """,
                (sorted(relpaths_filter),),
            )
        else:
            cur.execute(
                """
                SELECT relpath, sha256, byte_size
                FROM silver_partitions
                ORDER BY relpath ASC
                """
            )
        rows = cur.fetchall()

    for row in rows:
        out.silver_checked += 1
        relpath = str(row["relpath"])
        db_relpaths.add(relpath)
        full = (root / relpath).resolve()
        if not full.is_relative_to(root) or not full.exists():
            out.silver_missing.append(relpath)
            continue
        actual_size = full.stat().st_size
        if actual_size != int(row["byte_size"]):
            out.silver_corrupt.append(
                f"{relpath}: size expected={row['byte_size']} actual={actual_size}"
            )
            continue
        actual_sha = _file_sha256(full)
        if actual_sha != str(row["sha256"]).strip():
            out.silver_corrupt.append(
                f"{relpath}: sha256 expected={row['sha256']} actual={actual_sha}"
            )
            continue
        out.silver_verified_ok += 1

    if root.exists():
        for pq_file in sorted(root.rglob("*.parquet")):
            rel = pq_file.relative_to(root).as_posix()
            if rel not in db_relpaths:
                out.silver_orphans.append(rel)

    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Neton Bronze & Silver integrity vs PG16.")
    parser.add_argument(
        "--bronze-dir",
        type=Path,
        default=Path(os.environ.get("NETON_BRONZE_DIR", "data/bronze")),
        help="Path to Bronze root directory",
    )
    parser.add_argument(
        "--silver-dir",
        type=Path,
        default=Path(os.environ.get("NETON_SILVER_DIR", "data/silver")),
        help="Path to Silver root directory",
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN),
        help="PostgreSQL connection DSN",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Also exit non-zero on unregistered/orphan Bronze or Silver files",
    )
    args = parser.parse_args(argv)

    store = BronzeStore(args.bronze_dir)
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        report = audit_bronze(store, conn)
        audit_silver(args.silver_dir, conn, report)

    print(
        f"Bronze audit: checked={report.checked_db_rows} verified_ok={report.verified_ok} "
        f"missing={len(report.missing_on_disk)} corrupt={len(report.corrupt_on_disk)} "
        f"db_mismatch={len(report.mismatched_db_meta)} "
        f"orphans_no_meta={len(report.orphan_blobs_no_meta)} "
        f"unregistered={len(report.unregistered_blobs_in_db)}"
    )
    print(
        f"Silver audit: checked={report.silver_checked} verified_ok={report.silver_verified_ok} "
        f"missing={len(report.silver_missing)} corrupt={len(report.silver_corrupt)} "
        f"orphans={len(report.silver_orphans)}"
    )
    for label, items in (
        ("MISSING", report.missing_on_disk),
        ("CORRUPT", report.corrupt_on_disk),
        ("DB_MISMATCH", report.mismatched_db_meta),
        ("ORPHAN_NO_META", report.orphan_blobs_no_meta),
        ("UNREGISTERED", report.unregistered_blobs_in_db),
        ("SILVER_MISSING", report.silver_missing),
        ("SILVER_CORRUPT", report.silver_corrupt),
        ("SILVER_ORPHAN", report.silver_orphans),
    ):
        for item in items:
            print(f"  [{label}] {item}", file=sys.stderr)

    if report.has_integrity_failure or (args.strict and report.has_any_issue):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
