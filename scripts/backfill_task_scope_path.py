#!/usr/bin/env python3
"""
S6-1: One-off back-fill for `tasks.scope_path` using Identity's `/internal/org-units`.

Dry-run by default: reports how many tasks have an `owning_unit_id` missing `scope_path`
and any units whose path could not be resolved. Pass `--apply` to write `tasks.scope_path`.

Usage:
  ./.venv/bin/python scripts/backfill_task_scope_path.py \\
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
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ORG_UNITS_BATCH_SIZE = 200


def _sync_db_url(raw_url: str) -> str:
    if raw_url.startswith("mysql+aiomysql://"):
        return "mysql+pymysql://" + raw_url.removeprefix("mysql+aiomysql://")
    if raw_url.startswith("sqlite+aiosqlite://"):
        return "sqlite://" + raw_url.removeprefix("sqlite+aiosqlite://")
    return raw_url


def _norm_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _norm_uuid(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(uuid.UUID(str(value)))


def _internal_headers(token: Optional[str]) -> dict[str, str]:
    cleaned = _norm_str(token)
    return {"X-FBOS-Internal-Token": cleaned} if cleaned else {}


async def _fetch_unit_paths(
    client: httpx.AsyncClient,
    identity_url: str,
    headers: dict[str, str],
    org_id: str,
    unit_ids: list[str],
) -> dict[str, Optional[str]]:
    paths: dict[str, Optional[str]] = {}
    url = f"{identity_url}/api/identity/v1/internal/org-units"
    for idx in range(0, len(unit_ids), ORG_UNITS_BATCH_SIZE):
        batch = unit_ids[idx : idx + ORG_UNITS_BATCH_SIZE]
        params: list[tuple[str, str]] = [("organization_id", org_id)]
        params.extend(("unit_id", uid) for uid in batch)
        response = await client.get(url, headers=headers, params=params)
        response.raise_for_status()
        for row in response.json().get("data", []):
            uid = _norm_uuid(row.get("id"))
            path = _norm_str(row.get("path"))
            if uid:
                paths[uid] = path[:255] if path and len(path) > 255 else path
    return paths


def _load_target_tasks(
    engine: Engine,
    organization_id: Optional[str],
    include_existing: bool,
) -> list[dict[str, Any]]:
    filters = ["owning_unit_id IS NOT NULL"]
    params: dict[str, Any] = {}
    if not include_existing:
        filters.append("(scope_path IS NULL OR scope_path = '')")
    if organization_id is not None:
        org_uid = uuid.UUID(organization_id)
        filters.append("(organization_id = :org_id OR organization_id = :org_hex)")
        params["org_id"] = str(org_uid)
        params["org_hex"] = org_uid.hex

    stmt = text(
        "SELECT id, organization_id, owning_unit_id, scope_path FROM tasks WHERE "
        + " AND ".join(filters)
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt, params).mappings().all()

    tasks: list[dict[str, Any]] = []
    for row in rows:
        tasks.append(
            {
                "id": _norm_uuid(row["id"]) or str(row["id"]),
                "organization_id": _norm_uuid(row["organization_id"]) or str(row["organization_id"]),
                "owning_unit_id": _norm_uuid(row["owning_unit_id"]),
                "current_scope_path": _norm_str(row["scope_path"]),
                "_id_raw": row["id"],
                "_org_raw": row["organization_id"],
            }
        )
    return tasks


def _apply_task_scope_updates(engine: Engine, updates: list[dict[str, Any]]) -> None:
    if not updates:
        return
    stmt = text(
        "UPDATE tasks SET scope_path = :scope_path WHERE id = :task_id AND organization_id = :org_id"
    )
    with engine.begin() as conn:
        for item in updates:
            conn.execute(
                stmt,
                {
                    "scope_path": item["scope_path"],
                    "task_id": item.get("_id_raw", item["task_id"]),
                    "org_id": item.get("_org_raw", item["organization_id"]),
                },
            )


async def backfill_task_scope_path(
    *,
    delivery_db_url: str,
    identity_url: str,
    internal_token: str = "",
    organization_id: Optional[str] = None,
    include_existing: bool = False,
    apply: bool = False,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """
    Scan `tasks` with `owning_unit_id`, look up each unit's path from Identity, and update
    `tasks.scope_path` when `apply=True` (dry-run by default).
    """
    base_url = identity_url.rstrip("/")
    headers = _internal_headers(internal_token)
    engine = create_engine(_sync_db_url(delivery_db_url))

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        rows = _load_target_tasks(engine, organization_id, include_existing)
        by_org: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_org.setdefault(r["organization_id"], []).append(r)

        updates: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []

        for org_id, org_tasks in sorted(by_org.items()):
            unit_ids = sorted({t["owning_unit_id"] for t in org_tasks if t["owning_unit_id"]})
            paths = await _fetch_unit_paths(client, base_url, headers, org_id, unit_ids)
            for t in org_tasks:
                uid = t["owning_unit_id"]
                resolved = paths.get(uid) if uid else None
                if not resolved:
                    unresolved.append(
                        {
                            "organization_id": org_id,
                            "task_id": t["id"],
                            "owning_unit_id": uid,
                            "reason": "Unit path unavailable or unit not found",
                        }
                    )
                    continue
                if t["current_scope_path"] == resolved:
                    continue
                updates.append(
                    {
                        "organization_id": org_id,
                        "task_id": t["id"],
                        "owning_unit_id": uid,
                        "scope_path": resolved,
                        "_id_raw": t["_id_raw"],
                        "_org_raw": t["_org_raw"],
                    }
                )

        if apply:
            _apply_task_scope_updates(engine, updates)
    finally:
        if owns_client:
            await client.aclose()
        engine.dispose()

    clean_updates = [{k: v for k, v in u.items() if not k.startswith("_")} for u in updates]
    return {
        "apply": apply,
        "tasks_scanned": len(rows),
        "updates": clean_updates,
        "unresolved": unresolved,
        "totals": {
            "tasks_scanned": len(rows),
            "updates": len(clean_updates),
            "unresolved": len(unresolved),
        },
    }


def _print_report(report: dict[str, Any]) -> None:
    mode = "APPLY" if report["apply"] else "DRY-RUN"
    totals = report["totals"]
    print(
        f"[{mode}] scanned={totals['tasks_scanned']} "
        f"updates={totals['updates']} unresolved={totals['unresolved']}"
    )
    for item in report["unresolved"]:
        print(
            f"  UNRESOLVED [{item['organization_id']}] task={item['task_id']} "
            f"unit={item['owning_unit_id']} ({item['reason']})"
        )


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dry-run (default) or --apply backfill of tasks.scope_path from Identity org unit paths."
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
    parser.add_argument(
        "--organization-id",
        default=None,
        help="Optional organization UUID filter.",
    )
    parser.add_argument(
        "--all",
        dest="include_existing",
        action="store_true",
        help="Also verify/refresh tasks that already have a non-empty scope_path.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write tasks.scope_path updates (dry-run by default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON.",
    )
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
        backfill_task_scope_path(
            delivery_db_url=args.delivery_db_url,
            identity_url=args.identity_url,
            internal_token=args.internal_token,
            organization_id=args.organization_id,
            include_existing=args.include_existing,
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
