"""Migration 9e5a1c3d7b24 (project imports: customer_import_id, project_import_id, skip_existing) goes up, down and up again."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

SERVICE_DIR = Path(__file__).resolve().parents[1]
NEW = {"customer_import_id", "project_import_id", "skip_existing"}


def _alembic(db_url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(SERVICE_DIR / "alembic.ini"), *args],
        cwd=str(SERVICE_DIR), env={**os.environ, "DATABASE_URL": db_url}, check=True, capture_output=True, text=True,
    )


def _columns(db_file: Path) -> set[str]:
    conn = sqlite3.connect(db_file)
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(project_imports)")}
    finally:
        conn.close()


def test_one_file_columns_come_and_go(tmp_path):
    db_file = tmp_path / "one_file.db"
    url = f"sqlite+aiosqlite:///{db_file}"  # a scratch file: the configured databases are never touched
    for _ in range(2):
        _alembic(url, "upgrade", "head")
        assert NEW <= _columns(db_file)
        _alembic(url, "downgrade", "-1")
        assert not NEW & _columns(db_file)
    _alembic(url, "upgrade", "head")
    assert NEW <= _columns(db_file)
