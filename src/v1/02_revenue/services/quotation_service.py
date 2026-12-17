from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ApprovalsUnavailableError,
    ChangeNoteRequiredError,
    InvalidStateTransitionError,
    OfferingNotFoundError,
    OpportunityNotFoundError,
    PreconditionRequiredError,
    ProposalAlreadyQuotedError,
    ProposalHasNoServicesError,
    ProposalRequiredError,
    QuotationApprovalRequiredError,
    QuotationFrozenError,
    QuotationNotFoundError,
    QuotationSelfApprovalError,
    SendBackReasonRequiredError,
    ValidityInPastError,
    VersionConflictError,
)
from finance import policies
from finance.money import ZERO, as_float, to_decimal
from finance.numbering import next_document_number
from finance.tax.store import load_snapshot
from models.client import Client
from models.document_tax import DocumentTaxLine
from models.offering import Offering
from models.opportunity import Opportunity
from models.proposal import Proposal, ProposalItem
from models.quotation import NegotiationNote, Quotation, QuotationItem
from services.outbox_tasks import queue_linked_task, queue_linked_task_close
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.opportunity import ClientRef
from schemas.quotation import (
    QuotationChangeRequest,
    QuotationCreate,
    QuotationItemInput,
    QuotationItemResponse,
    QuotationItemsReplace,
    QuotationListItem,
    QuotationReject,
    QuotationResponse,
    QuotationTotals,
    QuotationUpdate,
    QuotationValidityUpdate,
    QuotationWithdrawal,
    OpportunityRef,
    LineTerms,
    RecurringTotal,
)
from schemas.tax import LineTax, TaxAmount, WithholdingPreview
from services import opportunity_stage, proposal_service, quotation_approvals, quotation_events
from services.quotation_approvals import QuotationApprovals
from services.client_service import require_billing_address
from services.opportunity_stage import OPEN_STAGES
from services.lead_service import convert_on_acceptance
from services.quotation_events import label, now_utc
from services.selling_terms import LineAmount, QuoteMoney, quote_money, terms_of
from services.tax_service import (
    DocumentLineSpec,
    TaxCalculation,
    calculate_document,
    copy_tax_lines,
    legacy_rate,
    legacy_split,
    load_tax_lines,
    replace_tax_lines,
    totals_of,
    withholding_json,
)


QUOTATION_DOCUMENT = "quotation"  # DocumentTaxLine.document_type

# With the customer, waiting for their answer: these expire once past valid_until.
AWAITING_CUSTOMER = ("sent", "changes_requested")
# Not yet answered for good: still ours to take back, and open on the opportunity.
OPEN_QUOTATION = ("draft", "pending_approval", "approved", "sent", "changes_requested")
WITHDRAWABLE = OPEN_QUOTATION
# Revising answers the customer: a new revision after they have seen this one.
REVISABLE = ("sent", "rejected", "changes_requested")
REJECTABLE = AWAITING_CUSTOMER
VALIDITY_EDITABLE = WITHDRAWABLE
WITHDRAWAL_REASONS = {
    "mistake": "sent by mistake",
    "price_change": "price change",
    "scope_change": "scope change",
    "customer_request": "customer's request",
    "other": "other",
}
# A copy made once the copied quotation's date has passed is valid this long.
COPY_VALID_DAYS = 30


async def _hold_for_approval(
    session: AsyncSession, org_id: uuid.UUID, quote: Quotation, approvals: Optional[QuotationApprovals],
    actor_user_id: Optional[uuid.UUID],
) -> None:
    """The discount is over the organization's limit: the quotation waits on a control request (C4.4)."""
    if approvals is None:
        raise ApprovalsUnavailableError()
    # Control first: when it can't be reached nothing here has changed (503).
    request_id = await quotation_approvals.raise_request(
        session, approvals, quote, actor_user_id, subject_version=quote.version + 1
    )
    quote.status = "pending_approval"
    quote.version += 1
    quote.approved_request_id = request_id


async def _ensure_proposal_first(session: AsyncSession, opp: Opportunity) -> None:
    """
    A sale that started from a lead is quoted from its accepted proposal. Opportunities quoted
    before proposals existed (they already have quotations) carry on as they were.
    """
    if not opp.lead_id:
        return
    accepted = (
        await session.execute(select(Proposal.id).where(Proposal.opportunity_id == opp.id, Proposal.status == "accepted"))
    ).scalars().first()
    if accepted:
        return
    quoted = (await session.execute(select(Quotation.id).where(Quotation.opportunity_id == opp.id))).scalars().first()
    if not quoted:
        raise ProposalRequiredError()


@dataclass(frozen=True)
class _QuotedItem:
    offering: Offering
    description: str
    spec: DocumentLineSpec


async def _quoted_items(session: AsyncSession, org_id: uuid.UUID, items: List[QuotationItemInput]) -> list[_QuotedItem]:
    offering_ids = {item.offering_id for item in items}
    rows = await session.execute(select(Offering).where(Offering.id.in_(offering_ids), Offering.organization_id == org_id))
    offerings = {offering.id: offering for offering in rows.scalars().all()}
    quoted = []
    for line_no, item in enumerate(items, start=1):
        offering = offerings.get(item.offering_id)
        if not offering:
            raise OfferingNotFoundError(str(item.offering_id))
        unit_price = item.unit_price.amount if item.unit_price is not None else (offering.list_price or 0)
        # The line's own choice, else the offering's default; with neither, the company default applies.
        category = item.tax_category_code or offering.tax_category_code
        quoted.append(_QuotedItem(
            offering=offering,
            description=item.description or offering.name,
            spec=DocumentLineSpec(
                line_no=line_no,
                quantity=to_decimal(item.quantity),
                unit_price=to_decimal(unit_price),
                discount_percent=to_decimal(item.discount_pct),
                category_code=category,
                legacy_rate=None if category else legacy_rate(offering.gst_code),
                classification_code=offering.sac_code,
            ),
        ))
    return quoted


async def _stored_items_as_quoted(session: AsyncSession, org_id: uuid.UUID, items: list[QuotationItem]) -> list[_QuotedItem]:
    rows = await session.execute(
        select(Offering).where(Offering.id.in_({item.offering_id for item in items}), Offering.organization_id == org_id)
    )
    offerings = {offering.id: offering for offering in rows.scalars().all()}
    return [
        _QuotedItem(
            offering=offerings[item.offering_id],
            description=item.description or offerings[item.offering_id].name,
            spec=DocumentLineSpec(
                line_no=item.line_no,
                quantity=to_decimal(item.quantity),
                unit_price=to_decimal(item.unit_price),
                discount_percent=to_decimal(item.discount_pct),
                category_code=item.tax_category_code,
                classification_code=offerings[item.offering_id].sac_code,
            ),
        )
        for item in items
    ]


async def _calculate(
    session: AsyncSession, org_id: uuid.UUID, client: Client, quoted: list[_QuotedItem], quote: Quotation
) -> TaxCalculation:
    return await calculate_document(
        session, org_id, client, [item.spec for item in quoted], date.today(), QUOTATION_DOCUMENT, quote.currency,
        quote.tax_registration_id, quote.place_of_supply,
    )


async def _store_calculation(
    session: AsyncSession, org_id: uuid.UUID, quote: Quotation, quoted: list[_QuotedItem], calculation: TaxCalculation
) -> list[QuotationItem]:
    """Write totals, items and frozen tax lines from a calculation, replacing any previous ones."""
    result = calculation.result
    quote.tax_registration_id = calculation.registration.id
    quote.place_of_supply = result.place_of_supply or quote.place_of_supply
    quote.supply_type = result.supply_type
    quote.config_revision = result.config_revision
    quote.subtotal = result.subtotal
    quote.discount_total = result.discount_total
    quote.tax_total = result.tax_total
    quote.round_off = result.round_off
    quote.grand_total = result.grand_total
    quote.tax_notes = list(result.notes)
    quote.withholding = withholding_json(result)

    old_items = await session.execute(select(QuotationItem).where(QuotationItem.quotation_id == quote.id))
    for old_item in old_items.scalars().all():
        await session.delete(old_item)
    items = [
        QuotationItem(
            quotation_id=quote.id, offering_id=item.offering.id, line_no=line.line_no, description=item.description,
            quantity=item.spec.quantity, unit=item.offering.unit or "project", unit_price=item.spec.unit_price,
            discount_pct=item.spec.discount_percent, gst_rate=line.effective_percent, net_price=line.taxable_value,
            billing_model=item.offering.billing_model, line_total=line.line_total, tax_category_code=line.category_code,
            terms=terms_of(item.offering),
        )
        for line, item in zip(result.lines, quoted)
    ]
    session.add_all(items)
    await replace_tax_lines(session, org_id, QUOTATION_DOCUMENT, quote.id, result)
    await session.flush()
    return items


def _quote_money(items: List[QuotationItem]) -> QuoteMoney:
    return quote_money(LineAmount(amount=to_decimal(item.net_price), terms=item.terms) for item in items)


def _money(amount, currency: str) -> Money:
    return Money(amount=as_float(to_decimal(amount)), currency=currency)


def is_expired(quote: Quotation, today: Optional[date] = None) -> bool:
    """Waiting for the customer past its valid-until date. Derived, never a stored status."""
    return (
        quote.status in AWAITING_CUSTOMER
        and quote.valid_until is not None
        and quote.valid_until < (today or date.today())
    )


def format_quotation_response(
    quote: Quotation,
    client: Client,
    items: List[QuotationItem],
    tax_lines: list[DocumentTaxLine],
    last_sent_at: Optional[datetime] = None,
) -> QuotationResponse:
    currency = quote.currency
    totals = totals_of(tax_lines)
    split = legacy_split(totals)
    item_responses = [
        QuotationItemResponse(
            line_no=item.line_no,
            offering_id=item.offering_id,
            description=item.description,
            quantity=float(item.quantity),
            unit=item.unit or "project",
            unit_price=_money(item.unit_price, currency),
            discount_pct=float(item.discount_pct),
            taxable_value=_money(item.net_price, currency),
            gst_rate=float(item.gst_rate),
            sac_code=None,
            line_total=_money(item.line_total, currency),
            tax_category_code=item.tax_category_code,
            billing_model=item.billing_model,
            terms=LineTerms.model_validate(item.terms) if item.terms else None,
            taxes=[
                LineTax(component_code=tax.component_code, label=tax.label, behaviour=tax.behaviour,
                        rate=as_float(to_decimal(tax.rate_percent)), amount=_money(tax.tax_amount, currency),
                        base=_money(tax.base_amount, currency), rule_code=tax.rule_code)
                for tax in tax_lines
                if tax.line_no == item.line_no
            ],
        )
        for item in items
    ]
    withheld = sum((to_decimal(entry["amount"]) for entry in quote.withholding or []), ZERO)
    money = _quote_money(items)
    return QuotationResponse(
        id=quote.id,
        quote_no=quote.quote_no,
        revision_no=quote.revision_no,
        previous_revision_id=quote.previous_revision_id,
        opportunity_id=quote.opportunity_id,
        name=quote.name,
        is_main=quote.is_main,
        client=ClientRef(id=client.id, name=client.name),
        status=quote.status,
        valid_until=quote.valid_until,
        is_expired=is_expired(quote),
        status_note=quote.status_note,
        status_reason=quote.status_reason,
        currency=currency,
        place_of_supply=quote.place_of_supply or "",
        items=item_responses,
        totals=QuotationTotals(
            subtotal=_money(quote.subtotal, currency),
            discount_total=_money(quote.discount_total, currency),
            taxable_total=_money(to_decimal(quote.subtotal) - to_decimal(quote.discount_total), currency),
            cgst=_money(split["cgst"], currency),
            sgst=_money(split["sgst"], currency),
            igst=_money(split["igst"], currency),
            grand_total=_money(quote.grand_total, currency),
            taxes=[
                TaxAmount(component_code=total.component_code, label=total.label, behaviour=total.behaviour,
                          rate=as_float(total.percent), amount=_money(total.amount, currency))
                for total in totals
            ],
            tax_total=_money(quote.tax_total, currency),
            round_off=_money(quote.round_off, currency),
            one_time_total=_money(money.one_time, currency),
            recurring_totals=[
                RecurringTotal(billing_period=period, amount=_money(amount, currency)) for period, amount in money.recurring.items()
            ],
            deal_value=_money(money.deal_value, currency),
        ),
        approval_request_id=quote.approved_request_id,
        pdf_document_id=quote.pdf_document_id,
        pdf_version_no=quote.pdf_version_no,
        proposal_id=quote.proposal_id,
        terms=quote.summary,
        sent_at=quote.sent_at,
        last_sent_at=last_sent_at or quote.sent_at,
        accepted_at=quote.completed_at if quote.status == "accepted" else None,
        version=quote.version,
        supply_type=quote.supply_type,
        tax_notes=list(quote.tax_notes or []),
        withholding=[
            WithholdingPreview(
                section_code=entry["section_code"], statute_ref=entry["statute_ref"], payment_code=entry.get("payment_code"),
                rate=float(entry["percent"]), base=_money(entry["base"], currency), amount=_money(entry["amount"], currency),
                certificate_no=entry.get("certificate_no"),
            )
            for entry in quote.withholding or []
        ],
        net_receivable=_money(to_decimal(quote.grand_total) - withheld, currency),
    )


async def _quote_number(session: AsyncSession, org_id: uuid.UUID, on: date) -> str:
    snapshot = await load_snapshot(session, org_id, on)
    settings = await policies.load_settings(session, org_id)

    async def numbers_used() -> list[str]:
        rows = await session.execute(
            select(Quotation.quote_no).join(Client, Client.id == Quotation.client_id).where(Client.organization_id == org_id)
        )
        return list(rows.scalars().all())

    _, number = await next_document_number(
        session, org_id, "quotation", on, snapshot, policies.fiscal_year_start(settings, None), numbers_used
    )
    return number


async def get_quote_in_org(session: AsyncSession, org_id: uuid.UUID, quotation_id: uuid.UUID) -> Quotation:
    """The quotation if it belongs to the organization (through its client), else 404."""
    res = await session.execute(
        select(Quotation)
        .join(Client, Client.id == Quotation.client_id)
        .where(Quotation.id == quotation_id, Client.organization_id == org_id)
    )
    quote = res.scalars().first()
    if not quote:
        raise QuotationNotFoundError(str(quotation_id))
    return quote


def _check_version(if_match: Optional[str], version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    if int(if_match.strip('"').replace("W/", "")) != version:
        raise VersionConflictError(version)


async def _advance_stage(session: AsyncSession, quote: Quotation, stage: str) -> None:
    await opportunity_stage.advance(session, quote.opportunity_id, stage)


async def _quotes_on(session: AsyncSession, opportunity_id: uuid.UUID) -> list[Quotation]:
    rows = await session.execute(select(Quotation).where(Quotation.opportunity_id == opportunity_id))
    return list(rows.scalars().all())


async def _sync_expected_value(session: AsyncSession, quote: Quotation) -> None:
    """The main quotation's value before tax is the open opportunity's expected value."""
    if not quote.is_main or not quote.opportunity_id:
        return
    opp = await session.get(Opportunity, quote.opportunity_id)
    if not opp or opp.status not in OPEN_STAGES:
        return
    items = (await session.execute(select(QuotationItem).where(QuotationItem.quotation_id == quote.id))).scalars().all()
    # With recurring lines, the deal is worth each one over its minimum term (Q-R20).
    value = _quote_money(items).deal_value if items else to_decimal(quote.subtotal) - to_decimal(quote.discount_total)
    if opp.expected_value is not None and to_decimal(opp.expected_value) == value and opp.currency == quote.currency:
        return
    opp.expected_value = value
    opp.currency = quote.currency
    opp.version += 1


async def _make_main(session: AsyncSession, quote: Quotation) -> None:
    """This quotation becomes the opportunity's main one, and no other is."""
    for other in await _quotes_on(session, quote.opportunity_id):
        if other.id != quote.id and other.is_main:
            other.is_main = False
            other.version += 1
    quote.is_main = True
    await _sync_expected_value(session, quote)


async def _items_as_input(session: AsyncSession, quote: Quotation) -> list[QuotationItemInput]:
    """A quotation's lines as they were entered, to quote them again."""
    rows = await session.execute(
        select(QuotationItem).where(QuotationItem.quotation_id == quote.id).order_by(QuotationItem.line_no.asc())
    )
    return [
        QuotationItemInput(
            offering_id=item.offering_id,
            description=item.description,
            quantity=float(item.quantity),
            unit_price=_money(item.unit_price, quote.currency),
            discount_pct=float(item.discount_pct),
            tax_category_code=item.tax_category_code,
        )
        for item in rows.scalars()
    ]


async def _check_decider(
    session: AsyncSession, org_id: uuid.UUID, quote: Quotation, actor_user_id: Optional[uuid.UUID], action: str
) -> None:
    """Only a quotation waiting for approval is decided, and never by its submitter or the opportunity owner (A10)."""
    if quote.status != "pending_approval":
        raise InvalidStateTransitionError(quote.status, action)
    if actor_user_id is None:
        return
    if actor_user_id == await quotation_events.last_actor(session, quote.id, "submitted"):
        raise QuotationSelfApprovalError()
    if quote.opportunity_id:
        opportunity = await session.get(Opportunity, quote.opportunity_id)
        if opportunity is not None and opportunity.owner_user_id == actor_user_id:
            raise QuotationSelfApprovalError()


def _clean_name(name: Optional[str]) -> Optional[str]:
    return (name or "").strip() or None


class QuotationService:
    @staticmethod
    async def create_quotation(
        session: AsyncSession,
        org_id: uuid.UUID,
        opportunity_id: uuid.UUID,
        payload: QuotationCreate,
        actor_user_id: Optional[uuid.UUID] = None,
        proposal_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        opp_res = await session.execute(
            select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organization_id == org_id)
        )
        opp = opp_res.scalars().first()
        if not opp:
            raise OpportunityNotFoundError(str(opportunity_id))
        if opp.status not in OPEN_STAGES:
            raise InvalidStateTransitionError(opp.status, "add_quotation")
        # A copy is of a quotation on this opportunity, which therefore is already being quoted.
        if not payload.copy_from:
            await _ensure_proposal_first(session, opp)

        source = None
        items, valid_until, terms = payload.items, payload.valid_until, payload.terms
        place_of_supply, registration_id = payload.place_of_supply, payload.tax_registration_id
        if payload.copy_from:
            source = await get_quote_in_org(session, org_id, payload.copy_from)
            if source.opportunity_id != opp.id:
                raise QuotationNotFoundError(str(payload.copy_from))
            items = items or await _items_as_input(session, source)
            still_valid = source.valid_until and source.valid_until >= date.today()
            valid_until = valid_until or (source.valid_until if still_valid else date.today() + timedelta(days=COPY_VALID_DAYS))
            terms = terms if terms is not None else source.summary
            place_of_supply = place_of_supply or source.place_of_supply
            registration_id = registration_id or source.tax_registration_id

        client = await session.get(Client, opp.client_id)
        quoted = await _quoted_items(session, org_id, items)
        siblings = await _quotes_on(session, opp.id)

        quote = Quotation(
            opportunity_id=opp.id,
            client_id=client.id,
            quote_no=await _quote_number(session, org_id, date.today()),
            revision_no=1,
            currency="INR",
            summary=terms,
            place_of_supply=place_of_supply,
            tax_registration_id=registration_id,
            status="draft",
            valid_until=valid_until,
            name=_clean_name(payload.name),
            proposal_id=proposal_id,
            # The first open option is the main one; another is made main by hand.
            is_main=not any(q.is_main and q.status in OPEN_QUOTATION for q in siblings),
            version=1,
        )
        if payload.created_on:
            quote.created_at = datetime.combine(payload.created_on, datetime.min.time())
        calculation = await _calculate(session, org_id, client, quoted, quote)
        session.add(quote)
        await session.flush()

        items = await _store_calculation(session, org_id, quote, quoted, calculation)
        if quote.is_main:
            await _make_main(session, quote)
        copied = {"copied_from": str(source.id), "quote_no": source.quote_no, "revision_no": source.revision_no} if source else None
        if proposal_id:
            copied = {"proposal_id": str(proposal_id)}
        await quotation_events.record(session, org_id, quote, "created", actor_user_id, data=copied)
        return format_quotation_response(quote, client, items, await load_tax_lines(session, QUOTATION_DOCUMENT, [quote.id]))

    @staticmethod
    async def create_from_proposal(
        session: AsyncSession,
        org_id: uuid.UUID,
        proposal_id: uuid.UUID,
        actor_user_id: uuid.UUID,
    ) -> QuotationResponse:
        """
        The quotation for an accepted proposal, as a draft: its services (taxed as of today),
        its terms, valid for 30 days. The quotation then goes its own way (discounts, revisions).
        """
        proposal = await proposal_service.get_in_org(session, org_id, proposal_id)
        if proposal.status != "accepted":
            raise InvalidStateTransitionError(proposal.status, "quote")
        made = (await session.execute(select(Quotation.id).where(Quotation.proposal_id == proposal.id))).scalars().first()
        if made:
            raise ProposalAlreadyQuotedError(made)
        lines = (
            await session.execute(
                select(ProposalItem).where(ProposalItem.proposal_id == proposal.id).order_by(ProposalItem.line_no)
            )
        ).scalars().all()
        if not lines:
            raise ProposalHasNoServicesError()
        payload = QuotationCreate(
            name=proposal.title[:120],
            valid_until=date.today() + timedelta(days=COPY_VALID_DAYS),
            terms=proposal.terms,
            items=[
                QuotationItemInput(
                    offering_id=line.offering_id,
                    description=line.description,
                    quantity=float(line.quantity),
                    unit_price=_money(line.unit_price, proposal.currency),
                )
                for line in lines
            ],
        )
        quotation = await QuotationService.create_quotation(
            session, org_id, proposal.opportunity_id, payload, actor_user_id, proposal_id=proposal.id
        )
        await proposal_service.record(
            session, org_id, proposal, "quoted", actor_user_id,
            data={"quotation_id": str(quotation.id), "quote_no": quotation.quote_no},
            timeline=f"Made quotation {quotation.quote_no} from proposal {proposal_service.label(proposal)}.",
        )
        return quotation

    @staticmethod
    async def get_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> QuotationResponse:
        quote = await get_quote_in_org(session, org_id, quotation_id)

        client = await session.get(Client, quote.client_id)
        items_res = await session.execute(
            select(QuotationItem).where(QuotationItem.quotation_id == quotation_id).order_by(QuotationItem.line_no.asc())
        )
        items = list(items_res.scalars().all())

        return format_quotation_response(
            quote, client, items, await load_tax_lines(session, QUOTATION_DOCUMENT, [quote.id]),
            await quotation_events.last_sent_at(session, quote.id),
        )

    @staticmethod
    async def replace_quotation_items(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationItemsReplace,
        if_match: Optional[str] = None,
    ) -> QuotationResponse:
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status != "draft":
            raise QuotationFrozenError("replace items on", quote.status)

        client = await session.get(Client, quote.client_id)
        quoted = await _quoted_items(session, org_id, payload.items)
        calculation = await _calculate(session, org_id, client, quoted, quote)
        items = await _store_calculation(session, org_id, quote, quoted, calculation)
        quote.version += 1
        await _sync_expected_value(session, quote)
        await session.flush()
        return format_quotation_response(quote, client, items, await load_tax_lines(session, QUOTATION_DOCUMENT, [quote.id]))

    @staticmethod
    async def submit_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
        approvals: Optional[QuotationApprovals] = None,
    ) -> QuotationResponse:
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status != "draft":
            raise InvalidStateTransitionError(quote.status, "submit")

        # A discount over the organization's limit waits for approval in control; otherwise approved now.
        if await quotation_approvals.needs_approval(session, org_id, quote):
            await _hold_for_approval(session, org_id, quote, approvals, actor_user_id)
        else:
            quote.status = "approved"
            quote.version += 1
        await quotation_events.record(session, org_id, quote, "submitted", actor_user_id, data={"status": quote.status})
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def send_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
        via_email: bool = False,
        approvals: Optional[QuotationApprovals] = None,
    ) -> QuotationResponse:
        """
        Marks the quotation sent. Emailing it records its own event and timeline line
        (`via_email`), so this one then records nothing.
        """
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status not in ("approved", "draft"):
            raise InvalidStateTransitionError(quote.status, "send")

        # A discount over the limit is approved first: Send sends it for approval instead.
        if quote.status == "draft" and await quotation_approvals.needs_approval(session, org_id, quote):
            if via_email:
                raise QuotationApprovalRequiredError()
            await _hold_for_approval(session, org_id, quote, approvals, actor_user_id)
            await quotation_events.record(
                session, org_id, quote, "submitted", actor_user_id, data={"status": quote.status}
            )
            await session.flush()
            return await QuotationService.get_quotation(session, quotation_id, org_id)

        # What the customer receives is taxed as of the day it is sent, then frozen.
        client = await session.get(Client, quote.client_id)
        require_billing_address(client, "sending the quotation")
        stored = await session.execute(
            select(QuotationItem).where(QuotationItem.quotation_id == quote.id).order_by(QuotationItem.line_no.asc())
        )
        quoted = await _stored_items_as_quoted(session, org_id, list(stored.scalars().all()))
        await _store_calculation(session, org_id, quote, quoted, await _calculate(session, org_id, client, quoted, quote))

        await _sync_expected_value(session, quote)
        moment = now_utc()
        quote.status = "sent"
        quote.sent_at = quote.sent_at or moment
        quote.version += 1
        await _advance_stage(session, quote, "proposal")
        if quote.opportunity_id:
            queue_linked_task_close(
                session,
                org_id,
                aggregate_type="opportunity",
                aggregate_id=quote.opportunity_id,
                link_key=f"revenue.opportunity:{quote.opportunity_id}:proposal",
                outcome="quotation_sent",
                actor_user_id=actor_user_id,
            )
        opp_owner = None
        if quote.opportunity_id:
            opp_row = await session.get(Opportunity, quote.opportunity_id)
            opp_owner = opp_row.owner_user_id if opp_row else None
        queue_linked_task(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:follow_up",
            event_key="revenue.quotation.sent",
            title=f"Follow up quotation {label(quote)}",
            subject_type="revenue.quotation",
            subject_id=quote.id,
            task_type_code="follow_up",
            assignee_user_id=opp_owner,
            assignee_rule={"type": "record_owner"},
            due_in_days=3,
            created_by=actor_user_id,
        )
        if not via_email:
            await quotation_events.record(
                session, org_id, quote, "sent", actor_user_id, occurred_at=moment,
                timeline=f"Marked quotation {label(quote)} as sent to the customer.",
            )
        await session.flush()
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def revise_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """Revision N+1 as a draft, answering what the customer said; this one is superseded."""
        curr_quote = await get_quote_in_org(session, org_id, quotation_id)
        if curr_quote.status not in REVISABLE:
            raise InvalidStateTransitionError(curr_quote.status, "revise")

        client = await session.get(Client, curr_quote.client_id)
        old_items_res = await session.execute(
            select(QuotationItem).where(QuotationItem.quotation_id == quotation_id).order_by(QuotationItem.line_no.asc())
        )
        old_items = list(old_items_res.scalars().all())

        curr_quote.status = "superseded"
        curr_quote.version += 1
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=curr_quote.id,
            link_key=f"revenue.quotation:{curr_quote.id}:follow_up",
            outcome="revised",
            actor_user_id=actor_user_id,
        )
        # The new revision takes over the option's name and whether it is the main one.
        was_main, curr_quote.is_main = curr_quote.is_main, False
        await session.flush()

        new_rev = Quotation(
            opportunity_id=curr_quote.opportunity_id,
            client_id=curr_quote.client_id,
            previous_revision_id=curr_quote.id,
            quote_no=curr_quote.quote_no,
            revision_no=curr_quote.revision_no + 1,
            currency=curr_quote.currency,
            summary=curr_quote.summary,
            place_of_supply=curr_quote.place_of_supply,
            subtotal=curr_quote.subtotal,
            discount_total=curr_quote.discount_total,
            tax_total=curr_quote.tax_total,
            grand_total=curr_quote.grand_total,
            tax_registration_id=curr_quote.tax_registration_id,
            supply_type=curr_quote.supply_type,
            config_revision=curr_quote.config_revision,
            round_off=curr_quote.round_off,
            tax_notes=curr_quote.tax_notes,
            withholding=curr_quote.withholding,
            status="draft",
            valid_until=curr_quote.valid_until,
            name=curr_quote.name,
            is_main=was_main,
            version=1,
        )
        session.add(new_rev)
        await session.flush()

        persisted_items = []
        for it in old_items:
            new_item = QuotationItem(
                quotation_id=new_rev.id,
                offering_id=it.offering_id,
                line_no=it.line_no,
                description=it.description,
                quantity=it.quantity,
                unit=it.unit,
                unit_price=it.unit_price,
                discount_pct=it.discount_pct,
                gst_rate=it.gst_rate,
                net_price=it.net_price,
                billing_model=it.billing_model,
                line_total=it.line_total,
                tax_category_code=it.tax_category_code,
                terms=it.terms,
            )
            session.add(new_item)
            persisted_items.append(new_item)

        await session.flush()
        tax_lines = await copy_tax_lines(session, org_id, QUOTATION_DOCUMENT, curr_quote.id, new_rev.id)
        await _advance_stage(session, curr_quote, "negotiation")
        await quotation_events.record(
            session, org_id, curr_quote, "revised", actor_user_id,
            data={"revision_id": str(new_rev.id), "revision_no": new_rev.revision_no},
        )
        await quotation_events.record(
            session, org_id, new_rev, "created", actor_user_id,
            data={"revision_id": str(curr_quote.id), "revision_no": curr_quote.revision_no},
        )
        return format_quotation_response(new_rev, client, persisted_items, tax_lines)

    @staticmethod
    async def list_for_opportunity(
        session: AsyncSession,
        org_id: uuid.UUID,
        opportunity_id: uuid.UUID,
    ) -> List[QuotationResponse]:
        """Every option and revision quoted on the opportunity: newest option first, its latest revision first."""
        res = await session.execute(
            select(Quotation.id)
            .join(Client, Client.id == Quotation.client_id)
            .where(Quotation.opportunity_id == opportunity_id, Client.organization_id == org_id)
            .order_by(Quotation.quote_no.desc(), Quotation.revision_no.desc())
        )
        return [await QuotationService.get_quotation(session, qid, org_id) for qid in res.scalars().all()]

    @staticmethod
    async def approve_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
        approvals: Optional[QuotationApprovals] = None,
    ) -> QuotationResponse:
        """
        Approve a quotation held for its discount. Control decides whether the caller may (A3, A4,
        A10) and whether more approvals are needed; the quotation is approved once control's request is.
        """
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)
        await _check_decider(session, org_id, quote, actor_user_id, "approve")
        if approvals is None:
            raise ApprovalsUnavailableError()

        outcome = await quotation_approvals.decide(session, approvals, quote, "approve")
        if outcome.request_completed and outcome.request.status == "approved":
            quote.status = "approved"
            quote.version += 1
            await quotation_events.record(session, org_id, quote, "approved", actor_user_id)
        else:
            # One step of several: the quotation waits for the next approver.
            await quotation_events.record(session, org_id, quote, "approval_step", actor_user_id)
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def send_back_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        reason: str,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
        approvals: Optional[QuotationApprovals] = None,
    ) -> QuotationResponse:
        """
        An approver sends a quotation held for its discount back to its author (A13): it returns to
        `draft` with the reason in `status_note`; submitting it again opens a new request.
        """
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)
        reason = (reason or "").strip()
        if not reason:
            raise SendBackReasonRequiredError()
        await _check_decider(session, org_id, quote, actor_user_id, "send_back")
        if approvals is None:
            raise ApprovalsUnavailableError()

        await quotation_approvals.decide(session, approvals, quote, "request_revision", comment=reason)
        quote.status = "draft"
        quote.status_note = reason
        quote.status_reason = None
        quote.approved_request_id = None
        quote.version += 1
        await quotation_events.record(
            session, org_id, quote, "sent_back", actor_user_id, note=reason,
            timeline=f"Quotation {label(quote)} sent back for changes: {reason}",
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def accept_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """
        The customer agreed: the opportunity is won, its lead converted and a prospect becomes a
        customer. Expired is no bar.
        """
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status != "sent":
            raise InvalidStateTransitionError(quote.status, "accept")

        expired = is_expired(quote)
        quote.status = "accepted"
        quote.completed_at = now_utc()
        quote.version += 1

        # One accepted quotation per opportunity: the other open options close, and the
        # accepted one's value is the deal's.
        not_chosen = []
        if quote.opportunity_id:
            for other in await _quotes_on(session, quote.opportunity_id):
                if other.id == quote.id or other.status not in OPEN_QUOTATION:
                    continue
                other.status = "not_chosen"
                other.version += 1
                queue_linked_task_close(
                    session,
                    org_id,
                    aggregate_type="quotation",
                    aggregate_id=other.id,
                    link_key=f"revenue.quotation:{other.id}:follow_up",
                    outcome="not_chosen",
                    actor_user_id=actor_user_id,
                )
                not_chosen.append(other)
                await quotation_events.record(
                    session, org_id, other, "not_chosen", actor_user_id,
                    data={"accepted_id": str(quote.id), "quote_no": quote.quote_no, "revision_no": quote.revision_no},
                )
            await _make_main(session, quote)

        if quote.opportunity_id:
            opp = await session.get(Opportunity, quote.opportunity_id)
            if opp:
                opp.status = "won"
                opp.updated_at = now_utc()
                opp.version += 1
                # The lead it came from is converted, crediting whoever handled it.
                await convert_on_acceptance(session, org_id, opp.lead_id, actor_user_id)

        # A prospect becomes a customer once it accepts a quotation.
        client = await session.get(Client, quote.client_id)
        if client and client.status == "prospect":
            client.status = "active"
            client.version += 1

        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:follow_up",
            outcome="accepted",
            actor_user_id=actor_user_id,
        )
        if quote.opportunity_id:
            queue_linked_task_close(
                session,
                org_id,
                aggregate_type="opportunity",
                aggregate_id=quote.opportunity_id,
                link_key=f"revenue.opportunity:{quote.opportunity_id}:proposal",
                outcome="accepted",
                actor_user_id=actor_user_id,
            )
        opp_owner_acc = None
        if quote.opportunity_id:
            opp_row = await session.get(Opportunity, quote.opportunity_id)
            opp_owner_acc = opp_row.owner_user_id if opp_row else None
        client_name = client.name if client else label(quote)
        queue_linked_task(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:prepare_contract",
            event_key="revenue.quotation.accepted",
            title=f"Prepare contract for {client_name}",
            subject_type="revenue.quotation",
            subject_id=quote.id,
            task_type_code="task",
            assignee_user_id=opp_owner_acc,
            assignee_rule={"type": "record_owner"},
            due_in_days=2,
            created_by=actor_user_id,
        )

        await quotation_events.record(
            session, org_id, quote, "accepted", actor_user_id,
            data={"expired": True} if expired else None,
            timeline=(
                f"Customer accepted quotation {label(quote)}"
                + (" after its validity ran out." if expired else ".")
                + (f" Not chosen: {', '.join(label(q) for q in not_chosen)}." if not_chosen else "")
            ),
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def reject_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationReject,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status not in REJECTABLE:
            raise InvalidStateTransitionError(quote.status, "reject")

        quote.status = "rejected"
        quote.status_note = payload.reason
        quote.status_reason = None
        quote.version += 1
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:follow_up",
            outcome="rejected",
            actor_user_id=actor_user_id,
        )

        session.add(NegotiationNote(
            quotation_id=quote.id,
            summary=f"Quotation rejected by client: {payload.reason}",
            requested_changes=payload.reason,
            round_no=quote.revision_no,
        ))
        await quotation_events.record(
            session, org_id, quote, "rejected", actor_user_id, note=payload.reason,
            timeline=f"Customer rejected quotation {label(quote)}: {payload.reason}",
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def request_changes(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationChangeRequest,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """The customer replied asking for changes; a revision answers them."""
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status != "sent":
            raise InvalidStateTransitionError(quote.status, "request_changes")
        note = (payload.note or "").strip()
        if not note:
            raise ChangeNoteRequiredError()

        quote.status = "changes_requested"
        quote.status_note = note
        quote.status_reason = None
        quote.version += 1
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:follow_up",
            outcome="changes_requested",
            actor_user_id=actor_user_id,
        )

        session.add(NegotiationNote(
            quotation_id=quote.id,
            summary=f"Customer asked for changes: {note}",
            requested_changes=note,
            round_no=quote.revision_no,
        ))
        await _advance_stage(session, quote, "negotiation")
        await quotation_events.record(
            session, org_id, quote, "changes_requested", actor_user_id, note=note,
            timeline=f"Customer asked for changes to quotation {label(quote)}: {note}",
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def withdraw_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationWithdrawal,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """We take the quotation back (a mistake, a wrong price, the deal changed)."""
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if quote.status not in WITHDRAWABLE:
            raise InvalidStateTransitionError(quote.status, "withdraw")

        note = (payload.note or "").strip() or None
        quote.status = "withdrawn"
        quote.status_reason = payload.reason
        quote.status_note = note
        quote.version += 1
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:follow_up",
            outcome="withdrawn",
            actor_user_id=actor_user_id,
        )

        summary = f"Withdrew quotation {label(quote)} ({WITHDRAWAL_REASONS[payload.reason]})"
        await quotation_events.record(
            session, org_id, quote, "withdrawn", actor_user_id, note=note, data={"reason": payload.reason},
            timeline=f"{summary}: {note}" if note else f"{summary}.",
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def update_validity(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationValidityUpdate,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """A new valid-until date, today or later, for a quotation still open. Its status stays."""
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if payload.valid_until < date.today():
            raise ValidityInPastError(payload.valid_until.isoformat())
        if quote.status not in VALIDITY_EDITABLE:
            raise InvalidStateTransitionError(quote.status, "update_validity")

        previous = quote.valid_until
        quote.valid_until = payload.valid_until
        quote.version += 1

        # Only a change the customer has been told about belongs on the timeline.
        told = quote.status in AWAITING_CUSTOMER
        await quotation_events.record(
            session, org_id, quote, "validity_extended", actor_user_id,
            data={"from": previous.isoformat() if previous else None, "to": payload.valid_until.isoformat()},
            timeline=f"Quotation {label(quote)} is now valid until {payload.valid_until:%d %b %Y}." if told else None,
        )
        return await QuotationService.get_quotation(session, quotation_id, org_id)

    @staticmethod
    async def update_quotation(
        session: AsyncSession,
        quotation_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: QuotationUpdate,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> QuotationResponse:
        """Rename the option, or make it the opportunity's main quotation (an open one only)."""
        quote = await get_quote_in_org(session, org_id, quotation_id)
        _check_version(if_match, quote.version)

        if payload.is_main and (quote.status not in OPEN_QUOTATION or not quote.opportunity_id):
            raise InvalidStateTransitionError(quote.status, "make_main")

        changed = False
        name = _clean_name(payload.name)
        if "name" in payload.model_fields_set and name != quote.name:
            await quotation_events.record(
                session, org_id, quote, "renamed", actor_user_id, data={"from": quote.name, "to": name}
            )
            quote.name = name
            changed = True
        if payload.is_main and not quote.is_main:
            await _make_main(session, quote)
            await quotation_events.record(session, org_id, quote, "made_main", actor_user_id)
            changed = True

        if changed:
            quote.version += 1
            await session.flush()
        return await QuotationService.get_quotation(session, quotation_id, org_id)


async def list_quotations(
    session: AsyncSession,
    org_id: uuid.UUID,
    statuses: Optional[List[str]] = None,
    client_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[QuotationListItem]:
    """Quotations across opportunities, newest first: e.g. those waiting for approval."""
    query = (
        select(Quotation, Client, Opportunity)
        .join(Client, Client.id == Quotation.client_id)
        .outerjoin(Opportunity, Opportunity.id == Quotation.opportunity_id)
        .where(Client.organization_id == org_id)
    )
    if statuses:
        query = query.where(Quotation.status.in_(statuses))
    if client_id:
        query = query.where(Quotation.client_id == client_id)
    after = decode_cursor(cursor) if cursor else {}
    if after.get("created_at") and after.get("id"):
        created_at, last_id = datetime.fromisoformat(after["created_at"]), uuid.UUID(after["id"])
        query = query.where(
            (Quotation.created_at < created_at) | ((Quotation.created_at == created_at) & (Quotation.id < last_id))
        )

    rows = list(
        (await session.execute(query.order_by(Quotation.created_at.desc(), Quotation.id.desc()).limit(limit + 1))).all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1][0] if rows else None
    next_cursor = (
        encode_cursor({"created_at": last.created_at.isoformat(), "id": str(last.id)}) if has_more and last else None
    )
    return PageResponse(
        data=[
            QuotationListItem(
                id=quote.id,
                quote_no=quote.quote_no,
                revision_no=quote.revision_no,
                name=quote.name,
                status=quote.status,
                grand_total=Money(amount=float(quote.grand_total or 0), currency=quote.currency),
                client=ClientRef(id=client.id, name=client.name),
                opportunity=OpportunityRef(id=opp.id, name=opp.name) if opp else None,
                valid_until=quote.valid_until,
                created_at=quote.created_at,
                version=quote.version,
            )
            for quote, client, opp in rows
        ],
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )
