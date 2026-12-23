"""Moving a month's share of advance billing to income."""
from fastapi import APIRouter, Depends

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.fixed_assets import DepreciationResult, DepreciationRunCreate
from services import deferred_income

router = APIRouter(prefix="/deferred-income", tags=["deferred income"])


@router.post("/runs", response_model=DepreciationResult,
             dependencies=[Depends(require_permission(permissions.JOURNAL_WRITE))],
             summary="Recognise income up to a finished month; months already done are skipped")
async def run(body: DepreciationRunCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId):
    posted, total = await deferred_income.run_month(session, org_id, body.month, user_id)
    await session.commit()
    return DepreciationResult(month=body.month, posted=posted, total=total)
