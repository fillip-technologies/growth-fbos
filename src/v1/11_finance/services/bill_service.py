"""
Bills (vendor invoices): numbering, tax/TDS calculation via the tax engine, MSME warning, CRUD and
aging (Money plan phase 4, step 4.5).

Step 4.6 wires Control approval (`finance.bill`) and step 4.7 wires ledger posting.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import (
    ApprovalsUnavailableError,
    BillHasAllocationsError,
    BillNotFoundError,
    BillSelfApprovalError,
    BillStateError,
    DuplicateVendorInvoiceNoError,
    FinanceServiceError,
    ValidationFailedError,
    VendorNotFoundError,
)
from finance.errors import TaxConfigError
from finance.money import ZERO, round_money, to_decimal
from finance.tax.context import (
    CustomerParty,
    LineInput,
    SupplierParty,
    TaxContext,
    WithholdingProfile,
)
from finance.tax.engine import calculate
from finance.tax.registrations import jurisdiction_from_registration
from finance.tax.result import TaxLine
from finance.tax.store import load_snapshot
from models.bill import Bill, BillCounter, BillLine
from models.fixed_asset import FixedAsset
from models.document_tax import DocumentTaxLine
from models.finance import ExpenseCategory, FinanceSettings
from models.ledger import LedgerAccount
from models.tax_registration import OrgTaxRegistration
from models.vendor import Vendor
from schemas.bill import (
    BillAgingBucket,
    BillCreate,
    BillDecision,
    BillLineInput,
    BillLineResponse,
    BillPreviewLine,
    BillPreviewRequest,
    BillPreviewResponse,
    BillResponse,
    BillTaxLineResponse,
    BillUpdate,
    BillVendorRef,
)
from schemas.common import PageResponse
from schemas.finance import LedgerEntryRef
from services import periods, settings_service
from services.control_client import ControlClient
from services.identity_client import Actor
from services.pagination import paginate
from services.versioning import check_version

SUBJECT_TYPE, REQUEST_TYPE = "finance.bill", "bill"


@dataclass(frozen=True)
class BillApprovals:
    control: Optional[ControlClient]
    actor: Actor

BILL_DOC_TYPE = "bill"
MSME_LIMIT_DAYS = 45
BOOKS_CURRENCY = "INR"
OPEN_STATUSES = ("open", "partially_paid")


@dataclass(frozen=True)
class ComputedLine:
    spec: BillLineInput
    line_no: int
    taxable_amount: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    tax_amount: Decimal
    line_total: Decimal
    itc_claimable: bool
    taxes: tuple[TaxLine, ...]


@dataclass(frozen=True)
class ComputedBill:
    due_date: date
    place_of_supply: Optional[str]
    reverse_charge: bool
    msme_warning: bool
    subtotal: Decimal
    discount_total: Decimal
    taxable_total: Decimal
    cgst_total: Decimal
    sgst_total: Decimal
    igst_total: Decimal
    tax_total: Decimal
    rcm_tax_total: Decimal
    grand_total: Decimal
    tds_enabled: bool
    tds_section: Optional[str]
    tds_rate: Decimal
    tds_amount: Decimal
    tds_threshold_hint: Optional[str]
    net_payable: Decimal
    lines: list[ComputedLine]
    taxes: list[BillTaxLineResponse]


def _format_threshold_hint(thresholds) -> Optional[str]:
    if not thresholds:
        return None
    parts = []
    for t in thresholds:
        amt = f"{Decimal(str(t.amount)):,.0f}"
        basis = getattr(t, "basis", "annual").replace("_", " ")
        parts.append(f"INR {amt} {basis}")
    return "Threshold (not auto-applied): " + "; ".join(parts)


async def _get_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> Vendor:
    vendor = await session.get(Vendor, vendor_id)
    if vendor is None or vendor.organization_id != org_id:
        raise VendorNotFoundError(str(vendor_id))
    return vendor


async def _get_settings(session: AsyncSession, org_id: uuid.UUID) -> Optional[FinanceSettings]:
    return await session.get(FinanceSettings, org_id)


async def _org_gst_registration(
    session: AsyncSession, org_id: uuid.UUID, on: date
) -> Optional[OrgTaxRegistration]:
    rows = (
        await session.execute(
            select(OrgTaxRegistration)
            .where(
                OrgTaxRegistration.organization_id == org_id,
                OrgTaxRegistration.status == "active",
            )
            .order_by(OrgTaxRegistration.is_default.desc(), OrgTaxRegistration.valid_from.desc())
        )
    ).scalars().all()
    for reg in rows:
        if reg.active_on(on):
            return reg
    return rows[0] if rows else None


async def _next_bill_no(session: AsyncSession, org_id: uuid.UUID, bill_date: date) -> str:
    fiscal_year = (await periods.fiscal_year_for(org_id, bill_date)).label
    await session.execute(
        insert_ignore(BillCounter),
        [{"id": uuid.uuid4(), "organization_id": org_id, "fiscal_year": fiscal_year, "last_number": 0}],
    )
    counter = await session.scalar(
        select(BillCounter)
        .where(BillCounter.organization_id == org_id, BillCounter.fiscal_year == fiscal_year)
        .with_for_update()
    )
    counter.last_number += 1
    return f"BILL/{fiscal_year}/{counter.last_number:05d}"


async def _check_line_refs(session: AsyncSession, org_id: uuid.UUID, lines: list[BillLineInput]) -> None:
    for idx, line in enumerate(lines):
        if line.line_kind == "expense" and line.ledger_account_id is None and line.expense_category_id is None:
            raise ValidationFailedError(f"lines[{idx}]", "choose an account or expense category")
        if line.ledger_account_id is not None:
            acct = await session.get(LedgerAccount, line.ledger_account_id)
            if acct is None or acct.organization_id != org_id:
                raise ValidationFailedError(f"lines[{idx}].ledger_account_id", "no such account in this organization")
            if not acct.is_active:
                raise ValidationFailedError(f"lines[{idx}].ledger_account_id", "this account is switched off")
        if line.expense_category_id is not None:
            cat = await session.get(ExpenseCategory, line.expense_category_id)
            if cat is None or cat.organization_id != org_id:
                raise ValidationFailedError(f"lines[{idx}].expense_category_id", "no such expense category")


async def _check_vendor_invoice_unique(
    session: AsyncSession,
    org_id: uuid.UUID,
    vendor_id: uuid.UUID,
    vendor_invoice_no: Optional[str],
    exclude_bill_id: Optional[uuid.UUID] = None,
) -> None:
    if not vendor_invoice_no:
        return
    q = select(Bill.id).where(
        Bill.organization_id == org_id,
        Bill.vendor_id == vendor_id,
        func.lower(Bill.vendor_invoice_no) == vendor_invoice_no.lower(),
        Bill.status != "void",
    )
    if exclude_bill_id is not None:
        q = q.where(Bill.id != exclude_bill_id)
    if await session.scalar(q) is not None:
        raise DuplicateVendorInvoiceNoError(vendor_invoice_no)


def _split_gst(taxes: tuple[TaxLine, ...]) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    cgst = sgst = igst = charged = rcm = ZERO
    for t in taxes:
        box = (t.return_box or t.component_code or "").lower()
        if "cgst" in box:
            cgst += t.amount
        elif "sgst" in box or "utgst" in box:
            sgst += t.amount
        elif "igst" in box:
            igst += t.amount
        if t.behaviour == "reverse_charge":
            rcm += t.amount
        else:
            charged += t.amount
    return cgst, sgst, igst, charged, rcm


async def compute_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    vendor: Vendor,
    *,
    bill_date: date,
    due_date: Optional[date],
    place_of_supply: Optional[str],
    reverse_charge: bool,
    currency: str,
    tds_enabled: Optional[bool],
    tds_section: Optional[str],
    lines: list[BillLineInput],
) -> ComputedBill:
    org_settings = await _get_settings(session, org_id)
    if due_date is None:
        days = vendor.payment_terms_days if vendor.payment_terms_days is not None else (
            org_settings.default_payment_terms_days if org_settings else 15
        )
        due_date = bill_date + timedelta(days=days)
    if due_date < bill_date:
        raise ValidationFailedError("due_date", "due date cannot be before the bill date")

    msme_warning = bool(vendor.is_msme and (due_date - bill_date).days > MSME_LIMIT_DAYS)
    vendor_has_gstin = bool(vendor.gstin)

    # Determine TDS settings
    eff_section = tds_section if tds_section is not None else vendor.default_tds_section
    if tds_enabled is None:
        eff_tds_enabled = bool(eff_section)
    else:
        eff_tds_enabled = bool(tds_enabled and eff_section)

    reg = await _org_gst_registration(session, org_id, bill_date)
    company_state = None
    if reg is not None:
        company_state = reg.jurisdiction_code or jurisdiction_from_registration("IN-GST", reg.registration_no)
    vendor_state = vendor.state_code or (vendor.gstin[:2] if vendor.gstin and len(vendor.gstin) >= 2 and vendor.gstin[:2].isdigit() else None)
    eff_pos = place_of_supply or company_state or vendor_state

    # Load tax snapshot when any line asks for a tax category or TDS is enabled.
    any_tax_category = any(bool(line.tax_category_code) for line in lines)
    snapshot = None
    if any_tax_category or eff_tds_enabled or eff_section:
        try:
            snapshot = await load_snapshot(session, org_id, bill_date)
        except TaxConfigError:
            snapshot = None

    # Compute TDS hint whenever a section is selected and snapshot is available
    tds_hint: Optional[str] = None
    if snapshot is not None and eff_section:
        found_sec = snapshot.withholding_section(eff_section)
        if found_sec is not None:
            tds_hint = _format_threshold_hint(found_sec[1].thresholds)

    # Base line math
    subtotal = discount_total = taxable_total = ZERO
    raw_taxables: list[Decimal] = []
    for line in lines:
        gross = round_money(to_decimal(line.quantity) * to_decimal(line.unit_price), currency)
        disc = round_money(to_decimal(line.discount_amount), currency)
        if disc > gross:
            raise ValidationFailedError("discount_amount", "discount cannot exceed line amount")
        taxable = gross - disc
        subtotal += gross
        discount_total += disc
        taxable_total += taxable
        raw_taxables.append(taxable)

    computed_lines: list[ComputedLine] = []
    tax_line_responses: list[BillTaxLineResponse] = []
    cgst_total = sgst_total = igst_total = charged_tax_total = rcm_tax_total = ZERO
    tds_rate = Decimal("0.0000")
    tds_amount = ZERO

    use_engine = snapshot is not None and any_tax_category
    effective_rcm = bool(reverse_charge)
    if use_engine:
        # Engine: vendor is SUPPLIER, company is CUSTOMER (GST); vendor withholding is placed on customer for TDS math.
        withholding = None
        if eff_tds_enabled and eff_section and snapshot.withholding_section(eff_section) is not None:
            withholding = WithholdingProfile(
                section_code=eff_section,
                deductee_type=vendor.deductee_type or "default",
                has_pan=bool(vendor.has_pan and (vendor.pan or vendor.gstin or vendor.has_pan)),
            )
        regime_code = reg.regime_code if reg is not None else "IN-GST"
        supplier_party = SupplierParty(
            regime_code=regime_code,
            country="IN",
            jurisdiction_code=vendor_state or eff_pos,
            registration_no=vendor.gstin,
            registration_type="regular" if vendor_has_gstin else "unregistered",
        )
        customer_party = CustomerParty(
            country="IN",
            registration_type="regular" if reg is not None else "unregistered",
            place_of_supply=eff_pos,
            registration_no=reg.registration_no if reg is not None else None,
            withholding=withholding,
        )
        default_cat = org_settings.default_tax_category if org_settings else None
        engine_lines = []
        for idx, line in enumerate(lines, start=1):
            cat_code = line.tax_category_code or default_cat or "EXEMPT"
            engine_lines.append(
                LineInput(
                    line_no=idx,
                    category_code=cat_code,
                    quantity=to_decimal(line.quantity),
                    unit_price=to_decimal(line.unit_price),
                    discount_amount=to_decimal(line.discount_amount),
                    classification_code=line.hsn_sac,
                )
            )
        ctx = TaxContext(
            tax_point_date=bill_date,
            document_type=BILL_DOC_TYPE,
            currency=currency,
            supplier=supplier_party,
            customer=customer_party,
            lines=tuple(engine_lines),
            place_of_supply_override=eff_pos,
            reverse_charge=reverse_charge,
        )
        try:
            result = calculate(ctx, snapshot)
        except TaxConfigError as exc:
            raise ValidationFailedError("tax_category_code", exc.message) from exc

        for idx, (line_in, res_line) in enumerate(zip(lines, result.lines), start=1):
            cgst, sgst, igst, charged, rcm = _split_gst(res_line.taxes)
            is_rcm_line = bool(reverse_charge or rcm > ZERO)
            # On reverse-charge lines the buyer self-assesses and claims GST even from an unregistered vendor (R4.2).
            itc = line_in.itc_claimable if line_in.itc_claimable is not None else (vendor_has_gstin or is_rcm_line)
            cgst_total += cgst
            sgst_total += sgst
            igst_total += igst
            charged_tax_total += charged
            rcm_tax_total += rcm
            line_tax_amt = charged + rcm
            line_tot = res_line.taxable_value + charged
            computed_lines.append(ComputedLine(
                spec=line_in,
                line_no=idx,
                taxable_amount=res_line.taxable_value,
                cgst_amount=cgst,
                sgst_amount=sgst,
                igst_amount=igst,
                tax_amount=line_tax_amt,
                line_total=line_tot,
                itc_claimable=itc,
                taxes=res_line.taxes,
            ))
            for tl in res_line.taxes:
                tax_line_responses.append(BillTaxLineResponse(
                    line_no=idx,
                    component_code=tl.component_code,
                    label=tl.label,
                    behaviour=tl.behaviour,
                    rate_percent=tl.percent,
                    base_amount=tl.base,
                    tax_amount=tl.amount,
                ))
        effective_rcm = bool(reverse_charge or getattr(result, "reverse_charge", False) or rcm_tax_total > ZERO)
        if result.withholding:
            w = result.withholding[0]
            tds_rate = w.percent
            tds_amount = w.amount
    else:
        for idx, (line_in, taxable) in enumerate(zip(lines, raw_taxables), start=1):
            itc = line_in.itc_claimable if line_in.itc_claimable is not None else vendor_has_gstin
            computed_lines.append(ComputedLine(
                spec=line_in,
                line_no=idx,
                taxable_amount=taxable,
                cgst_amount=ZERO,
                sgst_amount=ZERO,
                igst_amount=ZERO,
                tax_amount=ZERO,
                line_total=taxable,
                itc_claimable=itc,
                taxes=(),
            ))
        # Apply TDS alone when configured without GST tax categories
        if eff_tds_enabled and eff_section and snapshot is not None:
            found_sec = snapshot.withholding_section(eff_section)
            if found_sec is not None:
                _, sec = found_sec
                rate = sec.rates.get(vendor.deductee_type or "default", sec.rates["default"])
                if not vendor.has_pan and sec.no_pan_percent is not None:
                    rate = max(rate, sec.no_pan_percent)
                tds_rate = rate
                tds_amount = round_money(taxable_total * rate / Decimal("100"), currency)

    tax_total = charged_tax_total + rcm_tax_total
    grand_total = round_money(taxable_total + charged_tax_total, currency)
    net_payable = max(ZERO, grand_total - tds_amount)

    return ComputedBill(
        due_date=due_date,
        place_of_supply=eff_pos,
        reverse_charge=effective_rcm,
        msme_warning=msme_warning,
        subtotal=subtotal,
        discount_total=discount_total,
        taxable_total=taxable_total,
        cgst_total=cgst_total,
        sgst_total=sgst_total,
        igst_total=igst_total,
        tax_total=tax_total,
        rcm_tax_total=rcm_tax_total,
        grand_total=grand_total,
        tds_enabled=eff_tds_enabled,
        tds_section=eff_section if eff_tds_enabled else None,
        tds_rate=tds_rate if eff_tds_enabled else Decimal("0.0000"),
        tds_amount=tds_amount if eff_tds_enabled else ZERO,
        tds_threshold_hint=tds_hint,
        net_payable=net_payable,
        lines=computed_lines,
        taxes=tax_line_responses,
    )


async def preview_bill(session: AsyncSession, org_id: uuid.UUID, payload: BillPreviewRequest) -> BillPreviewResponse:
    vendor = await _get_vendor(session, org_id, payload.vendor_id)
    computed = await compute_bill(
        session, org_id, vendor,
        bill_date=payload.bill_date,
        due_date=payload.due_date,
        place_of_supply=payload.place_of_supply,
        reverse_charge=payload.reverse_charge,
        currency=payload.currency,
        tds_enabled=payload.tds_enabled,
        tds_section=payload.tds_section,
        lines=payload.lines,
    )
    return BillPreviewResponse(
        due_date=computed.due_date,
        place_of_supply=computed.place_of_supply,
        reverse_charge=computed.reverse_charge,
        msme_warning=computed.msme_warning,
        subtotal=computed.subtotal,
        discount_total=computed.discount_total,
        taxable_total=computed.taxable_total,
        cgst_total=computed.cgst_total,
        sgst_total=computed.sgst_total,
        igst_total=computed.igst_total,
        tax_total=computed.tax_total,
        rcm_tax_total=computed.rcm_tax_total,
        grand_total=computed.grand_total,
        tds_enabled=computed.tds_enabled,
        tds_section=computed.tds_section,
        tds_rate=computed.tds_rate,
        tds_amount=computed.tds_amount,
        tds_threshold_hint=computed.tds_threshold_hint,
        net_payable=computed.net_payable,
        lines=[
            BillPreviewLine(
                line_no=l.line_no,
                taxable_amount=l.taxable_amount,
                cgst_amount=l.cgst_amount,
                sgst_amount=l.sgst_amount,
                igst_amount=l.igst_amount,
                tax_amount=l.tax_amount,
                line_total=l.line_total,
                itc_claimable=l.itc_claimable,
            )
            for l in computed.lines
        ],
        taxes=computed.taxes,
    )


def _apply_computed(bill: Bill, computed: ComputedBill) -> None:
    bill.due_date = computed.due_date
    bill.place_of_supply = computed.place_of_supply
    bill.reverse_charge = computed.reverse_charge
    bill.msme_warning = computed.msme_warning
    bill.subtotal = computed.subtotal
    bill.discount_total = computed.discount_total
    bill.taxable_total = computed.taxable_total
    bill.cgst_total = computed.cgst_total
    bill.sgst_total = computed.sgst_total
    bill.igst_total = computed.igst_total
    bill.tax_total = computed.tax_total
    bill.rcm_tax_total = computed.rcm_tax_total
    bill.grand_total = computed.grand_total
    bill.tds_enabled = computed.tds_enabled
    bill.tds_section = computed.tds_section
    bill.tds_rate = computed.tds_rate
    bill.tds_amount = computed.tds_amount
    bill.tds_threshold_hint = computed.tds_threshold_hint
    bill.net_payable = computed.net_payable
    bill.balance_due = max(ZERO, computed.net_payable - Decimal(bill.paid_amount or 0) - Decimal(bill.credit_applied or 0))


async def _replace_lines_and_taxes(session: AsyncSession, bill: Bill, computed: ComputedBill) -> None:
    await session.execute(delete(BillLine).where(BillLine.bill_id == bill.id))
    await session.execute(
        delete(DocumentTaxLine).where(
            DocumentTaxLine.document_type == BILL_DOC_TYPE,
            DocumentTaxLine.document_id == bill.id,
        )
    )
    for cl in computed.lines:
        session.add(BillLine(
            id=uuid.uuid4(),
            bill_id=bill.id,
            line_no=cl.line_no,
            line_kind=cl.spec.line_kind,
            ledger_account_id=cl.spec.ledger_account_id,
            expense_category_id=cl.spec.expense_category_id,
            description=cl.spec.description,
            hsn_sac=cl.spec.hsn_sac,
            quantity=cl.spec.quantity,
            unit_price=cl.spec.unit_price,
            discount_amount=cl.spec.discount_amount,
            tax_category_code=cl.spec.tax_category_code,
            itc_claimable=cl.itc_claimable,
            work_unit_id=cl.spec.work_unit_id,
            org_unit_id=cl.spec.org_unit_id,
            asset_id=cl.spec.asset_id,
            subscription_id=cl.spec.subscription_id,
            taxable_amount=cl.taxable_amount,
            cgst_amount=cl.cgst_amount,
            sgst_amount=cl.sgst_amount,
            igst_amount=cl.igst_amount,
            tax_amount=cl.tax_amount,
            line_total=cl.line_total,
        ))
        for tl in cl.taxes:
            session.add(DocumentTaxLine(
                id=uuid.uuid4(),
                organization_id=bill.organization_id,
                document_type=BILL_DOC_TYPE,
                document_id=bill.id,
                line_no=cl.line_no,
                component_code=tl.component_code,
                label=tl.label,
                behaviour=tl.behaviour,
                rate_code=tl.rate_code,
                rate_percent=tl.percent,
                base_amount=tl.base,
                tax_amount=tl.amount,
                rule_code=tl.rule_code,
                return_box=tl.return_box,
            ))


async def _get_bill_model(session: AsyncSession, org_id: uuid.UUID, bill_id: uuid.UUID) -> Bill:
    bill = await session.get(Bill, bill_id)
    if bill is None or bill.organization_id != org_id:
        raise BillNotFoundError(str(bill_id))
    return bill


async def _build_responses(session: AsyncSession, org_id: uuid.UUID, bills: list[Bill], *, include_lines: bool = True) -> list[BillResponse]:
    if not bills:
        return []
    vendor_ids = {b.vendor_id for b in bills}
    vendors = {
        v.id: v
        for v in (await session.execute(select(Vendor).where(Vendor.id.in_(vendor_ids)))).scalars().all()
    }
    lines_map: dict[uuid.UUID, list[BillLineResponse]] = {b.id: [] for b in bills}
    tax_map: dict[uuid.UUID, list[BillTaxLineResponse]] = {b.id: [] for b in bills}
    if include_lines:
        ids = [b.id for b in bills]
        line_rows = (
            await session.execute(select(BillLine).where(BillLine.bill_id.in_(ids)).order_by(BillLine.bill_id, BillLine.line_no))
        ).scalars().all()
        for row in line_rows:
            lines_map[row.bill_id].append(BillLineResponse.model_validate(row))
        tax_rows = (
            await session.execute(
                select(DocumentTaxLine)
                .where(DocumentTaxLine.document_type == BILL_DOC_TYPE, DocumentTaxLine.document_id.in_(ids))
                .order_by(DocumentTaxLine.document_id, DocumentTaxLine.line_no)
            )
        ).scalars().all()
        for row in tax_rows:
            tax_map[row.document_id].append(BillTaxLineResponse.model_validate(row))

    # Attach standing journal entries.
    from services import payables_postings
    raw_entries = await payables_postings.standing_entries(session, org_id, payables_postings.BILL, [b.id for b in bills])
    entries_map: dict[uuid.UUID, list[LedgerEntryRef]] = {
        bid: [LedgerEntryRef.model_validate(e) for e in es] for bid, es in raw_entries.items()
    }

    results: list[BillResponse] = []
    for bill in bills:
        v = vendors.get(bill.vendor_id)
        data = BillResponse.model_validate(bill)
        results.append(data.model_copy(update={
            "vendor": BillVendorRef(id=v.id, code=v.code, name=v.name, gstin=v.gstin, is_msme=v.is_msme) if v else None,
            "lines": lines_map.get(bill.id, []),
            "taxes": tax_map.get(bill.id, []),
            "ledger_entries": entries_map.get(bill.id, []),
        }))
    return results


async def list_bills(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    vendor_id: Optional[uuid.UUID] = None,
    asset_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    due_before: Optional[date] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[BillResponse]:
    query = select(Bill).where(Bill.organization_id == org_id)
    if vendor_id is not None:
        query = query.where(Bill.vendor_id == vendor_id)
    if asset_id is not None:
        query = query.where(Bill.id.in_(select(BillLine.bill_id).where(BillLine.asset_id == asset_id)))
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        query = query.where(Bill.status.in_(statuses))
    if due_before is not None:
        query = query.where(Bill.due_date <= due_before)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(Bill.bill_no).like(like),
                func.lower(func.coalesce(Bill.vendor_invoice_no, "")).like(like),
            )
        )
    rows, meta = await paginate(session, query, Bill, limit, cursor, order_by=Bill.bill_date, descending=True, page=page)
    data = await _build_responses(session, org_id, rows, include_lines=False)
    return PageResponse(data=data, page=meta)


async def get_bill(session: AsyncSession, org_id: uuid.UUID, bill_id: uuid.UUID) -> BillResponse:
    bill = await _get_bill_model(session, org_id, bill_id)
    return (await _build_responses(session, org_id, [bill], include_lines=True))[0]


async def bill_aging(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    as_of: Optional[date] = None,
    currency: Optional[str] = None,
) -> list[BillAgingBucket]:
    today = as_of or date.today()
    clauses = [
        Bill.organization_id == org_id,
        Bill.status.in_(OPEN_STATUSES),
        Bill.balance_due > 0,
    ]
    if currency is not None:
        clauses.append(func.upper(Bill.currency) == currency.upper())
    rows = (
        await session.execute(select(Bill.due_date, Bill.balance_due).where(*clauses))
    ).all()
    buckets = [
        ("Not due", 0, Decimal("0.00")),
        ("1-30 days", 0, Decimal("0.00")),
        ("31-60 days", 0, Decimal("0.00")),
        ("61-90 days", 0, Decimal("0.00")),
        ("90+ days", 0, Decimal("0.00")),
    ]
    counts = [0, 0, 0, 0, 0]
    totals = [Decimal("0.00")] * 5
    for due, bal in rows:
        days = (today - due).days
        if days <= 0:
            idx = 0
        elif days <= 30:
            idx = 1
        elif days <= 60:
            idx = 2
        elif days <= 90:
            idx = 3
        else:
            idx = 4
        counts[idx] += 1
        totals[idx] += Decimal(str(bal))
    return [BillAgingBucket(label=b[0], count=counts[i], amount=totals[i]) for i, b in enumerate(buckets)]


async def create_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: BillCreate,
    *,
    approvals=None,
) -> BillResponse:
    vendor = await _get_vendor(session, org_id, payload.vendor_id)
    await _check_line_refs(session, org_id, payload.lines)
    await _check_vendor_invoice_unique(session, org_id, vendor.id, payload.vendor_invoice_no)

    computed = await compute_bill(
        session, org_id, vendor,
        bill_date=payload.bill_date,
        due_date=payload.due_date,
        place_of_supply=payload.place_of_supply,
        reverse_charge=payload.reverse_charge,
        currency=payload.currency,
        tds_enabled=payload.tds_enabled,
        tds_section=payload.tds_section,
        lines=payload.lines,
    )
    if payload.submit:
        await periods.open_period_on(session, org_id, payload.bill_date)

    bill = Bill(
        id=uuid.uuid4(),
        organization_id=org_id,
        vendor_id=vendor.id,
        bill_no=await _next_bill_no(session, org_id, payload.bill_date),
        vendor_invoice_no=payload.vendor_invoice_no,
        bill_date=payload.bill_date,
        due_date=computed.due_date,
        place_of_supply=computed.place_of_supply,
        reverse_charge=payload.reverse_charge,
        currency=payload.currency,
        document_id=payload.document_id,
        notes=payload.notes,
        status="draft",
        version=1,
        created_by=user_id,
    )
    _apply_computed(bill, computed)
    session.add(bill)
    await session.flush()
    await _replace_lines_and_taxes(session, bill, computed)

    if payload.submit:
        await _submit_bill(session, bill, vendor, approvals=approvals, actor_user_id=user_id)

    await session.commit()
    return await get_bill(session, org_id, bill.id)


async def _withdraw_bill_request(approvals: Optional[BillApprovals], bill: Bill, reason: str) -> None:
    if bill.approval_request_id is None or bill.status != "awaiting_approval":
        return
    if approvals is None or approvals.control is None:
        raise ApprovalsUnavailableError()
    try:
        await approvals.control.withdraw(approvals.actor, bill.approval_request_id, reason)
    except FinanceServiceError as exc:
        if exc.status_code != 404:
            raise


async def _raise_bill_request(approvals: BillApprovals, bill: Bill, vendor: Vendor) -> uuid.UUID:
    if approvals.control is None:
        raise ApprovalsUnavailableError()
    total = Decimal(bill.grand_total)
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=bill.id,
        subject_version=str(bill.approval_version),
        request_type=REQUEST_TYPE,
        title=f"Bill {bill.bill_no}: {vendor.name[:80]} ({bill.currency} {total:,.2f})",
        context={
            "amount": float(total),
            "currency": bill.currency,
            "vendor_id": str(vendor.id),
            "vendor_name": vendor.name,
            "bill_no": bill.bill_no,
            "no_approve_user_ids": [],
        },
        requester_user_id=bill.created_by,
    )
    return state.id


async def _submit_bill(
    session: AsyncSession,
    bill: Bill,
    vendor: Vendor,
    *,
    approvals: Optional[BillApprovals] = None,
    actor_user_id=None,
) -> None:
    # Check closed month BEFORE calling Control so nothing is raised when the month is closed.
    await periods.open_period_on(session, bill.organization_id, bill.bill_date)
    threshold = await settings_service.bill_approval_threshold(session, bill.organization_id)
    waits = threshold is not None and Decimal(bill.grand_total) > Decimal(threshold)
    await _withdraw_bill_request(approvals, bill, "The bill changed; it is approved afresh")
    bill.approval_request_id = None
    bill.decided_by = None
    bill.decided_at = None
    bill.decision_comment = None
    if waits:
        if approvals is None or approvals.control is None:
            raise ApprovalsUnavailableError()
        bill.approval_version = (bill.approval_version or 0) + 1
        bill.approval_request_id = await _raise_bill_request(approvals, bill, vendor)
        bill.status = "awaiting_approval"
    else:
        bill.status = "open"
        bill.balance_due = max(ZERO, Decimal(bill.net_payable) - Decimal(bill.paid_amount or 0) - Decimal(bill.credit_applied or 0))
    await _sync_posting(session, bill, created_by=actor_user_id)


async def decide_bill(
    session: AsyncSession,
    bill_id: uuid.UUID,
    body: BillDecision,
    approvals: BillApprovals,
) -> BillResponse:
    actor = approvals.actor
    bill = await _get_bill_model(session, actor.organization_id, bill_id)
    if bill.status != "awaiting_approval":
        raise BillStateError(f"Only a bill waiting for approval can be decided (currently {bill.status})")
    if bill.created_by == actor.user_id and not actor.is_superuser:
        raise BillSelfApprovalError()
    if approvals.control is None:
        raise ApprovalsUnavailableError()
    if body.decision == "approve":
        await periods.open_period_on(session, actor.organization_id, bill.bill_date)

    vendor = await _get_vendor(session, actor.organization_id, bill.vendor_id)
    if bill.approval_request_id is None:
        bill.approval_version = (bill.approval_version or 0) + 1
        bill.approval_request_id = await _raise_bill_request(approvals, bill, vendor)

    outcome = await approvals.control.decide(
        actor,
        bill.approval_request_id,
        decision="approve" if body.decision == "approve" else "reject",
        subject_version=str(bill.approval_version),
        comment=body.comment,
    )
    if outcome.request_completed:
        bill.status = "open" if body.decision == "approve" else "rejected"
        bill.decided_by = actor.user_id
        bill.decided_at = datetime.now(timezone.utc)
        bill.decision_comment = body.comment
        if bill.status == "open":
            bill.balance_due = max(ZERO, Decimal(bill.net_payable) - Decimal(bill.paid_amount or 0) - Decimal(bill.credit_applied or 0))
    bill.version += 1
    bill.updated_at = datetime.now(timezone.utc)
    await _sync_posting(session, bill, created_by=actor.user_id)
    await session.commit()
    return await get_bill(session, actor.organization_id, bill.id)


async def _sync_posting(session: AsyncSession, bill: Bill, *, created_by=None) -> None:
    from services import payables_postings
    await payables_postings.sync_bill(session, bill, created_by=created_by)


async def _refuse_if_capitalised(session: AsyncSession, bill: Bill) -> None:
    """The asset register moved a line's cost, so the bill can't change under it."""
    held = await session.scalar(
        select(FixedAsset.name).join(BillLine, BillLine.id == FixedAsset.bill_line_id).where(BillLine.bill_id == bill.id)
    )
    if held is not None:
        raise BillStateError(f"'{held}' from this bill is in the fixed-asset register. Remove or dispose of it first")


async def update_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    bill_id: uuid.UUID,
    payload: BillUpdate,
    if_match: Optional[str],
    *,
    approvals=None,
) -> BillResponse:
    bill = await _get_bill_model(session, org_id, bill_id)
    check_version(if_match, bill.version)
    if bill.status in ("void", "paid", "partially_paid"):
        raise BillStateError(f"A {bill.status.replace('_', ' ')} bill cannot be edited")

    vendor = await _get_vendor(session, org_id, bill.vendor_id)
    changes = payload.model_dump(exclude_unset=True)
    if "vendor_invoice_no" in changes:
        await _check_vendor_invoice_unique(session, org_id, vendor.id, changes["vendor_invoice_no"], exclude_bill_id=bill.id)

    if payload.lines is not None:
        await _refuse_if_capitalised(session, bill)
        await _check_line_refs(session, org_id, payload.lines)
        line_inputs = payload.lines
    else:
        existing_lines = (
            await session.execute(select(BillLine).where(BillLine.bill_id == bill.id).order_by(BillLine.line_no))
        ).scalars().all()
        line_inputs = [
            BillLineInput(
                line_kind=l.line_kind,
                ledger_account_id=l.ledger_account_id,
                expense_category_id=l.expense_category_id,
                description=l.description,
                hsn_sac=l.hsn_sac,
                quantity=l.quantity,
                unit_price=l.unit_price,
                discount_amount=l.discount_amount,
                tax_category_code=l.tax_category_code,
                itc_claimable=l.itc_claimable,
                work_unit_id=l.work_unit_id,
                org_unit_id=l.org_unit_id,
                asset_id=l.asset_id,
                subscription_id=l.subscription_id,
            )
            for l in existing_lines
        ]

    old_bill_date = bill.bill_date
    old_total = Decimal(bill.grand_total)
    new_bill_date = changes.get("bill_date", bill.bill_date)
    new_due_date = changes.get("due_date", bill.due_date if "bill_date" not in changes else None)
    new_pos = changes.get("place_of_supply", bill.place_of_supply)
    new_rcm = changes.get("reverse_charge", bill.reverse_charge)
    new_currency = changes.get("currency", bill.currency)
    new_tds_enabled = changes.get("tds_enabled", bill.tds_enabled)
    new_tds_section = changes.get("tds_section", bill.tds_section)

    computed = await compute_bill(
        session, org_id, vendor,
        bill_date=new_bill_date,
        due_date=new_due_date,
        place_of_supply=new_pos,
        reverse_charge=new_rcm,
        currency=new_currency,
        tds_enabled=new_tds_enabled,
        tds_section=new_tds_section,
        lines=line_inputs,
    )

    if bill.status == "open":
        await periods.open_period_on(session, org_id, old_bill_date)
        await periods.open_period_on(session, org_id, new_bill_date)

    bill.vendor_invoice_no = changes.get("vendor_invoice_no", bill.vendor_invoice_no)
    bill.bill_date = new_bill_date
    bill.reverse_charge = new_rcm
    bill.currency = new_currency
    bill.document_id = changes.get("document_id", bill.document_id)
    bill.notes = changes.get("notes", bill.notes)
    _apply_computed(bill, computed)
    await _replace_lines_and_taxes(session, bill, computed)
    bill.version += 1
    bill.updated_at = datetime.now(timezone.utc)

    money_changed = (
        payload.lines is not None
        or Decimal(bill.grand_total) != old_total
        or new_bill_date != old_bill_date
        or "reverse_charge" in changes
        or "tds_enabled" in changes
        or "tds_section" in changes
    )
    if bill.status in ("open", "awaiting_approval", "rejected") and money_changed:
        await _submit_bill(session, bill, vendor, approvals=approvals, actor_user_id=user_id)
    elif bill.status == "open":
        await _sync_posting(session, bill, created_by=user_id)

    await session.commit()
    return await get_bill(session, org_id, bill.id)


async def submit_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    bill_id: uuid.UUID,
    *,
    approvals=None,
) -> BillResponse:
    bill = await _get_bill_model(session, org_id, bill_id)
    if bill.status not in ("draft", "rejected"):
        raise BillStateError(f"Only a draft or rejected bill can be submitted (currently {bill.status})")
    vendor = await _get_vendor(session, org_id, bill.vendor_id)
    await _submit_bill(session, bill, vendor, approvals=approvals, actor_user_id=user_id)
    bill.version += 1
    await session.commit()
    return await get_bill(session, org_id, bill.id)


async def void_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    bill_id: uuid.UUID,
    reason: Optional[str] = None,
    *,
    approvals=None,
) -> BillResponse:
    bill = await _get_bill_model(session, org_id, bill_id)
    if bill.status == "void":
        return await get_bill(session, org_id, bill.id)
    if Decimal(bill.paid_amount or 0) > ZERO or Decimal(bill.credit_applied or 0) > ZERO:
        raise BillHasAllocationsError()
    await _refuse_if_capitalised(session, bill)
    if bill.status == "open":
        await periods.open_period_on(session, org_id, bill.bill_date)
    await _withdraw_bill_request(approvals, bill, reason or "The bill was voided")
    bill.status = "void"
    bill.balance_due = ZERO
    if reason:
        bill.notes = f"{bill.notes}\nVoided: {reason}".strip() if bill.notes else f"Voided: {reason}"
    bill.version += 1
    bill.updated_at = datetime.now(timezone.utc)
    await _sync_posting(session, bill, created_by=user_id)
    await session.commit()
    return await get_bill(session, org_id, bill.id)
