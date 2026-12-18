"""
Executive consolidated departments screen (`GET /screens/departments`): one row per top-level
department across the caller's companies, combining Delivery, Management (KPIs and budgets), and People.
"""

import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional
import uuid

import httpx

from config import settings
import permissions
from schemas.ceo import OrganizationRef, Period
from schemas.departments import (
    DepartmentRow,
    DepartmentsScreen,
    DepartmentSources,
    DepartmentSourceStatus,
)
from services.ceo_screen import section_state
from services.ceo_service import companies_of, resolve_period
from services.ceo_sources import DELIVERY_PATH, NOT_ASKED, SourceResult, SummaryReader
from services.identity_client import Actor, IdentityClient, Organization

ORG_UNITS_PATH = "/api/identity/v1/org-units"
WORKERS_SUMMARY_PATH = "/api/people/v1/workers/summary"
FISCAL_YEARS_PATH = "/api/management/v1/fiscal-years"
PLANNING_PERIODS_PATH = "/api/management/v1/planning-periods"
KPI_RESULTS_PATH = "/api/management/v1/kpi-results"
BUDGETS_SUMMARY_PATH = "/api/management/v1/budgets/summary"

_PERIOD_TYPE_PRIORITY = {"quarter": 0, "month": 1, "half": 2, "year": 3}


@dataclass
class OrgDepartmentData:
    units: SourceResult
    delivery: SourceResult
    people: SourceResult
    budget: SourceResult
    management: SourceResult
    kpi_results: dict[uuid.UUID, SourceResult]


def _top_level_departments(
    raw_units: list[dict[str, Any]],
    delivery_depts: list[dict[str, Any]],
) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, uuid.UUID]]:
    """
    Returns `(dept_names, unit_to_dept)` for top-level departments (units of type `department`
    with no `department` ancestor). Falls back to Delivery's `departments` list if Identity units
    are unavailable.
    """
    active_by_id: dict[uuid.UUID, dict[str, Any]] = {}
    for row in raw_units:
        if row.get("status") == "inactive":
            continue
        try:
            uid = uuid.UUID(str(row["id"]))
        except (KeyError, ValueError):
            continue
        active_by_id[uid] = row

    dept_names: dict[uuid.UUID, str] = {}
    unit_to_dept: dict[uuid.UUID, uuid.UUID] = {}

    for uid in active_by_id:
        chain: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        cur: Optional[uuid.UUID] = uid
        while cur is not None and cur not in seen and cur in active_by_id:
            seen.add(cur)
            chain.append(cur)
            raw_parent = active_by_id[cur].get("parent_id")
            try:
                cur = uuid.UUID(str(raw_parent)) if raw_parent else None
            except ValueError:
                cur = None
        # Walk root -> leaf so the outermost `department` wins.
        for anc_id in reversed(chain):
            anc = active_by_id[anc_id]
            if anc.get("unit_type") == "department":
                dept_names[anc_id] = anc.get("name") or str(anc_id)
                unit_to_dept[uid] = anc_id
                break

    for d in delivery_depts:
        try:
            did = uuid.UUID(str(d["unit_id"]))
        except (KeyError, ValueError):
            continue
        if did not in dept_names:
            dept_names[did] = d.get("name") or str(did)
            unit_to_dept.setdefault(did, did)

    return dept_names, unit_to_dept


def _own_unit_results(results: list[dict[str, Any]], unit_id: uuid.UUID) -> list[dict[str, Any]]:
    """
    The department's own KPI results. Management's `unit_id` filter matches every scope naming the
    unit, so a target for one person filed under it comes back too: that one is the person's.
    """
    own = []
    for r in results:
        scope = r.get("scope") or {}
        if scope.get("user_id") or str(scope.get("unit_id")) != str(unit_id):
            continue
        own.append(r)
    return own


def _pick_covering(items: list[dict[str, Any]], target_iso: str, *, prefer_period_type: bool = False) -> Optional[dict[str, Any]]:
    covering = [
        item
        for item in items
        if str(item.get("start_date", "")) <= target_iso <= str(item.get("end_date", ""))
    ]
    if not covering:
        return None
    if prefer_period_type:
        covering.sort(
            key=lambda p: (_PERIOD_TYPE_PRIORITY.get(p.get("period_type"), 9), str(p.get("start_date", "")))
        )
    else:
        covering.sort(key=lambda y: str(y.get("start_date", "")))
    return covering[0]


async def _read_org(
    reader: SummaryReader,
    org_id: uuid.UUID,
    period: Period,
    with_financials: bool,
) -> OrgDepartmentData:
    period_params = {"from": period.from_date.isoformat(), "to": period.to_date.isoformat()}
    units_call = reader.get_all(settings.identity_service_url, ORG_UNITS_PATH, {}, org_id)
    delivery_call = reader.get(
        settings.delivery_service_url, DELIVERY_PATH, {**period_params, "departments": "true"}, org_id
    )
    people_call = reader.get(settings.people_service_url, WORKERS_SUMMARY_PATH, {}, org_id)
    years_call = reader.get_all(settings.management_service_url, FISCAL_YEARS_PATH, {}, org_id)

    units_res, delivery_res, people_res, years_res = await asyncio.gather(
        units_call, delivery_call, people_call, years_call
    )

    raw_units = (units_res.data or {}).get("data", []) if units_res.ok else []
    delivery_depts = ((delivery_res.data or {}).get("departments") or []) if delivery_res.ok else []
    dept_names, _ = _top_level_departments(raw_units, delivery_depts)

    to_iso = period.to_date.isoformat()
    management_status = years_res
    kpi_results: dict[uuid.UUID, SourceResult] = {}

    fy = _pick_covering((years_res.data or {}).get("data", []), to_iso) if years_res.ok else None
    # The budgets of the fiscal year the period ends in (Management's default is today's year).
    budget_res = (
        await reader.get(
            settings.management_service_url,
            BUDGETS_SUMMARY_PATH,
            {"fiscal_year_id": str(fy["id"])} if fy else {},
            org_id,
        )
        if with_financials
        else NOT_ASKED
    )
    if years_res.ok:
        if fy is None:
            management_status = SourceResult("not_set_up")
        else:
            periods_res = await reader.get_all(
                settings.management_service_url,
                PLANNING_PERIODS_PATH,
                {"fiscal_year_id": str(fy["id"])},
                org_id,
            )
            management_status = periods_res
            if periods_res.ok:
                covering_period = _pick_covering(
                    (periods_res.data or {}).get("data", []), to_iso, prefer_period_type=True
                )
                if covering_period is None:
                    management_status = SourceResult("not_set_up")
                elif dept_names:
                    dept_ids = list(dept_names)
                    kpi_calls = await asyncio.gather(
                        *(
                            reader.get_all(
                                settings.management_service_url,
                                KPI_RESULTS_PATH,
                                {"period_id": str(covering_period["id"]), "unit_id": str(did)},
                                org_id,
                            )
                            for did in dept_ids
                        )
                    )
                    kpi_results = dict(zip(dept_ids, kpi_calls))
                    ok_kpis = [r for r in kpi_calls if r.ok]
                    if not ok_kpis:
                        state = section_state(kpi_calls)
                        management_status = SourceResult(state["reason"])
                    else:
                        management_status = SourceResult("ok")

    return OrgDepartmentData(
        units=units_res,
        delivery=delivery_res,
        people=people_res,
        budget=budget_res,
        management=management_status,
        kpi_results=kpi_results,
    )


def _source_status(results: list[SourceResult]) -> DepartmentSourceStatus:
    state = section_state(results)
    return DepartmentSourceStatus(available=state["available"], reason=state.get("reason"))


def build_departments_screen(
    *,
    period: Period,
    organizations: list[Organization],
    per_org: dict[uuid.UUID, OrgDepartmentData],
) -> DepartmentsScreen:
    rows: list[DepartmentRow] = []

    for org in organizations:
        data = per_org[org.id]
        raw_units = (data.units.data or {}).get("data", []) if data.units.ok else []
        delivery_depts = ((data.delivery.data or {}).get("departments") or []) if data.delivery.ok else []
        dept_names, unit_to_dept = _top_level_departments(raw_units, delivery_depts)

        delivery_by_dept: dict[uuid.UUID, dict[str, Any]] = {}
        if data.delivery.ok:
            for d in delivery_depts:
                try:
                    delivery_by_dept[uuid.UUID(str(d["unit_id"]))] = d
                except (KeyError, ValueError):
                    continue

        headcount_by_dept: dict[uuid.UUID, int] = {}
        if data.people.ok:
            for item in (data.people.data or {}).get("by_unit") or []:
                raw_uid = item.get("unit_id")
                if not raw_uid:
                    continue
                try:
                    uid = uuid.UUID(str(raw_uid))
                except ValueError:
                    continue
                dept_id = unit_to_dept.get(uid)
                if dept_id is not None:
                    headcount_by_dept[dept_id] = headcount_by_dept.get(dept_id, 0) + int(item.get("count") or 0)

        budget_by_dept: dict[uuid.UUID, tuple[float, float, set]] = {}
        if data.budget.ok:
            for b in (data.budget.data or {}).get("budgets") or []:
                raw_uid = b.get("scope_unit_id")
                if not raw_uid:
                    continue
                try:
                    uid = uuid.UUID(str(raw_uid))
                except ValueError:
                    continue
                dept_id = unit_to_dept.get(uid)
                if dept_id is None:
                    continue
                prev_app, prev_act, currencies = budget_by_dept.get(dept_id, (0.0, 0.0, set()))
                budget_by_dept[dept_id] = (
                    prev_app + float(b.get("approved") or 0),
                    prev_act + float(b.get("actual") or 0),
                    currencies | {b.get("currency")},
                )

        for dept_id, dept_name in dept_names.items():
            deliv = delivery_by_dept.get(dept_id)
            delivery_ok = data.delivery.ok and data.delivery.data is not None and data.delivery.data.get("departments") is not None

            kpi_res = data.kpi_results.get(dept_id)
            kpi_avg: Optional[float] = None
            kpis_red: Optional[int] = None
            if kpi_res is not None and kpi_res.ok:
                results_list = _own_unit_results((kpi_res.data or {}).get("data") or [], dept_id)
                achievements = [
                    float(r["achievement_pct"])
                    for r in results_list
                    if r.get("achievement_pct") is not None
                ]
                kpi_avg = round(sum(achievements) / len(achievements), 1) if achievements else None
                kpis_red = sum(1 for r in results_list if r.get("status") == "red")

            budget_pct: Optional[float] = None
            if data.budget.ok and dept_id in budget_by_dept:
                approved, actual, currencies = budget_by_dept[dept_id]
                # Amounts in different currencies can't be added: no share rather than a wrong one.
                if approved > 0 and len(currencies) == 1:
                    budget_pct = round(actual / approved * 100, 1)

            rows.append(
                DepartmentRow(
                    organization_id=org.id,
                    unit_id=dept_id,
                    name=dept_name,
                    headcount=headcount_by_dept.get(dept_id, 0) if data.people.ok else None,
                    open_tasks=int(deliv["open"]) if (delivery_ok and deliv) else (0 if delivery_ok else None),
                    overdue=int(deliv["overdue"]) if (delivery_ok and deliv) else (0 if delivery_ok else None),
                    finished=int(deliv["finished"]) if (delivery_ok and deliv) else (0 if delivery_ok else None),
                    time_limit_met_pct=deliv.get("met_pct") if (delivery_ok and deliv) else None,
                    kpi_average_pct=kpi_avg,
                    kpis_red=kpis_red,
                    budget_spent_pct=budget_pct,
                )
            )

    rows.sort(
        key=lambda r: (
            -(r.overdue if r.overdue is not None else -1),
            r.time_limit_met_pct is None,
            r.time_limit_met_pct if r.time_limit_met_pct is not None else 0.0,
            -(r.kpis_red if r.kpis_red is not None else -1),
            r.name.lower(),
        )
    )

    delivery_results = [
        per_org[o.id].delivery
        if not (per_org[o.id].delivery.ok and (per_org[o.id].delivery.data or {}).get("departments") is None)
        else SourceResult("unavailable")
        for o in organizations
    ]

    return DepartmentsScreen(
        period=period,
        time_limits_truncated=any(
            per_org[o.id].delivery.ok and bool((per_org[o.id].delivery.data or {}).get("departments_truncated"))
            for o in organizations
        ),
        organizations=[OrganizationRef(id=o.id, name=o.name, relationship=o.relationship) for o in organizations],
        departments=rows,
        sources=DepartmentSources(
            delivery=_source_status(delivery_results),
            management=_source_status([per_org[o.id].management for o in organizations]),
            people=_source_status([per_org[o.id].people for o in organizations]),
            budget=_source_status([per_org[o.id].budget for o in organizations]),
        ),
    )


async def load_departments_screen(
    actor: Actor,
    authorization: str,
    identity: IdentityClient,
    http: httpx.AsyncClient,
    from_date: Optional[date],
    to_date: Optional[date],
) -> DepartmentsScreen:
    period, _ = resolve_period(from_date, to_date, date.today())
    organizations = await companies_of(actor, authorization, identity)
    with_financials = actor.has(permissions.CEO_DASHBOARD_FINANCIALS)
    reader = SummaryReader(http, authorization)
    results = await asyncio.gather(*(_read_org(reader, org.id, period, with_financials) for org in organizations))
    per_org = dict(zip((org.id for org in organizations), results))
    return build_departments_screen(period=period, organizations=organizations, per_org=per_org)
