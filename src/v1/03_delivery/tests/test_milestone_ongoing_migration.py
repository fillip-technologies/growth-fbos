"""Migration b8c9d0e1f2a8: milestones.planned_date nullable + milestones.ongoing, including downgrade backfill."""

from pathlib import Path
import sqlite3
import uuid

from alembic import command
from alembic.config import Config

SERVICE_DIR = Path(__file__).resolve().parents[1]


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(SERVICE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(SERVICE_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_milestone_ongoing_migration_upgrade_and_downgrade_backfill(tmp_path, monkeypatch):
    db_file = tmp_path / "migration.db"
    async_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", async_url)

    # Clear cached settings URL by patching config.settings directly for env.py.
    from config import settings

    monkeypatch.setattr(settings, "database_url", async_url)
    cfg = _alembic_config(async_url)

    command.upgrade(cfg, "b8c9d0e1f2a8")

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

    command.downgrade(cfg, "a7b8c9d0e1f7")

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

    command.upgrade(cfg, "b8c9d0e1f2a8")
