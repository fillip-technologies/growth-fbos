"""
Recurring engine reports: MRR/ARR & movement, ledger-based margin, and unified renewals calendar
(Money plan phase 5, step 5.8, P5-g / P5-j).
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, round_money, to_decimal
from finance.recurring import add_months, monthly_value, movement_kind
from models.customer import Customer
from models.finance import FinanceSettings
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from models.recurring import RecurringBill, RecurringBillLine, Subscription, SubscriptionItem
from models.vendor import Vendor
from services.subscriptions import _subscription_mrr

MOVEMENT_LABELS = {
    "new": "new",
    "more": "expansion",
    "less": "contraction",
    "lost": "churn",
}


async def _main_currency(session: AsyncSession, org_id: uuid.UUID) -> str:
    cur = await session.scalar(
        select(FinanceSettings.default_currency).where(FinanceSettings.organization_id == org_id)
    )
    return (cur or "INR").upper()


def _active_on(sub: Subscription, day: date) -> bool:
    if sub.status == "paused":
        return False
    if sub.start_date is not None and day < sub.start_date:
        return False
    if sub.end_date is not None and day > sub.end_date:
        return False
    if sub.status == "cancelled" and sub.end_date is None:
        return False
    return True


def _month_windows(from_date: date, to_date: date) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cur = date(from_date.year, from_date.month, 1)
    end_month = date(to_date.year, to_date.month, 1)
    while cur <= end_month:
        nxt = add_months(cur, 1, anchor_day=1)
        windows.append((cur, nxt - timedelta(days=1)))
        cur = nxt
    return windows


def _fmt_money(amount: Decimal, currency: str) -> str:
    return f"{round_money(amount, currency):.2f}"


async def mrr_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    from_date: date,
    to_date: date,
) -> dict:
    """MRR, ARR, active count, and monthly movement in the org's main currency; other currencies separate."""
    main_cur = await _main_currency(session, org_id)
    subs = list(
        (await session.execute(
            select(Subscription).where(
                Subscription.organization_id == org_id,
                Subscription.billing != "none",
            )
        )).scalars().all()
    )
    sub_ids = [s.id for s in subs]
    items_map: dict[uuid.UUID, list[SubscriptionItem]] = {sid: [] for sid in sub_ids}
    if sub_ids:
        for item in (await session.execute(
            select(SubscriptionItem).where(SubscriptionItem.subscription_id.in_(sub_ids))
        )).scalars().all():
            items_map[item.subscription_id].append(item)

    sub_mrr: dict[uuid.UUID, Decimal] = {
        s.id: _subscription_mrr(s, items_map[s.id]) for s in subs
    }

    main_subs = [s for s in subs if s.currency.upper() == main_cur]
    other_subs: dict[str, list[Subscription]] = {}
    for s in subs:
        c = s.currency.upper()
        if c != main_cur:
            other_subs.setdefault(c, []).append(s)

    current_mrr = sum((sub_mrr[s.id] for s in main_subs if _active_on(s, to_date) and sub_mrr[s.id] > ZERO), ZERO)
    active_count = sum(1 for s in main_subs if _active_on(s, to_date) and sub_mrr[s.id] > ZERO)

    months: list[dict] = []
    for m_start, m_end in _month_windows(from_date, to_date):
        before_day = m_start - timedelta(days=1)
        buckets = {"new": ZERO, "expansion": ZERO, "contraction": ZERO, "churn": ZERO}
        closing = ZERO
        for s in main_subs:
            m_val = sub_mrr[s.id]
            b = m_val if _active_on(s, before_day) else ZERO
            a = m_val if _active_on(s, m_end) else ZERO
            closing += a
            kind = movement_kind(b, a)
            if kind in MOVEMENT_LABELS:
                buckets[MOVEMENT_LABELS[kind]] += abs(a - b)
        months.append({
            "month": m_start.strftime("%Y-%m"),
            "mrr": _fmt_money(closing, main_cur),
            "new": _fmt_money(buckets["new"], main_cur),
            "expansion": _fmt_money(buckets["expansion"], main_cur),
            "contraction": _fmt_money(buckets["contraction"], main_cur),
            "churn": _fmt_money(buckets["churn"], main_cur),
        })

    other_currencies = []
    for cur, cur_subs in sorted(other_subs.items()):
        c_mrr = sum((sub_mrr[s.id] for s in cur_subs if _active_on(s, to_date) and sub_mrr[s.id] > ZERO), ZERO)
        c_active = sum(1 for s in cur_subs if _active_on(s, to_date) and sub_mrr[s.id] > ZERO)
        if c_mrr > ZERO or c_active > 0:
            other_currencies.append({
                "currency": cur,
                "mrr": _fmt_money(c_mrr, cur),
                "arr": _fmt_money(c_mrr * Decimal(12), cur),
                "active_count": c_active,
            })

    return {
        "currency": main_cur,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "mrr": _fmt_money(current_mrr, main_cur),
        "arr": _fmt_money(current_mrr * Decimal(12), main_cur),
        "active_count": active_count,
        "months": months,
        "other_currencies": other_currencies,
    }


async def subscription_ledger_totals(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    *,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Decimal, Decimal]:
    """`(income, expense)` from active posted journal lines tagged with `subscription_id`."""
    query = (
        select(LedgerAccount.account_type, JournalLine.debit, JournalLine.credit)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(
            JournalEntry.organization_id == org_id,
            JournalEntry.status == "posted",
            JournalEntry.reversal_of_id.is_(None),
            JournalLine.subscription_id == subscription_id,
            LedgerAccount.account_type.in_(("income", "expense")),
        )
    )
    if from_date is not None:
        query = query.where(JournalEntry.entry_date >= from_date)
    if to_date is not None:
        query = query.where(JournalEntry.entry_date <= to_date)
    income = ZERO
    expense = ZERO
    for acct_type, debit, credit in (await session.execute(query)).all():
        d, c = to_decimal(debit), to_decimal(credit)
        if acct_type == "income":
            income += c - d
        elif acct_type == "expense":
            expense += d - c
    return income, expense


async def margin_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    from_date: date,
    to_date: date,
    group: Literal["subscription", "customer", "offering"] = "subscription",
    *,
    has_ledger_access: bool = False,
) -> dict:
    """Margin per subscription, customer, or offering from posted journal lines (P5-g).

    Without `finance.ledger.read`, ledger figures are omitted (`None`) and only expected figures
    are returned.
    """
    main_cur = await _main_currency(session, org_id)
    subs = list(
        (await session.execute(
            select(Subscription).where(Subscription.organization_id == org_id)
        )).scalars().all()
    )
    sub_by_id = {s.id: s for s in subs}
    cust_ids = {s.customer_id for s in subs}
    cust_names = (
        dict((await session.execute(select(Customer.id, Customer.name).where(Customer.id.in_(cust_ids)))).all())
        if cust_ids
        else {}
    )
    items_by_sub: dict[uuid.UUID, list[SubscriptionItem]] = {s.id: [] for s in subs}
    if subs:
        for item in (await session.execute(
            select(SubscriptionItem).where(SubscriptionItem.subscription_id.in_(list(sub_by_id)))
        )).scalars().all():
            items_by_sub[item.subscription_id].append(item)

    # Active linked recurring bills per subscription (for deciding whether expected cost is shown separately).
    linked_cost_by_sub: dict[uuid.UUID, Decimal] = {}
    if subs:
        rb_rows = (
            await session.execute(
                select(RecurringBillLine, RecurringBill)
                .join(RecurringBill, RecurringBill.id == RecurringBillLine.recurring_bill_id)
                .where(
                    RecurringBill.organization_id == org_id,
                    RecurringBill.status == "active",
                    RecurringBillLine.subscription_id.in_(list(sub_by_id)),
                )
            )
        ).all()
        for line, rb in rb_rows:
            if line.subscription_id is not None:
                m_cost = monthly_value(to_decimal(line.quantity) * to_decimal(line.unit_price), rb.period)
                linked_cost_by_sub[line.subscription_id] = linked_cost_by_sub.get(line.subscription_id, ZERO) + m_cost

    # Aggregate expected figures per group key.
    groups: dict[str, dict] = {}

    def _bucket(key: str, label: str, currency: str) -> dict:
        if key not in groups:
            groups[key] = {
                "key": key,
                "label": label,
                "currency": currency,
                "expected_revenue_monthly": ZERO,
                "expected_cost_monthly": ZERO,
                "income": ZERO,
                "expense": ZERO,
            }
        return groups[key]

    def _group_for_sub(s: Subscription, offering_id: Optional[uuid.UUID] = None) -> tuple[str, str]:
        if group == "customer":
            return str(s.customer_id), cust_names.get(s.customer_id) or str(s.customer_id)
        if group == "offering":
            oid = str(offering_id) if offering_id else "unassigned"
            return oid, oid if offering_id else "No offering"
        return str(s.id), s.name

    for s in subs:
        s_mrr = _subscription_mrr(s, items_by_sub[s.id])
        exp_cost = ZERO
        if s.id not in linked_cost_by_sub and s.cost_amount is not None:
            exp_cost = monthly_value(to_decimal(s.cost_amount), s.cost_period or s.period)
        offering_id = items_by_sub[s.id][0].offering_id if items_by_sub[s.id] else None
        gkey, glabel = _group_for_sub(s, offering_id)
        b = _bucket(gkey, glabel, s.currency)
        b["expected_revenue_monthly"] += s_mrr
        b["expected_cost_monthly"] += exp_cost

    if has_ledger_access:
        jrows = (
            await session.execute(
                select(
                    JournalLine.subscription_id,
                    JournalLine.offering_id,
                    LedgerAccount.account_type,
                    JournalLine.debit,
                    JournalLine.credit,
                )
                .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
                .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
                .where(
                    JournalEntry.organization_id == org_id,
                    JournalEntry.status == "posted",
                    JournalEntry.reversal_of_id.is_(None),
                    JournalEntry.entry_date >= from_date,
                    JournalEntry.entry_date <= to_date,
                    JournalLine.subscription_id.is_not(None),
                    LedgerAccount.account_type.in_(("income", "expense")),
                )
            )
        ).all()
        for sub_id, offering_id, acct_type, debit, credit in jrows:
            s = sub_by_id.get(sub_id)
            if s is not None:
                eff_off = offering_id or (items_by_sub[s.id][0].offering_id if items_by_sub[s.id] else None)
                gkey, glabel = _group_for_sub(s, eff_off)
                cur = s.currency
            else:
                gkey, glabel = (str(offering_id), str(offering_id)) if (group == "offering" and offering_id) else (str(sub_id), str(sub_id))
                cur = main_cur
            b = _bucket(gkey, glabel, cur)
            d, c = to_decimal(debit), to_decimal(credit)
            if acct_type == "income":
                b["income"] += c - d
            elif acct_type == "expense":
                b["expense"] += d - c

    rows_out = []
    for b in sorted(groups.values(), key=lambda x: x["label"].lower()):
        cur = b["currency"]
        if has_ledger_access:
            inc = round_money(b["income"], cur)
            exp = round_money(b["expense"], cur)
            mgn = round_money(inc - exp, cur)
        else:
            inc = exp = mgn = None
        rows_out.append({
            "key": b["key"],
            "label": b["label"],
            "currency": cur,
            "expected_revenue_monthly": _fmt_money(b["expected_revenue_monthly"], cur),
            "expected_cost_monthly": _fmt_money(b["expected_cost_monthly"], cur),
            "income": f"{inc:.2f}" if inc is not None else None,
            "expense": f"{exp:.2f}" if exp is not None else None,
            "margin": f"{mgn:.2f}" if mgn is not None else None,
        })

    return {
        "currency": main_cur,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "group": group,
        "has_ledger_access": has_ledger_access,
        "rows": rows_out,
    }


async def renewals_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    within: int = 90,
    *,
    today: Optional[date] = None,
) -> dict:
    """Unified date-sorted list of upcoming subscription renewals/ends and recurring bill due dates."""
    run_date = today or date.today()
    cutoff = run_date + timedelta(days=within)
    events: list[dict] = []

    sub_rows = (
        await session.execute(
            select(Subscription, Customer.name, Vendor.name)
            .join(Customer, Customer.id == Subscription.customer_id)
            .outerjoin(Vendor, Vendor.id == Subscription.vendor_id)
            .where(
                Subscription.organization_id == org_id,
                Subscription.status == "active",
            )
        )
    ).all()
    for sub, cust_name, vend_name in sub_rows:
        target_date = sub.renewal_date or sub.end_date
        if target_date is None or target_date < run_date or target_date > cutoff:
            continue
        events.append({
            "kind": "subscription",
            "id": str(sub.id),
            "name": sub.name,
            "source": sub.source,
            "contract_id": str(sub.contract_id) if sub.contract_id else None,
            "party_name": cust_name,
            "vendor_name": vend_name,
            "date": target_date.isoformat(),
            "days_until": (target_date - run_date).days,
            "auto_renew": sub.auto_renew,
            "period": sub.period,
            "currency": sub.currency,
        })

    rb_rows = (
        await session.execute(
            select(RecurringBill, Vendor.name)
            .outerjoin(Vendor, Vendor.id == RecurringBill.vendor_id)
            .where(
                RecurringBill.organization_id == org_id,
                RecurringBill.status == "active",
                RecurringBill.next_bill_date.is_not(None),
                RecurringBill.next_bill_date >= run_date,
                RecurringBill.next_bill_date <= cutoff,
            )
        )
    ).all()
    for rb, vend_name in rb_rows:
        events.append({
            "kind": "recurring_bill",
            "id": str(rb.id),
            "name": rb.name,
            "source": "recurring_bill",
            "contract_id": None,
            "party_name": vend_name,
            "vendor_name": vend_name,
            "date": rb.next_bill_date.isoformat(),
            "days_until": (rb.next_bill_date - run_date).days,
            "auto_renew": True,
            "period": rb.period,
            "currency": rb.currency,
        })

    events.sort(key=lambda e: (e["date"], e["kind"], e["name"].lower()))
    return {"as_of": run_date.isoformat(), "within_days": within, "items": events}
