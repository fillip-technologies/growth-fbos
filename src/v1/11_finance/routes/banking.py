"""Banking routes: money accounts and statement imports (Money plan phase 3)."""
from datetime import date
from decimal import Decimal
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, get_control_client, require_permission
import permissions
from services.control_client import ControlClient
from schemas.banking import (
    BankImportCheckResponse,
    BankImportCreate,
    BankImportResponse,
    BankImportRowResponse,
    BankImportRowsBatch,
    BankImportRun,
    BankMatchRecordType,
    BankMatchSuggestionsResponse,
    BankRuleApplyRequest,
    BankRuleApplyResponse,
    BankRuleCreate,
    BankRuleList,
    BankRuleResponse,
    BankRuleUpdate,
    BankTransactionCategorize,
    BankTransactionExclude,
    BankTransactionExpenseCreate,
    BankTransactionIncomeCreate,
    BankTransactionMatchesUpdate,
    BankTransactionPaymentCreate,
    BankTransactionResponse,
    BankTransactionStatutoryPaymentCreate,
    BankTransactionTransferCreate,
    BankTransactionVendorPaymentCreate,
    MoneyAccountCreate,
    MoneyAccountDetailsList,
    MoneyAccountResponse,
    MoneyAccountUpdate,
    MoneyTransferCreate,
    MoneyTransferResponse,
    MoneyTransferUpdate,
    ReconciliationCreate,
    ReconciliationList,
    ReconciliationResponse,
    ReconciliationUndo,
    RecordMatchesResponse,
    StatementImportFormat,
)
from schemas.common import PageResponse
from services import bank_import, bank_matching, bank_rules, bank_transactions, money_accounts, money_transfers, reconciliations
from services.expense_service import ExpenseApprovals

router = APIRouter(prefix="/banking", tags=["banking"])

CAN_READ = Depends(require_permission(permissions.BANK_READ))
CAN_WRITE = Depends(require_permission(permissions.BANK_WRITE))
CAN_RECONCILE = Depends(require_permission(permissions.BANK_RECONCILE))
CAN_PAYMENT_WRITE = Depends(require_permission(permissions.PAYMENT_WRITE))
CAN_EXPENSE_WRITE = Depends(require_permission(permissions.EXPENSE_WRITE))
CAN_INVESTMENT_WRITE = Depends(require_permission(permissions.INVESTMENT_WRITE))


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
    user_id: UserId,
) -> BankImportResponse:
    return await bank_import.run_import(session, org_id, import_id, skip_errors=body.skip_errors, user_id=user_id)


# --------------------------------------------------------------------------- transactions


@router.get(
    "/transactions",
    response_model=PageResponse[BankTransactionResponse],
    dependencies=[CAN_READ],
)
async def list_bank_transactions(
    session: DatabaseSession,
    org_id: OrgId,
    account_id: Optional[uuid.UUID] = None,
    status_filter: Optional[Literal["unreviewed", "categorized", "matched", "transfer", "excluded"]] = Query(None, alias="status"),
    direction: Optional[Literal["in", "out"]] = None,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    q: Optional[str] = Query(None, max_length=100),
    min_amount: Optional[Decimal] = Query(None, ge=0),
    max_amount: Optional[Decimal] = Query(None, ge=0),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = None,
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[BankTransactionResponse]:
    rows, meta = await bank_transactions.list_transactions(
        session,
        org_id,
        account_id=account_id,
        status=status_filter,
        direction=direction,
        from_date=from_date,
        to_date=to_date,
        search=q,
        min_amount=min_amount,
        max_amount=max_amount,
        limit=limit,
        cursor=cursor,
        page=page,
    )
    return PageResponse(data=rows, page=meta)


@router.get("/transactions/{txn_id}", response_model=BankTransactionResponse, dependencies=[CAN_READ])
async def get_bank_transaction(
    txn_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> BankTransactionResponse:
    return await bank_transactions.read_transaction(session, org_id, txn_id)


@router.put("/transactions/{txn_id}/categorize", response_model=BankTransactionResponse, dependencies=[CAN_WRITE])
async def categorize_bank_transaction(
    txn_id: uuid.UUID,
    body: BankTransactionCategorize,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_transactions.categorize_transaction(session, org_id, user_id, txn_id, if_match, body)


@router.post("/transactions/{txn_id}/exclude", response_model=BankTransactionResponse, dependencies=[CAN_WRITE])
async def exclude_bank_transaction(
    txn_id: uuid.UUID,
    body: BankTransactionExclude,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_transactions.exclude_transaction(session, org_id, user_id, txn_id, if_match, body.reason)


@router.post("/transactions/{txn_id}/reset", response_model=BankTransactionResponse, dependencies=[CAN_WRITE])
async def reset_bank_transaction(
    txn_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_transactions.reset_transaction(session, org_id, user_id, txn_id, if_match)


# --------------------------------------------------------------------------- matching & records from a line


@router.get(
    "/transactions/{txn_id}/suggestions",
    response_model=BankMatchSuggestionsResponse,
    dependencies=[CAN_READ],
)
async def get_match_suggestions(
    txn_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    q: Optional[str] = Query(None, max_length=100),
) -> BankMatchSuggestionsResponse:
    return BankMatchSuggestionsResponse(data=await bank_matching.suggestions_for_txn(session, org_id, txn_id, q=q))


@router.put(
    "/transactions/{txn_id}/matches",
    response_model=BankTransactionResponse,
    dependencies=[CAN_WRITE],
)
async def match_bank_transaction(
    txn_id: uuid.UUID,
    body: BankTransactionMatchesUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.match_transaction(session, org_id, user_id, txn_id, if_match, body.matches)


@router.delete(
    "/transactions/{txn_id}/matches",
    response_model=BankTransactionResponse,
    dependencies=[CAN_WRITE],
)
async def unmatch_bank_transaction(
    txn_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.unmatch_transaction(session, org_id, user_id, txn_id, if_match)


@router.post(
    "/transactions/{txn_id}/payment",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, CAN_PAYMENT_WRITE],
)
async def create_payment_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionPaymentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.record_payment_from_txn(session, org_id, user_id, txn_id, if_match, body)


@router.post(
    "/transactions/{txn_id}/expense",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, CAN_EXPENSE_WRITE],
)
async def create_expense_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionExpenseCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    control: ControlClient = Depends(get_control_client),
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.record_expense_from_txn(
        session, ExpenseApprovals(control, actor), txn_id, if_match, body
    )


@router.post(
    "/transactions/{txn_id}/vendor-payment",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, Depends(require_permission(permissions.BILL_PAY))],
)
async def create_vendor_payment_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionVendorPaymentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.record_vendor_payment_from_txn(session, org_id, user_id, txn_id, if_match, body)


@router.post(
    "/transactions/{txn_id}/statutory-payment",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, Depends(require_permission(permissions.STATUTORY_WRITE))],
)
async def create_statutory_payment_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionStatutoryPaymentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.record_statutory_payment_from_txn(session, org_id, user_id, txn_id, if_match, body)


@router.post(
    "/transactions/{txn_id}/income",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, CAN_INVESTMENT_WRITE],
)
async def create_income_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionIncomeCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    return await bank_matching.record_income_from_txn(session, org_id, user_id, txn_id, if_match, body)


@router.post(
    "/transactions/{txn_id}/transfer",
    response_model=BankTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_transfer_from_line(
    txn_id: uuid.UUID,
    body: BankTransactionTransferCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BankTransactionResponse:
    from services.versioning import check_version

    txn = await bank_transactions.get_transaction(session, org_id, txn_id)
    check_version(if_match, txn.version)
    bank_transactions.ensure_not_reconciled(txn)
    await money_transfers.create_and_match_from_txn(
        session,
        txn,
        other_account_id=body.other_account_id,
        user_id=user_id,
        reference=body.reference,
        memo=body.memo,
    )
    await session.commit()
    return await bank_transactions.read_transaction(session, org_id, txn.id)


# --------------------------------------------------------------------------- transfers


@router.get("/transfers", response_model=PageResponse[MoneyTransferResponse], dependencies=[CAN_READ])
async def list_transfers(
    session: DatabaseSession,
    org_id: OrgId,
    account_id: Optional[uuid.UUID] = None,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    q: Optional[str] = Query(None, max_length=100),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = None,
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[MoneyTransferResponse]:
    rows, meta = await money_transfers.list_transfers(
        session,
        org_id,
        account_id=account_id,
        from_date=from_date,
        to_date=to_date,
        search=q,
        limit=limit,
        cursor=cursor,
        page=page,
    )
    return PageResponse(data=rows, page=meta)


@router.post(
    "/transfers",
    response_model=MoneyTransferResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_transfer(
    body: MoneyTransferCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> MoneyTransferResponse:
    transfer = await money_transfers.create_transfer(session, org_id, user_id, body)
    return await money_transfers.read_transfer(session, org_id, transfer.id)


@router.get("/transfers/{transfer_id}", response_model=MoneyTransferResponse, dependencies=[CAN_READ])
async def get_transfer(
    transfer_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> MoneyTransferResponse:
    return await money_transfers.read_transfer(session, org_id, transfer_id)


@router.patch("/transfers/{transfer_id}", response_model=MoneyTransferResponse, dependencies=[CAN_WRITE])
async def update_transfer(
    transfer_id: uuid.UUID,
    body: MoneyTransferUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MoneyTransferResponse:
    return await money_transfers.update_transfer(session, org_id, user_id, transfer_id, if_match, body)


@router.delete(
    "/transfers/{transfer_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
)
async def delete_transfer(
    transfer_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> Response:
    await money_transfers.delete_transfer(session, org_id, user_id, transfer_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- rules


@router.get("/rules", response_model=BankRuleList, dependencies=[CAN_READ])
async def list_rules(
    session: DatabaseSession,
    org_id: OrgId,
    account_id: Optional[uuid.UUID] = None,
    active_only: bool = False,
) -> BankRuleList:
    return BankRuleList(data=await bank_rules.list_rules(session, org_id, account_id=account_id, active_only=active_only))


@router.post("/rules", response_model=BankRuleResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_rule(
    body: BankRuleCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> BankRuleResponse:
    return await bank_rules.create_rule(session, org_id, body)


@router.post("/rules/apply", response_model=BankRuleApplyResponse, dependencies=[CAN_WRITE])
async def apply_rules(
    body: BankRuleApplyRequest,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> BankRuleApplyResponse:
    return await bank_rules.apply_rules(session, org_id, account_id=body.account_id, user_id=user_id)


@router.get("/rules/{rule_id}", response_model=BankRuleResponse, dependencies=[CAN_READ])
async def get_rule(
    rule_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> BankRuleResponse:
    return await bank_rules.read_rule(session, org_id, rule_id)


@router.patch("/rules/{rule_id}", response_model=BankRuleResponse, dependencies=[CAN_WRITE])
async def update_rule(
    rule_id: uuid.UUID,
    body: BankRuleUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> BankRuleResponse:
    return await bank_rules.update_rule(session, org_id, rule_id, body)


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_rule(
    rule_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    await bank_rules.delete_rule(session, org_id, rule_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- matches lookup


@router.get("/matches", response_model=RecordMatchesResponse, dependencies=[CAN_READ])
async def list_record_matches(
    session: DatabaseSession,
    org_id: OrgId,
    record_type: BankMatchRecordType = Query(...),
    record_id: uuid.UUID = Query(...),
) -> RecordMatchesResponse:
    return RecordMatchesResponse(
        data=await bank_transactions.matches_for_record(session, org_id, record_type, record_id)
    )


# --------------------------------------------------------------------------- reconciliations


@router.get(
    "/accounts/{account_id}/reconciliations",
    response_model=ReconciliationList,
    dependencies=[CAN_READ],
)
async def list_account_reconciliations(
    account_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> ReconciliationList:
    return ReconciliationList(data=await reconciliations.list_reconciliations(session, org_id, account_id))


@router.post(
    "/accounts/{account_id}/reconciliations",
    response_model=ReconciliationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_RECONCILE],
)
async def start_reconciliation(
    account_id: uuid.UUID,
    body: ReconciliationCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> ReconciliationResponse:
    return await reconciliations.start_reconciliation(session, org_id, account_id, body)


@router.get(
    "/reconciliations/{reconciliation_id}",
    response_model=ReconciliationResponse,
    dependencies=[CAN_READ],
)
async def get_reconciliation(
    reconciliation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> ReconciliationResponse:
    return await reconciliations.read_reconciliation(session, org_id, reconciliation_id)


@router.post(
    "/reconciliations/{reconciliation_id}/finish",
    response_model=ReconciliationResponse,
    dependencies=[CAN_RECONCILE],
)
async def finish_reconciliation(
    reconciliation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> ReconciliationResponse:
    return await reconciliations.finish_reconciliation(session, org_id, user_id, reconciliation_id)


@router.post(
    "/reconciliations/{reconciliation_id}/undo",
    response_model=ReconciliationResponse,
    dependencies=[CAN_RECONCILE],
)
async def undo_reconciliation(
    reconciliation_id: uuid.UUID,
    body: ReconciliationUndo,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> ReconciliationResponse:
    return await reconciliations.undo_reconciliation(session, org_id, user_id, reconciliation_id, body.reason)
