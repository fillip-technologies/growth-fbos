"""
The quarter's TDS on vendor bills, laid out for the Return Preparation Utility: a challan sheet and a
deductee sheet, columns in the order of Protean's file formats
(https://tinpan.proteantech.in/downloads/e-tds/eTDS-download-regular.html):

- from FY 2026-27: Form 140, file format version 1.2 (22-07-2026), Income-tax Act 2025;
- up to FY 2025-26: Form 26Q, file format version 7.8 (27-05-2025).

This is a worksheet to key or paste from, not the return file itself: no FVU file is made. Columns
those formats mark "not applicable" or filler are left out. TDS is taken as deducted when the bill was
recorded. Salary TDS (Form 138 / 24Q) is not here.

A challan is a `tds` statutory payment; it covers the deductions of its section and month, oldest first.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.errors import TaxConfigError
from finance.money import ZERO, to_decimal
from finance.tax.store import load_snapshot
from models.bill import Bill
from models.statutory import StatutoryPayment
from models.vendor import Vendor
from services.chart_of_accounts import normalize_tds_section
from services.payables_postings import POSTABLE_BILL_STATUSES

FIRST_FORM_140_DAY = date(2026, 4, 1)
PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
# Form 26Q annexure 2: its section codes, by our withholding section.
CODES_26Q = {
    "PROFESSIONAL_FEES": "4JB", "TECHNICAL_FEES": "4JA", "CONTRACTOR": "94C", "COMMISSION": "94H",
    "RENT_PLANT_MACHINERY": "4IA", "RENT_LAND_BUILDING": "4IB",
}


@dataclass
class Deduction:
    bill: Bill
    vendor: Vendor
    amount: Decimal
    challan: int | None = None  # its number in the challan sheet


def quarter_bounds(quarter: str) -> tuple[date, date]:
    """'2026-27-Q1' as April to June 2026."""
    match = re.fullmatch(r"(\d{4})-(\d{2})-Q([1-4])", quarter)
    if not match or (int(match[1]) + 1) % 100 != int(match[2]):
        raise TaxConfigError("INVALID_RETURN_PERIOD", "Give the quarter as FY-Qn, such as 2026-27-Q1.")
    number = int(match[3])
    year = int(match[1]) + (number == 4)
    start = date(year, (1, 4, 7, 10)[number % 4], 1)
    end = (start + timedelta(days=95)).replace(day=1) - timedelta(days=1)
    return start, end


def _d(day: date) -> str:
    return day.strftime("%d/%m/%Y")


def _link(deductions: list[Deduction], challans: list[StatutoryPayment]) -> None:
    left = [to_decimal(challan.amount) for challan in challans]
    for deduction in deductions:
        month = deduction.bill.bill_date.strftime("%Y-%m")
        section = normalize_tds_section(deduction.bill.tds_section)[0]
        for number, challan in enumerate(challans):
            if (challan.period_month == month and normalize_tds_section(challan.tds_section or "")[0] == section
                    and left[number] >= deduction.amount):
                left[number] -= deduction.amount
                deduction.challan = number + 1
                break


async def build(session: AsyncSession, org_id: uuid.UUID, quarter: str) -> tuple[str, list[tuple[str, list[dict]]]]:
    """(the form's number, the workbook's sheets)."""
    start, end = quarter_bounds(quarter)
    new_form = start >= FIRST_FORM_140_DAY
    bills = (await session.execute(select(Bill, Vendor).join(Vendor, Vendor.id == Bill.vendor_id).where(
        Bill.organization_id == org_id, Bill.status.in_(POSTABLE_BILL_STATUSES), Bill.tds_amount > 0,
        Bill.tds_section.is_not(None), Bill.bill_date >= start, Bill.bill_date <= end,
    ).order_by(Bill.bill_date, Bill.bill_no))).all()

    checks: list[str] = []
    deductions = []
    for bill, vendor in bills:
        if bill.currency != "INR":
            checks.append(f"Bill {bill.bill_no} is in {bill.currency} and is left out.")
            continue
        deductions.append(Deduction(bill, vendor, to_decimal(bill.tds_amount)))

    months = sorted({d.bill.bill_date.strftime("%Y-%m") for d in deductions})
    challans = list((await session.execute(select(StatutoryPayment).where(
        StatutoryPayment.organization_id == org_id, StatutoryPayment.kind == "tds",
        StatutoryPayment.period_month.in_(months),
    ).order_by(StatutoryPayment.payment_date, StatutoryPayment.created_at))).scalars())
    _link(deductions, challans)

    snapshots: dict = {}
    rows = []
    for number, deduction in enumerate(deductions, start=1):
        bill, vendor = deduction.bill, deduction.vendor
        problems = []
        pan = (vendor.pan or "").strip().upper()
        if not vendor.has_pan or not PAN.match(pan):
            problems.append("no valid PAN")
            pan = "PANNOTAVBL"
        if bill.bill_date not in snapshots:
            snapshots[bill.bill_date] = await load_snapshot(session, org_id, bill.bill_date)
        section = snapshots[bill.bill_date].withholding_section(bill.tds_section)
        if section is None:
            code = ""
        elif new_form:
            codes = section[1].payment_codes
            code = codes.get(vendor.deductee_type or "", codes.get("default", ""))
        else:
            code = CODES_26Q.get(section[0], "")
        if not code:
            problems.append(f"no section code for {bill.tds_section}")
        if deduction.challan is None:
            problems.append("no challan")
        check = "; ".join(problems)
        if check:
            checks.append(f"Bill {bill.bill_no} ({vendor.name}): {check}.")

        deposited = deduction.amount if deduction.challan else ZERO
        paid, day, rate = to_decimal(bill.taxable_total), _d(bill.bill_date), to_decimal(bill.tds_rate)
        if new_form:
            rows.append({
                "Deductee / Party Detail Record No": number, "Challan reference Number": deduction.challan, "Mode": "O",
                "Deductee's PAN": pan, "Name of the Deductee": vendor.name, "Section Code": code,
                "Deducted tax deposited (Y/N)": "Y" if deduction.challan else "N",
                "Date of payment / Credited": day, "Amount Paid/ Credited": paid, "Total Tax Deducted": deduction.amount,
                "Total Tax Deposited": deposited, "Date of deduction": day, "Rate at which Tax Deducted": rate,
                "Reason for non-deduction / lower / higher deduction": "", "Certificate number (section 395)": "",
                "To check": check,
            })
        else:
            rows.append({
                "Challan-Detail Record Number": deduction.challan, "Deductee / Party Detail Record No": number, "Mode": "O",
                "Deductee Code": "01" if vendor.deductee_type == "company" else "02", "Deductee's PAN": pan,
                "Deductee Ref. No.": "" if PAN.match(pan) else str(number), "Name of deductee": vendor.name,
                "TDS - Income Tax": deduction.amount, "TDS - Surcharge": ZERO, "Health and Education Cess": ZERO,
                "Total Income Tax Deducted at Source": deduction.amount, "Total Tax Deposited": deposited,
                "Amount of Payment / Credit": paid, "Date on which Amount paid / Credited": day,
                "Date on which tax Deducted": day, "Rate at which Tax Deducted": rate, "Book Entry / Cash Indicator": "N",
                "Reason for non-deduction / lower / higher deduction": "", "Section Code": code,
                "Certificate number (section 197)": "", "To check": check,
            })

    challan_rows = []
    for number, challan in enumerate(challans, start=1):
        covered = [d for d in deductions if d.challan == number]
        if not covered:
            continue
        annexure = sum((d.amount for d in covered), ZERO)
        tax, interest, fee = to_decimal(challan.amount), to_decimal(challan.interest), to_decimal(challan.late_fee)
        missing = [name for name, value in (("challan number", challan.challan_no), ("BSR code", challan.bsr_code)) if not value]
        if missing:
            checks.append(f"Challan {number} of {_d(challan.payment_date)}: no {' or '.join(missing)}.")
        head = {"Challan-Detail Record Number": number, "Count of Deductee / Party Records": len(covered), "NIL Challan Indicator": "N"}
        if new_form:
            challan_rows.append({
                **head, "Total tax Deducted": tax, "Total Interest": interest, "Total fee": fee, "Total Penalty / Others": ZERO,
                "Total of Deposit Amount as per Challan": tax + interest + fee, "Mode of payment": "Challan",
                "BSR Code": challan.bsr_code, "Bank Challan No": challan.challan_no, "Date of Bank Challan": _d(challan.payment_date),
                "Total Tax Deposited as per deductee annexure": annexure, "Total Tax Deducted as per deductee annexure": annexure,
                "Minor Head of Challan": "",
            })
        else:
            challan_rows.append({
                **head, "Bank Challan No": challan.challan_no, "BSR Code": challan.bsr_code,
                "Date of Bank Challan": _d(challan.payment_date), "Oltas TDS - Income Tax": tax, "Oltas TDS - Surcharge": ZERO,
                "Oltas TDS - Cess": ZERO, "Oltas TDS - Interest": interest, "Oltas TDS - Others": ZERO,
                "Total of Deposit Amount as per Challan": tax + interest + fee,
                "Total Tax Deposit Amount as per deductee annexure": annexure, "TDS - Income Tax": annexure,
                "TDS - Surcharge": ZERO, "TDS - Cess": ZERO, "Total Income Tax Deducted at Source": annexure,
                "TDS - Interest": interest, "TDS - Others": ZERO, "By Book entry": "N", "Fee": fee, "Minor Head of Challan": "",
            })

    form = "140" if new_form else "26Q"
    return form, [("Challans", challan_rows), ("Deductees", rows), ("To check", [{"To check": text} for text in checks])]
