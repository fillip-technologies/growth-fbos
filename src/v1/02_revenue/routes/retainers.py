"""Ongoing (retainer) contracts: monthly fees, how they moved, and the month's billing (B6)."""

from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query

from dependencies import DatabaseSession, OrgId, require_permission
from schemas.retainers import RetainerList
from services.retainers import list_retainers

router = APIRouter(tags=["contracts"])

CAN_READ = Depends(require_permission("revenue.contract.read"))
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


@router.get("/retainers", response_model=RetainerList, dependencies=[CAN_READ])
async def get_retainers(
    session: DatabaseSession,
    org_id: OrgId,
    month: str = Query(..., pattern=MONTH_PATTERN, description="YYYY-MM"),
    client_id: Optional[uuid.UUID] = Query(None, description="One customer's retainers"),
) -> RetainerList:
    """Every contract with a recurring fee running in the month: its monthly fee (MRR) and the one
    the month before, new / lost / more / less, its fees, and what was billed and paid for the
    month; with the totals. Largest fee first."""
    return await list_retainers(session, org_id, month, client_id)
