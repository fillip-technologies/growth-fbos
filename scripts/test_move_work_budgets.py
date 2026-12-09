import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

from move_work_budgets_to_management import plan_and_apply


def _init_dbs(tmp_path: Path) -> tuple[str, str, str, str]:
    org_id = str(uuid.uuid4())
    fy_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())

    d_path = tmp_path / "delivery.db"
    d_conn = sqlite3.connect(d_path)
    d_conn.execute(
        """CREATE TABLE work_units (
            id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL,
            planned_start TEXT, actual_start TEXT, created_at TEXT NOT NULL
        )"""
    )
    d_conn.execute(
        """CREATE TABLE work_budgets (
            id TEXT PRIMARY KEY, work_unit_id TEXT NOT NULL, currency TEXT NOT NULL,
            planned_amount NUMERIC NOT NULL, approved_amount NUMERIC NOT NULL, version_no INTEGER NOT NULL
        )"""
    )
    d_conn.execute(
        "INSERT INTO work_units VALUES (?, ?, 'PRJ-01', 'Clinic Build', '2026-04-15', NULL, '2026-04-01')",
        (project_id, org_id),
    )
    d_conn.execute("INSERT INTO work_budgets VALUES (?, ?, 'INR', 1000, 1000, 1)", (str(uuid.uuid4()), project_id))
    d_conn.execute("INSERT INTO work_budgets VALUES (?, ?, 'INR', 2500, 2000, 2)", (str(uuid.uuid4()), project_id))
    d_conn.commit()
    d_conn.close()

    m_path = tmp_path / "management.db"
    m_conn = sqlite3.connect(m_path)
    m_conn.execute(
        """CREATE TABLE fiscal_years (
            id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, code TEXT NOT NULL,
            start_date TEXT NOT NULL, end_date TEXT NOT NULL, status TEXT NOT NULL
        )"""
    )
    m_conn.execute(
        """CREATE TABLE budgets (
            id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, fiscal_year_id TEXT NOT NULL,
            scope_unit_id TEXT, scope_vertical_id TEXT, linked_work_unit_id TEXT,
            code TEXT NOT NULL, name TEXT NOT NULL, currency TEXT NOT NULL,
            revision_no INTEGER NOT NULL, status TEXT NOT NULL, approval_request_id TEXT
        )"""
    )
    m_conn.execute(
        """CREATE TABLE budget_lines (
            id TEXT PRIMARY KEY, budget_id TEXT NOT NULL, category TEXT NOT NULL,
            description TEXT, planned_amount NUMERIC NOT NULL, approved_amount NUMERIC NOT NULL
        )"""
    )
    m_conn.execute(
        "INSERT INTO fiscal_years VALUES (?, ?, 'FY26', '2026-04-01', '2027-03-31', 'open')",
        (fy_id, org_id),
    )
    m_conn.commit()
    m_conn.close()

    return f"sqlite:///{d_path}", f"sqlite:///{m_path}", str(m_path), project_id


def test_move_work_budgets_reports_by_default_and_applies_idempotently(tmp_path: Path) -> None:
    d_url, m_url, m_file, project_id = _init_dbs(tmp_path)

    # 1. Default report writes nothing.
    report = plan_and_apply(delivery_db_url=d_url, management_db_url=m_url, apply=False)
    assert len(report) == 1
    assert report[0]["action"] == "would_create"
    assert (report[0]["planned_amount"], report[0]["approved_amount"]) == (2500.0, 2000.0)

    conn = sqlite3.connect(m_file)
    assert conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 0
    conn.close()

    # 2. --apply creates the budget and project_cost line in one transaction.
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("move_work_budgets_to_management.py")),
            "--delivery-db-url",
            d_url,
            "--management-db-url",
            m_url,
            "--apply",
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    applied = json.loads(proc.stdout)
    assert applied[0]["action"] == "created"
    assert applied[0]["budget_code"] == "PRJ-PRJ-01"

    conn = sqlite3.connect(m_file)
    b_row = conn.execute("SELECT linked_work_unit_id, status, currency FROM budgets").fetchone()
    l_row = conn.execute("SELECT category, planned_amount, approved_amount FROM budget_lines").fetchone()
    conn.close()
    assert b_row == (project_id, "approved", "INR")
    assert l_row == ("project_cost", 2500, 2000)

    # 3. Re-running with --apply skips the already migrated project.
    rerun = plan_and_apply(delivery_db_url=d_url, management_db_url=m_url, apply=True)
    assert rerun[0]["action"] == "skip_existing"
