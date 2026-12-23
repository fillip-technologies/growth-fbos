"""The ledger: chart of accounts, journal entries, general ledger, trial balance, periods, opening balances."""
from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, require_any_permission, require_permission
from exceptions import ValidationFailedError
import permissions
from schemas.common import PageResponse
from schemas.ledger import (
    AccountCreate, AccountList, AccountRef, AccountResponse, AccountTransactions, AccountUpdate, BooksLockResponse,
    BooksLockUpdate, BooksStartResponse, BooksStartUpdate, EntryRejection, EntryReversalCreate,
    JournalEntryResponse, JournalEntrySummary, ManualEntryCreate, MoneyAccountList, OpeningBalances,
    OpeningBalancesUpdate, PeriodList, PeriodResponse, PeriodUpdate, TrialBalance,
)
from services import books_lock, books_start, chart_of_accounts, ledger_service, periods

router = APIRouter(tags=["ledger"])

CAN_READ = Depends(require_permission(permissions.LEDGER_READ))
CAN_MANAGE = Depends(require_permission(permissions.LEDGER_MANAGE))
CAN_JOURNAL = Depends(require_permission(permissions.JOURNAL_WRITE))
CAN_APPROVE = Depends(require_permission(permissions.JOURNAL_APPROVE))
CAN_CLOSE = Depends(require_permission(permissions.PERIOD_CLOSE))
CAN_LOCK = Depends(require_permission(permissions.PERIOD_LOCK))
CAN_SEE_LOCK = Depends(require_any_permission(permissions.LEDGER_READ, permissions.PERIOD_LOCK))
# Picking where money was paid from: whoever records expenses, investments or income, or reads the books.
CAN_PICK_MONEY_ACCOUNT = Depends(require_any_permission(
    permissions.LEDGER_READ, permissions.EXPENSE_WRITE, permissions.INVESTMENT_WRITE, permissions.LEDGER_MANAGE,
))


# --------------------------------------------------------------------------- accounts


@router.get("/ledger-accounts", response_model=AccountList, dependencies=[CAN_READ], summary="The chart of accounts with balances")
async def list_ledger_accounts(
    session: DatabaseSession,
    org_id: OrgId,
    active_only: bool = False,
    as_of: Optional[date] = Query(None, description="Balances on this day (all postings when not given)"),
) -> AccountList:
    return AccountList(data=await ledger_service.list_accounts(session, org_id, active_only=active_only, as_of=as_of))


@router.get(
    "/money-accounts", response_model=MoneyAccountList, dependencies=[CAN_PICK_MONEY_ACCOUNT],
    summary="Bank, cash, card and gateway accounts to pay from or receive into",
)
async def list_money_accounts(session: DatabaseSession, org_id: OrgId) -> MoneyAccountList:
    accounts, default = await ledger_service.money_accounts(session, org_id)
    return MoneyAccountList(data=[AccountRef.model_validate(a) for a in accounts], default_account_id=default)


@router.post("/ledger-accounts", response_model=AccountResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_ledger_account(body: AccountCreate, session: DatabaseSession, org_id: OrgId) -> AccountResponse:
    account = await chart_of_accounts.create_account(session, org_id, body.model_dump())
    return ledger_service.account_response(account, {})


@router.get("/ledger-accounts/{account_id}", response_model=AccountResponse, dependencies=[CAN_READ])
async def get_ledger_account(account_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> AccountResponse:
    return await ledger_service.read_account(session, org_id, account_id)


@router.patch("/ledger-accounts/{account_id}", response_model=AccountResponse, dependencies=[CAN_MANAGE])
async def update_ledger_account(account_id: uuid.UUID, body: AccountUpdate, session: DatabaseSession, org_id: OrgId) -> AccountResponse:
    changes = body.model_dump(exclude_unset=True)
    for field in ("code", "name", "account_type", "is_active"):
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, "cannot be empty")
    await chart_of_accounts.update_account(session, org_id, account_id, changes)
    return await ledger_service.read_account(session, org_id, account_id)


@router.get(
    "/ledger-accounts/{account_id}/transactions", response_model=AccountTransactions, dependencies=[CAN_READ],
    summary="The general ledger of one account, with a running balance",
)
async def get_account_transactions(
    account_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
) -> AccountTransactions:
    return await ledger_service.account_transactions(session, org_id, account_id, from_date, to_date)


# --------------------------------------------------------------------------- journal entries


@router.get("/journal-entries", response_model=PageResponse[JournalEntrySummary], dependencies=[CAN_READ])
async def list_journal_entries(
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    source_type: Optional[str] = Query(None, max_length=40, description="e.g. expense, investment, income_entry, manual_journal"),
    source_id: Optional[uuid.UUID] = None,
    account_id: Optional[uuid.UUID] = None,
    status_filter: Optional[Literal["posted", "reversed", "pending", "rejected"]] = Query(
        None, alias="status", description="Without it: the entries in the books (posted and reversed)"
    ),
    q: Optional[str] = Query(None, max_length=100, description="Matches the memo or the entry number"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = None,
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[JournalEntrySummary]:
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    rows, meta = await ledger_service.list_entries(
        session, org_id, limit=limit, cursor=cursor, page=page, from_date=from_date, to_date=to_date,
        source_type=source_type, source_id=source_id, account_id=account_id, status=status_filter, search=q,
    )
    return PageResponse(data=rows, page=meta)


@router.post(
    "/journal-entries", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_JOURNAL],
    summary="A manual journal entry (an accountant's correction)",
)
async def create_journal_entry(body: ManualEntryCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor) -> JournalEntryResponse:
    return await ledger_service.create_manual_entry(
        session, org_id, actor.user_id, body, can_approve=actor.has(permissions.JOURNAL_APPROVE)
    )


@router.get("/journal-entries/{entry_id}", response_model=JournalEntryResponse, dependencies=[CAN_READ])
async def get_journal_entry(entry_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> JournalEntryResponse:
    return await ledger_service.entry_response(session, await ledger_service.get_entry(session, org_id, entry_id))


@router.post(
    "/journal-entries/{entry_id}/reversals", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_JOURNAL], summary="Reverse a manual entry (entries made by records follow their record)",
)
async def reverse_journal_entry(
    entry_id: uuid.UUID, body: EntryReversalCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> JournalEntryResponse:
    return await ledger_service.reverse_by_hand(
        session, org_id, actor.user_id, entry_id, body.memo, can_approve=actor.has(permissions.JOURNAL_APPROVE)
    )


@router.post(
    "/journal-entries/{entry_id}/approve", response_model=JournalEntryResponse, dependencies=[CAN_APPROVE],
    summary="Post a waiting manual entry (not one's own)",
)
async def approve_journal_entry(entry_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> JournalEntryResponse:
    return await ledger_service.approve_entry(session, org_id, user_id, entry_id)


@router.post("/journal-entries/{entry_id}/reject", response_model=JournalEntryResponse, dependencies=[CAN_APPROVE])
async def reject_journal_entry(
    entry_id: uuid.UUID, body: EntryRejection, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> JournalEntryResponse:
    return await ledger_service.reject_entry(session, org_id, user_id, entry_id, body.reason.strip())


# --------------------------------------------------------------------------- reports


@router.get("/trial-balance", response_model=TrialBalance, dependencies=[CAN_READ])
async def get_trial_balance(
    session: DatabaseSession, org_id: OrgId, as_of: Optional[date] = Query(None, description="Today when not given")
) -> TrialBalance:
    return await ledger_service.trial_balance(session, org_id, as_of)


# --------------------------------------------------------------------------- periods


@router.get("/accounting-periods", response_model=PeriodList, dependencies=[CAN_READ], summary="The months of a fiscal year")
async def list_accounting_periods(
    session: DatabaseSession, org_id: OrgId, on: Optional[date] = Query(None, description="A day in the fiscal year; today when not given")
) -> PeriodList:
    rows = await periods.list_periods(session, org_id, on)
    return PeriodList(data=[PeriodResponse.model_validate(row) for row in rows])


@router.patch(
    "/accounting-periods/{period_id}", response_model=PeriodResponse, dependencies=[CAN_CLOSE],
    summary="Close a month, or open it again with a reason",
)
async def update_accounting_period(
    period_id: uuid.UUID, body: PeriodUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> PeriodResponse:
    if body.status == "closed":
        row = await periods.close_period(session, org_id, period_id, user_id)
    else:
        row = await periods.reopen_period(session, org_id, period_id, user_id, body.reason.strip())
    return PeriodResponse.model_validate(row)


# --------------------------------------------------------------------------- books lock


@router.get("/books-lock", response_model=BooksLockResponse, dependencies=[CAN_SEE_LOCK], summary="The books lock date and its history")
async def get_books_lock(session: DatabaseSession, org_id: OrgId) -> BooksLockResponse:
    return await books_lock.read(session, org_id)


@router.put("/books-lock", response_model=BooksLockResponse, dependencies=[CAN_LOCK], summary="Lock the books up to a day, or move that day")
async def put_books_lock(body: BooksLockUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> BooksLockResponse:
    return await books_lock.update(session, org_id, user_id, body)


@router.get("/books-start", response_model=BooksStartResponse, dependencies=[CAN_SEE_LOCK], summary="The books start date")
async def get_books_start(session: DatabaseSession, org_id: OrgId) -> BooksStartResponse:
    return await books_start.read(session, org_id)


@router.put(
    "/books-start", response_model=BooksStartResponse, dependencies=[CAN_LOCK],
    summary="Set or move the day the books begin; payments and expenses before it are kept as history, not posted",
)
async def put_books_start(body: BooksStartUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> BooksStartResponse:
    return await books_start.update_start_date(session, org_id, user_id, body)


# --------------------------------------------------------------------------- opening balances


@router.get("/opening-balances", response_model=OpeningBalances, dependencies=[CAN_READ])
async def get_opening_balances(session: DatabaseSession, org_id: OrgId) -> OpeningBalances:
    return await ledger_service.read_opening_balances(session, org_id)


@router.put(
    "/opening-balances", response_model=OpeningBalances, dependencies=[CAN_MANAGE],
    summary="Set (or replace) the opening balances; the difference goes to 'Opening balance adjustments'",
)
async def set_opening_balances(
    body: OpeningBalancesUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> OpeningBalances:
    return await ledger_service.set_opening_balances(session, org_id, user_id, body)
