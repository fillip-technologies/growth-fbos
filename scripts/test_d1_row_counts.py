import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from d1_row_counts import TARGET_TABLES, collect_counts


def test_d1_row_counts_reads_only_and_handles_missing_tables(tmp_path: Path) -> None:
    delivery_db = tmp_path / "fbos_delivery.db"
    conn = sqlite3.connect(delivery_db)
    conn.execute("CREATE TABLE board_columns (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO board_columns (id) VALUES ('c1'), ('c2')")
    conn.execute("CREATE TABLE work_budgets (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    rows = collect_counts(sqlite_dir=tmp_path)
    by_key = {(row["db"], row["table"]): row for row in rows}
    assert len(rows) == len(TARGET_TABLES)
    assert by_key[("fbos_delivery", "board_columns")]["count"] == 2
    assert by_key[("fbos_delivery", "board_columns")]["status"] == "ok"
    assert by_key[("fbos_delivery", "work_budgets")]["count"] == 0
    assert by_key[("fbos_delivery", "work_templates")]["status"] == "table_missing"
    assert by_key[("fbos_insight", "dim_date")]["status"] == "db_missing"

    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("d1_row_counts.py")), "--sqlite-dir", str(tmp_path), "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(proc.stdout)
    assert len(parsed) == len(TARGET_TABLES)
