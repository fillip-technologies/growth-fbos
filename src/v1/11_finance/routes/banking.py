"""Banking routes: money accounts and statement imports (Money plan phase 3)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, status

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.banking import (
    MoneyAccountCreate,
    MoneyAccountDetailsList,
    MoneyAccountResponse,
    MoneyAccountUpdate,
)
from services import money_accounts

router = APIRouter(prefix="/banking", tags=["banking"])

CAN_READ = Depends(require_permission(permissions.BANK_READ))
CAN_WRITE = Depends(require_permission(permissions.BANK_WRITE))


# --------------------------------------------------------------------------- money accounts


@router.get("/accounts", response_model=MoneyAccountDetailsList, dependencies=[CAN_READ])
async def list_money_accounts(session: DatabaseSession, org_id: OrgId) -> MoneyAccountDetailsList:
    return MoneyAccountDetailsList(data=await money_accounts.list_accounts(session, org_id))


@router.post(
    "/accounts",
    response_model=MoneyAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_money_account(
    body: MoneyAccountCreate, session: DatabaseSession, org_id: OrgId
) -> MoneyAccountResponse:
    return await money_accounts.create_account(session, org_id, body)


@router.get("/accounts/{account_id}", response_model=MoneyAccountResponse, dependencies=[CAN_READ])
async def get_money_account(
    account_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> MoneyAccountResponse:
    return await money_accounts.read_account(session, org_id, account_id)


@router.patch("/accounts/{account_id}", response_model=MoneyAccountResponse, dependencies=[CAN_WRITE])
async def update_money_account(
    account_id: uuid.UUID,
    body: MoneyAccountUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MoneyAccountResponse:
    return await money_accounts.update_account(session, org_id, account_id, if_match, body)

