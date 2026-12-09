#!/usr/bin/env python3
"""
C7: One-off migration script moving Delivery `work_budgets` rows into Management `budgets`.

Reads the latest version of each project's `work_budgets` row from Delivery and reports what would
be created in Management (`Budget` + one `project_cost` `BudgetLine` per project). Does NOT modify
either database unless `--apply` is passed, and never deletes from Delivery `work_budgets`.

Usage:
  ./.venv/bin/python scripts/move_work_budgets_to_management.py \\
      --delivery-db-url "mysql+pymysql://..." \\
      --management-db-url "mysql+pymysql://..."
  # Add --apply to write into Management in one transaction.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any, Optional
import uuid

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url


DEFAULT_CATEGORY = "project_cost"


@dataclass(frozen=True)
class MoveCandidate:
    organization_id: str
    work_unit_id: str
    work_unit_code: str
    work_unit_name: str
    currency: str
    planned_amount: Decimal
    approved_amount: Decimal
    version_no: int
    anchor_date: Optional[date]


def _sync_url(raw_url: str) -> URL:
    url = make_url(raw_url)
    if url.drivername == "mysql+aiomysql":
        return url.set(drivername="mysql+pymysql")
    if url.drivername == "sqlite+aiosqlite":
        return url.set(drivername="sqlite")
    return url


def _as_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _norm_uuid(value: Any) -> str:
    return str(uuid.UUID(str(value)))


def _load_candidates(delivery_conn) -> list[MoveCandidate]:
    rows = delivery_conn.execute(
        text(
            """
            SELECT wb.work_unit_id, wb.currency, wb.planned_amount, wb.approved_amount, wb.version_no,
                   wu.organization_id, wu.code, wu.name, wu.planned_start, wu.actual_start, wu.created_at
            FROM work_budgets wb
            JOIN work_units wu ON wu.id = wb.work_unit_id
            ORDER BY wb.work_unit_id, wb.version_no DESC
            """
        )
    ).mappings().all()

    latest_by_project: dict[str, MoveCandidate] = {}
    for row in rows:
        pid = _norm_uuid(row["work_unit_id"])
        if pid in latest_by_project:
            continue
        anchor = _as_date(row["planned_start"]) or _as_date(row["actual_start"]) or _as_date(row["created_at"])
        latest_by_project[pid] = MoveCandidate(
            organization_id=_norm_uuid(row["organization_id"]),
            work_unit_id=pid,
            work_unit_code=str(row["code"]),
            work_unit_name=str(row["name"]),
            currency=str(row["currency"] or "INR").upper(),
            planned_amount=Decimal(str(row["planned_amount"] or 0)),
            approved_amount=Decimal(str(row["approved_amount"] or 0)),
            version_no=int(row["version_no"]),
            anchor_date=anchor,
        )
    return list(latest_by_project.values())


def _pick_fiscal_year(years: list[dict[str, Any]], anchor: Optional[date]) -> Optional[dict[str, Any]]:
    if not years:
        return None
    if anchor is not None:
        matching = [
            y for y in years
            if _as_date(y["start_date"]) <= anchor <= _as_date(y["end_date"])
        ]
        if len(matching) == 1:
            return matching[0]
        if matching:
            active = [y for y in matching if y["status"] != "closed"]
            return active[0] if len(active) == 1 else matching[0]
    open_years = [y for y in years if y["status"] != "closed"]
    if len(open_years) == 1:
        return open_years[0]
    if len(years) == 1:
        return years[0]
    return None


def _unique_code(base_code: str, project_id: str, taken: set[str]) -> str:
    candidate = base_code[:100]
    if candidate not in taken:
        taken.add(candidate)
        return candidate
    suffix = f"-{project_id[:8]}"
    candidate = f"{base_code[: 100 - len(suffix)]}{suffix}"
    taken.add(candidate)
    return candidate


def plan_and_apply(
    *,
    delivery_db_url: str,
    management_db_url: str,
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Inspect Delivery `work_budgets` and either report planned Management budgets or create them (`--apply`)."""
    delivery_engine = create_engine(_sync_url(delivery_db_url))
    mgmt_engine = create_engine(_sync_url(management_db_url))
    try:
        with delivery_engine.connect() as d_conn:
            candidates = _load_candidates(d_conn)

        report: list[dict[str, Any]] = []
        with mgmt_engine.begin() as m_conn:
            fy_rows = m_conn.execute(
                text("SELECT id, organization_id, code, start_date, end_date, status FROM fiscal_years ORDER BY start_date DESC")
            ).mappings().all()
            fys_by_org: dict[str, list[dict[str, Any]]] = {}
            for row in fy_rows:
                fys_by_org.setdefault(_norm_uuid(row["organization_id"]), []).append(dict(row))

            existing_budgets = m_conn.execute(
                text("SELECT id, organization_id, code, linked_work_unit_id FROM budgets")
            ).mappings().all()
            migrated_projects: set[tuple[str, str]] = set()
            codes_by_org: dict[str, set[str]] = {}
            for row in existing_budgets:
                oid = _norm_uuid(row["organization_id"])
                codes_by_org.setdefault(oid, set()).add(str(row["code"]))
                if row["linked_work_unit_id"] is not None:
                    migrated_projects.add((oid, _norm_uuid(row["linked_work_unit_id"])))

            for item in candidates:
                if (item.organization_id, item.work_unit_id) in migrated_projects:
                    report.append({
                        "work_unit_id": item.work_unit_id,
                        "work_unit_code": item.work_unit_code,
                        "action": "skip_existing",
                        "currency": item.currency,
                        "planned_amount": float(item.planned_amount),
                        "approved_amount": float(item.approved_amount),
                    })
                    continue

                fy = _pick_fiscal_year(fys_by_org.get(item.organization_id, []), item.anchor_date)
                if fy is None:
                    report.append({
                        "work_unit_id": item.work_unit_id,
                        "work_unit_code": item.work_unit_code,
                        "action": "unmatched_fiscal_year",
                        "currency": item.currency,
                        "planned_amount": float(item.planned_amount),
                        "approved_amount": float(item.approved_amount),
                    })
                    continue

                taken = codes_by_org.setdefault(item.organization_id, set())
                budget_code = _unique_code(f"PRJ-{item.work_unit_code}", item.work_unit_id, taken)
                status_val = "approved" if item.approved_amount > 0 else "draft"
                budget_id = str(uuid.uuid4())
                line_id = str(uuid.uuid4())

                if apply:
                    m_conn.execute(
                        text(
                            """
                            INSERT INTO budgets (
                                id, organization_id, fiscal_year_id, scope_unit_id, scope_vertical_id,
                                linked_work_unit_id, code, name, currency, revision_no, status, approval_request_id
                            ) VALUES (
                                :id, :org_id, :fy_id, NULL, NULL,
                                :project_id, :code, :name, :currency, 1, :status, NULL
                            )
                            """
                        ),
                        {
                            "id": budget_id,
                            "org_id": item.organization_id,
                            "fy_id": _norm_uuid(fy["id"]),
                            "project_id": item.work_unit_id,
                            "code": budget_code,
                            "name": f"{item.work_unit_name} budget"[:255],
                            "currency": item.currency,
                            "status": status_val,
                        },
                    )
                    m_conn.execute(
                        text(
                            """
                            INSERT INTO budget_lines (
                                id, budget_id, category, description, planned_amount, approved_amount
                            ) VALUES (
                                :id, :budget_id, :category, :description, :planned_amount, :approved_amount
                            )
                            """
                        ),
                        {
                            "id": line_id,
                            "budget_id": budget_id,
                            "category": DEFAULT_CATEGORY,
                            "description": f"Migrated from Delivery WorkBudget v{item.version_no}",
                            "planned_amount": float(item.planned_amount),
                            "approved_amount": float(item.approved_amount),
                        },
                    )
                    migrated_projects.add((item.organization_id, item.work_unit_id))

                report.append({
                    "work_unit_id": item.work_unit_id,
                    "work_unit_code": item.work_unit_code,
                    "budget_code": budget_code,
                    "fiscal_year_code": str(fy["code"]),
                    "status": status_val,
                    "action": "created" if apply else "would_create",
                    "currency": item.currency,
                    "planned_amount": float(item.planned_amount),
                    "approved_amount": float(item.approved_amount),
                })

            if not apply:
                m_conn.rollback()
        return report
    finally:
        delivery_engine.dispose()
        mgmt_engine.dispose()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Move Delivery work_budgets to Management budgets (C7).")
    parser.add_argument("--delivery-db-url", required=True, help="SQLAlchemy URL for Delivery DB (read-only)")
    parser.add_argument("--management-db-url", required=True, help="SQLAlchemy URL for Management DB")
    parser.add_argument("--apply", action="store_true", help="Write budgets into Management; default is dry-run report only")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    rows = plan_and_apply(
        delivery_db_url=args.delivery_db_url,
        management_db_url=args.management_db_url,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        mode = "APPLIED" if args.apply else "DRY-RUN REPORT"
        print(f"[{mode}] {len(rows)} project work budget(s):")
        for row in rows:
            print(f"  - {row['work_unit_code']} ({row['work_unit_id']}): {row['action']} [{row['currency']} planned={row['planned_amount']} approved={row['approved_amount']}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
