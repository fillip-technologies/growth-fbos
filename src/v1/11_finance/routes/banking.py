"""Banking routes: money accounts and statement imports (Money plan phase 3)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, status

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.banking import (
    BankImportCheckResponse,
    BankImportCreate,
    BankImportResponse,
    BankImportRowResponse,
    BankImportRowsBatch,
    BankImportRun,
    MoneyAccountCreate,
    MoneyAccountDetailsList,
    MoneyAccountResponse,
    MoneyAccountUpdate,
    StatementImportFormat,
)
from schemas.common import PageResponse
from services import bank_import, money_accounts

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


# --------------------------------------------------------------------------- statement imports


@router.get("/imports/format", response_model=StatementImportFormat, dependencies=[CAN_READ])
async def get_import_format() -> StatementImportFormat:
    return bank_import.FORMAT


@router.post(
    "/accounts/{account_id}/imports",
    response_model=BankImportResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def start_statement_import(
    account_id: uuid.UUID,
    body: BankImportCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> BankImportResponse:
    return await bank_import.start_import(session, org_id, user_id, account_id, body)


@router.post(
    "/imports/{import_id}/rows",
    response_model=BankImportCheckResponse,
    dependencies=[CAN_WRITE],
)
async def check_statement_import_rows(
    import_id: uuid.UUID,
    body: BankImportRowsBatch,
    session: DatabaseSession,
    org_id: OrgId,
) -> BankImportCheckResponse:
    job, rows = await bank_import.check_rows(session, org_id, import_id, body.rows)
    return BankImportCheckResponse(bank_import=job, rows=rows)


@router.get("/imports/{import_id}", response_model=BankImportResponse, dependencies=[CAN_READ])
async def get_statement_import(
    import_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> BankImportResponse:
    return bank_import.to_response(await bank_import.get_import(session, org_id, import_id))


@router.get(
    "/imports/{import_id}/rows",
    response_model=PageResponse[BankImportRowResponse],
    dependencies=[CAN_READ],
)
async def list_statement_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    problem: Optional[str] = Query(None, description="Filter: error | warning | duplicate | new"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
) -> PageResponse[BankImportRowResponse]:
    rows, meta = await bank_import.list_import_rows(session, org_id, import_id, problem=problem, page=page, limit=limit)
    return PageResponse(data=rows, page=meta)


@router.post("/imports/{import_id}/run", response_model=BankImportResponse, dependencies=[CAN_WRITE])
async def run_statement_import(
    import_id: uuid.UUID,
    body: BankImportRun,
    session: DatabaseSession,
    org_id: OrgId,
) -> BankImportResponse:
    return await bank_import.run_import(session, org_id, import_id, skip_errors=body.skip_errors)
