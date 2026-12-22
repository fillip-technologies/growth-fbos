"""
Invoices, credit notes and debit notes.

Taxes come from the tax engine (services/tax_service.py) on the organization's configuration:
worked out when a draft is saved, worked out again as of the issue date when it is issued,
then frozen. Numbers come from series templates. Credit notes copy the original's tax
treatment and never mark an invoice paid; write-offs change no tax.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, List, Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ContractNotFoundError,
    CrmUnavailableError,
    InvalidDateRangeError,
    InvalidStateTransitionError,
    InvoiceAlreadyIssuedError,
    InvoiceNotFoundError,
    InvoiceNotIssuedError,
    OfferingNotFoundError,
    PermissionDeniedError,
    PreconditionRequiredError,
    ProformaNotIssuableError,
    FinanceServiceError,
    VersionConflictError,
)
from finance import policies
from finance.deadlines import Deadline, deadlines_for
from finance.errors import FinanceConflictError, TaxConfigError
from finance.money import ZERO, as_float, to_decimal
from finance.numbering import next_document_number
from finance.packs import get_pack
from finance.receivables import settlement
from finance.tax.config_schema import SeriesTemplateData
from finance.tax.result import TaxResult
from finance.tax.store import load_snapshot
from models.customer import Client
from models.document_tax import DocumentTaxLine
from models.invoice import Invoice, InvoiceLine
from models.receivables import InvoiceWriteOff
from models.tax_registration import OrgTaxRegistration
from schemas.common import CUSTOMER_PO_FIELDS, Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.invoice import (
    CreditNoteCreate,
    DebitNoteCreate,
    InvoiceDraftCreate,
    InvoiceIssue,
    InvoiceLineInput,
    InvoiceLineResponse,
    InvoiceResponse,
    InvoiceTotals,
    InvoiceUpdate,
    WriteOffCreate,
)
from schemas.common import ClientRef
from schemas.tax import DeadlineInfo, LineTax, TaxAmount, WithholdingPreview
from services import customers, org_fiscal, revenue_client, sales_postings
from schemas.finance import LedgerEntryRef
from services.customers import require_billing_address
from services.list_search import contains, customer_matches, search_term
from services.revenue_client import OfferingFacts
from services.pagination import count_rows, page_offset
from services.tax_service import (
    DocumentLineSpec,
    TaxCalculation,
    calculate_document,
    copy_tax_lines,
    group_by_document,
    legacy_rate,
    legacy_split,
    load_tax_lines,
    parse_address,
    registration_snapshot,
    replace_tax_lines,
    totals_of,
    withholding_json,
)

TAX_DOCUMENT = "invoice"  # DocumentTaxLine.document_type for every invoice doc_type
CREDITABLE_STATUSES = ("issued", "partially_paid", "paid", "overdue")
PROFORMA = "proforma"


@dataclass(frozen=True)
class CustomerPo:
    """The customer's purchase order / work order a document bills against (B4)."""

    number: Optional[str] = None
    dated: Optional[date] = None


@dataclass(frozen=True)
class DraftLine:
    """A line to put on a document: what it says, plus what the tax engine needs."""

    description: str
    offering_id: Optional[uuid.UUID]
    spec: DocumentLineSpec
    subscription_id: Optional[uuid.UUID] = None


# ---------------------------------------------------------------- building lines


async def _offerings_for(org_id: uuid.UUID, ids: Iterable[Optional[uuid.UUID]]) -> dict[uuid.UUID, OfferingFacts]:
    """The offerings the lines name, from the CRM (which keeps them)."""
    wanted = {offering_id for offering_id in ids if offering_id is not None}
    if not wanted:
        return {}
    revenue = revenue_client.current()
    if revenue is None:
        raise CrmUnavailableError()
    found = await revenue.offerings(org_id, wanted)
    missing = wanted - set(found)
    if missing:
        raise OfferingNotFoundError(str(next(iter(missing))))
    return found


def draft_lines_from_inputs(lines: List[InvoiceLineInput], offerings: dict[uuid.UUID, OfferingFacts]) -> list[DraftLine]:
    """Category precedence: the line's, the offering's, the line's legacy rate, the offering's legacy rate."""
    drafted = []
    for line_no, line in enumerate(lines, start=1):
        offering = offerings.get(line.offering_id) if line.offering_id else None
        category = line.tax_category_code or (offering.tax_category_code if offering else None)
        rate = None
        if category is None:
            if line.gst_rate is not None:
                rate = to_decimal(line.gst_rate)
            elif offering is not None:
                rate = legacy_rate(offering.gst_code)
        drafted.append(DraftLine(
            description=line.description,
            offering_id=line.offering_id,
            subscription_id=line.subscription_id,
            spec=DocumentLineSpec(
                line_no=line_no,
                quantity=to_decimal(line.quantity),
                unit_price=to_decimal(line.unit_price.amount),
                discount_amount=to_decimal(line.discount.amount) if line.discount else ZERO,
                category_code=category,
                legacy_rate=rate,
                classification_code=line.sac_code or (offering.sac_code if offering else None),
            ),
        ))
    return drafted


def _specs_from_stored(lines: list[InvoiceLine]) -> list[DocumentLineSpec]:
    return [
        DocumentLineSpec(
            line_no=line.line_no,
            quantity=to_decimal(line.quantity),
            unit_price=to_decimal(line.unit_price),
            discount_amount=to_decimal(line.discount),
            category_code=line.tax_category_code,
            classification_code=line.hsn_code,
        )
        for line in lines
    ]


# ---------------------------------------------------------------- writing results


def _write_header(invoice: Invoice, calculation: TaxCalculation, client: Client, tax_point: date) -> None:
    result = calculation.result
    split = legacy_split(result.taxes)
    invoice.tax_registration_id = calculation.registration.id
    invoice.supplier_gstin = calculation.registration.registration_no
    invoice.recipient_gstin = client.gstin
    invoice.place_of_supply = result.place_of_supply or _customer_country(client, calculation)
    invoice.supply_type = result.supply_type
    invoice.reverse_charge = result.reverse_charge
    invoice.tax_point_date = tax_point
    invoice.config_revision = result.config_revision
    invoice.tax_notes = list(result.notes)
    invoice.withholding = withholding_json(result)
    invoice.expected_withholding = result.withheld_total
    invoice.taxable_total = result.taxable_total
    invoice.cgst_total, invoice.sgst_total, invoice.igst_total = split["cgst"], split["sgst"], split["igst"]
    invoice.round_off = result.round_off
    invoice.grand_total = result.grand_total


def _customer_country(client: Client, calculation: TaxCalculation) -> str:
    return (parse_address(client.billing_address).get("country") or calculation.regime.country).upper()


def _write_lines(invoice_id: uuid.UUID, result: TaxResult, drafted: list[DraftLine]) -> list[InvoiceLine]:
    rows = []
    for line, draft in zip(result.lines, drafted):
        split = legacy_split(line.taxes)
        rows.append(InvoiceLine(
            invoice_id=invoice_id, offering_id=draft.offering_id, subscription_id=draft.subscription_id,
            line_no=line.line_no, description=draft.description,
            hsn_code=line.classification_code, quantity=draft.spec.quantity, unit_price=draft.spec.unit_price,
            discount=line.discount, taxable_value=line.taxable_value, cgst_amount=split["cgst"],
            sgst_amount=split["sgst"], igst_amount=split["igst"], line_total=line.line_total,
            tax_category_code=line.category_code, tax_rate=line.effective_percent,
        ))
    return rows


def _refresh_lines(stored: list[InvoiceLine], result: TaxResult) -> None:
    by_line = {line.line_no: line for line in result.lines}
    for row in stored:
        line = by_line[row.line_no]
        split = legacy_split(line.taxes)
        row.discount, row.taxable_value, row.line_total = line.discount, line.taxable_value, line.line_total
        row.cgst_amount, row.sgst_amount, row.igst_amount = split["cgst"], split["sgst"], split["igst"]
        row.tax_category_code, row.tax_rate, row.hsn_code = line.category_code, line.effective_percent, line.classification_code


# ---------------------------------------------------------------- reading back


def _money(amount, currency: str) -> Money:
    return Money(amount=as_float(to_decimal(amount)), currency=currency)


def _line_taxes(tax_lines: list[DocumentTaxLine], line_no: int, currency: str) -> list[LineTax]:
    return [
        LineTax(component_code=tax.component_code, label=tax.label, behaviour=tax.behaviour,
                rate=as_float(to_decimal(tax.rate_percent)), amount=_money(tax.tax_amount, currency),
                base=_money(tax.base_amount, currency), rule_code=tax.rule_code)
        for tax in tax_lines
        if tax.line_no == line_no
    ]


def _totals(invoice: Invoice, tax_lines: list[DocumentTaxLine]) -> InvoiceTotals:
    currency = invoice.currency
    totals = totals_of(tax_lines)
    return InvoiceTotals(
        taxable_total=_money(invoice.taxable_total, currency),
        cgst_total=_money(invoice.cgst_total, currency),
        sgst_total=_money(invoice.sgst_total, currency),
        igst_total=_money(invoice.igst_total, currency),
        grand_total=_money(invoice.grand_total, currency),
        taxes=[
            TaxAmount(component_code=total.component_code, label=total.label, behaviour=total.behaviour,
                      rate=as_float(total.percent), amount=_money(total.amount, currency))
            for total in totals
        ],
        tax_total=_money(sum((total.amount for total in totals if total.behaviour in ("added", "collected")), ZERO), currency),
        round_off=_money(invoice.round_off, currency),
    )


def _withholding_previews(invoice: Invoice) -> list[WithholdingPreview]:
    currency = invoice.currency
    return [
        WithholdingPreview(
            section_code=item["section_code"], statute_ref=item["statute_ref"], payment_code=item.get("payment_code"),
            rate=float(item["percent"]), base=_money(item["base"], currency), amount=_money(item["amount"], currency),
            certificate_no=item.get("certificate_no"),
        )
        for item in invoice.withholding or []
    ]


def format_invoice_response(
    invoice: Invoice,
    client: Client,
    lines: List[InvoiceLine],
    tax_lines: list[DocumentTaxLine],
    deadlines: Optional[list[DeadlineInfo]] = None,
) -> InvoiceResponse:
    currency = invoice.currency
    line_responses = [
        InvoiceLineResponse(
            line_no=line.line_no,
            description=line.description,
            sac_code=line.hsn_code,
            quantity=float(line.quantity),
            unit_price=_money(line.unit_price, currency),
            discount=_money(line.discount, currency),
            taxable_value=_money(line.taxable_value, currency),
            gst_rate=as_float(to_decimal(line.tax_rate)) if line.tax_rate is not None else 0.0,
            cgst=_money(line.cgst_amount, currency),
            sgst=_money(line.sgst_amount, currency),
            igst=_money(line.igst_amount, currency),
            line_total=_money(line.line_total, currency),
            tax_category_code=line.tax_category_code,
            subscription_id=line.subscription_id,
            taxes=_line_taxes(tax_lines, line.line_no, currency),
        )
        for line in lines
    ]
    return InvoiceResponse(
        id=invoice.id,
        invoice_no=invoice.invoice_no,
        doc_type=invoice.doc_type,
        status=invoice.status,
        client=ClientRef(id=client.id, name=client.name),
        contract_id=invoice.contract_id,
        work_unit_id=invoice.work_unit_id,
        service_period_start=invoice.service_period_start,
        service_period_end=invoice.service_period_end,
        original_invoice_id=invoice.original_invoice_id,
        issue_date=invoice.issue_date,
        due_date=invoice.due_date,
        supplier_gstin=invoice.supplier_gstin,
        recipient_gstin=invoice.recipient_gstin,
        place_of_supply=invoice.place_of_supply,
        currency=currency,
        lines=line_responses,
        totals=_totals(invoice, tax_lines),
        amount_settled=_money(invoice.amount_settled, currency),
        balance_due=_money(invoice.balance_due, currency),
        e_invoice=None,
        pdf_document_id=invoice.pdf_document_id,
        client_snapshot=invoice.client_snapshot,
        version=invoice.version,
        tax_registration_id=invoice.tax_registration_id,
        supplier_snapshot=invoice.supplier_snapshot,
        supply_type=invoice.supply_type,
        tax_point_date=invoice.tax_point_date,
        tax_notes=list(invoice.tax_notes or []),
        withholding=_withholding_previews(invoice),
        net_receivable=_money(to_decimal(invoice.grand_total) - to_decimal(invoice.expected_withholding), currency),
        credited_amount=_money(invoice.credited_amount, currency),
        written_off_amount=_money(invoice.written_off_amount, currency),
        schedule_line_id=invoice.schedule_line_id,
        note_reason=invoice.note_reason,
        deadlines=deadlines or [],
        sent_at=invoice.sent_at,
        converted_to_id=invoice.converted_to_id,
        converted_from_id=invoice.converted_from_id,
        customer_po_number=invoice.customer_po_number,
        customer_po_date=invoice.customer_po_date,
    )


async def _lines_of(session: AsyncSession, invoice_id: uuid.UUID) -> list[InvoiceLine]:
    rows = await session.execute(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id).order_by(InvoiceLine.line_no.asc())
    )
    return list(rows.scalars().all())


async def _invoice_in_org(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice:
    invoice = await session.get(Invoice, invoice_id)
    if not invoice or invoice.organization_id != org_id:
        raise InvoiceNotFoundError(str(invoice_id))
    return invoice


def _check_version(if_match: Optional[str], version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    if int(if_match.strip('"').replace("W/", "")) != version:
        raise VersionConflictError(version)


async def _numbers_used(session: AsyncSession, org_id: uuid.UUID, doc_type: str, supplier_gstin: Optional[str]) -> list[str]:
    rows = await session.execute(
        select(Invoice.invoice_no).where(
            Invoice.organization_id == org_id, Invoice.doc_type == doc_type, Invoice.supplier_gstin == supplier_gstin,
            Invoice.invoice_no.is_not(None),
        )
    )
    return [number for number in rows.scalars().all() if number]


async def _issue_number(
    session: AsyncSession, org_id: uuid.UUID, doc_type: str, on: date, registration_id: Optional[uuid.UUID]
) -> str:
    """The next number in the registration's series for this document type, as of `on`."""
    snapshot = await load_snapshot(session, org_id, on)
    registration = await session.get(OrgTaxRegistration, registration_id) if registration_id else None
    regime = snapshot.regime(registration.regime_code) if registration else None
    _, number = await next_document_number(
        session, org_id, doc_type, on, snapshot, await org_fiscal.document_fiscal_year_start(org_id, regime),
        existing_numbers=lambda: _numbers_used(session, org_id, doc_type, registration.registration_no if registration else None),
        registration_id=registration_id,
        number_rules=regime.document_number if regime else None,
        jurisdiction=registration.jurisdiction_code if registration else None,
    )
    return number


def _shipped_template(doc_type: str) -> Optional[SeriesTemplateData]:
    """The number format the service ships for a document type (the latest core pack)."""
    entry = next(
        (e for e in get_pack("core").entries if e.kind == "series_template" and e.code == doc_type), None
    )
    return SeriesTemplateData(**entry.data) if entry else None


async def _proforma_number(session: AsyncSession, org_id: uuid.UUID, on: date) -> str:
    """The next proforma number (PF-2026-0001): the organization's own series, never the tax invoices'."""
    snapshot = await load_snapshot(session, org_id, on)

    async def used() -> list[str]:
        rows = await session.execute(
            select(Invoice.invoice_no).where(
                Invoice.organization_id == org_id, Invoice.doc_type == PROFORMA, Invoice.invoice_no.is_not(None)
            )
        )
        return [number for number in rows.scalars().all() if number]

    _, number = await next_document_number(
        session, org_id, PROFORMA, on, snapshot, await org_fiscal.document_fiscal_year_start(org_id, None),
        existing_numbers=used, default_template=_shipped_template(PROFORMA),
    )
    return number


def _client_snapshot(client: Client) -> dict:
    address = parse_address(client.billing_address)
    return {
        "legal_name": client.legal_name or client.name,
        "gstin": client.gstin,
        "address": f"{address.get('line1', '')}, {address.get('city', '')} {address.get('postal_code', '')}" if address else "",
        "state_code": address.get("state_code"),
        "country": address.get("country"),
    }


# ---------------------------------------------------------------- service


def _build_invoice_query(
    org_id: uuid.UUID,
    *,
    status: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    contract_id: Optional[uuid.UUID] = None,
    issue_from: Optional[date] = None,
    issue_to: Optional[date] = None,
    doc_type: Optional[str] = None,
    q: Optional[str] = None,
    customer: Optional[str] = None,
    opportunity_contract_ids: Optional[list[uuid.UUID]] = None,
):
    """`opportunity_contract_ids`: the contracts whose opportunity matches `q` (from the CRM)."""
    query = select(Invoice, Client).join(Client, Client.id == Invoice.client_id).where(Invoice.organization_id == org_id)
    if doc_type:
        query = query.where(Invoice.doc_type == doc_type)
    term = search_term(q)
    if term:
        query = query.where(or_(
            contains(term, Invoice.invoice_no), customer_matches(term),
            Invoice.contract_id.in_(opportunity_contract_ids or []),
        ))
    if customer and customer.strip():
        cust_raw = customer.strip()
        try:
            cust_uuid = uuid.UUID(cust_raw)
        except ValueError:
            query = query.where(customer_matches(cust_raw.lower()))
        else:
            query = query.where(Invoice.client_id == cust_uuid)
    if status:
        query = query.where(Invoice.status == status)
    if client_id:
        query = query.where(Invoice.client_id == client_id)
    if contract_id:
        query = query.where(Invoice.contract_id == contract_id)
    if issue_from:
        query = query.where(Invoice.issue_date >= issue_from)
    if issue_to:
        query = query.where(Invoice.issue_date <= issue_to)
    return query


async def _contracts_matching(org_id: uuid.UUID, q: Optional[str]) -> list[uuid.UUID]:
    term = search_term(q)
    revenue = revenue_client.current()
    if term is None or revenue is None:
        return []
    return await revenue.contracts_matching(org_id, term)


def _days_overdue(invoice: Invoice, today: date) -> int:
    if invoice.due_date is None:
        return 0
    if invoice.status not in ("issued", "partially_paid", "overdue"):
        return 0
    if to_decimal(invoice.balance_due) <= 0:
        return 0
    return max(0, (today - invoice.due_date).days)


class InvoiceService:
    @staticmethod
    async def list_invoices(
        session: AsyncSession,
        org_id: uuid.UUID,
        status: Optional[str] = None,
        client_id: Optional[uuid.UUID] = None,
        contract_id: Optional[uuid.UUID] = None,
        issue_from: Optional[date] = None,
        issue_to: Optional[date] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        doc_type: Optional[str] = None,
        q: Optional[str] = None,
    ) -> PageResponse[InvoiceResponse]:
        query = _build_invoice_query(
            org_id,
            status=status,
            client_id=client_id,
            contract_id=contract_id,
            issue_from=issue_from,
            issue_to=issue_to,
            doc_type=doc_type,
            q=q,
            opportunity_contract_ids=await _contracts_matching(org_id, q),
        )
        total = None
        if page is not None:
            total = await count_rows(session, query)
            query = query.offset(page_offset(page, limit))
        elif cursor:
            cursor_data = decode_cursor(cursor)
            if "last_id" in cursor_data:
                query = query.where(Invoice.id > uuid.UUID(cursor_data["last_id"]))

        rows = list((await session.execute(query.order_by(Invoice.id.asc()).limit(limit + 1))).all())
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = encode_cursor({"last_id": str(page_rows[-1][0].id)}) if has_more and page_rows else None

        invoice_ids = [invoice.id for invoice, _ in page_rows]
        taxes_by_invoice = group_by_document(await load_tax_lines(session, TAX_DOCUMENT, invoice_ids))
        line_rows = await session.execute(
            select(InvoiceLine).where(InvoiceLine.invoice_id.in_(invoice_ids)).order_by(InvoiceLine.line_no.asc())
        ) if invoice_ids else None
        lines_by_invoice: dict[uuid.UUID, list[InvoiceLine]] = {}
        for line in (line_rows.scalars().all() if line_rows is not None else []):
            lines_by_invoice.setdefault(line.invoice_id, []).append(line)

        return PageResponse(
            data=[
                format_invoice_response(invoice, client, lines_by_invoice.get(invoice.id, []), taxes_by_invoice.get(invoice.id, []))
                for invoice, client in page_rows
            ],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    @staticmethod
    async def list_sales_report_rows(
        session: AsyncSession,
        org_id: uuid.UUID,
        actor,
        *,
        delivery=None,
        issue_from: Optional[date] = None,
        issue_to: Optional[date] = None,
        status: Optional[str] = None,
        customer: Optional[str] = None,
        client_id: Optional[uuid.UUID] = None,
        after: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[list[dict], Optional[str]]:
        """Sales report rows applying the same `revenue.invoice.read` visibility rule as `list_invoices`."""
        if not actor.has("revenue.invoice.read"):
            raise PermissionDeniedError("revenue.invoice.read")
        if issue_from and issue_to and issue_to < issue_from:
            raise InvalidDateRangeError("'issue_to' must be on or after 'issue_from'")

        query = _build_invoice_query(
            org_id,
            status=status,
            client_id=client_id,
            issue_from=issue_from,
            issue_to=issue_to,
            customer=customer,
        )
        if after:
            try:
                after_id = uuid.UUID(after)
            except ValueError as exc:
                raise FinanceServiceError(422, "VALIDATION_FAILED", "Invalid 'after' cursor.") from exc
            query = query.where(Invoice.id > after_id)

        rows = list((await session.execute(query.order_by(Invoice.id.asc()).limit(limit + 1))).all())
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_after = str(page_rows[-1][0].id) if has_more and page_rows else None

        work_unit_ids = [inv.work_unit_id for inv, _ in page_rows if inv.work_unit_id is not None]
        project_names: dict[uuid.UUID, str] = {}
        if work_unit_ids and delivery is not None:
            project_names = await delivery.work_unit_names(org_id, work_unit_ids)

        today = datetime.now(timezone.utc).date()
        result_rows = [
            {
                "invoice_no": invoice.invoice_no,
                "doc_type": invoice.doc_type,
                "customer_name": client.name,
                "project_name": project_names.get(invoice.work_unit_id) if invoice.work_unit_id else None,
                "issue_date": invoice.issue_date.isoformat() if invoice.issue_date else None,
                "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
                "currency": invoice.currency,
                "taxable_total": float(round(to_decimal(invoice.taxable_total), 2)),
                "igst_total": float(round(to_decimal(invoice.igst_total), 2)),
                "cgst_total": float(round(to_decimal(invoice.cgst_total), 2)),
                "sgst_total": float(round(to_decimal(invoice.sgst_total), 2)),
                "grand_total": float(round(to_decimal(invoice.grand_total), 2)),
                "amount_settled": float(round(to_decimal(invoice.amount_settled), 2)),
                "balance_due": float(round(to_decimal(invoice.balance_due), 2)),
                "status": invoice.status,
                "days_overdue": _days_overdue(invoice, today),
            }
            for invoice, client in page_rows
        ]
        return result_rows, next_after

    @staticmethod
    async def create_draft_invoice(
        session: AsyncSession,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: InvoiceDraftCreate,
    ) -> InvoiceResponse:
        client = await customers.fresh(session, org_id, payload.client_id)
        customer_po = None
        if payload.contract_id:
            contract = await _contract(org_id, payload.contract_id)
            if contract is None or contract.client_id != client.id:
                raise ContractNotFoundError(str(payload.contract_id))
            settings = await policies.load_settings(session, org_id)
            policies.require_schedule_line(settings, contract.has_schedule, schedule_line_given=False)
            customer_po = CustomerPo(contract.customer_po_number, contract.customer_po_date)

        offerings = await _offerings_for(org_id, (line.offering_id for line in payload.lines))
        sent_po = payload.model_fields_set & CUSTOMER_PO_FIELDS
        return await create_draft(
            session, org_id, user_id, client, draft_lines_from_inputs(payload.lines, offerings),
            contract_id=payload.contract_id, due_date=payload.due_date, registration_id=payload.tax_registration_id,
            doc_type=payload.doc_type,
            customer_po=CustomerPo(payload.customer_po_number, payload.customer_po_date) if sent_po else customer_po or CustomerPo(),
        )

    @staticmethod
    async def update_draft(
        session: AsyncSession,
        org_id: uuid.UUID,
        invoice_id: uuid.UUID,
        payload: InvoiceUpdate,
        if_match: Optional[str],
    ) -> InvoiceResponse:
        """Set or correct the customer's PO on a draft (a tax invoice or a proforma); fixed once it leaves draft."""
        invoice = await _invoice_in_org(session, org_id, invoice_id)
        _check_version(if_match, invoice.version)
        if invoice.status != "draft":
            raise InvalidStateTransitionError(invoice.status, "edit")
        fields = payload.model_fields_set
        changed = False
        for field in CUSTOMER_PO_FIELDS & fields:
            if getattr(payload, field) != getattr(invoice, field):
                setattr(invoice, field, getattr(payload, field))
                changed = True
        if changed:
            invoice.version += 1
            await session.flush()
        return await InvoiceService.get_invoice(session, invoice_id, org_id)

    @staticmethod
    async def get_invoice(session: AsyncSession, invoice_id: uuid.UUID, org_id: uuid.UUID) -> InvoiceResponse:
        invoice = await _invoice_in_org(session, org_id, invoice_id)
        client = await customers.get(session, org_id, invoice.client_id)
        tax_lines = await load_tax_lines(session, TAX_DOCUMENT, [invoice.id])
        deadlines = [
            DeadlineInfo(code=item.code, description=item.description, due_on=item.due_on, severity=item.severity)
            for item in await _deadlines(session, org_id, invoice)
        ]
        response = format_invoice_response(invoice, client, await _lines_of(session, invoice.id), tax_lines, deadlines)
        entries = await sales_postings.entries_of(session, org_id, sales_postings.INVOICE, invoice.id)
        if invoice.doc_type in ("tax_invoice", "debit_note"):
            for write_off in (await session.execute(
                select(InvoiceWriteOff.id).where(InvoiceWriteOff.invoice_id == invoice.id)
            )).scalars():
                entries += await sales_postings.entries_of(session, org_id, sales_postings.WRITE_OFF, write_off)
        response.ledger_entries = [LedgerEntryRef.model_validate(entry) for entry in entries]
        return response

    @staticmethod
    async def issue_invoice(
        session: AsyncSession,
        invoice_id: uuid.UUID,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        if_match: Optional[str] = None,
        payload: Optional[InvoiceIssue] = None,
    ) -> InvoiceResponse:
        invoice = await _invoice_in_org(session, org_id, invoice_id)
        _check_version(if_match, invoice.version)
        if invoice.doc_type == PROFORMA:
            raise ProformaNotIssuableError()
        if invoice.status == "issued":
            raise InvoiceAlreadyIssuedError(invoice.invoice_no or str(invoice_id))
        if invoice.status != "draft":
            raise InvalidStateTransitionError(invoice.status, "issue")

        client = await customers.fresh(session, org_id, invoice.client_id)
        require_billing_address(client, "issuing the invoice")
        issue_date = (payload.issue_date if payload else None) or date.today()
        stored_lines = await _lines_of(session, invoice.id)
        # Rates and rules as of the issue date, then frozen.
        calculation = await calculate_document(
            session, org_id, client, _specs_from_stored(stored_lines), issue_date, invoice.doc_type,
            invoice.currency, invoice.tax_registration_id,
        )
        _write_header(invoice, calculation, client, issue_date)
        _refresh_lines(stored_lines, calculation.result)
        await replace_tax_lines(session, org_id, TAX_DOCUMENT, invoice.id, calculation.result)

        invoice.invoice_no = await _issue_number(session, org_id, invoice.doc_type, issue_date, calculation.registration.id)
        invoice.status = "issued"
        invoice.issue_date = issue_date
        invoice.due_date = policies.due_date(calculation.settings, issue_date, invoice.due_date)
        invoice.issued_by = user_id
        invoice.client_snapshot = _client_snapshot(client)
        invoice.supplier_snapshot = registration_snapshot(calculation.registration)
        settlement.recompute(invoice)
        await session.flush()
        await sales_postings.sync_invoice(session, invoice, created_by=user_id)
        return await InvoiceService.get_invoice(session, invoice_id, org_id)

    @staticmethod
    async def issue_credit_note(
        session: AsyncSession,
        invoice_id: uuid.UUID,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: CreditNoteCreate,
        razorpay_client=None,
    ) -> InvoiceResponse:
        original = await _invoice_in_org(session, org_id, invoice_id)
        if original.doc_type != "tax_invoice" or original.status not in CREDITABLE_STATUSES:
            raise InvoiceNotIssuedError(original.status)
        client = await customers.get(session, org_id, original.client_id)
        today = date.today()

        settings = await policies.load_settings(session, org_id)
        deadlines = await _deadlines(session, org_id, original, "credit_note")
        policies.check_credit_note_deadline(settings, deadlines, today, payload.override_reason)

        if payload.lines:
            note = await _note_from_lines(session, org_id, user_id, client, original, payload.lines, "credit_note", today)
        else:
            note = await _full_reversal(session, org_id, user_id, original, today)

        if to_decimal(note.grand_total) > to_decimal(original.grand_total) - to_decimal(original.credited_amount):
            raise TaxConfigError(
                "CREDIT_EXCEEDS_INVOICE", "Credit notes can't add up to more than the invoice they correct."
            )
        note.note_reason, note.note_text = payload.reason, payload.note
        note.deadline_override_reason = payload.override_reason
        # Credit beyond what the customer still owed is owed back to them, shown as the note's balance.
        note.balance_due = settlement.apply_credit(original, to_decimal(note.grand_total))
        note.amount_settled = ZERO
        await session.flush()
        from services import payment_links

        await payment_links.cancel_for_balance_change(
            session,
            org_id,
            original.id,
            razorpay_client,
            reason="invoice_settled" if to_decimal(original.balance_due) <= ZERO else "credit_note",
        )
        await sales_postings.sync_invoice(session, note, created_by=user_id)
        return await InvoiceService.get_invoice(session, note.id, org_id)

    @staticmethod
    async def issue_debit_note(
        session: AsyncSession,
        invoice_id: uuid.UUID,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: DebitNoteCreate,
    ) -> InvoiceResponse:
        original = await _invoice_in_org(session, org_id, invoice_id)
        if original.doc_type != "tax_invoice" or original.status not in CREDITABLE_STATUSES:
            raise InvoiceNotIssuedError(original.status)
        client = await customers.get(session, org_id, original.client_id)
        note = await _note_from_lines(session, org_id, user_id, client, original, payload.lines, "debit_note", date.today())
        note.note_reason, note.note_text = payload.reason, payload.note
        settings = await policies.load_settings(session, org_id)
        note.due_date = policies.due_date(settings, note.issue_date, None)
        settlement.recompute(note)
        await session.flush()
        await sales_postings.sync_invoice(session, note, created_by=user_id)
        return await InvoiceService.get_invoice(session, note.id, org_id)

    @staticmethod
    async def write_off(
        session: AsyncSession,
        invoice_id: uuid.UUID,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: WriteOffCreate,
        if_match: Optional[str],
        razorpay_client=None,
    ) -> InvoiceResponse:
        invoice = await _invoice_in_org(session, org_id, invoice_id)
        _check_version(if_match, invoice.version)
        if invoice.doc_type not in ("tax_invoice", "debit_note") or invoice.status not in settlement.OPEN_STATUSES:
            raise InvoiceNotIssuedError(invoice.status)
        amount = to_decimal(payload.amount.amount)
        if amount <= ZERO or amount > to_decimal(invoice.balance_due):
            raise FinanceConflictError(
                "WRITE_OFF_EXCEEDS_BALANCE", f"Only the balance ({invoice.balance_due}) can be written off.",
            )
        write_off = InvoiceWriteOff(
            organization_id=org_id, invoice_id=invoice.id, amount=amount, reason=payload.reason,
            written_off_on=payload.written_off_on or date.today(), created_by=user_id,
        )
        session.add(write_off)
        settlement.apply_write_off(invoice, amount)
        await session.flush()
        from services import payment_links

        await payment_links.cancel_for_balance_change(
            session,
            org_id,
            invoice.id,
            razorpay_client,
            reason="invoice_settled" if to_decimal(invoice.balance_due) <= ZERO else "write_off",
        )
        await sales_postings.sync_write_off(session, invoice, write_off, created_by=user_id)
        return await InvoiceService.get_invoice(session, invoice.id, org_id)

    @staticmethod
    async def get_invoice_pdf(session: AsyncSession, invoice_id: uuid.UUID, org_id: uuid.UUID) -> tuple[bytes, str]:
        """Render a tax invoice, credit note, or debit note as a PDF on the company's letterhead."""
        from services import collection_service, pdf_render, upi

        invoice = await _invoice_in_org(session, org_id, invoice_id)
        response = await InvoiceService.get_invoice(session, invoice.id, org_id)
        client = await customers.get(session, org_id, invoice.client_id)
        org = await pdf_render.letterhead(session, org_id, invoice.tax_registration_id)
        images = await pdf_render.fetch_letterhead_images(org_id)
        original_invoice_no: Optional[str] = None
        if invoice.original_invoice_id:
            original = await session.get(Invoice, invoice.original_invoice_id)
            if original is not None and original.organization_id == org_id:
                original_invoice_no = original.invoice_no
        upi_qr = None
        if (
            invoice.doc_type in ("tax_invoice", "debit_note")
            and invoice.status not in ("draft", "pending_approval", "cancelled", "written_off", "paid")
        ):
            billing = await policies.load_settings(session, org_id)
            payable = await collection_service.amount_to_chase(session, [invoice], billing.collections_on_net)
            from_party = pdf_render._party_from_snapshot(response.supplier_snapshot, org)
            upi_qr = upi.make_upi_qr(
                billing.upi_id,
                billing.upi_payee_name or (from_party.name if from_party else None),
                payable,
                invoice.currency,
                note=f"Invoice {invoice.invoice_no}" if invoice.invoice_no else None,
            )
        html = pdf_render.invoice_html(
            org,
            pdf_render.customer(client),
            response,
            images=images,
            original_invoice_no=original_invoice_no,
            upi_qr=upi_qr,
        )
        labels = {"tax_invoice": "Tax invoice", "credit_note": "Credit note", "debit_note": "Debit note"}
        filename = pdf_render.safe_pdf_filename(labels.get(invoice.doc_type, "Tax invoice"), invoice.invoice_no)
        return await pdf_render.to_pdf(html), filename


# ---------------------------------------------------------------- shared steps


async def create_draft(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    client: Client,
    drafted: list[DraftLine],
    contract_id: Optional[uuid.UUID] = None,
    due_date: Optional[date] = None,
    registration_id: Optional[uuid.UUID] = None,
    schedule_line_id: Optional[uuid.UUID] = None,
    currency: str = "INR",
    doc_type: str = "tax_invoice",
    converted_from_id: Optional[uuid.UUID] = None,
    service_period: Optional[tuple[date, date]] = None,
    customer_po: Optional[CustomerPo] = None,
) -> InvoiceResponse:
    """
    A draft tax invoice, taxed as of today (it is taxed again as of its issue date). A proforma
    is taxed the same way to show the customer, numbered now in its own series, and owes nothing.
    Without `customer_po`, a contract's draft carries the contract's PO number and date.
    """
    require_billing_address(client, "invoicing them")
    if customer_po is None:
        customer_po = await _contract_po(session, org_id, contract_id)
    today = date.today()
    calculation = await calculate_document(
        session, org_id, client, [draft.spec for draft in drafted], today, "tax_invoice", currency, registration_id
    )
    invoice = Invoice(
        organization_id=org_id, client_id=client.id, contract_id=contract_id, doc_type=doc_type, status="draft",
        due_date=policies.due_date(calculation.settings, today, due_date), currency=currency, amount_settled=ZERO,
        issued_by=user_id, schedule_line_id=schedule_line_id, converted_from_id=converted_from_id, version=1,
        service_period_start=service_period[0] if service_period else None,
        service_period_end=service_period[1] if service_period else None,
        customer_po_number=customer_po.number, customer_po_date=customer_po.dated,
    )
    _write_header(invoice, calculation, client, today)
    invoice.balance_due = invoice.grand_total
    if doc_type == PROFORMA:
        invoice.invoice_no = await _proforma_number(session, org_id, today)
        invoice.balance_due = ZERO
    session.add(invoice)
    await session.flush()

    lines = _write_lines(invoice.id, calculation.result, drafted)
    session.add_all(lines)
    await replace_tax_lines(session, org_id, TAX_DOCUMENT, invoice.id, calculation.result)
    await session.flush()
    return format_invoice_response(invoice, client, lines, await load_tax_lines(session, TAX_DOCUMENT, [invoice.id]))


async def _contract(org_id: uuid.UUID, contract_id: uuid.UUID):
    """The contract's billing facts from the CRM (None when it has no such contract)."""
    revenue = revenue_client.current()
    if revenue is None:
        raise CrmUnavailableError()
    return await revenue.contract(org_id, contract_id)


async def _contract_po(session: AsyncSession, org_id: uuid.UUID, contract_id: Optional[uuid.UUID]) -> CustomerPo:
    contract = await _contract(org_id, contract_id) if contract_id else None
    if contract is None:
        return CustomerPo()
    return CustomerPo(contract.customer_po_number, contract.customer_po_date)


async def _note_from_lines(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    client: Client,
    original: Invoice,
    lines: List[InvoiceLineInput],
    doc_type: str,
    today: date,
) -> Invoice:
    """A credit or debit note for given lines, taxed exactly as the original was (its date, place, registration)."""
    offerings = await _offerings_for(org_id, (line.offering_id for line in lines))
    drafted = draft_lines_from_inputs(lines, offerings)
    tax_point = original.tax_point_date or original.issue_date or today
    calculation = await calculate_document(
        session, org_id, client, [draft.spec for draft in drafted], tax_point, doc_type, original.currency,
        original.tax_registration_id, original.place_of_supply if original.supply_type != "export" else None,
    )
    note = _new_note(original, doc_type, user_id, today)
    _write_header(note, calculation, client, tax_point)
    note.invoice_no = await _issue_number(session, org_id, doc_type, today, calculation.registration.id)
    session.add(note)
    await session.flush()
    session.add_all(_write_lines(note.id, calculation.result, drafted))
    await replace_tax_lines(session, org_id, TAX_DOCUMENT, note.id, calculation.result)
    await session.flush()
    return note


async def _full_reversal(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, original: Invoice, today: date) -> Invoice:
    """A credit note for the whole invoice: its lines and taxes copied, never recomputed."""
    original_lines = await _lines_of(session, original.id)
    remaining = to_decimal(original.grand_total) - to_decimal(original.credited_amount)
    if remaining < to_decimal(original.grand_total):
        raise FinanceConflictError(
            "INVOICE_PARTLY_CREDITED", "This invoice already has a credit note. Credit the rest line by line."
        )
    note = _new_note(original, "credit_note", user_id, today)
    for field in ("supplier_gstin", "recipient_gstin", "place_of_supply", "supply_type", "reverse_charge", "tax_point_date",
                  "config_revision", "tax_notes", "taxable_total", "cgst_total", "sgst_total", "igst_total", "round_off",
                  "grand_total", "tax_registration_id"):
        setattr(note, field, getattr(original, field))
    note.withholding, note.expected_withholding = [], ZERO
    note.invoice_no = await _issue_number(session, org_id, "credit_note", today, original.tax_registration_id)
    session.add(note)
    await session.flush()
    session.add_all([
        InvoiceLine(
            invoice_id=note.id, offering_id=line.offering_id, line_no=line.line_no,
            description=f"Credit adjustment: {line.description}", hsn_code=line.hsn_code, quantity=line.quantity,
            unit_price=line.unit_price, discount=line.discount, taxable_value=line.taxable_value,
            cgst_amount=line.cgst_amount, sgst_amount=line.sgst_amount, igst_amount=line.igst_amount,
            line_total=line.line_total, tax_category_code=line.tax_category_code, tax_rate=line.tax_rate,
        )
        for line in original_lines
    ])
    await copy_tax_lines(session, org_id, TAX_DOCUMENT, original.id, note.id)
    await session.flush()
    return note


def _new_note(original: Invoice, doc_type: str, user_id: uuid.UUID, today: date) -> Invoice:
    return Invoice(
        organization_id=original.organization_id, client_id=original.client_id, contract_id=original.contract_id,
        original_invoice_id=original.id, doc_type=doc_type, status="issued", issue_date=today, currency=original.currency,
        exchange_rate=original.exchange_rate, supplier_gstin=original.supplier_gstin, place_of_supply=original.place_of_supply,
        client_snapshot=original.client_snapshot, supplier_snapshot=original.supplier_snapshot, amount_settled=ZERO,
        balance_due=ZERO, issued_by=user_id, version=1,
        customer_po_number=original.customer_po_number, customer_po_date=original.customer_po_date,
    )


async def _deadlines(
    session: AsyncSession, org_id: uuid.UUID, invoice: Invoice, for_doc_type: Optional[str] = None
) -> list[Deadline]:
    """Deadlines that hang off an issued invoice (for its own type, or for a note raised against it)."""
    if invoice.status in ("draft", "pending_approval") or invoice.tax_registration_id is None:
        return []
    registration = await session.get(OrgTaxRegistration, invoice.tax_registration_id)
    if registration is None:
        return []
    snapshot = await load_snapshot(session, org_id, date.today())
    regime_entry = snapshot.find("regime", registration.regime_code)
    return deadlines_for(
        snapshot, registration.regime_code, for_doc_type or invoice.doc_type,
        {"issue_date": invoice.issue_date, "tax_point_date": invoice.tax_point_date},
        await org_fiscal.document_fiscal_year_start(org_id, regime_entry.data if regime_entry else None),  # type: ignore[arg-type]
    )
