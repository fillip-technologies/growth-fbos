"""The Alembic migrations build exactly the tables the models describe (start.sh runs them in production)."""
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.runtime.environment import EnvironmentContext
from sqlalchemy import create_engine

from database.base import Base
import models  # noqa: F401

SERVICE_ROOT = Path(__file__).resolve().parent.parent


def test_single_head():
    config = Config(str(SERVICE_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1


def test_migrations_match_models(tmp_path):
    config = Config(str(SERVICE_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVICE_ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    engine = create_engine(f"sqlite:///{tmp_path / 'finance.db'}")

    with engine.begin() as connection:
        def upgrade(rev, context):
            return script._upgrade_revs("head", rev)

        with EnvironmentContext(config, script, fn=upgrade, destination_rev="head") as env:
            env.configure(connection=connection, target_metadata=Base.metadata)
            with env.begin_transaction():
                env.run_migrations()

        context = MigrationContext.configure(connection, opts={"compare_type": False})
        diff = compare_metadata(context, Base.metadata)
    assert diff == []


def test_project_import_columns_come_and_go(tmp_path):
    """e8a4c0d6f2b9 adds project_import_id to both import tables; up, down, up on a scratch SQLite file."""
    import os
    import sqlite3
    import subprocess
    import sys

    url = f"sqlite+aiosqlite:///{tmp_path / 'one_file.db'}"  # scratch: the configured databases are never touched

    def alembic(*args: str) -> None:
        subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(SERVICE_ROOT / "alembic.ini"), *args],
            cwd=str(SERVICE_ROOT), env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True, text=True,
        )

    def has_column() -> list[bool]:
        conn = sqlite3.connect(tmp_path / "one_file.db")
        try:
            return [
                "project_import_id" in {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
                for t in ("payment_imports", "expense_imports")
            ]
        finally:
            conn.close()

    for _ in range(2):
        alembic("upgrade", "head")
        assert has_column() == [True, True]
        alembic("downgrade", "a9c1e5b7d3f2")
        assert has_column() == [False, False]
    alembic("upgrade", "head")
    assert has_column() == [True, True]


def test_vendor_bank_details_columns_come_and_go(tmp_path):
    """f9b5d1e7a3c0 adds bank_name, account_holder_name and account_number_encrypted to vendors; up, down, up on scratch SQLite."""
    import os
    import sqlite3
    import subprocess
    import sys

    url = f"sqlite+aiosqlite:///{tmp_path / 'vendor_bank.db'}"
    expected = {"bank_name", "account_holder_name", "account_number_encrypted"}

    def alembic(*args: str) -> None:
        subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(SERVICE_ROOT / "alembic.ini"), *args],
            cwd=str(SERVICE_ROOT), env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True, text=True,
        )

    def vendor_columns() -> set[str]:
        conn = sqlite3.connect(tmp_path / "vendor_bank.db")
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(vendors)")}
        finally:
            conn.close()

    for _ in range(2):
        alembic("upgrade", "head")
        assert expected.issubset(vendor_columns())
        alembic("downgrade", "e8a4c0d6f2b9")
        assert expected.isdisjoint(vendor_columns())
    alembic("upgrade", "head")
    assert expected.issubset(vendor_columns())
