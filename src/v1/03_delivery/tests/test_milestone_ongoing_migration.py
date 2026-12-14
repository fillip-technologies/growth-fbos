"""Migration b8c9d0e1f2a8: milestones.planned_date nullable + milestones.ongoing, including downgrade backfill."""

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

SERVICE_DIR = Path(__file__).resolve().parents[1]


def _run_alembic(db_url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(SERVICE_DIR / "alembic.ini"), *args],
        cwd=str(SERVICE_DIR),
        env={**os.environ, "DATABASE_URL": db_url},
        check=True,
        capture_output=True,
        text=True,
    )


def test_milestone_ongoing_migration_upgrade_and_downgrade_backfill(tmp_path):
    db_file = tmp_path / "migration.db"
    async_url = f"sqlite+aiosqlite:///{db_file}"

    _run_alembic(async_url, "upgrade", "b8c9d0e1f2a8")

    type_id = uuid.uuid4().hex
    unit_id = uuid.uuid4().hex
    ms_with_start = uuid.uuid4().hex
    ms_without_start = uuid.uuid4().hex
    org_id = uuid.uuid4().hex

    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "INSERT INTO work_unit_types (id, code, name, category, requires_client) VALUES (?, ?, ?, ?, ?)",
            (type_id, "retainer_test", "Retainer test", "retainer", 1),
        )
        conn.execute(
            """
            INSERT INTO work_units (
                id, organization_id, code, name, work_unit_type_id, planned_start,
                status, priority, billable, currency, progress_pct, health, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (unit_id, org_id, "PRJ-1", "Retainer", type_id, "2026-12-01", "active", "medium", 1, "INR", 0, "green", 1),
        )
        conn.execute(
            """
            INSERT INTO milestones (
                id, work_unit_id, code, name, seq, weight, planned_start, planned_date,
                is_billing_milestone, requires_client_acceptance, status, ongoing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ms_with_start, unit_id, "M1", "Stream 1", 1, 0, "2026-12-05", None, 0, 0, "pending", 1),
        )
        conn.execute(
            """
            INSERT INTO milestones (
                id, work_unit_id, code, name, seq, weight, planned_start, planned_date,
                is_billing_milestone, requires_client_acceptance, status, ongoing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ms_without_start, unit_id, "M2", "Stream 2", 2, 0, None, None, 0, 0, "pending", 1),
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic(async_url, "downgrade", "a7b8c9d0e1f7")

    conn = sqlite3.connect(db_file)
    try:
        rows = dict(conn.execute("SELECT id, planned_date FROM milestones").fetchall())
        cols = {row[1]: row[3] for row in conn.execute("PRAGMA table_info(milestones)").fetchall()}
    finally:
        conn.close()

    assert rows[ms_with_start] == "2026-12-05"
    assert rows[ms_without_start] == "2026-12-01"
    assert "ongoing" not in cols
    assert cols["planned_date"] == 1  # notnull == 1

    _run_alembic(async_url, "upgrade", "b8c9d0e1f2a8")
