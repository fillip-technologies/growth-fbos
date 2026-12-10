#!/usr/bin/env python3
"""
One-off back-fill: tasks with no team take their assignee's home team from Identity's
company structure (`/internal/people`), as new tasks do since migration `d4e5f6a7b8c4`.

Run delivery's migrations first: that migration marks the existing personal tasks (made by
someone for themselves) in `tasks.personal`, so they stay personal once they carry a team. The
script refuses to write while that column is missing.

Dry-run by default: reports which tasks would take which team, and the ones it cannot place
(assignee unknown to Identity or inactive, or with no home team). `--apply` writes the team,
the team it came from (when unset) and the team's path, all in one transaction.

Usage:
  ./.venv/bin/python scripts/backfill_task_home_team.py \\
    --delivery-db-url "mysql+pymysql://user:pass@host:3306/fbos_delivery" \\
    --identity-url "http://localhost:8001" \\
    --internal-token "$INTERNAL_SERVICE_TOKEN"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

from backfill_task_scope_path import _fetch_unit_paths, _internal_headers, _norm_uuid, _sync_db_url

PEOPLE_PATH = "/api/identity/v1/internal/people"


async def _fetch_home_units(
    client: httpx.AsyncClient, identity_url: str, headers: dict[str, str], org_id: str
) -> dict[str, Optional[str]]:
    """Every active person of the organization and their home team (None when they have none)."""
    response = await client.get(f"{identity_url}{PEOPLE_PATH}", headers=headers, params={"organization_id": org_id})
    response.raise_for_status()
    homes: dict[str, Optional[str]] = {}
    for row in response.json().get("data", []):
        person_id = _norm_uuid(row.get("id"))
        if person_id:
            homes[person_id] = _norm_uuid(row.get("home_unit_id"))
    return homes


def _has_personal_column(engine: Engine) -> bool:
    return any(col["name"] == "personal" for col in inspect(engine).get_columns("tasks"))


def _load_teamless_tasks(engine: Engine, organization_id: Optional[str]) -> list[dict[str, Any]]:
    filters = ["owning_unit_id IS NULL", "assignee_user_id IS NOT NULL"]
    params: dict[str, Any] = {}
    if organization_id is not None:
        filters.append("organization_id = :org_id")
        params["org_id"] = str(uuid.UUID(organization_id))
    stmt = text("SELECT id, organization_id, code, assignee_user_id FROM tasks WHERE " + " AND ".join(filters))
    with engine.connect() as conn:
        rows = conn.execute(stmt, params).mappings().all()
    return [
        {
            "id": _norm_uuid(row["id"]) or str(row["id"]),
            "organization_id": _norm_uuid(row["organization_id"]) or str(row["organization_id"]),
            "code": row["code"],
            "assignee_user_id": _norm_uuid(row["assignee_user_id"]),
            "_id_raw": row["id"],
        }
        for row in rows
    ]


def _apply_updates(engine: Engine, updates: list[dict[str, Any]]) -> None:
    # Only still-teamless tasks: a task given a team meanwhile keeps it.
    stmt = text(
        "UPDATE tasks SET owning_unit_id = :unit_id, origin_unit_id = COALESCE(origin_unit_id, :unit_id), "
        "scope_path = :scope_path WHERE id = :task_id AND owning_unit_id IS NULL"
    )
    with engine.begin() as conn:
        for item in updates:
            conn.execute(
                stmt, {"unit_id": item["owning_unit_id"], "scope_path": item["scope_path"], "task_id": item["_id_raw"]}
            )


async def backfill_task_home_team(
    *,
    delivery_db_url: str,
    identity_url: str,
    internal_token: str = "",
    organization_id: Optional[str] = None,
    apply: bool = False,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Plan (and with `apply=True` write) each teamless task's team: its assignee's home team."""
    base_url = identity_url.rstrip("/")
    headers = _internal_headers(internal_token)
    engine = create_engine(_sync_db_url(delivery_db_url))
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        if apply and not _has_personal_column(engine):
            raise SystemExit("tasks.personal is missing: run delivery's migrations (d4e5f6a7b8c4) before --apply.")
        rows = _load_teamless_tasks(engine, organization_id)
        by_org: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_org.setdefault(row["organization_id"], []).append(row)

        updates: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        for org_id, org_tasks in sorted(by_org.items()):
            homes = await _fetch_home_units(client, base_url, headers, org_id)
            unit_ids = sorted({unit for unit in homes.values() if unit})
            paths = await _fetch_unit_paths(client, base_url, headers, org_id, unit_ids) if unit_ids else {}
            for task in org_tasks:
                assignee = task["assignee_user_id"]
                if assignee not in homes:
                    unresolved.append({**_public(task), "reason": "Assignee not found or not active"})
                    continue
                unit = homes[assignee]
                if unit is None:
                    unresolved.append({**_public(task), "reason": "Assignee has no home team"})
                    continue
                updates.append({**task, "owning_unit_id": unit, "scope_path": paths.get(unit)})

        if apply:
            _apply_updates(engine, updates)
    finally:
        if owns_client:
            await client.aclose()
        engine.dispose()

    clean_updates = [_public(u) for u in updates]
    return {
        "apply": apply,
        "updates": clean_updates,
        "unresolved": unresolved,
        "totals": {"tasks_scanned": len(rows), "updates": len(clean_updates), "unresolved": len(unresolved)},
    }


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _print_report(report: dict[str, Any]) -> None:
    mode = "APPLY" if report["apply"] else "DRY-RUN"
    totals = report["totals"]
    print(f"[{mode}] scanned={totals['tasks_scanned']} updates={totals['updates']} unresolved={totals['unresolved']}")
    for item in report["updates"]:
        print(f"  {item['code']}: team {item['owning_unit_id']} (assignee {item['assignee_user_id']})")
    for item in report["unresolved"]:
        print(f"  UNRESOLVED {item['code']}: assignee {item['assignee_user_id']} ({item['reason']})")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dry-run (default) or --apply: teamless tasks take their assignee's home team."
    )
    parser.add_argument(
        "--delivery-db-url",
        default=os.environ.get("DELIVERY_DATABASE_URL") or os.environ.get("DATABASE_URL"),
        help="Delivery SQLAlchemy database URL (defaults to DELIVERY_DATABASE_URL or DATABASE_URL).",
    )
    parser.add_argument(
        "--identity-url",
        default=os.environ.get("IDENTITY_SERVICE_URL"),
        help="Identity base URL (defaults to IDENTITY_SERVICE_URL).",
    )
    parser.add_argument(
        "--internal-token",
        default=os.environ.get("INTERNAL_SERVICE_TOKEN", ""),
        help="X-FBOS-Internal-Token value (defaults to INTERNAL_SERVICE_TOKEN).",
    )
    parser.add_argument("--organization-id", default=None, help="Optional organization UUID filter.")
    parser.add_argument("--apply", action="store_true", help="Write the teams (dry-run by default).")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    if not args.delivery_db_url:
        print("Error: --delivery-db-url (or DELIVERY_DATABASE_URL / DATABASE_URL) is required.", file=sys.stderr)
        return 2
    if not args.identity_url:
        print("Error: --identity-url (or IDENTITY_SERVICE_URL) is required.", file=sys.stderr)
        return 2
    report = asyncio.run(
        backfill_task_home_team(
            delivery_db_url=args.delivery_db_url,
            identity_url=args.identity_url,
            internal_token=args.internal_token,
            organization_id=args.organization_id,
            apply=args.apply,
        )
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
