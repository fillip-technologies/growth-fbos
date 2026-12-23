from datetime import date
from typing import Annotated, Optional

import httpx
from fastapi import APIRouter, Depends, Header, Query
import uuid

from dependencies import Authorization, CurrentActor, get_bearer_token, get_http_client, get_identity_client, require_permission
from schemas.inbox import Inbox
from schemas.my_work import MyWorkResponse, MyWorkSource
from services.approvals_inbox import load_inbox
from services.my_work import load_my_work
from schemas.project_money import CustomerMoney, ProjectMoney
from schemas.project_profit import ProjectProfit
from services.project_money import Flags, load_customer_money, load_project_money
from services.project_profit import load_project_profit
from schemas.retainers import RetainersScreen
from services.retainers_screen import load_retainers
import permissions
from schemas.ceo import CeoScreen
from schemas.departments import DepartmentsScreen
from schemas.home import HomeSummary
from services.aggregation_service import aggregation_service
from services.ceo_service import load_ceo_screen
from services.departments_screen import load_departments_screen
from services.identity_client import Actor, IdentityClient

router = APIRouter()


@router.get("/home", response_model=HomeSummary, tags=["aggregated-screens"])
async def get_home_summary(token: str = Depends(get_bearer_token)) -> HomeSummary:
    return await aggregation_service.get_home_summary(token)


@router.get("/screens/ceo", response_model=CeoScreen, tags=["aggregated-screens"])
async def get_ceo_screen(
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.CEO_DASHBOARD_READ))],
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    from_date: Optional[date] = Query(None, alias="from", description="First day; defaults to the 1st of this month"),
    to_date: Optional[date] = Query(None, alias="to", description="Last day; defaults to today"),
    compare: str = Query("previous_period", pattern="^previous_period$", description="What to compare with"),
) -> CeoScreen:
    """The CEO Command Center: every company's revenue, delivery, people, health, costs and alerts,
    added up, each card with the period before. Sensitive figures need the financials permission."""
    return await load_ceo_screen(actor, authorization, identity, http, from_date, to_date)


@router.get("/screens/departments", response_model=DepartmentsScreen, tags=["aggregated-screens"])
async def get_departments_screen(
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.CEO_DASHBOARD_READ))],
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    from_date: Optional[date] = Query(None, alias="from", description="First day; defaults to the 1st of this month"),
    to_date: Optional[date] = Query(None, alias="to", description="Last day; defaults to today"),
) -> DepartmentsScreen:
    """Consolidated department view across every active company: headcount, task workload,
    time-limit rate, KPI attainment, and budget spent."""
    return await load_departments_screen(actor, authorization, identity, http, from_date, to_date)


@router.get("/screens/projects/{project_id}/profit", response_model=ProjectProfit, tags=["aggregated-screens"])
async def get_project_profit(
    project_id: uuid.UUID,
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.PROJECT_PROFIT_READ))],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    from_month: Optional[str] = Query(None, alias="from", description="First month, YYYY-MM; defaults to five months back"),
    to_month: Optional[str] = Query(None, alias="to", description="Last month, YYYY-MM; defaults to this month (24 at most)"),
) -> ProjectProfit:
    """
    A project's money month by month (retainer plan B5): fees billed and ad spend billed back,
    against cost entries, approved project expenses and ad spend we paid, with the profit. Each
    service checks the caller's own access; `sources` says which parts were read, and profit is
    null unless all were.
    """
    return await load_project_profit(
        http, authorization, x_organization_id or actor.organization_id, project_id, from_month, to_month, date.today(),
        actor.has(permissions.FINANCE_EXPENSE_READ),
    )


def _money_flags(actor: Actor) -> Flags:
    """What the caller may see, from the permissions Identity gave the gateway for them."""
    return Flags(
        see_expenses=actor.has(permissions.FINANCE_EXPENSE_READ), see_pay=actor.has(permissions.PEOPLE_COMPENSATION_READ),
    )


@router.get("/screens/projects/{project_id}/money", response_model=ProjectMoney, tags=["aggregated-screens"])
async def get_project_money(
    project_id: uuid.UUID,
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.PROJECT_PROFIT_READ))],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
) -> ProjectMoney:
    """
    A project's money over its whole life: income before GST and the GST on it, what was received and is due (with GST,
    TDS counted as received), costs split into books, history-only expenses, ad spend we paid and team cost, then profit
    and margin. Needs insight.project_profit.read and the caller's own access to the project. Expenses need
    finance.expense.read; each person's team cost needs people.compensation.read, otherwise only the team total and the
    number of people. A part that can't be read is null and hides the profit; `problems` says why in plain words.
    """
    return await load_project_money(http, authorization, x_organization_id or actor.organization_id, project_id, _money_flags(actor))


@router.get("/screens/customers/{client_id}/project-money", response_model=CustomerMoney, tags=["aggregated-screens"])
async def get_customer_project_money(
    client_id: uuid.UUID,
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.PROJECT_PROFIT_READ))],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
) -> CustomerMoney:
    """
    The customer's projects (the ones the caller may see, at most 200) with the same figures as a project's money, a
    total only when every project is fully known and in one currency, and the customer's payments that belong to no
    project. A fixed number of calls whatever the number of projects. Never shows a person's team cost.
    """
    return await load_customer_money(http, authorization, x_organization_id or actor.organization_id, client_id, _money_flags(actor))


@router.get("/screens/retainers", response_model=RetainersScreen, tags=["aggregated-screens"])
async def get_retainers_screen(
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.RETAINERS_READ))],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    month: Optional[str] = Query(None, description="YYYY-MM; defaults to this month"),
) -> RetainersScreen:
    """
    Every ongoing (retainer) contract in the month: its monthly fee (MRR) and how it moved, what
    was billed and paid, how the month's work is going on its projects, and with
    insight.project_profit.read the month's profit. The totals are MRR now and the month before,
    new, lost, raised and lowered fees.
    """
    return await load_retainers(
        http, authorization, x_organization_id or actor.organization_id, month,
        actor.has(permissions.PROJECT_PROFIT_READ), date.today(), actor.has(permissions.FINANCE_EXPENSE_READ),
    )


@router.get("/approvals/inbox", response_model=Inbox, tags=["aggregated-screens"])
async def get_approvals_inbox(
    authorization: Authorization,
    actor: CurrentActor,
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    kind: Optional[str] = Query(None, description="Only one kind, e.g. finance.expense, delivery.task, people.role_change"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> Inbox:
    """
    Everything waiting for the caller's decision, from approvals, task reviews and role changes,
    oldest first, with the total (gap plan C4.1). Every signed-in user: it shows only their own
    items, and each service applies its own rules to the caller's token. `sources` says which
    parts answered.
    """
    return await load_inbox(http, authorization, x_organization_id or actor.organization_id, kind, limit, offset)


@router.get("/my-work", response_model=MyWorkResponse, tags=["aggregated-screens"])
async def get_my_work(
    authorization: Authorization,
    actor: CurrentActor,
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    source: Optional[MyWorkSource] = Query(None, description="sales, hiring, projects, or decisions"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> MyWorkResponse:
    """
    Unified My Work list (T5-5 / W-T1): combines open assigned tasks, live Control approvals,
    People role-change decisions, and Delivery task reviews using the caller's own token.
    """
    return await load_my_work(http, authorization, x_organization_id or actor.organization_id, source, limit, offset)
