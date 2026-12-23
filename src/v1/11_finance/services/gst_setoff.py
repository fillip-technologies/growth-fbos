"""
Setting a month's input tax credit off against its GST, and posting the journal for it.

Order: CGST Act sections 49, 49A, 49B and CGST Rules rule 88A, as set out in CBIC Circular 98/17/2019-GST
(23-04-2019, https://gstcouncil.gov.in/sites/default/files/2024-06/circular-98-17-2019-gst.pdf):
integrated-tax credit is used up first (integrated tax, then central and state in any proportion), then
central credit (central, then integrated) and state credit (state, then integrated). Central and state
credit never pay each other. Cess credit pays only cess (GST (Compensation to States) Act section 11).
Reverse-charge tax is paid in cash (CGST Act sections 2(82) and 49(4): it is not "output tax").

The journal moves output tax and the credit used out of their ledgers and leaves the cash due in
"GST payable", which a statutory payment of kind `gst` (the PMT-06 challan) clears.
"""
from decimal import Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.errors import FinanceConflictError, FinanceNotFoundError
from finance.money import to_decimal
from models.gst_setoff import GstSetoff
from services import chart_of_accounts, gst_documents, gstr3b
from services.books_lock import india_today
from services.posting import Desired, LineSpec, Source, sync_source

HEADS = ("iamt", "camt", "samt", "csamt")
_LEDGER = {"iamt": "igst", "camt": "cgst", "samt": "sgst", "csamt": "cess"}
ZERO = Decimal("0.00")


def allocate(liability: dict, credit: dict) -> tuple[list[dict], dict, dict]:
    """(credit used as from/to/amount, cash due per head, credit carried forward), in the legal order."""
    due = {head: max(liability[head], ZERO) for head in HEADS}
    left = {head: max(credit[head], ZERO) for head in HEADS}
    used: list[dict] = []

    def use(source: str, target: str, limit: Decimal | None = None) -> None:
        amount = min(left[source], due[target], *(() if limit is None else (limit,)))
        if amount > ZERO:
            left[source] -= amount
            due[target] -= amount
            used.append({"from": source, "to": target, "amount": amount})

    use("iamt", "iamt")
    # First where the head's own credit falls short, so that it saves cash; then whatever is still left.
    for head in ("camt", "samt"):
        use("iamt", head, max(due[head] - left[head], ZERO))
    for head in ("camt", "samt"):
        use("iamt", head)
    use("camt", "camt")
    use("camt", "iamt")
    use("samt", "samt")
    use("samt", "iamt")
    use("csamt", "csamt")
    # Reversals beyond the credit on hand are owed in cash.
    cash = {head: due[head] - min(credit[head], ZERO) for head in HEADS}
    return used, cash, left


def _text(amounts: dict) -> dict:
    return {head: str(amounts[head].quantize(ZERO)) for head in HEADS}


async def find(session: AsyncSession, org_id: uuid.UUID, gstin: str, period: str) -> GstSetoff | None:
    return (await session.execute(select(GstSetoff).where(
        GstSetoff.organization_id == org_id, GstSetoff.gstin == gstin, GstSetoff.period == period,
    ))).scalar_one_or_none()


async def _latest(session: AsyncSession, org_id: uuid.UUID, gstin: str) -> GstSetoff | None:
    return (await session.execute(select(GstSetoff).where(
        GstSetoff.organization_id == org_id, GstSetoff.gstin == gstin,
    ).order_by(GstSetoff.period.desc()).limit(1))).scalar_one_or_none()


async def create(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, gstin: str, period: str,
    opening_credit: dict | None,
) -> tuple[GstSetoff, bool]:
    """(the month's set-off, whether it was made now). Asking again returns the one already made."""
    _start, end = gst_documents.period_bounds(period)
    if opening_credit and opening_credit.get("csamt"):
        raise ValidationFailedError("opening_credit.cess", "cess credit is not tracked yet")
    gstin = (await gst_documents.registration(session, org_id, gstin)).registration_no
    existing = await find(session, org_id, gstin, period)
    if existing:
        return existing, False
    if end >= india_today():
        raise ValidationFailedError("period", "the month is not over yet")
    previous = await _latest(session, org_id, gstin)
    if previous and previous.period > period:
        raise FinanceConflictError(
            "SETOFF_OUT_OF_ORDER", f"{previous.period} is already set off, so an earlier month can't be added before it.",
        )
    if previous and opening_credit is not None:
        raise ValidationFailedError("opening_credit", "is taken from the last set-off and can't be given again")

    body, _warnings = await gstr3b.gstr3b(session, org_id, gstin, period)
    supplies = body["sup_details"]

    def amounts(*rows: dict) -> dict:
        return {head: sum((to_decimal(row.get(head, 0)) for row in rows), ZERO) for head in HEADS}

    liability = amounts(supplies["osup_det"], supplies["osup_zero"])
    reverse_charge = amounts(supplies["isup_rev"])
    net_credit = amounts(body["itc_elg"]["itc_net"])
    carried = amounts(previous.detail["carried_forward"] if previous else (opening_credit or {}))
    credit = {head: carried[head] + net_credit[head] for head in HEADS}
    used, cash, left = allocate(liability, credit)
    cash_payable = sum(cash.values(), ZERO) + sum(reverse_charge.values(), ZERO)

    row = GstSetoff(
        id=uuid.uuid4(), organization_id=org_id, gstin=gstin, period=period, cash_payable=cash_payable, created_by=user_id,
        detail={
            "liability": _text(liability), "reverse_charge": _text(reverse_charge), "opening_credit": _text(carried),
            "month_credit": _text(net_credit), "cash": _text(cash), "carried_forward": _text(left),
            # Heads where credit notes exceed invoices: nothing is set off or carried; kept to carry by hand.
            "negative_liability": {head: str(value.quantize(ZERO)) for head, value in liability.items() if value < ZERO},
            "used": [{**use, "amount": str(use["amount"].quantize(ZERO))} for use in used],
        },
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:  # someone else set the month off meanwhile
        await session.rollback()
        return await find(session, org_id, gstin, period), False

    async def account(key: str) -> uuid.UUID:
        return (await chart_of_accounts.system_account(session, org_id, key)).id

    lines: list[LineSpec] = []
    for head in HEADS:
        ledger = _LEDGER[head]
        if liability[head] > ZERO:
            lines.append(LineSpec(await account(f"gst_output_{ledger}"), debit=liability[head]))
        if reverse_charge[head] > ZERO:  # there is no reverse-charge cess account: bills carry no cess
            lines.append(LineSpec(await account(f"gst_rcm_payable_{ledger}"), debit=reverse_charge[head]))
        from_credit = sum((use["amount"] for use in used if use["from"] == head), ZERO) + min(credit[head], ZERO)
        if from_credit and head != "csamt":  # likewise no cess input credit
            key = await account(f"gst_input_{ledger}")
            lines.append(LineSpec(key, credit=from_credit) if from_credit > ZERO else LineSpec(key, debit=-from_credit))
    if cash_payable > ZERO:
        lines.append(LineSpec(await account("gst_payable"), credit=cash_payable))
    if lines:
        desired = {"set_off": Desired(end, lines, f"GST set-off {period} ({gstin})")}
        await sync_source(session, _source(row), desired, created_by=user_id)
    await session.commit()
    return row, True


def _source(row: GstSetoff) -> Source:
    return Source(row.organization_id, "finance", "gst_setoff", row.id)


async def delete(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, setoff_id: uuid.UUID) -> None:
    """Undo the newest set-off of its GSTIN: its journal entry is reversed."""
    row = await session.get(GstSetoff, setoff_id)
    if row is None or row.organization_id != org_id:
        raise FinanceNotFoundError("GST_SETOFF_NOT_FOUND", "That set-off no longer exists.")
    if (await _latest(session, org_id, row.gstin)).id != row.id:
        raise FinanceConflictError("SETOFF_NOT_LATEST", "Only the newest set-off can be undone; undo the later ones first.")
    await sync_source(session, _source(row), {}, created_by=user_id)
    await session.delete(row)
    await session.commit()
