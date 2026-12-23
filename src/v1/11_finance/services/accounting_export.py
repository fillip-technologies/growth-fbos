"""
The books of a period as a file for another accounting program.

Tally: TallyPrime's XML import requests, after https://help.tallysolutions.com/sample-xml/ (last updated
22-08-2025; copies of its samples are `tests/fixtures/tally_*.xml`). Two files in a zip, to import in
order: ledger masters (the chart of accounts under Tally's predefined groups), then vouchers. A debit
is ISDEEMEDPOSITIVE Yes with a negative amount, a credit No with a positive one; dates are YYYYMMDD.

Zoho Books: a CSV for Accountant > Manual Journals > Import. Zoho asks you to match columns to its
fields while importing, so these are plain names, not a fixed layout.

Only entries that are in the books go out: posted ones and reversed ones with their reversals, never
waiting or rejected ones.
"""
import csv
from datetime import date
import io
import re
import uuid
from xml.etree import ElementTree as ET
import zipfile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.ledger import JournalEntry, JournalLine, LedgerAccount
from services import chart_of_accounts
from services.posting import BOOKS_CURRENCY, IN_BOOKS

MONEY = ("bank", "cash", "card", "gateway")
# Ledger account sub type -> Tally's predefined group; what is not listed goes by account type.
GROUPS = {
    ("asset", "bank"): "Bank Accounts", ("asset", "gateway"): "Bank Accounts", ("asset", "cash"): "Cash-in-hand",
    ("asset", "receivable"): "Sundry Debtors", ("asset", "tax"): "Duties & Taxes",
    ("asset", "advance"): "Loans & Advances (Asset)", ("asset", "investment"): "Investments",
    ("asset", "fixed_asset"): "Fixed Assets", ("asset", "contra_asset"): "Fixed Assets",
    ("liability", "payable"): "Sundry Creditors", ("liability", "tax"): "Duties & Taxes",
    ("liability", "loan"): "Loans (Liability)", ("equity", "retained_earnings"): "Reserves & Surplus",
}
BY_TYPE = {
    "asset": "Current Assets", "liability": "Current Liabilities", "equity": "Capital Account",
    "income": "Indirect Incomes", "expense": "Indirect Expenses",
}
# Control accounts of money owed to staff or not yet billed by anyone are not trade creditors.
NOT_TRADE_CREDITORS = ("expenses_payable", "salary_payable")
SALES_KEYS = ("service_income", "product_income")
_UNSAFE = re.compile("[^\t\n\r -\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def tally_group(account: LedgerAccount) -> str:
    if account.system_key in SALES_KEYS:
        return "Sales Accounts"
    if account.system_key in NOT_TRADE_CREDITORS:
        return "Current Liabilities"
    return GROUPS.get((account.account_type, account.sub_type), BY_TYPE[account.account_type])


def _ledger_names(accounts: list[LedgerAccount]) -> dict[uuid.UUID, str]:
    """Tally knows a ledger by its name, so two accounts of one name are told apart by their code."""
    seen: dict[str, int] = {}
    for account in accounts:
        seen[account.name.casefold()] = seen.get(account.name.casefold(), 0) + 1
    return {a.id: a.name if seen[a.name.casefold()] == 1 else f"{a.name} ({a.code})" for a in accounts}


def voucher_type(entry: JournalEntry, lines: list[JournalLine], accounts: dict) -> str:
    """By what moved, since Tally refuses a Payment, Receipt or Contra whose money lines don't fit."""
    money = [line for line in lines if accounts[line.account_id].sub_type in MONEY]
    if money and len(money) == len(lines):
        return "Contra"
    into, out = any(line.debit for line in money), any(line.credit for line in money)
    if into != out:
        return "Receipt" if into else "Payment"
    if not money and entry.reversal_of_id is None:
        if entry.source_type == "invoice" and any(
            line.credit and accounts[line.account_id].account_type == "income" for line in lines
        ):
            return "Sales"
        if entry.source_type == "bill":
            return "Purchase"
    return "Journal"


async def load(session: AsyncSession, org_id: uuid.UUID, start: date, end: date):
    await chart_of_accounts.ensure_chart(session, org_id)
    accounts = list((await session.execute(
        select(LedgerAccount).where(LedgerAccount.organization_id == org_id).order_by(LedgerAccount.code)
    )).scalars())
    in_range = (
        JournalEntry.organization_id == org_id, JournalEntry.status.in_(IN_BOOKS), JournalEntry.currency == BOOKS_CURRENCY,
        JournalEntry.entry_date >= start, JournalEntry.entry_date <= end,
    )
    entries = list((await session.execute(
        select(JournalEntry).where(*in_range).order_by(JournalEntry.entry_date, JournalEntry.entry_no)
    )).scalars())
    lines: dict[uuid.UUID, list[JournalLine]] = {entry.id: [] for entry in entries}
    for line in (await session.execute(
        select(JournalLine).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(*in_range).order_by(JournalLine.line_no)
    )).scalars():
        lines[line.entry_id].append(line)
    return accounts, entries, lines


def _add(parent: ET.Element, tag: str, text: str | None = None, **attributes) -> ET.Element:
    element = ET.SubElement(parent, tag, attributes)
    if text is not None:
        element.text = _UNSAFE.sub("", text)
    return element


def _message(parent: ET.Element) -> ET.Element:
    return _add(parent, "TALLYMESSAGE", **{"xmlns:UDF": "TallyUDF"})


def tally_masters(accounts: list[LedgerAccount]) -> bytes:
    envelope = ET.Element("ENVELOPE")
    _add(_add(envelope, "HEADER"), "TALLYREQUEST", "Import Data")
    body = _add(_add(envelope, "BODY"), "IMPORTDATA")
    _add(_add(body, "REQUESTDESC"), "REPORTNAME", "All Masters")
    data = _add(body, "REQUESTDATA")
    names = _ledger_names(accounts)
    for account in accounts:
        ledger = _add(_message(data), "LEDGER", Action="Create")
        _add(ledger, "NAME", names[account.id])
        _add(ledger, "PARENT", tally_group(account))
    return ET.tostring(envelope, encoding="utf-8")


def tally_vouchers(accounts: list[LedgerAccount], entries: list[JournalEntry], lines: dict) -> bytes:
    by_id, names = {a.id: a for a in accounts}, _ledger_names(accounts)
    envelope = ET.Element("ENVELOPE")
    header = _add(envelope, "HEADER")
    for tag, text in (("VERSION", "1"), ("TALLYREQUEST", "Import"), ("TYPE", "Data"), ("ID", "Vouchers")):
        _add(header, tag, text)
    body = _add(envelope, "BODY")
    _add(body, "DESC")
    data = _add(body, "DATA")
    for entry in entries:
        voucher = _add(_message(data), "VOUCHER")
        _add(voucher, "DATE", entry.entry_date.strftime("%Y%m%d"))
        _add(voucher, "VOUCHERTYPENAME", voucher_type(entry, lines[entry.id], by_id))
        _add(voucher, "VOUCHERNUMBER", entry.entry_no)
        _add(voucher, "PERSISTEDVIEW", "Accounting Voucher View")
        _add(voucher, "ISINVOICE", "No")
        _add(voucher, "NARRATION", entry.memo or "")
        for line in lines[entry.id]:
            item = _add(voucher, "ALLLEDGERENTRIES.LIST")
            _add(item, "LEDGERNAME", names[line.account_id])
            _add(item, "ISDEEMEDPOSITIVE", "Yes" if line.debit else "No")
            _add(item, "AMOUNT", f"-{line.debit:.2f}" if line.debit else f"{line.credit:.2f}")
    return ET.tostring(envelope, encoding="utf-8")


def tally_zip(accounts, entries, lines) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("1-ledgers.xml", tally_masters(accounts))
        archive.writestr("2-vouchers.xml", tally_vouchers(accounts, entries, lines))
    return buffer.getvalue()


def _cell(text: str) -> str:
    """Spreadsheets run text that starts like a formula; keep it text."""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def zoho_csv(accounts, entries, lines) -> bytes:
    names = {a.id: a.name for a in accounts}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Journal Date", "Journal Number", "Reference Number", "Notes", "Account", "Description", "Debit", "Credit"])
    for entry in entries:
        for line in lines[entry.id]:
            writer.writerow([
                entry.entry_date.isoformat(), entry.entry_no, entry.entry_no, _cell(entry.memo or ""),
                _cell(names[line.account_id]), _cell(line.memo or ""),
                f"{line.debit:.2f}" if line.debit else "", f"{line.credit:.2f}" if line.credit else "",
            ])
    return buffer.getvalue().encode("utf-8")
