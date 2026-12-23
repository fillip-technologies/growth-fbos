"""
GSTR-3B: the month's summary return for one GSTIN.

Format: GSTN "GSTR3B - Save GSTR3B data" request payload, version v7.0 (published 15-09-2025, listed as
draft; the portal lists no final version), https://developer.gst.gov.in/apiportal/taxpayer/returns.
Its JSON schema is `tests/fixtures/gstr3b_save_v7.0.schema.json`. v7.1 (23-03-2026, draft) publishes no
request schema yet (checked 2026-12-23).

Table 4 follows CBIC Circular 170/02/2022-GST: all input tax is shown as available (4A), what may
not be claimed is reversed in 4B(1), and 4C is the difference.

Input tax comes from bills and vendor credits. With more than one GSTIN, a bill belongs to the
registration in its place of supply's state, else to the default one.

Not covered: imports (4A 1-2), ISD credit, table 5 (exempt inward supplies), e-commerce, interest and late fee.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import to_decimal
from models.bill import Bill, BillLine, VendorCredit, VendorCreditLine
from models.document_tax import DocumentTaxLine
from models.ledger import JournalEntry, JournalLine
from models.tax_registration import OrgTaxRegistration
from models.vendor import Vendor
from services import chart_of_accounts, gst_documents
from services.gst_documents import AMOUNTS, ReturnDocument, add_amounts
from services.payables_postings import POSTABLE_BILL_STATUSES

HEADS = ("iamt", "camt", "samt", "csamt")
# No cess: a bill's journal entry does not carry it, so the return and the set-off must not either.
_BOX = {"igst": "iamt", "cgst": "camt", "sgst": "samt"}


def _zero(keys=HEADS) -> dict:
    return dict.fromkeys(keys, Decimal("0.00"))


def outward(documents: list[ReturnDocument], warnings: list[str]) -> tuple[dict, dict]:
    """Table 3.1 (a), (b), (c), (e) and table 3.2 (inter-state supplies to unregistered buyers, by state)."""
    rows = {key: _zero(AMOUNTS) for key in ("osup_det", "osup_zero", "osup_nil_exmp", "osup_nongst")}
    unregistered: dict[str, dict] = {}
    for document in documents:
        sign = document.sign
        if document.reverse_charge:
            warnings.append(f"{document.number} is on reverse charge: the buyer pays its tax, so it is not in GSTR-3B.")
            continue
        zero_rated = document.export or document.inv_typ in ("SEWP", "SEWOP")
        for rate, amounts in document.rates.items():
            if zero_rated:
                add_amounts(rows["osup_zero"], amounts, sign)
            elif rate == 0:
                add_amounts(rows["osup_nil_exmp"], amounts, sign)
            else:
                add_amounts(rows["osup_det"], amounts, sign)
                if document.inter_state and not document.ctin:
                    add_amounts(unregistered.setdefault(document.pos, {}), amounts, sign)
        for treatment, value in document.untaxed.items():
            rows["osup_nongst" if treatment == "non_taxable" else "osup_nil_exmp"]["txval"] += sign * value
    return rows, unregistered


async def _attribution(session: AsyncSession, org_id: uuid.UUID, registration: OrgTaxRegistration):
    """Whether a purchase supplied to this place belongs to this registration."""
    rows = list((await session.execute(select(OrgTaxRegistration).where(
        OrgTaxRegistration.organization_id == org_id, OrgTaxRegistration.regime_code == "IN-GST",
    ).order_by(OrgTaxRegistration.is_default.desc(), OrgTaxRegistration.registration_no))).scalars())

    def belongs(place: Optional[str]) -> bool:
        owner = next((r for r in rows if r.registration_no[:2] == place), rows[0])
        return owner.id == registration.id

    return belongs, len(rows) > 1


async def inward(
    session: AsyncSession, org_id: uuid.UUID, registration: OrgTaxRegistration, start: date, end: date,
    warnings: list[str],
) -> tuple[dict, dict, dict]:
    """Table 3.1(d) reverse-charge purchases, 4A input tax available by kind, and 4B(1) not claimable."""
    belongs, several = await _attribution(session, org_id, registration)
    reverse_charge = _zero(AMOUNTS)
    available = {"ISRC": _zero(), "OTH": _zero()}
    blocked = _zero()

    bills = [bill for bill in (await session.execute(select(Bill).where(
        Bill.organization_id == org_id, Bill.status.in_(POSTABLE_BILL_STATUSES),
        Bill.bill_date >= start, Bill.bill_date <= end,
    ).order_by(Bill.bill_date, Bill.bill_no))).scalars() if belongs(bill.place_of_supply)]
    ids = [bill.id for bill in bills]
    lines = list((await session.execute(
        select(BillLine).where(BillLine.bill_id.in_(ids)).order_by(BillLine.line_no)
    )).scalars())
    taxes: dict[tuple, list] = {}
    for tax in (await session.execute(select(DocumentTaxLine).where(
        DocumentTaxLine.document_type == "bill", DocumentTaxLine.document_id.in_(ids),
    ))).scalars():
        taxes.setdefault((tax.document_id, tax.line_no), []).append(tax)
    unregistered_vendors = set((await session.execute(select(Vendor.id).where(
        Vendor.organization_id == org_id, Vendor.id.in_([bill.vendor_id for bill in bills]), Vendor.gstin.is_(None),
    ))).scalars())

    by_id = {bill.id: bill for bill in bills}
    for line in lines:
        bill = by_id[line.bill_id]
        if bill.currency != "INR":
            warnings.append(f"Bill {bill.bill_no} is in {bill.currency} and is left out.")
            continue
        on_line = taxes.get((bill.id, line.line_no), [])
        amounts = {"iamt": to_decimal(line.igst_amount), "camt": to_decimal(line.cgst_amount),
                   "samt": to_decimal(line.sgst_amount), "csamt": Decimal("0.00")}
        charged_back = [tax for tax in on_line if tax.behaviour == "reverse_charge"]
        if charged_back:
            amounts = _zero()
            for tax in charged_back:
                box = tax.return_box or tax.component_code.lower()
                if box not in _BOX:
                    warnings.append(f"Bill {bill.bill_no}: the tax {tax.component_code} is not tracked on bills and is left out.")
                    continue
                amounts[_BOX[box]] += to_decimal(tax.tax_amount)
        is_reverse_charge = bool(charged_back) or (not on_line and bill.reverse_charge)
        if not any(amounts.values()):
            continue
        if is_reverse_charge:
            add_amounts(reverse_charge, {**amounts, "txval": to_decimal(line.taxable_amount)})
        elif bill.vendor_id in unregistered_vendors:
            warnings.append(f"Bill {bill.bill_no} charges tax but its vendor has no GSTIN: check that it can be claimed.")
        kind = "ISRC" if is_reverse_charge else "OTH"
        for head in HEADS:
            available[kind][head] += amounts[head]
            if not line.itc_claimable:
                blocked[head] += amounts[head]

    # Vendor credits take input tax back. They carry no place of supply, so they stay with the default one.
    if belongs(None):
        for line, credit in (await session.execute(
            select(VendorCreditLine, VendorCredit).join(VendorCredit, VendorCredit.id == VendorCreditLine.vendor_credit_id)
            .where(VendorCredit.organization_id == org_id, VendorCredit.currency == "INR",
                   VendorCredit.credit_date >= start, VendorCredit.credit_date <= end)
        )).all():
            for head, value in (("iamt", line.igst_amount), ("camt", line.cgst_amount), ("samt", line.sgst_amount)):
                available["OTH"][head] -= to_decimal(value)
                if not line.itc_claimable:
                    blocked[head] -= to_decimal(value)
    # 4B(1) cannot be negative: what a credit takes back beyond this month's blocked tax is added back to 4A.
    for head in HEADS:
        if blocked[head] < 0:
            available["OTH"][head] -= blocked[head]
            blocked[head] = Decimal("0.00")

    if several and (bills or any(available["OTH"].values())):
        warnings.append("You have several GSTINs: check that these bills were supplied to this one (by place of supply).")
    account = await chart_of_accounts.system_account(session, org_id, "gst_input_unclassified")
    if (await session.execute(
        select(JournalLine.id).join(JournalEntry, JournalEntry.id == JournalLine.entry_id).where(
            JournalLine.account_id == account.id, JournalEntry.status.in_(("posted", "reversed")),
            JournalEntry.entry_date >= start, JournalEntry.entry_date <= end,
        ).limit(1)
    )).first():
        warnings.append("Some expense GST is still 'to classify' and is not counted: only bills are.")
    return reverse_charge, available, blocked


def _n(amounts: dict, *keys: str) -> dict:
    return {key: float(amounts[key]) for key in keys}


def payload(gstin: str, period_mmyyyy: str, supplies: dict, unregistered: dict, reverse_charge: dict,
            available: dict, blocked: dict) -> dict:
    net = {head: available["ISRC"][head] + available["OTH"][head] - blocked[head] for head in HEADS}
    body = {
        "gstin": gstin,
        "ret_period": period_mmyyyy,
        "sup_details": {
            "osup_det": _n(supplies["osup_det"], *AMOUNTS),
            "osup_zero": _n(supplies["osup_zero"], "txval", "iamt", "csamt"),
            "osup_nil_exmp": _n(supplies["osup_nil_exmp"], "txval"),
            "isup_rev": _n(reverse_charge, *AMOUNTS),
            "osup_nongst": _n(supplies["osup_nongst"], "txval"),
        },
        "itc_elg": {
            "itc_avl": [
                {"ty": kind, **_n(available.get(kind, _zero()), *HEADS)}
                for kind in ("IMPG", "IMPS", "ISRC", "ISD", "OTH")
            ],
            "itc_rev": [{"ty": "RUL", **_n(blocked, *HEADS)}, {"ty": "OTH", **_n(_zero(), *HEADS)}],
            "itc_net": _n(net, *HEADS),
        },
    }
    if unregistered:
        body["inter_sup"] = {"unreg_details": [
            {"pos": pos, **_n(amounts, "txval", "iamt")} for pos, amounts in sorted(unregistered.items())
        ]}
    return body


async def gstr3b(session: AsyncSession, org_id: uuid.UUID, gstin: str, period: str) -> tuple[dict, list[str]]:
    start, end = gst_documents.period_bounds(period)
    registration = await gst_documents.registration(session, org_id, gstin)
    documents, warnings = await gst_documents.load_documents(session, org_id, registration.registration_no, start, end)
    warnings = [w for w in warnings if "HSN" not in w and "unit OTH" not in w]  # GSTR-3B has no HSN table
    supplies, unregistered = outward(documents, warnings)
    reverse_charge, available, blocked = await inward(session, org_id, registration, start, end, warnings)
    body = payload(registration.registration_no, start.strftime("%m%Y"), supplies, unregistered,
                   reverse_charge, available, blocked)
    return body, warnings


SUMMARY_ROWS = (
    ("osup_det", "3.1(a) Outward taxable supplies"),
    ("osup_zero", "3.1(b) Zero-rated supplies"),
    ("osup_nil_exmp", "3.1(c) Nil-rated and exempt supplies"),
    ("isup_rev", "3.1(d) Purchases on reverse charge"),
    ("osup_nongst", "3.1(e) Non-GST supplies"),
)


def summary_rows(body: dict) -> list[dict]:
    """The return's figures as labelled rows, for reading on screen."""
    itc = body["itc_elg"]
    available = {row["ty"]: row for row in itc["itc_avl"]}
    rows = [(key, label, body["sup_details"][key]) for key, label in SUMMARY_ROWS]
    rows += [
        ("itc_reverse_charge", "4(A)(3) Input tax on reverse-charge purchases", available["ISRC"]),
        ("itc_other", "4(A)(5) All other input tax", available["OTH"]),
        ("itc_blocked", "4(B)(1) Input tax that cannot be claimed", itc["itc_rev"][0]),
        ("itc_net", "4(C) Net input tax credit", itc["itc_net"]),
    ]

    def value(row: dict, key: str) -> Decimal:
        return to_decimal(row.get(key, 0)).quantize(Decimal("0.00"))

    return [
        {
            "key": key, "label": label, "taxable_value": value(row, "txval") if "txval" in row else None,
            "igst": value(row, "iamt"), "cgst": value(row, "camt"), "sgst": value(row, "samt"), "cess": value(row, "csamt"),
        }
        for key, label, row in rows
    ]
