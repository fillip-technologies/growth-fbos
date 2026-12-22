"""Money dashboard route: one call returning permission-scoped overview tiles."""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query

from dependencies import CurrentActor, DatabaseSession, require_any_permission
import permissions
from schemas.dashboard import MoneyDashboard
from services import money_dashboard

router = APIRouter(tags=["dashboard"])

CAN_DASHBOARD = Depends(require_any_permission(
    permissions.BANK_READ,
    permissions.INVOICE_READ,
    permissions.BILL_READ,
    permissions.LEDGER_READ,
    permissions.SUBSCRIPTION_READ,
))


@router.get(
    "/dashboard",
    response_model=MoneyDashboard,
    dependencies=[CAN_DASHBOARD],
    summary="Money overview dashboard (each tile honours its own permission)",
)
async def get_money_dashboard(
    session: DatabaseSession,
    actor: CurrentActor,
    as_of: Optional[date] = Query(None, description="Today when not given"),
) -> MoneyDashboard:
    return await money_dashboard.build_dashboard(session, actor, as_of=as_of)
