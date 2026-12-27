"""Ordered, checksum-verified PostgreSQL migration runner.

Applies numbered SQL files from db/migrations/ strictly in lexicographic order,
records SHA-256 checksums in `schema_migrations`, refuses tampered already-applied
migrations, and never re-applies an older migration over a newer schema state.

Usage:
    .venv/bin/python -m db.migrate [--dsn ...] [--migrations-dir db/migrations]
    .venv/bin/python -m db.migrate --backfill-through 0002_bitemporal_hardening.sql
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
DEFAULT_MIGRATIONS_DIR = Path("db/migrations")


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied migration's file content diverges from recorded SHA-256."""


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Summary of a migration runner invocation."""

    applied: tuple[str, ...]
    skipped: tuple[str, ...]


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_migrations(migrations_dir: Path) -> list[Path]:
    """Return numbered SQL migration files in strict lexicographic order."""
    if not migrations_dir.is_dir():
        raise FileNotFoundError(f"Migrations directory not found: {migrations_dir}")
    files = sorted(p for p in migrations_dir.glob("[0-9]*.sql") if p.is_file())
    if not files:
        raise ValueError(f"No numbered SQL migrations found in {migrations_dir}")
    return files


def _ensure_migrations_table(conn: psycopg.Connection[Any]) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     text PRIMARY KEY CHECK (btrim(version) <> ''),
            sha256      char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            applied_at  timestamptz NOT NULL DEFAULT clock_timestamp()
        )
        """
    )


def _fetch_applied(conn: psycopg.Connection[Any]) -> dict[str, str]:
    rows = conn.execute(
        "SELECT version, sha256 FROM schema_migrations ORDER BY version ASC"
    ).fetchall()
    return {str(r[0]): str(r[1]).strip() for r in rows}


def backfill_migrations(
    conn: psycopg.Connection[Any],
    migrations_dir: Path,
    *,
    through_version: str,
) -> list[str]:
    """Record checksums for migrations already present in DB without re-executing them."""
    files = discover_migrations(migrations_dir)
    recorded: list[str] = []
    with conn.transaction():
        _ensure_migrations_table(conn)
        applied = _fetch_applied(conn)
        for path in files:
            version = path.name
            if version > through_version:
                break
            digest = _file_sha256(path)
            if version in applied:
                if applied[version] != digest:
                    raise MigrationChecksumError(
                        f"Migration {version} checksum mismatch: "
                        f"recorded={applied[version]} disk={digest}"
                    )
                continue
            conn.execute(
                "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, digest),
            )
            recorded.append(version)
    return recorded


def apply_migrations(
    conn: psycopg.Connection[Any],
    migrations_dir: Path,
    *,
    schema: str | None = None,
) -> MigrationResult:
    """Apply pending migrations inside transactions with SHA-256 tamper protection."""
    files = discover_migrations(migrations_dir)
    applied_now: list[str] = []
    skipped: list[str] = []

    if schema is not None:
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        conn.execute(f'SET search_path TO "{schema}", public')

    with conn.transaction():
        _ensure_migrations_table(conn)
        existing = _fetch_applied(conn)

        # Verify every already-applied migration against disk before applying anything new.
        for path in files:
            version = path.name
            if version in existing:
                digest = _file_sha256(path)
                if existing[version] != digest:
                    raise MigrationChecksumError(
                        f"Migration {version} was modified after being applied: "
                        f"recorded={existing[version]} disk={digest}"
                    )

        for path in files:
            version = path.name
            if version in existing:
                skipped.append(version)
                continue
            sql = path.read_text(encoding="utf-8")
            digest = _file_sha256(path)
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, digest),
            )
            applied_now.append(version)

    return MigrationResult(applied=tuple(applied_now), skipped=tuple(skipped))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Checksum-verified PostgreSQL migration runner")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--migrations-dir", type=Path, default=DEFAULT_MIGRATIONS_DIR)
    parser.add_argument(
        "--backfill-through",
        default=None,
        help="Record checksums for already-applied migrations up through this version",
    )
    args = parser.parse_args(argv)

    try:
        with psycopg.connect(args.dsn, autocommit=False) as conn:
            if args.backfill_through:
                recorded = backfill_migrations(
                    conn, args.migrations_dir, through_version=args.backfill_through
                )
                print(f"Backfilled schema_migrations: {recorded}")
            result = apply_migrations(conn, args.migrations_dir)
            print(f"Migrations applied={list(result.applied)} skipped={list(result.skipped)}")
    except MigrationChecksumError as exc:
        print(f"MIGRATION ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
