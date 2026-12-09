#!/usr/bin/env python3
"""
D1: Read-only row-count reporter for Part D, C7, C8, and C10/U5 cleanup candidate tables.

Does NOT modify any data or schema and refuses non-SELECT queries. Run manually by an
operator before preparing any DROP TABLE migrations (D2/D3, C10):

  ./.venv/bin/python scripts/d1_row_counts.py --mysql-url "mysql+pymysql://user:pass@host:3306"
  # Or using a local SQLite scratch/snapshot directory where <service_db>.db files live:
  ./.venv/bin/python scripts/d1_row_counts.py --sqlite-dir /tmp/snapshot_dbs
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Iterable, Optional

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, make_url


@dataclass(frozen=True)
class TableSpec:
    db_name: str
    table_name: str
    category: str
    note: str


# Static allowlist matching scripts/d1_row_counts.sql. Never build SQL from user input.
TARGET_TABLES: tuple[TableSpec, ...] = (
    # Insight (keep GovernancePolicy, PolicyAcknowledgement, ComplianceRequirement, ComplianceEvidence, AlertRule)
    TableSpec("fbos_insight", "dim_date", "D-drop", "Unused analytics dimension"),
    TableSpec("fbos_insight", "dim_org_unit", "D-drop", "Unused analytics dimension"),
    TableSpec("fbos_insight", "fact_tasks", "D-drop", "Unused analytics fact table"),
    TableSpec("fbos_insight", "fact_revenue", "D-drop", "Unused analytics fact table"),
    # Communication
    TableSpec("fbos_communication", "notification_templates", "D-drop-or-wire", "Drop or wire into email sending"),
    TableSpec("fbos_communication", "notification_channels", "D-drop-or-wire", "Unused channel registry"),
    TableSpec("fbos_communication", "deliveries", "D-drop-or-wire", "Unused delivery tracking"),
    TableSpec("fbos_communication", "delivery_attempts", "D-drop-or-wire", "Unused delivery attempts"),
    TableSpec("fbos_communication", "suppressions", "D-drop-or-wire", "Drop or wire email suppressions"),
    # Assets
    TableSpec("fbos_assets", "license_seats", "D-build-or-drop", "Build into Assets screens or drop"),
    TableSpec("fbos_assets", "credential_grants", "D-build-or-drop", "Build into Assets screens or drop"),
    TableSpec("fbos_assets", "vendor_contracts", "D-build-or-drop", "Build into Assets screens or drop"),
    TableSpec("fbos_assets", "outbox", "D-drop-or-wire", "Unwired event outbox"),
    TableSpec("fbos_assets", "idempotency_keys", "D-drop-or-wire", "Unwired idempotency keys table"),
    TableSpec("fbos_assets", "processed_events", "D-drop-or-wire", "Unwired consumer deduplication"),
    # People
    TableSpec("fbos_people", "outbox", "D-drop-or-wire", "Unwired event outbox"),
    TableSpec("fbos_people", "idempotency_keys", "D-drop-or-wire", "Unwired idempotency keys table"),
    TableSpec("fbos_people", "processed_events", "D-drop-or-wire", "Unwired consumer deduplication"),
    # Delivery
    TableSpec("fbos_delivery", "work_dependencies", "D-drop", "Superseded by task_dependencies"),
    TableSpec("fbos_delivery", "action_executions", "D-drop", "Unused automation execution log"),
    TableSpec("fbos_delivery", "work_unit_services", "D-drop", "Unused work_unit_services link table"),
    TableSpec("fbos_delivery", "board_columns", "C10/U5", "Drop if 0; otherwise hide from frontend"),
    TableSpec("fbos_delivery", "work_templates", "C10/U5", "Project template cleanup check"),
    TableSpec("fbos_delivery", "work_template_versions", "C10/U5", "Paired with work_templates"),
    TableSpec("fbos_delivery", "work_budgets", "C7", "Project budgets moved to Management budgets"),
    # Revenue (keep refunds for M3)
    TableSpec("fbos_revenue", "accounting_exports", "D-drop-or-wire", "Drop or build Tally export"),
    # Documents
    TableSpec("fbos_documents", "document_grants", "D-drop", "Superseded by document_shares"),
    # Control SLA (C8)
    TableSpec("fbos_control", "sla_policies", "C8", "Retired Control SLA policy table"),
    TableSpec("fbos_control", "sla_instances", "C8", "Retired Control SLA instance table"),
    TableSpec("fbos_control", "sla_exceptions", "C8", "Retired Control SLA exception table"),
    TableSpec("fbos_control", "sla_escalations", "C8", "Retired Control SLA escalation table"),
)


def _sync_mysql_url(base_url: str, db_name: str) -> URL:
    url = make_url(base_url)
    driver = url.drivername
    if driver == "mysql+aiomysql":
        url = url.set(drivername="mysql+pymysql")
    elif driver == "mysql":
        url = url.set(drivername="mysql+pymysql")
    return url.set(database=db_name)


def collect_counts(
    *,
    mysql_url: Optional[str] = None,
    sqlite_dir: Optional[Path] = None,
    specs: Iterable[TableSpec] = TARGET_TABLES,
) -> list[dict[str, object]]:
    """Read-only COUNT(*) across target schemas/tables; missing tables report count=None, status='missing'."""
    if not mysql_url and not sqlite_dir:
        raise ValueError("Pass either mysql_url or sqlite_dir")

    engines: dict[str, object] = {}
    results: list[dict[str, object]] = []
    try:
        for spec in specs:
            if spec.db_name not in engines:
                if sqlite_dir is not None:
                    db_file = sqlite_dir / f"{spec.db_name}.db"
                    if not db_file.exists():
                        engines[spec.db_name] = None
                    else:
                        engines[spec.db_name] = create_engine(f"sqlite:///{db_file}")
                else:
                    assert mysql_url is not None
                    engines[spec.db_name] = create_engine(_sync_mysql_url(mysql_url, spec.db_name))

            engine = engines[spec.db_name]
            if engine is None:
                results.append({
                    "db": spec.db_name,
                    "table": spec.table_name,
                    "category": spec.category,
                    "count": None,
                    "status": "db_missing",
                    "note": spec.note,
                })
                continue

            inspector = inspect(engine)
            if not inspector.has_table(spec.table_name):
                results.append({
                    "db": spec.db_name,
                    "table": spec.table_name,
                    "category": spec.category,
                    "count": None,
                    "status": "table_missing",
                    "note": spec.note,
                })
                continue

            with engine.connect() as conn:
                if engine.dialect.name.startswith("mysql"):
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                count = conn.execute(text(f"SELECT COUNT(*) FROM `{spec.table_name}`")).scalar_one()
            results.append({
                "db": spec.db_name,
                "table": spec.table_name,
                "category": spec.category,
                "count": int(count),
                "status": "ok",
                "note": spec.note,
            })
    finally:
        for engine in engines.values():
            if engine is not None:
                engine.dispose()
    return results


def _format_table(rows: list[dict[str, object]]) -> str:
    header = "| Service DB | Table | Category | Count | Status | Note |"
    sep = "|---|---|---|---|---|---|"
    lines = [header, sep]
    for row in rows:
        count_display = str(row["count"]) if row["count"] is not None else "-"
        lines.append(
            f"| `{row['db']}` | `{row['table']}` | {row['category']} | {count_display} | {row['status']} | {row['note']} |"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Part D / cleanup COUNT(*) reporter (D1).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--mysql-url", help="Base MySQL SQLAlchemy URL (user, pass, host, port; db is set per service).")
    group.add_argument("--sqlite-dir", type=Path, help="Directory holding <db_name>.db SQLite snapshots for local testing.")
    parser.add_argument("--json", action="store_true", help="Print JSON output instead of a markdown table.")
    args = parser.parse_args(argv)

    rows = collect_counts(mysql_url=args.mysql_url, sqlite_dir=args.sqlite_dir)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(_format_table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
