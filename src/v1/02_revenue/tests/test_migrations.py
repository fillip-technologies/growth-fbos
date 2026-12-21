"""Revenue's Alembic chain has one head and the drop-billing migration upgrades, downgrades and re-upgrades cleanly."""
from pathlib import Path

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from database.base import Base
import models  # noqa: F401

SERVICE_ROOT = Path(__file__).resolve().parent.parent
DROP_REV = "d9e0f1a2b3c4"
PREV_REV = "f4a5b6c7d8e0"
DROPPED_TABLES = {
    "collection_followups",
    "collection_case_invoices",
    "collection_cases",
    "payment_allocations",
    "refunds",
    "tds_receivables",
    "invoice_write_offs",
    "invoice_lines",
    "payments",
    "invoices",
    "webhook_inbox",
    "accounting_exports",
    "tax_pack_applications",
    "tax_config_revisions",
    "tax_config_entries",
    "client_tax_profiles",
    "org_tax_registrations",
}
KEPT_TABLES = {"invoice_series", "document_tax_lines", "finance_settings", "billing_schedule_lines", "clients"}


def _alembic_config() -> tuple[Config, ScriptDirectory]:
    config = Config(str(SERVICE_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
    return config, ScriptDirectory.from_config(config)


def _run(config: Config, script: ScriptDirectory, connection, fn, destination_rev: str) -> None:
    with EnvironmentContext(config, script, fn=fn, destination_rev=destination_rev) as env:
        env.configure(connection=connection, target_metadata=Base.metadata)
        with env.begin_transaction():
            env.run_migrations()


def test_single_head():
    _, script = _alembic_config()
    assert script.get_heads() == [DROP_REV]


def test_drop_billing_migration_up_down_up(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{DROP_REV}')")

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(PREV_REV, rev), PREV_REV)
        tables_after_down = set(inspect(conn).get_table_names())
        assert DROPPED_TABLES.issubset(tables_after_down)
        assert KEPT_TABLES.issubset(tables_after_down)

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        tables_after_up = set(inspect(conn).get_table_names())
        assert DROPPED_TABLES.isdisjoint(tables_after_up)
        assert KEPT_TABLES.issubset(tables_after_up)

        # Re-downgrade and re-upgrade to prove full round-trip idempotency.
        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(PREV_REV, rev), PREV_REV)
        assert DROPPED_TABLES.issubset(set(inspect(conn).get_table_names()))
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        assert DROPPED_TABLES.isdisjoint(set(inspect(conn).get_table_names()))

    engine.dispose()
