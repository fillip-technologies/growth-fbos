"""
Matching statement lines to records that already posted, creating records from a line,
and suggesting candidates.

Matching writes NO new journal entry. When a payment, expense, income entry or investment
posted to a different money account, P3-a moves that record to this statement's account and
re-syncs its existing entry (reversal + new entry) in the same transaction.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.money import ZERO, to_decimal
from models.banking import (
    BankTransaction,
    BankTransactionMatch,
    BankTransactionSplit,
    MoneyAccount,
    MoneyTransfer,
)
from models.customer import Customer
from models.finance import Expense, IncomeEntry, Investment
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from models.payment import Payment
from schemas.banking import (
    BankMatchCandidate,
    BankTransactionExpenseCreate,
    BankTransactionIncomeCreate,
    BankTransactionMatchInput,
    BankTransactionPaymentCreate,
    BankTransactionResponse,
)
from schemas.common import Money
from schemas.finance import ExpenseCreate, IncomeCreate
from schemas.payment import PaymentCreate
from services import (
    bank_transactions,
    books_start,
    categories,
    expense_service,
    investment_service,
    ledger_postings,
    sales_postings,
)
from services.expense_service import ExpenseApprovals
from services.payment_service import PaymentService
from services.posting import POSTED, sync_source
from services.versioning import check_version

_DATE_WINDOW_DAYS = 7
_MAX_SUGGESTIONS = 10
_OWN_SOURCE_TYPES = frozenset({
    "payment",
    "expense",
    "income_entry",
    "investment",
    "money_transfer",
    "bank_transaction",
    "vendor_payment",
    "statutory_payment",
})


# --------------------------------------------------------------------------- already-matched sums


async def _matched_totals_by_direction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    direction: str,
    *,
    exclude_txn_id: Optional[uuid.UUID] = None,
) -> dict[tuple[str, uuid.UUID], Decimal]:
    query = (
        select(
            BankTransactionMatch.record_type,
            BankTransactionMatch.record_id,
            func.coalesce(func.sum(BankTransactionMatch.amount), 0),
        )
        .join(BankTransaction, BankTransaction.id == BankTransactionMatch.bank_transaction_id)
        .where(
            BankTransactionMatch.organization_id == organization_id,
            BankTransaction.direction == direction,
        )
        .group_by(BankTransactionMatch.record_type, BankTransactionMatch.record_id)
    )
    if exclude_txn_id is not None:
        query = query.where(BankTransactionMatch.bank_transaction_id != exclude_txn_id)
    rows = (await session.execute(query)).all()
    return {(rtype, rid): to_decimal(total) for rtype, rid, total in rows}


async def _matched_for_record(
    session: AsyncSession,
    organization_id: uuid.UUID,
    record_type: str,
    record_id: uuid.UUID,
    direction: str,
    *,
    exclude_txn_id: uuid.UUID,
) -> Decimal:
    total = await session.scalar(
        select(func.coalesce(func.sum(BankTransactionMatch.amount), 0))
        .join(BankTransaction, BankTransaction.id == BankTransactionMatch.bank_transaction_id)
        .where(
            BankTransactionMatch.organization_id == organization_id,
            BankTransactionMatch.record_type == record_type,
            BankTransactionMatch.record_id == record_id,
            BankTransactionMatch.bank_transaction_id != exclude_txn_id,
            BankTransaction.direction == direction,
        )
    )
    return to_decimal(total)


# --------------------------------------------------------------------------- suggestions


def _score_candidate(
    txn: BankTransaction,
    *,
    record_type: str,
    candidate_amount: Decimal,
    candidate_date: date,
    refs: list[Optional[str]],
    text_hints: list[Optional[str]],
    same_account: bool,
    search_q: Optional[str],
) -> Optional[tuple[int, list[str]]]:
    txn_amt = to_decimal(txn.amount)
    exact_amount = candidate_amount == txn_amt
    if not exact_amount and not search_q:
        return None

    days_apart = abs((candidate_date - txn.txn_date).days)
    if days_apart > _DATE_WINDOW_DAYS and not search_q:
        return None

    score = 0
    reasons: list[str] = []

    if exact_amount:
        score += 100
        reasons.append("same amount")

    if days_apart <= _DATE_WINDOW_DAYS:
        score += max(0, 28 - days_apart * 4)
        if days_apart == 0:
            reasons.append("same date")
        else:
            reasons.append(f"{days_apart} day{'s' if days_apart != 1 else ''} apart")

    txn_ref = (txn.reference or "").strip().lower()
    if txn_ref:
        clean_refs = [r.strip().lower() for r in refs if r and r.strip()]
        if any(txn_ref == r for r in clean_refs):
            score += 80
            reasons.append("reference matches")
        elif any(txn_ref in r or r in txn_ref for r in clean_refs):
            score += 40
            reasons.append("partial reference match")

    txn_desc = (txn.description or "").lower()
    for hint in text_hints:
        h = (hint or "").strip().lower()
        if len(h) >= 3 and h in txn_desc:
            score += 25
            reasons.append("name or reference in description")
            break

    if same_account:
        score += 10
    if record_type == "transfer" and exact_amount:
        score += 30
        reasons.insert(0, "transfer")

    if search_q:
        q_lower = search_q.strip().lower()
        searchable = " ".join(x for x in [*refs, *text_hints] if x).lower()
        if q_lower not in searchable and f"{candidate_amount:.2f}" != q_lower:
            return None
        score += 20

    if not reasons:
        reasons.append("matches search")
    return score, reasons


async def suggestions_for_txn(
    session: AsyncSession,
    organization_id: uuid.UUID,
    txn_id: uuid.UUID,
    *,
    q: Optional[str] = None,
) -> list[BankMatchCandidate]:
    txn = await bank_transactions.get_transaction(session, organization_id, txn_id)
    money_acct = await session.get(MoneyAccount, txn.money_account_id)
    if money_acct is None:
        return []
    target_ledger_id = money_acct.ledger_account_id
    search_q = q.strip() if q and q.strip() else None

    matched = await _matched_totals_by_direction(session, organization_id, txn.direction, exclude_txn_id=txn.id)
    scored: list[tuple[int, BankMatchCandidate]] = []

    def consider(
        record_type: str,
        record_id: uuid.UUID,
        label: str,
        candidate_date: date,
        full_amount: Decimal,
        refs: list[Optional[str]],
        text_hints: list[Optional[str]],
        current_account_id: Optional[uuid.UUID],
        waiting_for_approval: bool = False,
    ) -> None:
        already = matched.get((record_type, record_id), ZERO)
        remaining = full_amount - already
        if remaining <= ZERO:
            return
        same_acct = current_account_id == target_ledger_id
        scored_hit = _score_candidate(
            txn,
            record_type=record_type,
            candidate_amount=remaining,
            candidate_date=candidate_date,
            refs=refs,
            text_hints=text_hints,
            same_account=same_acct,
            search_q=search_q,
        )
        if scored_hit is None:
            return
        score, reasons = scored_hit
        scored.append(
            (
                score,
                BankMatchCandidate(
                    record_type=record_type,
                    record_id=record_id,
                    label=label,
                    record_date=candidate_date,
                    amount=full_amount,
                    remaining_amount=remaining,
                    reference=next((r for r in refs if r), None),
                    current_account_id=current_account_id,
                    matches_other_account=(current_account_id is not None and not same_acct),
                    waiting_for_approval=waiting_for_approval,
                    score=score,
                    reason=", ".join(reasons),
                ),
            )
        )

    default_acct_id = await ledger_postings.money_account_id(session, organization_id)
    txn_amt = to_decimal(txn.amount)
    min_d = txn.txn_date - timedelta(days=_DATE_WINDOW_DAYS)
    max_d = txn.txn_date + timedelta(days=_DATE_WINDOW_DAYS)
    min_dt = datetime.combine(min_d, time.min)
    max_dt_excl = datetime.combine(max_d + timedelta(days=1), time.min)

    # Transfers touching this account (always check first).
    transfer_col = MoneyTransfer.to_account_id if txn.direction == "in" else MoneyTransfer.from_account_id
    tr_query = select(MoneyTransfer).where(
        MoneyTransfer.organization_id == organization_id,
        transfer_col == target_ledger_id,
    )
    if not search_q:
        tr_query = tr_query.where(
            MoneyTransfer.transfer_date >= min_d,
            MoneyTransfer.transfer_date <= max_d,
            MoneyTransfer.amount >= txn_amt,
        )
    transfers = (await session.execute(tr_query)).scalars().all()
    for tr in transfers:
        consider(
            "transfer",
            tr.id,
            f"Transfer: {tr.memo or tr.reference or 'between accounts'}",
            tr.transfer_date,
            to_decimal(tr.amount),
            [tr.reference],
            [tr.memo, tr.reference],
            target_ledger_id,
        )

    if txn.direction == "in":
        # Confirmed payments (SQL-filtered by date window and minimum amount unless searching).
        pay_query = (
            select(Payment, Customer)
            .outerjoin(Customer, Customer.id == Payment.client_id)
            .where(
                Payment.organization_id == organization_id,
                Payment.status.in_(("confirmed", "partially_refunded")),
                Payment.history_only.is_(False),
            )
        )
        if not search_q:
            pay_query = pay_query.where(
                Payment.received_at >= min_dt,
                Payment.received_at < max_dt_excl,
                (Payment.amount - Payment.charges) >= txn_amt,
            )
        pay_rows = (await session.execute(pay_query)).all()
        for pay, cust in pay_rows:
            net = to_decimal(pay.amount) - to_decimal(pay.charges)
            eff_acct = pay.received_in_account_id or default_acct_id
            cust_name = cust.name if cust else None
            cust_code = cust.code if cust else None
            consider(
                "payment",
                pay.id,
                f"Payment {pay.receipt_no}" + (f" — {cust_name}" if cust_name else ""),
                pay.received_at.date(),
                net,
                [pay.bank_reference, pay.gateway_payment_id, pay.receipt_no],
                [cust_name, cust_code, pay.receipt_no, pay.bank_reference, pay.gateway_payment_id],
                eff_acct,
            )

        # Other income entries.
        inc_query = select(IncomeEntry).where(IncomeEntry.organization_id == organization_id)
        if not search_q:
            inc_query = inc_query.where(
                IncomeEntry.received_on >= min_d,
                IncomeEntry.received_on <= max_d,
                (IncomeEntry.amount - IncomeEntry.tax_deducted) >= txn_amt,
            )
        incomes = (await session.execute(inc_query)).scalars().all()
        for inc in incomes:
            net = to_decimal(inc.amount) - to_decimal(inc.tax_deducted)
            eff_acct = inc.received_in_account_id or default_acct_id
            consider(
                "income",
                inc.id,
                f"Income: {inc.description or inc.income_type.replace('_', ' ')}",
                inc.received_on,
                net,
                [],
                [inc.description, inc.income_type],
                eff_acct,
            )

        # Matured / closed investments (principal returned).
        inv_query = select(Investment).where(
            Investment.organization_id == organization_id,
            Investment.status.in_(("matured", "closed")),
        )
        if not search_q:
            inv_date = func.coalesce(Investment.maturity_date, Investment.current_value_on, Investment.start_date)
            inv_amt = func.coalesce(Investment.current_value, Investment.principal)
            inv_query = inv_query.where(inv_date >= min_d, inv_date <= max_d, inv_amt >= txn_amt)
        invs = (await session.execute(inv_query)).scalars().all()
        for inv in invs:
            realised = to_decimal(inv.current_value) if inv.current_value is not None else to_decimal(inv.principal)
            eff_acct = inv.paid_from_account_id or default_acct_id
            consider(
                "investment",
                inv.id,
                f"Investment {inv.status}: {inv.name}",
                inv.maturity_date or inv.current_value_on or inv.start_date,
                realised,
                [inv.reference],
                [inv.name, inv.institution, inv.reference],
                eff_acct,
            )
    else:
        # Paid expenses (includes pending_approval so user sees "waiting for approval").
        exp_query = select(Expense).where(
            Expense.organization_id == organization_id,
            Expense.payment_status == "paid",
            Expense.approval_status != "rejected",
            Expense.history_only.is_(False),
        )
        if not search_q:
            exp_date = func.coalesce(Expense.paid_on, Expense.expense_date)
            exp_query = exp_query.where(
                exp_date >= min_d,
                exp_date <= max_d,
                (Expense.amount + Expense.tax_amount) >= txn_amt,
            )
        expenses = (await session.execute(exp_query)).scalars().all()
        for exp in expenses:
            total = to_decimal(exp.amount) + to_decimal(exp.tax_amount)
            eff_acct = exp.paid_from_account_id or default_acct_id
            consider(
                "expense",
                exp.id,
                f"Expense: {exp.description}",
                exp.paid_on or exp.expense_date,
                total,
                [exp.payment_reference],
                [exp.description, exp.vendor_name, exp.payment_reference],
                eff_acct,
                waiting_for_approval=(exp.approval_status == "pending_approval"),
            )

        # Active/bought investments (cash outflow).
        inv_query = select(Investment).where(Investment.organization_id == organization_id)
        if not search_q:
            inv_query = inv_query.where(
                Investment.start_date >= min_d,
                Investment.start_date <= max_d,
                Investment.principal >= txn_amt,
            )
        invs = (await session.execute(inv_query)).scalars().all()
        for inv in invs:
            eff_acct = inv.paid_from_account_id or default_acct_id
            consider(
                "investment",
                inv.id,
                f"Investment: {inv.name}",
                inv.start_date,
                to_decimal(inv.principal),
                [inv.reference],
                [inv.name, inv.institution, inv.reference],
                eff_acct,
            )

        # Vendor payments (Money plan phase 4, step 4.13).
        from models.bill import VendorPayment
        from models.statutory import StatutoryPayment
        from models.vendor import Vendor

        vp_query = select(VendorPayment, Vendor.name).join(Vendor, Vendor.id == VendorPayment.vendor_id).where(
            VendorPayment.organization_id == organization_id
        )
        if not search_q:
            vp_query = vp_query.where(
                VendorPayment.payment_date >= min_d,
                VendorPayment.payment_date <= max_d,
                VendorPayment.amount >= txn_amt,
            )
        for vp, vname in (await session.execute(vp_query)).all():
            eff_acct = vp.paid_from_account_id or default_acct_id
            consider(
                "vendor_payment",
                vp.id,
                f"Vendor payment: {vname}",
                vp.payment_date,
                to_decimal(vp.amount),
                [vp.reference],
                [vname, vp.reference, vp.notes],
                eff_acct,
            )

        # Statutory payments (TDS, PF, ESI, PT).
        sp_query = select(StatutoryPayment).where(StatutoryPayment.organization_id == organization_id)
        if not search_q:
            sp_query = sp_query.where(
                StatutoryPayment.payment_date >= min_d,
                StatutoryPayment.payment_date <= max_d,
                StatutoryPayment.total_paid >= txn_amt,
            )
        for sp in (await session.execute(sp_query)).scalars().all():
            eff_acct = sp.paid_from_account_id or default_acct_id
            label = f"{sp.kind.upper()} {sp.tds_section or ''} ({sp.period_month})".replace("  ", " ").strip()
            consider(
                "statutory_payment",
                sp.id,
                f"Statutory: {label}",
                sp.payment_date,
                to_decimal(sp.total_paid),
                [sp.challan_no],
                [label, sp.challan_no, sp.bsr_code, sp.notes],
                eff_acct,
            )

    # Standalone journal entries touching this account in the right direction.
    side_col = JournalLine.debit if txn.direction == "in" else JournalLine.credit
    je_query = (
        select(JournalEntry, side_col)
        .join(JournalLine, JournalLine.entry_id == JournalEntry.id)
        .where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.status == POSTED,
            JournalEntry.reversal_of_id.is_(None),
            JournalEntry.source_type.notin_(_OWN_SOURCE_TYPES),
            JournalLine.account_id == target_ledger_id,
            side_col > ZERO,
        )
    )
    if not search_q:
        je_query = je_query.where(
            JournalEntry.entry_date >= min_d,
            JournalEntry.entry_date <= max_d,
            side_col >= txn_amt,
        )
    je_rows = (await session.execute(je_query)).all()
    for entry, line_amt in je_rows:
        consider(
            "journal_entry",
            entry.id,
            f"Journal {entry.entry_no}" + (f": {entry.memo}" if entry.memo else ""),
            entry.entry_date,
            to_decimal(line_amt),
            [entry.entry_no],
            [entry.memo, entry.entry_no],
            target_ledger_id,
        )

    scored.sort(key=lambda item: (-item[0], abs((item[1].record_date - txn.txn_date).days)))
    return [cand for _, cand in scored[:_MAX_SUGGESTIONS]]


async def count_suggestions_map(
    session: AsyncSession, organization_id: uuid.UUID, txns: list[BankTransaction]
) -> dict[uuid.UUID, int]:
    counts: dict[uuid.UUID, int] = {}
    for txn in txns:
        if txn.status == "unreviewed":
            counts[txn.id] = len(await suggestions_for_txn(session, organization_id, txn.id))
        else:
            counts[txn.id] = 0
    return counts


# --------------------------------------------------------------------------- match & P3-a re-sync


async def _ensure_can_move_account(
    session: AsyncSession,
    organization_id: uuid.UUID,
    record_type: str,
    record_id: uuid.UUID,
    exclude_txn_id: uuid.UUID,
) -> None:
    """R3.2: refuse P3-a account move when the record is already matched on another statement line."""
    other = await session.scalar(
        select(BankTransactionMatch.id).where(
            BankTransactionMatch.organization_id == organization_id,
            BankTransactionMatch.record_type == record_type,
            BankTransactionMatch.record_id == record_id,
            BankTransactionMatch.bank_transaction_id != exclude_txn_id,
        ).limit(1)
    )
    if other is not None:
        raise ValidationFailedError(
            "matches",
            "This record is already matched to another statement line; unmatch that line before moving it",
        )


async def _resolve_and_sync_record(
    session: AsyncSession,
    organization_id: uuid.UUID,
    txn: BankTransaction,
    target_ledger_id: uuid.UUID,
    match: BankTransactionMatchInput,
    *,
    user_id: uuid.UUID,
) -> Decimal:
    """Validate record ownership, direction, capacity, and apply P3-a account move + re-sync."""
    rtype, rid = match.record_type, match.record_id
    match_amt = to_decimal(match.amount)
    if match_amt <= ZERO:
        raise ValidationFailedError("matches", "match amount must be positive")

    full_amount: Decimal
    if rtype == "payment":
        if txn.direction != "in":
            raise ValidationFailedError("matches", "payments can only match money-in lines")
        payment = await session.get(Payment, rid)
        if payment is None or payment.organization_id != organization_id:
            raise ValidationFailedError("matches", "payment not found in this organization")
        if payment.status not in ("confirmed", "partially_refunded"):
            raise ValidationFailedError("matches", "only confirmed payments can be matched")
        if payment.history_only:
            raise ValidationFailedError("matches", "a payment from before the books start date cannot be matched")
        full_amount = to_decimal(payment.amount) - to_decimal(payment.charges)
        current_acct = await ledger_postings.money_account_id(session, organization_id, payment.received_in_account_id)
        if current_acct != target_ledger_id:
            await _ensure_can_move_account(session, organization_id, rtype, rid, txn.id)
            payment.received_in_account_id = target_ledger_id
            await sales_postings.sync_payment(session, payment, created_by=user_id)
    elif rtype == "expense":
        if txn.direction != "out":
            raise ValidationFailedError("matches", "expenses can only match money-out lines")
        expense = await session.get(Expense, rid)
        if expense is None or expense.organization_id != organization_id:
            raise ValidationFailedError("matches", "expense not found in this organization")
        if expense.payment_status != "paid":
            raise ValidationFailedError("matches", "only paid expenses can be matched")
        if expense.history_only:
            raise ValidationFailedError("matches", "an expense from before the books start date cannot be matched")
        full_amount = to_decimal(expense.amount) + to_decimal(expense.tax_amount)
        current_acct = await ledger_postings.money_account_id(session, organization_id, expense.paid_from_account_id)
        if current_acct != target_ledger_id:
            await _ensure_can_move_account(session, organization_id, rtype, rid, txn.id)
            expense.paid_from_account_id = target_ledger_id
            category = await categories.get_category(session, organization_id, expense.category_id)
            await ledger_postings.sync_expense(session, expense, category, created_by=user_id)
    elif rtype == "income":
        if txn.direction != "in":
            raise ValidationFailedError("matches", "income entries can only match money-in lines")
        income = await session.get(IncomeEntry, rid)
        if income is None or income.organization_id != organization_id:
            raise ValidationFailedError("matches", "income entry not found in this organization")
        full_amount = to_decimal(income.amount) - to_decimal(income.tax_deducted)
        investment = await session.get(Investment, income.investment_id) if income.investment_id else None
        current_acct = await ledger_postings.money_account_id(
            session, organization_id, income.received_in_account_id, investment.paid_from_account_id if investment else None
        )
        if current_acct != target_ledger_id:
            await _ensure_can_move_account(session, organization_id, rtype, rid, txn.id)
            income.received_in_account_id = target_ledger_id
            await ledger_postings.sync_income(session, income, created_by=user_id)
    elif rtype == "investment":
        inv = await session.get(Investment, rid)
        if inv is None or inv.organization_id != organization_id:
            raise ValidationFailedError("matches", "investment not found in this organization")
        if txn.direction == "out":
            full_amount = to_decimal(inv.principal)
        else:
            if inv.status not in ("matured", "closed"):
                raise ValidationFailedError("matches", "only matured or closed investments match money-in lines")
            full_amount = to_decimal(inv.current_value) if inv.current_value is not None else to_decimal(inv.principal)
        current_acct = await ledger_postings.money_account_id(session, organization_id, inv.paid_from_account_id)
        if current_acct != target_ledger_id:
            la = await session.get(LedgerAccount, current_acct)
            acct_name = la.name if la is not None else "another account"
            raise ValidationFailedError(
                "matches", f"This investment was paid from {acct_name}; change it on the investment"
            )
    elif rtype == "transfer":
        tr = await session.get(MoneyTransfer, rid)
        if tr is None or tr.organization_id != organization_id:
            raise ValidationFailedError("matches", "transfer not found in this organization")
        expected_acct = tr.to_account_id if txn.direction == "in" else tr.from_account_id
        if expected_acct != target_ledger_id:
            raise ValidationFailedError("matches", "this transfer does not touch this account in that direction")
        full_amount = to_decimal(tr.amount)
    elif rtype == "journal_entry":
        entry = await session.get(JournalEntry, rid)
        if entry is None or entry.organization_id != organization_id or entry.status != POSTED:
            raise ValidationFailedError("matches", "posted journal entry not found in this organization")
        side_col = JournalLine.debit if txn.direction == "in" else JournalLine.credit
        line_sum = await session.scalar(
            select(func.coalesce(func.sum(side_col), 0)).where(
                JournalLine.entry_id == entry.id,
                JournalLine.account_id == target_ledger_id,
            )
        )
        full_amount = to_decimal(line_sum)
        if full_amount <= ZERO:
            raise ValidationFailedError("matches", "this journal entry has no line on this account in that direction")
    elif rtype == "vendor_payment":
        if txn.direction != "out":
            raise ValidationFailedError("matches", "vendor payments can only match money-out lines")
        from models.bill import VendorPayment
        from services import payables_postings

        vp = await session.get(VendorPayment, rid)
        if vp is None or vp.organization_id != organization_id:
            raise ValidationFailedError("matches", "vendor payment not found in this organization")
        full_amount = to_decimal(vp.amount)
        current_acct = await ledger_postings.money_account_id(session, organization_id, vp.paid_from_account_id)
        if current_acct != target_ledger_id:
            await _ensure_can_move_account(session, organization_id, rtype, rid, txn.id)
            vp.paid_from_account_id = target_ledger_id
            await payables_postings.sync_vendor_payment(session, vp, created_by=user_id)
    elif rtype == "statutory_payment":
        if txn.direction != "out":
            raise ValidationFailedError("matches", "statutory payments can only match money-out lines")
        from models.statutory import StatutoryPayment
        from services import payables_postings

        sp = await session.get(StatutoryPayment, rid)
        if sp is None or sp.organization_id != organization_id:
            raise ValidationFailedError("matches", "statutory payment not found in this organization")
        full_amount = to_decimal(sp.total_paid)
        current_acct = await ledger_postings.money_account_id(session, organization_id, sp.paid_from_account_id)
        if current_acct != target_ledger_id:
            await _ensure_can_move_account(session, organization_id, rtype, rid, txn.id)
            sp.paid_from_account_id = target_ledger_id
            await payables_postings.sync_statutory_payment(session, sp, created_by=user_id)
    else:
        raise ValidationFailedError("matches", f"unsupported record type '{rtype}'")

    already = await _matched_for_record(session, organization_id, rtype, rid, txn.direction, exclude_txn_id=txn.id)
    if already + match_amt > full_amount:
        raise ValidationFailedError(
            "matches",
            f"match total ({already + match_amt:.2f}) exceeds the {rtype}'s available amount ({full_amount:.2f})",
        )
    return match_amt


async def match_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    matches: list[BankTransactionMatchInput],
) -> BankTransactionResponse:
    txn = await bank_transactions.get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    bank_transactions.ensure_not_reconciled(txn)
    bank_transactions.ensure_not_matched(txn)

    total = sum((to_decimal(m.amount) for m in matches), ZERO)
    if total != to_decimal(txn.amount):
        raise ValidationFailedError(
            "matches",
            f"matched amounts ({total:.2f}) must equal the line amount ({to_decimal(txn.amount):.2f})",
        )
    seen = set()
    for m in matches:
        key = (m.record_type, m.record_id)
        if key in seen:
            raise ValidationFailedError("matches", "each record can appear only once")
        seen.add(key)

    money_acct = await session.get(MoneyAccount, txn.money_account_id)
    if money_acct is None:
        raise ValidationFailedError("matches", "money account not found")

    # Remove any prior categorization/splits (and reverse its entry) so nothing counts twice.
    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await sync_source(session, bank_transactions._source(organization_id, txn.id), {}, created_by=user_id)
    await session.flush()

    for m in matches:
        amt = await _resolve_and_sync_record(
            session, organization_id, txn, money_acct.ledger_account_id, m, user_id=user_id
        )
        session.add(
            BankTransactionMatch(
                id=uuid.uuid4(),
                organization_id=organization_id,
                bank_transaction_id=txn.id,
                record_type=m.record_type,
                record_id=m.record_id,
                amount=amt,
                created_by=user_id,
            )
        )

    txn.status = "transfer" if all(m.record_type == "transfer" for m in matches) else "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)


async def unmatch_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
) -> BankTransactionResponse:
    txn = await bank_transactions.get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    bank_transactions.ensure_not_reconciled(txn)

    await bank_transactions.release_line_matches(session, organization_id, txn, user_id=user_id)
    txn.status = "unreviewed"
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)


# --------------------------------------------------------------------------- create record from a line


async def _prepare_line_for_new_record(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    expected_direction: str,
) -> tuple[BankTransaction, MoneyAccount]:
    txn = await bank_transactions.get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    bank_transactions.ensure_not_reconciled(txn)
    bank_transactions.ensure_not_matched(txn)
    if txn.direction != expected_direction:
        label = "money-in" if expected_direction == "in" else "money-out"
        raise ValidationFailedError("direction", f"only a {label} line can create this record")
    money_acct = await session.get(MoneyAccount, txn.money_account_id)
    if money_acct is None:
        raise ValidationFailedError("money_account_id", "money account not found")
    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await sync_source(session, bank_transactions._source(organization_id, txn.id), {}, created_by=user_id)
    return txn, money_acct


async def record_payment_from_txn(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body: BankTransactionPaymentCreate,
) -> BankTransactionResponse:
    txn, money_acct = await _prepare_line_for_new_record(session, organization_id, user_id, txn_id, if_match, "in")
    await books_start.refuse_before(session, organization_id, txn.txn_date, "txn_date", "This statement line")
    payload = PaymentCreate(
        client_id=body.client_id,
        received_on=txn.txn_date,
        amount=Money(amount=float(to_decimal(txn.amount)), currency="INR"),
        method=body.method,
        bank_reference=txn.reference,
        tds_amount=body.tds_amount,
        received_in_account_id=money_acct.ledger_account_id,
        allocations=body.allocations,
    )
    payment = await PaymentService.record_payment(session, organization_id, user_id, payload)
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=organization_id,
            bank_transaction_id=txn.id,
            record_type="payment",
            record_id=payment.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)


async def record_expense_from_txn(
    session: AsyncSession,
    approvals: ExpenseApprovals,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body: BankTransactionExpenseCreate,
) -> BankTransactionResponse:
    org_id = approvals.actor.organization_id
    user_id = approvals.actor.user_id
    txn, money_acct = await _prepare_line_for_new_record(session, org_id, user_id, txn_id, if_match, "out")
    await books_start.refuse_before(session, org_id, body.expense_date or txn.txn_date, "expense_date", "This expense")
    total = to_decimal(body.amount) + to_decimal(body.tax_amount)
    if total != to_decimal(txn.amount):
        raise ValidationFailedError(
            "amount",
            f"expense total ({total:.2f}) must equal the line amount ({to_decimal(txn.amount):.2f})",
        )
    expense_body = ExpenseCreate(
        category_id=body.category_id,
        description=body.description or txn.description,
        vendor_name=body.vendor_name,
        expense_date=body.expense_date or txn.txn_date,
        amount=body.amount,
        tax_amount=body.tax_amount,
        currency="INR",
        payment_status="paid",
        paid_on=txn.txn_date,
        payment_reference=txn.reference,
        paid_from_account_id=money_acct.ledger_account_id,
        work_unit_id=body.work_unit_id,
        org_unit_id=body.org_unit_id,
        notes=body.notes,
    )
    expense = await expense_service.create_expense(session, approvals, expense_body, commit=False)
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=org_id,
            bank_transaction_id=txn.id,
            record_type="expense",
            record_id=expense.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, org_id, txn.id)


async def record_income_from_txn(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body: BankTransactionIncomeCreate,
) -> BankTransactionResponse:
    txn, money_acct = await _prepare_line_for_new_record(session, organization_id, user_id, txn_id, if_match, "in")
    net = to_decimal(body.amount) - to_decimal(body.tax_deducted)
    if net != to_decimal(txn.amount):
        raise ValidationFailedError(
            "amount",
            f"net income ({net:.2f}) must equal the line amount ({to_decimal(txn.amount):.2f})",
        )
    income_body = IncomeCreate(
        investment_id=body.investment_id,
        income_type=body.income_type,
        amount=body.amount,
        tax_deducted=body.tax_deducted,
        currency="INR",
        received_on=txn.txn_date,
        received_in_account_id=money_acct.ledger_account_id,
        description=body.description or txn.description,
    )
    income = await investment_service.create_income(session, organization_id, user_id, income_body, commit=False)
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=organization_id,
            bank_transaction_id=txn.id,
            record_type="income",
            record_id=income.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)


async def record_vendor_payment_from_txn(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body,
) -> BankTransactionResponse:
    from schemas.vendor_payment import PaymentBillAllocationIn, VendorPaymentCreate
    from services import vendor_payment_service

    txn, money_acct = await _prepare_line_for_new_record(session, organization_id, user_id, txn_id, if_match, "out")
    vp_body = VendorPaymentCreate(
        vendor_id=body.vendor_id,
        payment_date=txn.txn_date,
        paid_from_account_id=money_acct.ledger_account_id,
        amount=to_decimal(txn.amount),
        currency="INR",
        mode=body.mode,
        reference=body.reference or txn.reference,
        notes=body.notes,
        allocations=[PaymentBillAllocationIn(**a) for a in body.allocations],
    )
    vp = await vendor_payment_service.create_vendor_payment(session, organization_id, user_id, vp_body)
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=organization_id,
            bank_transaction_id=txn.id,
            record_type="vendor_payment",
            record_id=vp.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)


async def record_statutory_payment_from_txn(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body,
) -> BankTransactionResponse:
    from schemas.statutory import StatutoryPaymentCreate
    from services import statutory_service

    txn, money_acct = await _prepare_line_for_new_record(session, organization_id, user_id, txn_id, if_match, "out")
    total = to_decimal(body.amount) + to_decimal(body.interest) + to_decimal(body.late_fee)
    if total != to_decimal(txn.amount):
        raise ValidationFailedError(
            "amount",
            f"statutory total ({total:.2f}) must equal the line amount ({to_decimal(txn.amount):.2f})",
        )
    sp_body = StatutoryPaymentCreate(
        kind=body.kind,
        tds_section=body.tds_section,
        period_month=body.period_month,
        challan_no=body.challan_no or txn.reference,
        bsr_code=body.bsr_code,
        payment_date=txn.txn_date,
        paid_from_account_id=money_acct.ledger_account_id,
        amount=body.amount,
        interest=body.interest,
        late_fee=body.late_fee,
        notes=body.notes,
    )
    sp = await statutory_service.create_statutory_payment(session, organization_id, user_id, sp_body)
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=organization_id,
            bank_transaction_id=txn.id,
            record_type="statutory_payment",
            record_id=sp.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "matched"
    txn.exclude_reason = None
    txn.version += 1
    await session.commit()
    return await bank_transactions.read_transaction(session, organization_id, txn.id)
