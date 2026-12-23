"""
Operating expenses.

Approval: when the organization sets a threshold, an expense whose total (amount + tax) is above
it waits (`pending_approval`) on a control request (gap plan C4.2). Control picks the approver: the
head of the expense's unit up to its limit (25,000 by default), the holders of
`finance.expense.approve` above it, a delegate. Nobody decides an expense they recorded, except a
superuser (A1). Changing what was approved (amount, tax, category, date) or editing a rejected
expense sends it through the same rule again: a new request, the old one withdrawn. Only approved
expenses count in totals.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ApprovalsUnavailableError, ExpenseNotFoundError, ExpenseNotPendingError, FinanceServiceError,
    PermissionDeniedError, SelfApprovalError, ValidationFailedError,
)
import permissions
from models.banking import BankTransactionMatch
from models.finance import Expense, ExpenseCategory
from schemas.common import PageMeta
from schemas.finance import CategoryRef, ExpenseCreate, ExpenseDecision, ExpenseResponse, ExpenseUpdate, LedgerEntryRef
from services import bank_transactions, books_start, categories, chart_of_accounts, expense_notices, ledger_postings, settings_service
from services.control_client import ControlClient
from services.identity_client import Actor
from services.pagination import paginate

PENDING, APPROVED, REJECTED = "pending_approval", "approved", "rejected"
# Changing any of these on an approved expense means what was approved no longer stands.
APPROVED_FIELDS = ("amount", "tax_amount", "category_id", "expense_date")
# Money fields locked while the expense is matched to a finished reconciliation (P3-j).
RECONCILED_LOCKED_FIELDS = ("amount", "tax_amount", "expense_date", "paid_on", "paid_from_account_id", "payment_status", "currency")
REQUIRED_FIELDS = ("category_id", "description", "expense_date", "amount", "tax_amount", "currency", "payment_status")


def total_of(expense: Expense) -> Decimal:
    return Decimal(expense.amount) + Decimal(expense.tax_amount or 0)


def needs_approval(total: Decimal, threshold: Optional[Decimal]) -> bool:
    return threshold is not None and total > Decimal(threshold)


def to_response(expense: Expense, category: ExpenseCategory, ledger_entries=()) -> ExpenseResponse:
    return ExpenseResponse.model_validate(
        {
            **{column.key: getattr(expense, column.key) for column in Expense.__table__.columns},
            "category": CategoryRef.model_validate(category),
            "total": total_of(expense),
            "ledger_entries": [LedgerEntryRef.model_validate(entry) for entry in ledger_entries],
        }
    )


async def _response(session: AsyncSession, expense: Expense, category: ExpenseCategory) -> ExpenseResponse:
    entries = await ledger_postings.standing_entries(session, expense.organization_id, ledger_postings.EXPENSE, [expense.id])
    return to_response(expense, category, entries.get(expense.id, []))


async def _check_paid_from(session: AsyncSession, expense: Expense) -> None:
    if expense.paid_from_account_id is not None:
        await chart_of_accounts.money_account(session, expense.organization_id, expense.paid_from_account_id, "paid_from_account_id")


def _settle_payment(expense: Expense) -> None:
    """A paid expense has a payment date (the expense date unless given); an unpaid one has none."""
    if expense.payment_status == "paid":
        expense.paid_on = expense.paid_on or expense.expense_date
        return
    expense.paid_on = None
    expense.payment_reference = None


async def _apply_history(session: AsyncSession, expense: Expense) -> None:
    """
    History is decided by the expense's own date against the books start date, every time the date may
    have moved. A matched expense cannot become history: history stays out of bank matching. (An unpaid
    expense dated before the start but paid after it stays history: what is still owed belongs to the
    opening balances.)
    """
    was_history = bool(expense.history_only)
    start = await books_start.start_date(session, expense.organization_id)
    expense.history_only = books_start.is_history(start, expense.expense_date)
    if expense.history_only and not was_history and expense.id is not None:
        matched = await session.scalar(
            select(func.count()).select_from(BankTransactionMatch).where(
                BankTransactionMatch.organization_id == expense.organization_id,
                BankTransactionMatch.record_type == "expense",
                BankTransactionMatch.record_id == expense.id,
            )
        )
        if matched:
            raise ValidationFailedError(
                "expense_date",
                f"This expense is matched to a bank statement line, so it cannot be dated before the books start date ({start.isoformat()})",
            )


def _dates_to_post(expense: Expense) -> tuple[Optional[date], Optional[date]]:
    """The days an expense will post on: none for history (the entries it already has are checked on their own)."""
    return (None, None) if expense.history_only else (expense.expense_date, expense.paid_on)


SUBJECT_TYPE, REQUEST_TYPE = "finance.expense", "expense"


@dataclass(frozen=True)
class ExpenseApprovals:
    """Control, and who is acting (gap plan C4.2)."""

    control: Optional[ControlClient]
    actor: Actor


async def _withdraw(approvals: ExpenseApprovals, expense: Expense, reason: str) -> None:
    if expense.approval_request_id is None or expense.approval_status != PENDING:
        return
    if approvals.control is None:
        raise ApprovalsUnavailableError()
    try:
        await approvals.control.withdraw(approvals.actor, expense.approval_request_id, reason)
    except FinanceServiceError as exc:
        if exc.status_code != 404:  # control never knew it: nothing to take back
            raise


async def _raise_request(approvals: ExpenseApprovals, expense: Expense, category: Optional[ExpenseCategory]) -> uuid.UUID:
    if approvals.control is None:
        raise ApprovalsUnavailableError()
    total = total_of(expense)
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=expense.id,
        subject_version=str(expense.approval_version),
        request_type=REQUEST_TYPE,
        title=f"Expense: {expense.description[:120]} ({expense.currency} {total:,.2f})",
        context={
            "amount": float(total),
            "currency": expense.currency,
            "category": category.name if category is not None else None,
            "unit_id": str(expense.org_unit_id) if expense.org_unit_id else None,
            "project_id": str(expense.work_unit_id) if expense.work_unit_id else None,
            "work_unit_id": str(expense.work_unit_id) if expense.work_unit_id else None,
            # The recorder is control's requester: barred unless the policy allows self-approval (A1);
            # finance itself still refuses anyone but a superuser deciding their own.
            "no_approve_user_ids": [],
        },
        requester_user_id=expense.created_by,
    )
    return state.id


async def _apply_approval_rule(
    session: AsyncSession, expense: Expense, approvals: ExpenseApprovals, category: Optional[ExpenseCategory] = None
) -> None:
    """Over the threshold: a new control request (the previous one withdrawn). Control first, so a 503 changes nothing."""
    threshold = await settings_service.approval_threshold(session, expense.organization_id)
    # Old costs from before the books start are history: nothing is paid or posted, so nobody approves them.
    waits = not expense.history_only and needs_approval(total_of(expense), threshold)
    await _withdraw(approvals, expense, "The expense changed; it is approved afresh")
    expense.approval_request_id = None
    if waits:
        if expense.id is None:
            expense.id = uuid.uuid4()
        expense.approval_version = (expense.approval_version or 0) + 1
        expense.approval_request_id = await _raise_request(approvals, expense, category)
    expense.approval_status = PENDING if waits else APPROVED
    expense.decided_by = None
    expense.decided_at = None
    expense.decision_comment = None


async def get_expense(session: AsyncSession, organization_id: uuid.UUID, expense_id: uuid.UUID) -> Expense:
    expense = await session.get(Expense, expense_id)
    if expense is None or expense.organization_id != organization_id:
        raise ExpenseNotFoundError()
    return expense


async def read_expense(session: AsyncSession, organization_id: uuid.UUID, expense_id: uuid.UUID) -> ExpenseResponse:
    expense = await get_expense(session, organization_id, expense_id)
    return await _response(session, expense, await categories.get_category(session, organization_id, expense.category_id))


async def create_expense(
    session: AsyncSession, approvals: ExpenseApprovals, body: ExpenseCreate, *, commit: bool = True
) -> ExpenseResponse:
    organization_id = approvals.actor.organization_id
    category = await categories.usable_category(session, organization_id, body.category_id)
    values = body.model_dump(exclude={"project_id"})
    values["work_unit_id"] = body.resolved_work_unit_id()
    values["currency"] = body.currency or await settings_service.default_currency(session, organization_id)
    expense = Expense(
        id=uuid.uuid4(), organization_id=organization_id, created_by=approvals.actor.user_id, approval_version=0, **values
    )
    _settle_payment(expense)
    await _apply_history(session, expense)
    await _check_paid_from(session, expense)
    await ledger_postings.check_changeable(
        session, organization_id, ledger_postings.EXPENSE, None, *_dates_to_post(expense)
    )
    await _apply_approval_rule(session, expense, approvals, category)
    session.add(expense)
    await session.flush()
    await ledger_postings.sync_expense(session, expense, category, created_by=approvals.actor.user_id)
    if commit:
        await session.commit()
        await session.refresh(expense)
    return await _response(session, expense, category)


async def update_expense(
    session: AsyncSession, approvals: ExpenseApprovals, expense_id: uuid.UUID, body: ExpenseUpdate
) -> ExpenseResponse:
    organization_id = approvals.actor.organization_id
    expense = await get_expense(session, organization_id, expense_id)
    changes = body.model_dump(exclude_unset=True, exclude={"project_id"})
    if "project_id" in body.model_fields_set:
        changes["work_unit_id"] = body.resolved_work_unit_id()
    for field in REQUIRED_FIELDS:
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, "cannot be empty")
    if any(field in changes and changes[field] != getattr(expense, field) for field in RECONCILED_LOCKED_FIELDS):
        await bank_transactions.ensure_record_not_reconciled(session, organization_id, "expense", expense.id)
    if "category_id" in changes and changes["category_id"] != expense.category_id:
        await categories.usable_category(session, organization_id, changes["category_id"])

    approved_terms_changed = any(
        field in changes and changes[field] != getattr(expense, field) for field in APPROVED_FIELDS
    )
    for field, value in changes.items():
        setattr(expense, field, value)
    _settle_payment(expense)
    await _apply_history(session, expense)
    await _check_paid_from(session, expense)
    await ledger_postings.check_changeable(
        session, organization_id, ledger_postings.EXPENSE, expense.id, *_dates_to_post(expense)
    )
    category = await categories.get_category(session, organization_id, expense.category_id)
    if approved_terms_changed or expense.approval_status == REJECTED:
        await _apply_approval_rule(session, expense, approvals, category)

    await ledger_postings.sync_expense(session, expense, category, created_by=approvals.actor.user_id)
    await session.commit()
    await session.refresh(expense)
    return await _response(session, expense, category)


async def decide_expense(
    session: AsyncSession, approvals: ExpenseApprovals, expense_id: uuid.UUID, body: ExpenseDecision
) -> ExpenseResponse:
    """
    Recorded in control, which decides whether the caller is the approver; the expense is approved or
    rejected once control's request is finished (a second step keeps it pending).
    """
    actor = approvals.actor
    expense = await get_expense(session, actor.organization_id, expense_id)
    if expense.approval_status != PENDING:
        raise ExpenseNotPendingError(expense.approval_status)
    if expense.created_by == actor.user_id and not actor.is_superuser:
        raise SelfApprovalError()
    if approvals.control is None:
        raise ApprovalsUnavailableError()
    if body.decision == "approve":
        await ledger_postings.check_changeable(
            session, actor.organization_id, ledger_postings.EXPENSE, expense.id, *_dates_to_post(expense)
        )

    outcome = await _decide_in_control(session, approvals, expense, body)
    if outcome.request_completed:
        expense.approval_status = APPROVED if body.decision == "approve" else REJECTED
        expense.decided_by = actor.user_id
        expense.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
        expense.decision_comment = body.comment
    category = await categories.get_category(session, actor.organization_id, expense.category_id)
    await ledger_postings.sync_expense(session, expense, category, created_by=actor.user_id)
    await session.commit()
    await session.refresh(expense)
    if outcome.request_completed:
        expense_notices.expense_decided(actor, expense, category, body.comment)
    return await _response(session, expense, category)


async def _decide_in_control(session: AsyncSession, approvals: ExpenseApprovals, expense: Expense, body: ExpenseDecision):
    """The decision in control; an expense that waited before control did gets its request first."""
    decision = "approve" if body.decision == "approve" else "reject"
    if expense.approval_request_id is not None:
        try:
            return await approvals.control.decide(
                approvals.actor, expense.approval_request_id, decision=decision,
                subject_version=str(expense.approval_version), comment=body.comment,
            )
        except FinanceServiceError as exc:
            if exc.status_code != 404:
                raise
    category = await categories.get_category(session, expense.organization_id, expense.category_id)
    expense.approval_version = (expense.approval_version or 0) + 1
    expense.approval_request_id = await _raise_request(approvals, expense, category)
    return await approvals.control.decide(
        approvals.actor, expense.approval_request_id, decision=decision,
        subject_version=str(expense.approval_version), comment=body.comment,
    )


async def delete_expense(session: AsyncSession, approvals: ExpenseApprovals, expense_id: uuid.UUID) -> None:
    """A waiting expense takes its control request back first, so it leaves nobody's inbox empty-handed."""
    expense = await get_expense(session, approvals.actor.organization_id, expense_id)
    await bank_transactions.ensure_record_not_reconciled(session, approvals.actor.organization_id, "expense", expense.id)
    await ledger_postings.remove(
        session, expense.organization_id, ledger_postings.EXPENSE, expense.id, created_by=approvals.actor.user_id
    )
    await _withdraw(approvals, expense, "The expense was deleted")
    await session.delete(expense)
    await session.commit()


def expense_visibility_condition(actor: Actor) -> Optional[ColumnElement[bool]]:
    """
    Which expenses the caller may see under `finance.expense.read`:
    - superuser / company-wide grant -> None (all org expenses)
    - unit-scoped grant -> expenses in those units OR recorded by caller
    - own-records-only -> only expenses recorded by caller
    """
    if actor.is_superuser:
        return None
    if actor.only_own(permissions.EXPENSE_READ):
        return Expense.created_by == actor.user_id
    units = actor.units_for(permissions.EXPENSE_READ)
    if units is not None:
        return or_(Expense.org_unit_id.in_(units), Expense.created_by == actor.user_id) if units else (Expense.created_by == actor.user_id)
    return None


def _apply_expense_filters(
    query,
    *,
    visibility: Optional[ColumnElement[bool]] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    category_id: Optional[uuid.UUID] = None,
    approval_status: Optional[str] = None,
    payment_status: Optional[str] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
    search: Optional[str] = None,
):
    if visibility is not None:
        query = query.where(visibility)
    filters = {
        Expense.category_id: category_id,
        Expense.approval_status: approval_status,
        Expense.payment_status: payment_status,
        Expense.work_unit_id: work_unit_id,
        Expense.org_unit_id: org_unit_id,
    }
    for column, value in filters.items():
        if value is not None:
            query = query.where(column == value)
    if from_date:
        query = query.where(Expense.expense_date >= from_date)
    if to_date:
        query = query.where(Expense.expense_date <= to_date)
    if search:
        pattern = f"%{search.strip()}%"
        query = query.where(Expense.description.ilike(pattern) | Expense.vendor_name.ilike(pattern))
    return query


async def list_expenses(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
    visibility: Optional[ColumnElement[bool]] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    category_id: Optional[uuid.UUID] = None,
    approval_status: Optional[str] = None,
    payment_status: Optional[str] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
    search: Optional[str] = None,
) -> tuple[list[ExpenseResponse], PageMeta]:
    """Newest expense date first."""
    query = _apply_expense_filters(
        select(Expense).where(Expense.organization_id == organization_id),
        visibility=visibility,
        from_date=from_date,
        to_date=to_date,
        category_id=category_id,
        approval_status=approval_status,
        payment_status=payment_status,
        work_unit_id=work_unit_id,
        org_unit_id=org_unit_id,
        search=search,
    )

    rows, meta = await paginate(
        session, query, Expense, limit, cursor, order_by=Expense.expense_date, descending=True, page=page
    )
    by_id = {c.id: c for c in await categories.list_categories(session, organization_id, active_only=False)}
    entries = await ledger_postings.standing_entries(session, organization_id, ledger_postings.EXPENSE, [row.id for row in rows])
    return [to_response(row, by_id[row.category_id], entries.get(row.id, [])) for row in rows], meta


async def list_expense_report_rows(
    session: AsyncSession,
    organization_id: uuid.UUID,
    actor: Actor,
    *,
    identity,
    delivery=None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    category: Optional[str] = None,
    department: Optional[str] = None,
    project: Optional[str] = None,
    status: Optional[str] = None,
    after: Optional[str] = None,
    limit: int = 500,
) -> tuple[list[dict], Optional[str]]:
    if not actor.has(permissions.EXPENSE_READ):
        raise PermissionDeniedError(permissions.EXPENSE_READ)
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to_date", "'to_date' must be on or after 'from_date'")

    visibility = expense_visibility_condition(actor)
    category_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None

    query = _apply_expense_filters(
        select(Expense, ExpenseCategory.name.label("category_name"))
        .join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
        .where(Expense.organization_id == organization_id, Expense.history_only.is_(False)),
        visibility=visibility,
        from_date=from_date,
        to_date=to_date,
        approval_status=status.strip() if status and status.strip() else None,
    )

    if category and category.strip():
        raw_cat = category.strip()
        try:
            category_id = uuid.UUID(raw_cat)
        except ValueError:
            needle = raw_cat.lower()
            query = query.where(
                or_(
                    func.lower(ExpenseCategory.name).contains(needle, autoescape=True),
                    func.lower(ExpenseCategory.code).contains(needle, autoescape=True),
                )
            )
        else:
            query = query.where(Expense.category_id == category_id)

    if department and department.strip():
        raw_dept = department.strip()
        try:
            org_unit_id = uuid.UUID(raw_dept)
        except ValueError:
            base_vis = select(Expense.org_unit_id).where(Expense.organization_id == organization_id, Expense.org_unit_id.is_not(None))
            if visibility is not None:
                base_vis = base_vis.where(visibility)
            distinct_units = [u for u in (await session.execute(base_vis.distinct())).scalars().all() if u is not None]
            unit_map = await identity.org_units(organization_id, distinct_units)
            needle = raw_dept.lower()
            matching = [
                uid for uid, unit in unit_map.items()
                if needle in unit.name.lower() or (unit.code and needle in unit.code.lower())
            ]
            query = query.where(Expense.org_unit_id.in_(matching))
        else:
            query = query.where(Expense.org_unit_id == org_unit_id)

    if project and project.strip():
        raw_proj = project.strip()
        try:
            work_unit_id = uuid.UUID(raw_proj)
        except ValueError:
            if delivery is not None:
                base_vis = select(Expense.work_unit_id).where(Expense.organization_id == organization_id, Expense.work_unit_id.is_not(None))
                if visibility is not None:
                    base_vis = base_vis.where(visibility)
                distinct_projects = [p for p in (await session.execute(base_vis.distinct())).scalars().all() if p is not None]
                proj_map = await delivery.work_unit_names(organization_id, distinct_projects)
                needle = raw_proj.lower()
                matching = [pid for pid, pname in proj_map.items() if needle in pname.lower()]
                query = query.where(Expense.work_unit_id.in_(matching))
            else:
                query = query.where(Expense.work_unit_id.in_([]))
        else:
            query = query.where(Expense.work_unit_id == work_unit_id)

    if after:
        try:
            after_id = uuid.UUID(after)
        except ValueError as exc:
            raise ValidationFailedError("after", "Invalid 'after' cursor.") from exc
        query = query.where(Expense.id > after_id)

    raw_rows = (await session.execute(query.order_by(Expense.id.asc()).limit(limit + 1))).all()
    has_more = len(raw_rows) > limit
    page_rows = raw_rows[:limit]
    next_after = str(page_rows[-1][0].id) if has_more and page_rows else None

    if not page_rows:
        return [], None

    unit_ids = [exp.org_unit_id for exp, _ in page_rows if exp.org_unit_id is not None]
    unit_names = await identity.org_units(organization_id, unit_ids) if unit_ids else {}

    submitter_ids = [exp.created_by for exp, _ in page_rows if exp.created_by is not None]
    submitter_names = await identity.people_names(organization_id, submitter_ids) if submitter_ids else {}

    work_unit_ids = [exp.work_unit_id for exp, _ in page_rows if exp.work_unit_id is not None]
    project_names = await delivery.work_unit_names(organization_id, work_unit_ids) if work_unit_ids and delivery is not None else {}

    rows = [
        {
            "expense_date": exp.expense_date.isoformat(),
            "category_name": category_name,
            "description": exp.description,
            "vendor_name": exp.vendor_name,
            "amount": float(round(Decimal(str(exp.amount)), 2)),
            "tax_amount": float(round(Decimal(str(exp.tax_amount or 0)), 2)),
            "currency": exp.currency,
            "project_name": project_names.get(exp.work_unit_id) if exp.work_unit_id else None,
            "department_name": unit_names[exp.org_unit_id].name if exp.org_unit_id and exp.org_unit_id in unit_names else None,
            "approval_status": exp.approval_status,
            "payment_status": exp.payment_status,
            "paid_on": exp.paid_on.isoformat() if exp.paid_on else None,
            "submitted_by_name": submitter_names.get(exp.created_by),
        }
        for exp, category_name in page_rows
    ]
    return rows, next_after
