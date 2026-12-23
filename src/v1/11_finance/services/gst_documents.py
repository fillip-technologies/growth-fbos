"""
What one GSTIN issued in one month, in the shape GST returns need: each tax invoice, credit and
debit note with its amounts in rupees, grouped by rate, with its exempt part and HSN/SAC rows.
GSTR-1 (`gst_returns.py`) and GSTR-3B are both built from these.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.errors import TaxConfigError
from finance.money import round_money, to_decimal
from finance.tax.store import load_snapshot
from models.invoice import Invoice, InvoiceLine
from models.tax_registration import OrgTaxRegistration
from services.tax_service import load_tax_lines

DOC_TYPES = ("tax_invoice", "debit_note", "credit_note")
NOT_ISSUED = ("draft", "pending_approval", "cancelled")
AMOUNTS = ("txval", "iamt", "camt", "samt", "csamt")
_TAX_FIELD = {"igst": "iamt", "cgst": "camt", "sgst": "samt", "cess": "csamt"}
# The HSN table split into B2B and B2C from February 2025 (GSTN release note of 23 January 2025).
FIRST_PERIOD = date(2025, 2, 1)
STATE_CODE = re.compile(r"^(0[1-9]|[12][0-9]|3[0-8]|97)$")
HSN_CODE = re.compile(r"^[0-9]{2,8}$")


def period_bounds(period: str) -> tuple[date, date]:
    """'2026-04' as its first and last day."""
    match = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", period)
    if not match:
        raise TaxConfigError("INVALID_RETURN_PERIOD", "Give the month as YYYY-MM.")
    start = date(int(match[1]), int(match[2]), 1)
    if start < FIRST_PERIOD:
        raise TaxConfigError("RETURN_PERIOD_TOO_OLD", "Returns before February 2025 used an older format.")
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


def add_amounts(into: dict, amounts: dict, sign: int = 1) -> None:
    for key in AMOUNTS:
        into[key] = into.get(key, Decimal(0)) + sign * amounts.get(key, Decimal(0))


@dataclass
class HsnRow:
    hsn: str
    uqc: str
    rate: Decimal
    qty: Decimal
    amounts: dict


@dataclass
class ReturnDocument:
    doc_type: str
    number: str
    day: date
    ctin: Optional[str]  # the recipient's GSTIN; none for unregistered and overseas buyers
    pos: str
    export: bool
    inter_state: bool
    reverse_charge: bool
    inv_typ: str  # R, SEWP or SEWOP
    value: Decimal  # the whole document, in rupees
    original: Optional[Invoice]
    rates: dict = field(default_factory=dict)  # rate -> amounts of the taxed lines
    untaxed: dict = field(default_factory=dict)  # nil_rated / exempt / non_taxable -> value
    hsn: list = field(default_factory=list)

    @property
    def sign(self) -> int:
        return -1 if self.doc_type == "credit_note" else 1


async def registration(session: AsyncSession, org_id: uuid.UUID, gstin: str) -> OrgTaxRegistration:
    row = (await session.execute(select(OrgTaxRegistration).where(
        OrgTaxRegistration.organization_id == org_id, OrgTaxRegistration.regime_code == "IN-GST",
        OrgTaxRegistration.registration_no == gstin.strip().upper(),
    ))).scalar_one_or_none()
    if row is None:
        raise TaxConfigError("GSTIN_NOT_REGISTERED", "That GSTIN is not one of your tax registrations.")
    return row


async def load_documents(
    session: AsyncSession, org_id: uuid.UUID, gstin: str, start: date, end: date
) -> tuple[list[ReturnDocument], list[str]]:
    """The documents issued in the window, oldest first, and what a person should check before filing."""
    invoices = list((await session.execute(select(Invoice).where(
        Invoice.organization_id == org_id, Invoice.supplier_gstin == gstin, Invoice.doc_type.in_(DOC_TYPES),
        Invoice.status.not_in(NOT_ISSUED), Invoice.invoice_no.is_not(None),
        Invoice.issue_date >= start, Invoice.issue_date <= end,
    ).order_by(Invoice.issue_date, Invoice.invoice_no))).scalars())
    ids = [invoice.id for invoice in invoices]
    lines: dict[uuid.UUID, list[InvoiceLine]] = defaultdict(list)
    for line in (await session.execute(
        select(InvoiceLine).where(InvoiceLine.invoice_id.in_(ids)).order_by(InvoiceLine.line_no)
    )).scalars():
        lines[line.invoice_id].append(line)
    taxes: dict[tuple, list] = defaultdict(list)
    for tax in await load_tax_lines(session, "invoice", ids):
        taxes[(tax.document_id, tax.line_no)].append(tax)
    originals = {row.id: row for row in (await session.execute(select(Invoice).where(
        Invoice.organization_id == org_id,
        Invoice.id.in_([i.original_invoice_id for i in invoices if i.original_invoice_id]),
    ))).scalars()}

    warnings: list[str] = []
    snapshots: dict = {}
    documents = []
    for invoice in invoices:
        number = invoice.invoice_no
        fx = Decimal(1)
        if invoice.currency != "INR":
            fx = to_decimal(invoice.exchange_rate)
            if fx == 1:
                warnings.append(f"{number} is in {invoice.currency} with no exchange rate, so its amounts are not rupees.")

        def rupees(value) -> Decimal:
            return round_money(to_decimal(value) * fx, "INR")

        export = invoice.supply_type == "export"
        document = ReturnDocument(
            doc_type=invoice.doc_type, number=number, day=invoice.issue_date,
            ctin=None if export else (invoice.recipient_gstin or "").strip().upper() or None,
            pos=invoice.place_of_supply, export=export, inter_state=invoice.supply_type != "intra_state",
            reverse_charge=invoice.reverse_charge, inv_typ="R", value=rupees(invoice.grand_total),
            original=originals.get(invoice.original_invoice_id),
        )
        if not export and not STATE_CODE.match(document.pos or ""):
            warnings.append(f"{number} has no state as its place of supply and is left out.")
            continue
        for line in lines[invoice.id]:
            amounts = dict.fromkeys(AMOUNTS, Decimal(0))
            line_taxes = taxes.get((invoice.id, line.line_no), [])
            rate = Decimal(0)
            for tax in line_taxes:
                box = tax.return_box or tax.component_code.lower()
                if box not in _TAX_FIELD:  # a component added under Tax setup that the return has no column for
                    warnings.append(f"{number}: the tax {tax.component_code} is not a GST head and is left out of the return.")
                    continue
                amounts[_TAX_FIELD[box]] += rupees(tax.tax_amount)
                if box != "cess":
                    rate += to_decimal(tax.rate_percent)
                if tax.rule_code == "SEZ_UNDER_LUT":
                    document.inv_typ = "SEWOP"
                elif tax.rule_code == "SEZ_WITH_PAYMENT":
                    document.inv_typ = "SEWP"
            if line_taxes:
                amounts["txval"] = rupees(line_taxes[0].base_amount)
                add_amounts(document.rates.setdefault(rate, {}), amounts)
            else:
                # No tax at all: exempt, nil-rated or outside GST, by the category's treatment on that day.
                day = invoice.tax_point_date or invoice.issue_date
                if day not in snapshots:
                    snapshots[day] = await load_snapshot(session, org_id, day)
                category = snapshots[day].find("category", line.tax_category_code or "")
                treatment = category.data.treatment if category else "nil_rated"
                amounts["txval"] = rupees(line.taxable_value)
                document.untaxed[treatment] = document.untaxed.get(treatment, Decimal(0)) + amounts["txval"]

            hsn = (line.hsn_code or "").strip()
            if not HSN_CODE.match(hsn):
                warnings.append(f"{number}, line {line.line_no}: no valid HSN/SAC code, so it is missing from the HSN summary.")
                continue
            service = hsn.startswith("99")  # SAC codes are services, which have no unit or quantity
            if not service:
                warnings.append(f"{number}, line {line.line_no}: goods are reported with the unit OTH; check it.")
            document.hsn.append(HsnRow(
                hsn=hsn, uqc="NA" if service else "OTH", rate=rate,
                qty=Decimal(0) if service else to_decimal(line.quantity), amounts=amounts,
            ))
        documents.append(document)
    return documents, warnings
