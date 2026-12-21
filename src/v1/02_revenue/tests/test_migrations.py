"""Revenue's Alembic chain has one head and migration f4a5b6c7d8e0 upgrades and downgrades cleanly on SQLite.

Older Revenue revisions use ALTER constraints unsupported by SQLite, so the fixture creates tables
from `Base.metadata` (matching the revision under test) and exercises `f4a5b6c7d8e0` directly.
"""
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from database.base import Base
import models  # noqa: F401

SERVICE_ROOT = Path(__file__).resolve().parent.parent
HEAD_REV = "f4a5b6c7d8e0"
PREV_REV = "e3f4a5b6c7d9"


def _alembic_config() -> tuple[Config, ScriptDirectory]:
    config = Config(str(SERVICE_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
    return config, ScriptDirectory.from_config(config)


def _run(config: Config, script: ScriptDirectory, connection, fn, destination_rev: str) -> None:
    with EnvironmentContext(config, script, fn=fn, destination_rev=destination_rev) as env:
        env.configure(connection=connection, target_metadata=Base.metadata)
        with env.begin_transaction():
            env.run_migrations()


def _invoice_id_fks(connection) -> list[dict]:
    return [
        fk
        for fk in inspect(connection).get_foreign_keys("billing_schedule_lines")
        if fk["referred_table"] == "invoices" and fk["constrained_columns"] == ["invoice_id"]
    ]


def test_single_head():
    _, script = _alembic_config()
    assert script.get_heads() == [HEAD_REV]


def test_models_match_metadata(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_models.db'}")
    Base.metadata.create_all(engine)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": False})
        assert compare_metadata(context, Base.metadata) == []
    engine.dispose()


def test_f4a5b6c7d8e0_up_down_up(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_f4.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{HEAD_REV}')")

        # At HEAD (f4a5b6c7d8e0), the column stays and the FK to invoices is absent.
        assert "invoice_id" in {col["name"] for col in inspect(conn).get_columns("billing_schedule_lines")}
        assert _invoice_id_fks(conn) == []

        # Downgrade restores the FK to invoices.
        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(PREV_REV, rev), PREV_REV)
        assert len(_invoice_id_fks(conn)) == 1

        # Upgrade drops the FK again and keeps the column.
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(HEAD_REV, rev), HEAD_REV)
        assert _invoice_id_fks(conn) == []
        assert "invoice_id" in {col["name"] for col in inspect(conn).get_columns("billing_schedule_lines")}

        # Round-trip a second time to verify idempotency.
        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(PREV_REV, rev), PREV_REV)
        assert len(_invoice_id_fks(conn)) == 1
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(HEAD_REV, rev), HEAD_REV)
        assert _invoice_id_fks(conn) == []

    engine.dispose()
