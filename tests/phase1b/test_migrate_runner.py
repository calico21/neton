"""Phase 1B tests for checksum-verified migration runner (db.migrate)."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.migrate import MigrationChecksumError, apply_migrations

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


def test_migrate_runner_applies_skips_and_rejects_tampering(tmp_path: Path) -> None:
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    m1 = mig_dir / "0001_init.sql"
    m2 = mig_dir / "0002_alter.sql"
    m1.write_text("CREATE TABLE t_mig (id int PRIMARY KEY);", encoding="utf-8")
    m2.write_text("ALTER TABLE t_mig ADD COLUMN note text;", encoding="utf-8")

    schema = f"test_mig_{uuid4().hex[:8]}"
    try:
        with psycopg.connect(TEST_DSN, autocommit=False, connect_timeout=3) as conn:
            res1 = apply_migrations(conn, mig_dir, schema=schema)
            assert res1.applied == ("0001_init.sql", "0002_alter.sql")
            assert res1.skipped == ()

            # Re-run skips both cleanly (never re-executes 0001 over 0002).
            m1_guard = "SELECT 1/0;"  # Would crash if 0001 re-executed!
            res2 = apply_migrations(conn, mig_dir, schema=schema)
            assert res2.applied == ()
            assert res2.skipped == ("0001_init.sql", "0002_alter.sql")

            # Tampering with already-applied migration raises MigrationChecksumError.
            m1.write_text(m1_guard, encoding="utf-8")
            with pytest.raises(MigrationChecksumError, match=r"0001_init\.sql"):
                apply_migrations(conn, mig_dir, schema=schema)
    finally:
        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
