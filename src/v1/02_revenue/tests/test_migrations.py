"""Revenue's Alembic chain has one head, models match metadata, and both f4a5b6c7d8e0 and the
drop-billing migration (with its document and tax-setup guards) behave cleanly on SQLite."""
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, inspect

from database.base import Base
import models  # noqa: F401

SERVICE_ROOT = Path(__file__).resolve().parent.parent
DROP_CS_REV = "e0f1a2b3c4d5"
DROP_REV = "d9e0f1a2b3c4"
DATA_FILE_REV = "a1b2c3d4e5f6"
LEAD_ENRICH_REV = "d5e6f7a8b9c0"
F4_REV = "f4a5b6c7d8e0"
PROSPECTS_BASE_REV = "f1a2b3c4d5e6"
PROSPECTS_REV = "c4d5e6f7a8b9"
RUNS_REV = "b3c4d5e6f7a8"
RUN_TABLES = {"prospect_source_settings", "prospect_runs", "prospect_domain_candidates", "prospect_provider_keys"}
PROSPECT_TABLES = {
    "prospects", "prospect_searches", "prospect_country_rules", "prospect_do_not_contact", "prospect_credit_uses",
} | RUN_TABLES
E3_REV = "e3f4a5b6c7d9"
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
INSERT_TAX_REG = (
    "INSERT INTO org_tax_registrations "
    "(id, organization_id, regime_code, registration_no, legal_name, registration_type, is_default, status, created_at, version) "
    "VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002', "
    "'IN-GST', '29AABCF9876L1Z5', 'Test Co', 'regular', 1, 'active', '2026-01-01T00:00:00', 1)"
)
INSERT_INVOICE = (
    "INSERT INTO invoices "
    "(id, organization_id, doc_type, client_id, supplier_gstin, place_of_supply, reverse_charge, "
    "currency, exchange_rate, taxable_total, igst_total, cgst_total, sgst_total, grand_total, "
    "amount_settled, balance_due, status, round_off, expected_withholding, credited_amount, "
    "written_off_amount, created_at, version) "
    "VALUES ('00000000-0000-0000-0000-000000000010', '00000000-0000-0000-0000-000000000002', "
    "'tax_invoice', '00000000-0000-0000-0000-000000000003', '29AABCF9876L1Z5', '29', 0, "
    "'INR', 1, 100, 0, 9, 9, 118, 0, 118, 'issued', 0, 0, 0, 0, '2026-01-01T00:00:00', 1)"
)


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


def _seed_pre_drop(conn, config: Config, script: ScriptDirectory) -> None:
    conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{DROP_CS_REV}')")
    _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(F4_REV, rev), F4_REV)


def test_single_head():
    _, script = _alembic_config()
    assert script.get_heads() == [LEAD_ENRICH_REV]


def test_prospects_migration_down_up_matches_the_models(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_prospects.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{PROSPECTS_REV}')")
        assert PROSPECT_TABLES <= set(inspect(conn).get_table_names())

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DROP_CS_REV, rev), DROP_CS_REV)
        assert not PROSPECT_TABLES & set(inspect(conn).get_table_names())

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(PROSPECTS_REV, rev), PROSPECTS_REV)
        assert PROSPECT_TABLES <= set(inspect(conn).get_table_names())
        context = MigrationContext.configure(conn, opts={"compare_type": False})
        assert compare_metadata(context, Base.metadata) == []
        # And the unique key that makes saving a person twice impossible.
        uniques = {u["name"] for u in inspect(conn).get_unique_constraints("prospects")}
        assert "uq_prospects_org_source_ref" in uniques

        # Down again, then up again, with nothing in the way (the migration is re-runnable).
        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DROP_CS_REV, rev), DROP_CS_REV)
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(PROSPECTS_REV, rev), PROSPECTS_REV)
        assert PROSPECT_TABLES <= set(inspect(conn).get_table_names())
    engine.dispose()


def test_prospect_runs_migration_down_up_keeps_the_earlier_prospect_tables(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_runs.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{PROSPECTS_REV}')")

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(PROSPECTS_BASE_REV, rev), PROSPECTS_BASE_REV)
        tables = set(inspect(conn).get_table_names())
        assert not RUN_TABLES & tables and "prospects" in tables
        assert "parent_prospect_id" not in {c["name"] for c in inspect(conn).get_columns("prospects")}
        assert "uq_prospects_org_registry" not in {i["name"] for i in inspect(conn).get_indexes("prospects")}

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(PROSPECTS_REV, rev), PROSPECTS_REV)
        assert RUN_TABLES <= set(inspect(conn).get_table_names())
        indexes = {i["name"]: i for i in inspect(conn).get_indexes("prospects")}
        assert indexes["uq_prospects_org_registry"]["unique"]
        uniques = {u["name"] for u in inspect(conn).get_unique_constraints("prospect_runs")}
        assert {"uq_prospect_runs_day", "uq_prospect_runs_running"} <= uniques
        context = MigrationContext.configure(conn, opts={"compare_type": False})
        assert compare_metadata(context, Base.metadata) == []
    engine.dispose()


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
        _seed_pre_drop(conn, config, script)
        assert "invoice_id" in {col["name"] for col in inspect(conn).get_columns("billing_schedule_lines")}
        assert _invoice_id_fks(conn) == []

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(E3_REV, rev), E3_REV)
        assert len(_invoice_id_fks(conn)) == 1

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(F4_REV, rev), F4_REV)
        assert _invoice_id_fks(conn) == []
        assert "invoice_id" in {col["name"] for col in inspect(conn).get_columns("billing_schedule_lines")}

    engine.dispose()


def test_drop_billing_migration_up_down_up_when_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("REVENUE_TAX_SETUP_COPIED", raising=False)
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        _seed_pre_drop(conn, config, script)
        tables_after_down = set(inspect(conn).get_table_names())
        assert DROPPED_TABLES.issubset(tables_after_down)
        assert KEPT_TABLES.issubset(tables_after_down)

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        tables_after_up = set(inspect(conn).get_table_names())
        assert DROPPED_TABLES.isdisjoint(tables_after_up)
        assert KEPT_TABLES.issubset(tables_after_up)

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(F4_REV, rev), F4_REV)
        assert DROPPED_TABLES.issubset(set(inspect(conn).get_table_names()))
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        assert DROPPED_TABLES.isdisjoint(set(inspect(conn).get_table_names()))

    engine.dispose()


def test_document_row_refuses_drop_even_with_tax_override(tmp_path, monkeypatch):
    monkeypatch.setenv("REVENUE_TAX_SETUP_COPIED", "1")
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_inv.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        _seed_pre_drop(conn, config, script)
        conn.exec_driver_sql(INSERT_INVOICE)

        with pytest.raises(RuntimeError, match=r"invoices=1.*these must be empty; stop"):
            _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)

        assert DROPPED_TABLES.issubset(set(inspect(conn).get_table_names()))
        assert KEPT_TABLES.issubset(set(inspect(conn).get_table_names()))

    engine.dispose()


def test_tax_setup_row_requires_override_flag(tmp_path, monkeypatch):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_tax.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        _seed_pre_drop(conn, config, script)
        conn.exec_driver_sql(INSERT_TAX_REG)

        # Without the flag: refused and every table still exists.
        monkeypatch.delenv("REVENUE_TAX_SETUP_COPIED", raising=False)
        with pytest.raises(RuntimeError, match=r"org_tax_registrations=1.*REVENUE_TAX_SETUP_COPIED=1"):
            _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        assert DROPPED_TABLES.issubset(set(inspect(conn).get_table_names()))

        # With the flag: all dropped, CRM tables kept.
        monkeypatch.setenv("REVENUE_TAX_SETUP_COPIED", "1")
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_REV, rev), DROP_REV)
        tables_after_up = set(inspect(conn).get_table_names())
        assert DROPPED_TABLES.isdisjoint(tables_after_up)
        assert KEPT_TABLES.issubset(tables_after_up)

    engine.dispose()


def test_drop_client_services_guard(tmp_path, monkeypatch):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_cs.db'}")
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{DROP_CS_REV}')")
        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DROP_REV, rev), DROP_REV)
        assert "client_services" in set(inspect(conn).get_table_names())

        conn.exec_driver_sql(
            "INSERT INTO client_services "
            "(id, organization_id, client_id, provider_id, name, managed_by, auto_renew, currency, status, version, created_at) "
            "VALUES ('00000000-0000-0000-0000-000000000099', '00000000-0000-0000-0000-000000000002', "
            "'00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000004', "
            "'acme.com', 'us', 0, 'INR', 'active', 1, '2026-01-01T00:00:00')"
        )
        monkeypatch.delenv("REVENUE_CLIENT_SERVICES_COPIED", raising=False)
        with pytest.raises(RuntimeError, match=r"Refusing to drop client_services.*REVENUE_CLIENT_SERVICES_COPIED=1"):
            _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_CS_REV, rev), DROP_CS_REV)
        assert "client_services" in set(inspect(conn).get_table_names())

        monkeypatch.setenv("REVENUE_CLIENT_SERVICES_COPIED", "1")
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DROP_CS_REV, rev), DROP_CS_REV)
        assert "client_services" not in set(inspect(conn).get_table_names())

    engine.dispose()


def test_data_file_imports_up_down_up(tmp_path):
    """The file record's two tables come and go on top of the earlier head, twice."""
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'data_file.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{DROP_CS_REV}')")
        for _ in range(2):
            _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(DATA_FILE_REV, rev), DATA_FILE_REV)
            tables = set(inspect(conn).get_table_names())
            assert {"data_file_imports", "data_file_import_parts"} <= tables
            _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DROP_CS_REV, rev), DROP_CS_REV)
            assert not {"data_file_imports", "data_file_import_parts"} & set(inspect(conn).get_table_names())
    engine.dispose()


def test_provider_keys_migration_down_up_keeps_the_run_tables(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue_keys.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{PROSPECTS_REV}')")

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(RUNS_REV, rev), RUNS_REV)
        tables = set(inspect(conn).get_table_names())
        assert "prospect_provider_keys" not in tables and "prospect_runs" in tables

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(PROSPECTS_REV, rev), PROSPECTS_REV)
        assert "prospect_provider_keys" in set(inspect(conn).get_table_names())
        uniques = {u["name"] for u in inspect(conn).get_unique_constraints("prospect_provider_keys")}
        assert "uq_prospect_provider_keys_org_provider" in uniques
        context = MigrationContext.configure(conn, opts={"compare_type": False})
        assert compare_metadata(context, Base.metadata) == []
    engine.dispose()
