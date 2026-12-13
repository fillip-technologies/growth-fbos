"""Ongoing (retainer) contracts: monthly fees, how they moved, and the month's billing (B6)."""

from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, Delivery, OrgId, require_permission
from models.contract import Contract
from schemas.contract import ContractResponse
from schemas.retainers import FeeChange, RetainerEnd, RetainerEnded, RetainerEnding, RetainerList
from services import retainer_changes
from services.retainers import list_retainers

router = APIRouter(tags=["contracts"])

CAN_READ = Depends(require_permission("revenue.contract.read"))
CAN_WRITE = Depends(require_permission("revenue.contract.write"))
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


@router.post(
    "/contracts/{contract_id}/fee-changes", response_model=ContractResponse,
    status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE],
)
async def create_fee_change(
    contract_id: uuid.UUID,
    payload: FeeChange,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ContractResponse:
    """Change a running retainer's fee from a date (upgrade or downgrade): the old fee ends the day
    before, the new one runs from the date, and only schedule lines not yet invoiced from then are
    made again. FEE_ALREADY_BILLED when that period is already invoiced."""
    contract = await retainer_changes.change_fee(session, org_id, contract_id, payload, if_match, actor.user_id)
    await session.commit()
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.get("/contracts/{contract_id}/ending", response_model=RetainerEnding, dependencies=[CAN_READ])
async def get_ending(contract_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> RetainerEnding:
    """The notice a retainer was sold with and the end it gives if notice is given today."""
    return await retainer_changes.ending(session, org_id, contract_id)


@router.put("/contracts/{contract_id}/ending", response_model=RetainerEnded, dependencies=[CAN_WRITE])
async def put_ending(
    contract_id: uuid.UUID,
    payload: RetainerEnd,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    delivery: Delivery,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> RetainerEnded:
    """End a retainer: it runs until `end_date` (default: today plus its notice). Lines not yet
    invoiced after it go, the last part month is billed for its days, and its projects' repeating
    work stops that day. Invoices already sent for later days are listed, not changed. Sending it
    again with the same date only repeats the Delivery step (when `delivery` came back failed)."""
    ended = await retainer_changes.end_retainer(session, org_id, contract_id, payload, if_match, actor.user_id)
    await session.commit()
    contract = await session.get(Contract, contract_id)
    ended.delivery = await retainer_changes.end_project_work(delivery, contract)
    response.headers["ETag"] = f'"{ended.contract.version}"'
    return ended
