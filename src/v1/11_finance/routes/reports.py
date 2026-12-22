"""Financial statement report routes: profit and loss, balance sheet."""
from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.reports import BalanceSheet, CompareMode, ProfitAndLoss
from services import financial_statements

router = APIRouter(prefix="/reports", tags=["reports"])

CAN_READ = Depends(require_permission(permissions.LEDGER_READ))


@router.get(
    "/profit-and-loss",
    response_model=ProfitAndLoss,
    dependencies=[CAN_READ],
    summary="Profit and loss statement from posted journal lines",
)
async def get_profit_and_loss(
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    compare: CompareMode = Query("none"),
    work_unit_id: Optional[uuid.UUID] = Query(None),
    org_unit_id: Optional[uuid.UUID] = Query(None),
) -> ProfitAndLoss:
    return await financial_statements.profit_and_loss(
        session, org_id, from_date, to_date,
        compare=compare, work_unit_id=work_unit_id, org_unit_id=org_unit_id,
    )


@router.get(
    "/balance-sheet",
    response_model=BalanceSheet,
    dependencies=[CAN_READ],
    summary="Balance sheet from posted journal lines",
)
async def get_balance_sheet(
    session: DatabaseSession,
    org_id: OrgId,
    as_of: Optional[date] = Query(None),
    compare_as_of: Optional[date] = Query(None),
) -> BalanceSheet:
    return await financial_statements.balance_sheet(
        session, org_id, as_of, compare_as_of=compare_as_of,
    )
