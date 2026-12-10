#!/usr/bin/env python3
"""
ES-3: Cross-check and sync employee codes and phone numbers between People (`workers`)
and Identity (`/internal/people/...`), reporting conflicts and unlinked employee logins.

Dry-run by default: reads DB + Identity and reports planned updates, conflicts, and
employee logins without a worker record. Pass `--apply` to write non-conflicting fills.

When both sides have a different employee code, nothing changes unless `--prefer` says which
side is right: `--prefer people` copies the employee record's code to the login, `--prefer
identity` copies the login's code to the employee record. A code already held by someone else
is never copied; it stays in the report as a conflict (or an Identity problem).

Usage:
  ./.venv/bin/python scripts/sync_employee_codes.py \\
    --people-db-url "mysql+pymysql://user:pass@host:3306/fbos_people" \\
    --identity-url "http://localhost:8001" \\
    --internal-token "$INTERNAL_SERVICE_TOKEN"
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

STATES_BATCH_SIZE = 100
EMPLOYEES_PAGE_SIZE = 100


def _sync_db_url(raw_url: str) -> str:
    """Convert async driver URLs from service configs to synchronous SQLAlchemy drivers."""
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


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    params: Optional[Any] = None,
) -> dict[str, Any]:
    response = await client.get(url, headers=headers, params=params)
    response.raise_for_status()
    return response.json()


async def _fetch_organizations(
    client: httpx.AsyncClient,
    identity_url: str,
    headers: dict[str, str],
    organization_id: Optional[str],
) -> list[str]:
    if organization_id is not None:
        return [str(uuid.UUID(organization_id))]
    body = await _get_json(
        client,
        f"{identity_url}/api/identity/v1/internal/organizations",
        headers=headers,
    )
    return [str(uuid.UUID(row["id"])) for row in body.get("data", [])]


async def _fetch_employment_states(
    client: httpx.AsyncClient,
    identity_url: str,
    headers: dict[str, str],
    org_id: str,
    user_ids: list[str],
) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = {}
    url = f"{identity_url}/api/identity/v1/internal/people/users/employment"
    for idx in range(0, len(user_ids), STATES_BATCH_SIZE):
        batch = user_ids[idx : idx + STATES_BATCH_SIZE]
        params: list[tuple[str, str]] = [("organization_id", org_id)]
        params.extend(("user_id", uid) for uid in batch)
        body = await _get_json(client, url, headers=headers, params=params)
        for row in body.get("data", []):
            uid = _norm_uuid(row.get("user_id"))
            if uid:
                states[uid] = row
    return states


async def _fetch_all_employees(
    client: httpx.AsyncClient,
    identity_url: str,
    headers: dict[str, str],
    org_id: str,
) -> list[dict[str, Any]]:
    employees: list[dict[str, Any]] = []
    offset = 0
    url = f"{identity_url}/api/identity/v1/internal/people/employees"
    while True:
        body = await _get_json(
            client,
            url,
            headers=headers,
            params={"organization_id": org_id, "limit": EMPLOYEES_PAGE_SIZE, "offset": offset},
        )
        rows = body.get("data", [])
        employees.extend(rows)
        if not body.get("has_more") or not rows:
            break
        offset += len(rows)
    return employees


def _load_org_workers(engine: Engine, org_id: str) -> list[dict[str, Any]]:
    uid_obj = uuid.UUID(org_id)
    stmt = text(
        "SELECT id, organization_id, user_id, worker_code, first_name, last_name, work_email, phone, status "
        "FROM workers WHERE organization_id = :org_id OR organization_id = :org_hex"
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt, {"org_id": str(uid_obj), "org_hex": uid_obj.hex}).mappings().all()
    workers: list[dict[str, Any]] = []
    for row in rows:
        workers.append(
            {
                "id": _norm_uuid(row["id"]) or str(row["id"]),
                "organization_id": _norm_uuid(row["organization_id"]) or str(uid_obj),
                "_id_raw": row["id"],
                "_org_raw": row["organization_id"],
                "user_id": _norm_uuid(row["user_id"]),
                "worker_code": _norm_str(row["worker_code"]),
                "first_name": row["first_name"],
                "last_name": row["last_name"],
                "work_email": row["work_email"],
                "phone": _norm_str(row["phone"]),
                "status": row["status"],
            }
        )
    return workers


def _plan_org_sync(
    org_id: str,
    workers: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
    identity_employees: list[dict[str, Any]],
    prefer: Optional[str] = None,
) -> dict[str, Any]:
    used_codes: dict[str, str] = {}
    worker_by_user: dict[str, dict[str, Any]] = {}
    for w in workers:
        if w["worker_code"]:
            used_codes[w["worker_code"].lower()] = w["id"]
        if w["user_id"]:
            worker_by_user[w["user_id"]] = w

    people_updates: list[dict[str, Any]] = []
    identity_updates: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for w in workers:
        uid = w["user_id"]
        if not uid:
            continue
        state = states.get(uid)
        if state is None:
            continue

        p_fields: dict[str, str] = {}
        i_fields: dict[str, str] = {}

        p_code = w["worker_code"]
        i_code = _norm_str(state.get("employee_code"))
        if p_code and not i_code:
            i_fields["employee_code"] = p_code
        elif i_code and not p_code:
            holder = used_codes.get(i_code.lower())
            if holder is not None and holder != w["id"]:
                conflicts.append(
                    {
                        "organization_id": org_id,
                        "worker_id": w["id"],
                        "user_id": uid,
                        "field": "employee_code",
                        "people_value": None,
                        "identity_value": i_code,
                        "reason": f"Code '{i_code}' is already held by worker {holder}",
                    }
                )
            else:
                used_codes[i_code.lower()] = w["id"]
                p_fields["worker_code"] = i_code
        elif p_code and i_code and p_code.lower() != i_code.lower() and prefer == "people":
            # Identity refuses a code another login holds and says so in `problems`.
            i_fields["employee_code"] = p_code
        elif p_code and i_code and p_code.lower() != i_code.lower() and prefer == "identity":
            holder = used_codes.get(i_code.lower())
            if holder is not None and holder != w["id"]:
                conflicts.append(
                    {
                        "organization_id": org_id,
                        "worker_id": w["id"],
                        "user_id": uid,
                        "field": "employee_code",
                        "people_value": p_code,
                        "identity_value": i_code,
                        "reason": f"Code '{i_code}' is already held by worker {holder}",
                    }
                )
            else:
                used_codes.pop(p_code.lower(), None)
                used_codes[i_code.lower()] = w["id"]
                p_fields["worker_code"] = i_code
        elif p_code and i_code and p_code.lower() != i_code.lower():
            conflicts.append(
                {
                    "organization_id": org_id,
                    "worker_id": w["id"],
                    "user_id": uid,
                    "field": "employee_code",
                    "people_value": p_code,
                    "identity_value": i_code,
                    "reason": "Both sides have different codes",
                }
            )

        p_phone = w["phone"]
        i_phone = _norm_str(state.get("phone"))
        if p_phone and not i_phone:
            i_fields["phone"] = p_phone
        elif i_phone and not p_phone:
            p_fields["phone"] = i_phone
        elif p_phone and i_phone and p_phone != i_phone:
            conflicts.append(
                {
                    "organization_id": org_id,
                    "worker_id": w["id"],
                    "user_id": uid,
                    "field": "phone",
                    "people_value": p_phone,
                    "identity_value": i_phone,
                    "reason": "Both sides have different phone numbers",
                }
            )

        if p_fields:
            people_updates.append(
                {
                    "organization_id": org_id,
                    "worker_id": w["id"],
                    "_id_raw": w["_id_raw"],
                    "_org_raw": w["_org_raw"],
                    "user_id": uid,
                    "fields": p_fields,
                }
            )
        if i_fields:
            identity_updates.append(
                {
                    "organization_id": org_id,
                    "worker_id": w["id"],
                    "user_id": uid,
                    "declaration": i_fields,
                }
            )

    unlinked_logins: list[dict[str, Any]] = []
    for emp in identity_employees:
        emp_id = _norm_uuid(emp.get("id"))
        if not emp_id or emp_id in worker_by_user:
            continue
        unlinked_logins.append(
            {
                "organization_id": org_id,
                "user_id": emp_id,
                "name": emp.get("name"),
                "email": emp.get("email"),
                "employee_code": _norm_str(emp.get("employee_code")),
                "phone": _norm_str(emp.get("phone")),
            }
        )

    return {
        "organization_id": org_id,
        "workers_scanned": len(workers),
        "people_updates": people_updates,
        "identity_updates": identity_updates,
        "conflicts": conflicts,
        "unlinked_logins": unlinked_logins,
        "identity_problems": [],
    }


def _apply_people_updates(engine: Engine, updates: list[dict[str, Any]]) -> None:
    if not updates:
        return
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        for item in updates:
            fields = item["fields"]
            if "worker_code" in fields and "phone" in fields:
                stmt = text(
                    "UPDATE workers SET worker_code = :worker_code, phone = :phone, updated_at = :updated_at "
                    "WHERE id = :worker_id AND organization_id = :org_id"
                )
            elif "worker_code" in fields:
                stmt = text(
                    "UPDATE workers SET worker_code = :worker_code, updated_at = :updated_at "
                    "WHERE id = :worker_id AND organization_id = :org_id"
                )
            else:
                stmt = text(
                    "UPDATE workers SET phone = :phone, updated_at = :updated_at "
                    "WHERE id = :worker_id AND organization_id = :org_id"
                )
            params: dict[str, Any] = {
                "worker_id": item.get("_id_raw", item["worker_id"]),
                "org_id": item.get("_org_raw", item["organization_id"]),
                "updated_at": now,
                **fields,
            }
            conn.execute(stmt, params)


async def _apply_identity_updates(
    client: httpx.AsyncClient,
    identity_url: str,
    headers: dict[str, str],
    updates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for item in updates:
        url = f"{identity_url}/api/identity/v1/internal/people/users/{item['user_id']}/employment"
        try:
            response = await client.put(
                url,
                headers=headers,
                params={"organization_id": item["organization_id"]},
                json=item["declaration"],
            )
            response.raise_for_status()
            body = response.json()
            for prob in body.get("problems", []):
                problems.append(
                    {
                        "organization_id": item["organization_id"],
                        "worker_id": item["worker_id"],
                        "user_id": item["user_id"],
                        "field": prob.get("field"),
                        "issue": prob.get("issue"),
                    }
                )
        except httpx.HTTPStatusError as exc:
            problems.append(
                {
                    "organization_id": item["organization_id"],
                    "worker_id": item["worker_id"],
                    "user_id": item["user_id"],
                    "field": None,
                    "issue": f"HTTP {exc.response.status_code}: {exc.response.text}",
                }
            )
    return problems


async def sync_employee_codes(
    *,
    people_db_url: str,
    identity_url: str,
    internal_token: str = "",
    organization_id: Optional[str] = None,
    apply: bool = False,
    prefer: Optional[str] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """
    Scan workers and Identity employee logins across organizations, plan missing code/phone fills,
    detect conflicts and unlinked logins, and apply updates when `apply=True`.
    """
    base_url = identity_url.rstrip("/")
    headers = _internal_headers(internal_token)
    engine = create_engine(_sync_db_url(people_db_url))

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        org_ids = await _fetch_organizations(client, base_url, headers, organization_id)
        org_reports: list[dict[str, Any]] = []
        for org_id in org_ids:
            workers = _load_org_workers(engine, org_id)
            linked_user_ids = [w["user_id"] for w in workers if w["user_id"]]
            states = (
                await _fetch_employment_states(client, base_url, headers, org_id, linked_user_ids)
                if linked_user_ids
                else {}
            )
            identity_employees = await _fetch_all_employees(client, base_url, headers, org_id)
            report = _plan_org_sync(org_id, workers, states, identity_employees, prefer=prefer)
            if apply:
                _apply_people_updates(engine, report["people_updates"])
                report["identity_problems"] = await _apply_identity_updates(
                    client,
                    base_url,
                    headers,
                    report["identity_updates"],
                )
            org_reports.append(report)
    finally:
        if owns_client:
            await client.aclose()
        engine.dispose()

    return {
        "apply": apply,
        "prefer": prefer,
        "organizations": [
            {
                **r,
                "people_updates": [
                    {k: v for k, v in u.items() if not k.startswith("_")}
                    for u in r["people_updates"]
                ],
            }
            for r in org_reports
        ],
        "totals": {
            "organizations": len(org_reports),
            "workers_scanned": sum(r["workers_scanned"] for r in org_reports),
            "people_updates": sum(len(r["people_updates"]) for r in org_reports),
            "identity_updates": sum(len(r["identity_updates"]) for r in org_reports),
            "conflicts": sum(len(r["conflicts"]) for r in org_reports),
            "unlinked_logins": sum(len(r["unlinked_logins"]) for r in org_reports),
            "identity_problems": sum(len(r["identity_problems"]) for r in org_reports),
        },
    }


def _print_report(report: dict[str, Any]) -> None:
    mode = "APPLY" if report["apply"] else "DRY-RUN"
    totals = report["totals"]
    print(
        f"[{mode}] orgs={totals['organizations']} workers={totals['workers_scanned']} "
        f"people_updates={totals['people_updates']} identity_updates={totals['identity_updates']} "
        f"conflicts={totals['conflicts']} unlinked_logins={totals['unlinked_logins']} "
        f"identity_problems={totals['identity_problems']}"
    )
    for org in report["organizations"]:
        oid = org["organization_id"]
        for item in org["people_updates"]:
            print(f"  PEOPLE   [{oid}] worker={item['worker_id']} set={item['fields']}")
        for item in org["identity_updates"]:
            print(f"  IDENTITY [{oid}] user={item['user_id']} declare={item['declaration']}")
        for item in org["conflicts"]:
            print(
                f"  CONFLICT [{oid}] worker={item['worker_id']} user={item['user_id']} "
                f"field={item['field']} people={item['people_value']!r} "
                f"identity={item['identity_value']!r} ({item['reason']})"
            )
        for item in org["unlinked_logins"]:
            print(
                f"  UNLINKED [{oid}] user={item['user_id']} name={item['name']!r} "
                f"email={item['email']!r} code={item['employee_code']!r}"
            )
        for item in org["identity_problems"]:
            print(
                f"  PROBLEM  [{oid}] user={item['user_id']} field={item['field']} issue={item['issue']}"
            )


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dry-run (default) or --apply employee code/phone sync between People and Identity."
    )
    parser.add_argument(
        "--people-db-url",
        default=os.environ.get("PEOPLE_DATABASE_URL") or os.environ.get("DATABASE_URL"),
        help="People SQLAlchemy database URL (defaults to PEOPLE_DATABASE_URL or DATABASE_URL).",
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
        help="Optional organization UUID to restrict the run to one company.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write missing codes/phones instead of dry-run reporting.",
    )
    parser.add_argument(
        "--prefer",
        choices=("people", "identity"),
        default=None,
        help="Which side wins when the two employee codes differ (default: neither; report only).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of text summary.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    if not args.people_db_url:
        print("Error: --people-db-url (or PEOPLE_DATABASE_URL / DATABASE_URL) is required.", file=sys.stderr)
        return 2
    if not args.identity_url:
        print("Error: --identity-url (or IDENTITY_SERVICE_URL) is required.", file=sys.stderr)
        return 2

    report = asyncio.run(
        sync_employee_codes(
            people_db_url=args.people_db_url,
            identity_url=args.identity_url,
            internal_token=args.internal_token,
            organization_id=args.organization_id,
            apply=args.apply,
            prefer=args.prefer,
        )
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
