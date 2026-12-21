import uuid
from datetime import date, datetime, timezone
from typing import List, Optional

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcChoiceInvalidError,
    AmcContractManagedOnAmcError,
    ContractAlreadyBilledError,
    ContractDatesInvalidError,
    ContractHasProjectError,
    ContractNotFoundError,
    ContractPaymentReadyError,
    DeliveryServiceUnavailableError,
    DocumentNotLinkedError,
    InvalidStateTransitionError,
    OneTimeTermsNotNeededError,
    PaymentTermsTotalError,
    PreconditionRequiredError,
    QuotationHasContractError,
    QuotationNotAcceptedError,
    SignedCopyRequiredError,
    VersionConflictError,
)
from models.activity import Activity
from models.billing import BillingSchedule, BillingScheduleLine
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.offering import Offering
from models.quotation import QuotationItem
from schemas.amc import AmcAddRequest, AmcRenewRequest, AmcResponse
from schemas.common import CUSTOMER_PO_FIELDS, Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.contract import (
    CONTRACT_STATUSES,
    ContractCancel,
    ContractInclusion,
    PaymentTermInput,
    ContractCreate,
    ContractResponse,
    ContractUpdate,
    PaymentTermResponse,
)
from schemas.opportunity import ClientRef
from services import amc_service
from services.finance_client import billed_invoice_id
from services.list_search import contains, customer_matches, opportunity_ids_matching, search_term
from services.billing_schedule_service import build_schedule, replan_schedule, skipped_periods
from services.contract_term_sync import queue_contract_term_delete, queue_contract_terms
from services.delivery_client import DeliveryClient
from services.documents_client import DocumentsClient
from services.outbox_tasks import queue_linked_task_close
from services.pagination import count_rows, page_offset
from services.quotation_service import get_quote_in_org
from services.versioning import check_version

# Statuses in which the signed copy can still be (re)attached.
SIGNABLE_STATUSES = ("draft", "pending_signature")
# A contract can be corrected or cancelled until something of it is invoiced (B3).
CORRECTABLE_STATUSES = ("pending_signature", "active")
NOT_BILLED_LINES = ("planned", "ready", "no_spend")
# What counts as billing the customer; a proforma is only a request.
BILLING_DOCUMENTS = ("tax_invoice", "debit_note")
TIMELINE_SUBJECTS = ("commercial.contract", "commercial.opportunity")


async def get_contract_in_org(session: AsyncSession, org_id: uuid.UUID, contract_id: uuid.UUID) -> Contract:
    contract = (
        await session.execute(select(Contract).where(Contract.id == contract_id, Contract.organization_id == org_id))
    ).scalars().first()
    if not contract:
        raise ContractNotFoundError(str(contract_id))
    return contract


async def log_on_timeline(
    session: AsyncSession,
    contract: Contract,
    actor_user_id: Optional[uuid.UUID],
    summary: str,
    outcome: str,
    activity_type: str = "note",
) -> None:
    """One line on the contract's timeline, and the same on its opportunity's (the deal's story)."""
    if actor_user_id is None:
        return
    moment = datetime.now(timezone.utc).replace(tzinfo=None)
    subjects = [("commercial.contract", contract.id)]
    if contract.opportunity_id:
        subjects.append(("commercial.opportunity", contract.opportunity_id))
    for subject_type, subject_id in subjects:
        session.add(
            Activity(
                organization_id=contract.organization_id,
                subject_type=subject_type,
                subject_id=subject_id,
                activity_type=activity_type,
                owner_user_id=actor_user_id,
                occurred_at=moment,
                summary=summary,
                outcome=outcome,
            )
        )
    await session.flush()


async def _inclusions(session: AsyncSession, contract: Contract) -> List[ContractInclusion]:
    """What each period of the contract's recurring lines includes (retainer plan O4 / Q-R18)."""
    if contract.accepted_quotation_id is None:
        return []
    rows = (await session.execute(
        select(QuotationItem.line_no, QuotationItem.terms)
        .where(QuotationItem.quotation_id == contract.accepted_quotation_id)
        .order_by(QuotationItem.line_no)
    )).all()
    return [
        ContractInclusion(quotation_line_no=line_no, label=item["label"], quantity=item.get("quantity"), task_key=item.get("task_key"))
        for line_no, terms in rows
        if isinstance(terms, dict)
        for item in terms.get("inclusions") or []
        if isinstance(item, dict) and item.get("label")
    ]


def format_contract_response(
    contract: Contract,
    client: Client,
    terms: List[ContractPaymentTerm],
    fulfilment: Optional[List[str]] = None,
) -> ContractResponse:
    payment_terms = [
        PaymentTermResponse(
            seq=pt.seq,
            trigger_type=pt.trigger_type,
            milestone_code=pt.milestone_code,
            percent=float(pt.percent) if pt.percent is not None else None,
            amount=Money(amount=float(pt.amount), currency=contract.currency) if pt.amount is not None else None,
            due_offset_days=pt.due_offset_days or 15,
            billing_period=pt.billing_period,
            bill_timing=pt.bill_timing,
            prorate=pt.prorate,
            quotation_line_no=pt.quotation_line_no,
            fee_type=pt.fee_type or "fixed",
            fee_percent=float(pt.fee_percent) if pt.fee_percent is not None else None,
            minimum_fee=Money(amount=float(pt.minimum_fee), currency=contract.currency) if pt.minimum_fee is not None else None,
            start_date=pt.start_date,
            end_date=pt.end_date,
        )
        for pt in terms
    ]

    return ContractResponse(
        id=contract.id,
        contract_no=contract.contract_no,
        contract_type=contract.contract_type,
        client=ClientRef(id=client.id, name=client.name),
        deal_id=contract.deal_id,
        accepted_quotation_id=contract.accepted_quotation_id,
        opportunity_id=contract.opportunity_id,
        status=contract.status if contract.status in CONTRACT_STATUSES else "active",
        start_date=contract.start_date,
        end_date=contract.end_date,
        total_value=Money(amount=float(contract.total_value), currency=contract.currency),
        payment_terms=payment_terms,
        signed_at=contract.signed_at,
        signed_document_id=contract.signed_document_id,
        version=contract.version,
        notice_given_on=contract.notice_given_on,
        end_reason=contract.end_reason,
        customer_po_number=contract.customer_po_number,
        customer_po_date=contract.customer_po_date,
        fulfilment=fulfilment or [],
    )


async def _fulfilment_by_contract(session: AsyncSession, contract_ids: List[uuid.UUID]) -> dict[uuid.UUID, List[str]]:
    """How each contract's offerings are delivered, projects first, without "none"."""
    rows = await session.execute(
        select(ContractTerm.contract_id, Offering.fulfilment)
        .join(Offering, Offering.id == ContractTerm.offering_id)
        .where(ContractTerm.contract_id.in_(contract_ids))
    )
    kinds: dict[uuid.UUID, set[str]] = {}
    for contract_id, kind in rows.all():
        kinds.setdefault(contract_id, set()).add(kind)
    return {cid: [k for k in ("project", "service") if k in found] for cid, found in kinds.items()}


async def _fulfilment(session: AsyncSession, contract_id: uuid.UUID) -> List[str]:
    return (await _fulfilment_by_contract(session, [contract_id])).get(contract_id, [])


def _recurring_term_for(item: QuotationItem, seq: int, currency: str) -> PaymentTermInput:
    """A recurring quotation line's fee term, from the terms the line copied from its offering (O3)."""
    terms = item.terms or {}
    fee_type = terms.get("fee_type") or "fixed"
    minimum = terms.get("minimum_fee") if fee_type == "percent_of_spend" else None
    return PaymentTermInput(
        seq=seq, trigger_type="recurring", amount=Money(amount=float(item.net_price), currency=currency),
        billing_period=terms.get("billing_period") or "month", bill_timing=terms.get("bill_timing") or "advance",
        prorate=terms.get("prorate_first_period", True), quotation_line_no=item.line_no,
        fee_type=fee_type,
        fee_percent=terms.get("fee_percent") if fee_type == "percent_of_spend" else None,
        minimum_fee=Money(amount=float(minimum), currency=currency) if minimum is not None else None,
    )


async def _quoted_items(session: AsyncSession, quotation_id: Optional[uuid.UUID]) -> List[QuotationItem]:
    if quotation_id is None:
        return []
    return list((await session.execute(
        select(QuotationItem).where(QuotationItem.quotation_id == quotation_id).order_by(QuotationItem.line_no)
    )).scalars().all())


def check_payment_terms(quoted_items: List[QuotationItem], payment_terms: List[PaymentTermInput]) -> None:
    """One-time terms only for a quotation with one-time lines, and then needed; percentages total 100."""
    has_one_time = any(not item.terms for item in quoted_items) or not quoted_items
    one_time_terms = [pt for pt in payment_terms if pt.trigger_type != "recurring"]
    if one_time_terms and not has_one_time:
        raise OneTimeTermsNotNeededError()
    if has_one_time and not payment_terms:
        raise PaymentTermsTotalError(0)
    percent_terms = [pt.percent for pt in payment_terms if pt.percent is not None]
    if percent_terms:
        total_pct = sum(percent_terms)
        if abs(total_pct - 100.0) > 0.01:
            raise PaymentTermsTotalError(total_pct)


def _with_recurring_terms(
    payment_terms: List[PaymentTermInput], quoted_items: List[QuotationItem], currency: str
) -> List[PaymentTermInput]:
    """Each recurring quotation line gets its own fee term unless recurring terms were given."""
    terms_in = list(payment_terms)
    if any(pt.trigger_type == "recurring" for pt in terms_in):
        return terms_in
    recurring_items = [item for item in quoted_items if item.terms]
    return terms_in + [
        _recurring_term_for(item, len(terms_in) + index, currency) for index, item in enumerate(recurring_items, start=1)
    ]


def _payment_term_rows(contract_id: uuid.UUID, terms_in: List[PaymentTermInput]) -> List[ContractPaymentTerm]:
    return [
        ContractPaymentTerm(
            contract_id=contract_id,
            seq=pt.seq,
            trigger_type=pt.trigger_type,
            milestone_code=pt.milestone_code,
            percent=pt.percent,
            amount=pt.amount.amount if pt.amount else None,
            due_offset_days=pt.due_offset_days,
            billing_period=pt.billing_period,
            bill_timing=pt.bill_timing,
            prorate=pt.prorate,
            quotation_line_no=pt.quotation_line_no,
            fee_type=pt.fee_type,
            fee_percent=pt.fee_percent,
            minimum_fee=pt.minimum_fee.amount if pt.minimum_fee else None,
        )
        for pt in terms_in
    ]


def _number(value) -> Optional[float]:
    return float(value) if value is not None else None


def _row_key(term: ContractPaymentTerm) -> tuple:
    return (
        term.seq, term.trigger_type, term.milestone_code, _number(term.percent), _number(term.amount),
        term.due_offset_days, term.billing_period, term.bill_timing, term.prorate, term.quotation_line_no,
        term.fee_type or "fixed", _number(term.fee_percent), _number(term.minimum_fee), term.start_date, term.end_date,
    )


def _terms_label(terms: List[ContractPaymentTerm]) -> str:
    """The terms in a line of history: "50% advance, 50% milestone DESIGN, 30000 recurring per month"."""
    parts = []
    for term in sorted(terms, key=lambda item: item.seq):
        share = f"{float(term.percent):g}%" if term.percent is not None else (
            f"{float(term.amount):g}" if term.amount is not None else (term.fee_type or "")
        )
        part = " ".join(bit for bit in (share, term.trigger_type.replace("_", " "), term.milestone_code) if bit)
        parts.append(part + (f" per {term.billing_period}" if term.billing_period else ""))
    return ", ".join(parts) or "none"


def _day(value: Optional[date]) -> str:
    return value.isoformat() if value else "none"


async def _ensure_not_billed(session: AsyncSession, contract: Contract) -> None:
    """Nothing of the contract is invoiced: no invoice made against it (a cancelled one or a proforma
    doesn't count) and no schedule line invoiced."""
    invoice_id = await billed_invoice_id(contract.organization_id, contract.id, BILLING_DOCUMENTS)
    if invoice_id is None:
        billed_line = (await session.execute(
            select(BillingScheduleLine.invoice_id)
            .join(BillingSchedule, BillingSchedule.id == BillingScheduleLine.schedule_id)
            .where(BillingSchedule.context_id == contract.id, BillingScheduleLine.status == "invoiced")
            .limit(1)
        )).first()
        if billed_line is None:
            return
        invoice_id = billed_line[0]
    raise ContractAlreadyBilledError(invoice_id)


async def _schedule_of(session: AsyncSession, contract: Contract) -> Optional[BillingSchedule]:
    return await session.scalar(select(BillingSchedule).where(BillingSchedule.context_id == contract.id))


async def _schedule_lines(session: AsyncSession, schedule: BillingSchedule) -> List[BillingScheduleLine]:
    return list((await session.execute(
        select(BillingScheduleLine).where(BillingScheduleLine.schedule_id == schedule.id)
    )).scalars().all())


async def _next_contract_no(session: AsyncSession, org_id: uuid.UUID) -> str:
    current_year = datetime.now(timezone.utc).year
    count_res = await session.execute(
        select(func.count(Contract.id)).where(Contract.organization_id == org_id)
    )
    c_count = (count_res.scalar_one() or 0) + 1
    while True:
        candidate = f"CT-{current_year}-{c_count:04d}"
        exists = (
            await session.execute(
                select(Contract.id).where(Contract.organization_id == org_id, Contract.contract_no == candidate).limit(1)
            )
        ).first()
        if exists is None:
            return candidate
        c_count += 1


async def _activate_single_contract(
    session: AsyncSession,
    contract: Contract,
    actor_user_id: Optional[uuid.UUID],
) -> None:
    contract.status = "active"
    contract.version += 1
    queue_linked_task_close(
        session,
        contract.organization_id,
        aggregate_type="contract",
        aggregate_id=contract.id,
        link_key=f"revenue.contract:{contract.id}:sign",
        outcome="signed",
        actor_user_id=actor_user_id,
    )
    await session.flush()
    # Staged billing: the contract's money is invoiced line by line from its schedule.
    await build_schedule(session, contract)
    await queue_contract_terms(session, contract)
    await log_on_timeline(session, contract, actor_user_id, f"Contract {contract.contract_no} activated.", "activated")


async def _cancel_single_contract(
    session: AsyncSession,
    contract: Contract,
    reason: str,
    actor_user_id: Optional[uuid.UUID],
) -> None:
    was_awaiting_signature = contract.status in SIGNABLE_STATUSES
    contract.status = "cancelled"
    contract.end_reason = reason
    contract.version += 1
    await queue_contract_terms(session, contract)
    schedule = await _schedule_of(session, contract)
    if schedule is not None:
        schedule.status = "cancelled"
        for line in await _schedule_lines(session, schedule):
            if line.status in NOT_BILLED_LINES:
                line.status = "cancelled"
                line.version += 1
    if was_awaiting_signature:
        queue_linked_task_close(
            session,
            contract.organization_id,
            aggregate_type="contract",
            aggregate_id=contract.id,
            link_key=f"revenue.contract:{contract.id}:sign",
            outcome="cancelled",
            actor_user_id=actor_user_id,
        )
    await session.flush()
    await log_on_timeline(
        session, contract, actor_user_id, f"Contract {contract.contract_no} cancelled: {reason}", "cancelled",
    )


class ContractService:
    @staticmethod
    async def create_contract(
        session: AsyncSession,
        org_id: uuid.UUID,
        payload: ContractCreate,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ContractResponse:
        quote = await get_quote_in_org(session, org_id, payload.quotation_id)

        if quote.status != "accepted":
            raise QuotationNotAcceptedError(quote.status)

        existing = await session.scalar(
            select(Contract).where(
                Contract.organization_id == org_id,
                Contract.accepted_quotation_id == quote.id,
                Contract.status != "cancelled",
            ).limit(1)
        )
        if existing is not None:
            raise QuotationHasContractError(existing.id, existing.contract_no)

        quoted_items = await _quoted_items(session, quote.id)
        from services import amc_renewals

        renewal_amc = await amc_renewals.find_pending_renewal_amc(session, org_id, quote.opportunity_id)
        if renewal_amc is not None:
            # An AMC renewal bills on the plan's own fee term, not the quotation line's or the request's terms.
            if len(quoted_items) != 1:
                raise AmcChoiceInvalidError("A renewal quotation must hold only the AMC renewal line.")
            renewal_line = quoted_items[0]
            validated_amcs = None
        else:
            check_payment_terms(quoted_items, payload.payment_terms)
            validated_amcs = await amc_service.validate_onboarding_choices(session, org_id, quoted_items, payload.amcs)

        client = await session.get(Client, quote.client_id)
        contract_no = await _next_contract_no(session, org_id)

        contract = Contract(
            organization_id=org_id,
            client_id=client.id,
            accepted_quotation_id=quote.id,
            opportunity_id=quote.opportunity_id,
            contract_no=contract_no,
            contract_type="amc" if renewal_amc is not None else payload.contract_type,
            status="pending_signature",
            sla_tier=payload.sla_tier,
            customer_po_number=payload.customer_po_number,
            customer_po_date=payload.customer_po_date,
            start_date=payload.start_date,
            end_date=payload.end_date,
            total_value=quote.grand_total,
            currency=quote.currency,
            version=1,
        )
        session.add(contract)
        await session.flush()

        persisted_terms = (
            []
            if renewal_amc is not None
            else _payment_term_rows(
                contract.id, _with_recurring_terms(payload.payment_terms, quoted_items, quote.currency)
            )
        )
        session.add_all(persisted_terms)

        # Copy line items from quote
        for qi in quoted_items:
            c_term = ContractTerm(
                contract_id=contract.id,
                offering_id=qi.offering_id,
                description=qi.description,
                quantity=qi.quantity,
                unit_price=qi.unit_price,
                billing_model=qi.billing_model,
                billing_frequency=(qi.terms or {}).get("billing_period"),
            )
            session.add(c_term)

        await session.flush()
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="quotation",
            aggregate_id=quote.id,
            link_key=f"revenue.quotation:{quote.id}:prepare_contract",
            outcome="contract_created",
            actor_user_id=actor_user_id,
        )
        await log_on_timeline(
            session, contract, actor_user_id,
            f"Contract {contract.contract_no} created from quotation {quote.quote_no} rev {quote.revision_no}.", "created",
        )
        if renewal_amc is not None:
            await amc_renewals.renew_amc(
                session,
                org_id,
                renewal_amc.id,
                AmcRenewRequest(
                    start_date=contract.start_date,
                    price=Money(amount=float(renewal_line.net_price), currency=quote.currency),
                ),
                actor_user_id=actor_user_id,
                existing_contract=contract,
                quotation_line_no=renewal_line.line_no,
            )
            await session.flush()
            persisted_terms = list(
                (
                    await session.execute(
                        select(ContractPaymentTerm)
                        .where(ContractPaymentTerm.contract_id == contract.id)
                        .order_by(ContractPaymentTerm.seq)
                    )
                ).scalars().all()
            )
        else:
            await amc_service.create_from_onboarding(
                session,
                org_id,
                contract,
                quote,
                quoted_items,
                payload.amcs,
                actor_user_id,
                validated=validated_amcs,
                next_contract_no_fn=_next_contract_no,
                log_fn=log_on_timeline,
            )
        response = format_contract_response(contract, client, persisted_terms, await _fulfilment(session, contract.id))
        response.amcs, response.amc_of = await amc_service.contract_amc_context(session, contract)
        return response

    @staticmethod
    async def list_contracts(
        session: AsyncSession,
        org_id: uuid.UUID,
        client_id: Optional[uuid.UUID] = None,
        opportunity_id: Optional[uuid.UUID] = None,
        status: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        q: Optional[str] = None,
    ) -> PageResponse[ContractResponse]:
        query = (
            select(Contract, Client)
            .join(Client, Client.id == Contract.client_id)
            .where(Contract.organization_id == org_id)
        )
        term = search_term(q)
        if term:
            query = query.where(or_(
                contains(term, Contract.contract_no), customer_matches(term),
                Contract.opportunity_id.in_(opportunity_ids_matching(term)),
            ))
        if client_id:
            query = query.where(Contract.client_id == client_id)
        if opportunity_id:
            query = query.where(Contract.opportunity_id == opportunity_id)
        if status:
            query = query.where(Contract.status == status)
        total = None
        if page is not None:
            total = await count_rows(session, query)
            query = query.offset(page_offset(page, limit))
        elif cursor:
            last_id = decode_cursor(cursor).get("last_id")
            if last_id:
                query = query.where(Contract.id > uuid.UUID(last_id))

        rows = list((await session.execute(query.order_by(Contract.id.asc()).limit(limit + 1))).all())
        has_more = len(rows) > limit
        rows = rows[:limit]

        terms_by_contract: dict[uuid.UUID, list[ContractPaymentTerm]] = {contract.id: [] for contract, _ in rows}
        if rows:
            terms = await session.execute(
                select(ContractPaymentTerm)
                .where(ContractPaymentTerm.contract_id.in_(terms_by_contract))
                .order_by(ContractPaymentTerm.seq.asc())
            )
            for term in terms.scalars().all():
                terms_by_contract[term.contract_id].append(term)
        fulfilment = await _fulfilment_by_contract(session, list(terms_by_contract)) if rows else {}

        next_cursor = encode_cursor({"last_id": str(rows[-1][0].id)}) if has_more and rows else None
        return PageResponse(
            data=[
                format_contract_response(contract, client, terms_by_contract[contract.id], fulfilment.get(contract.id))
                for contract, client in rows
            ],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    @staticmethod
    async def get_contract(
        session: AsyncSession,
        contract_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> ContractResponse:
        c_res = await session.execute(
            select(Contract).where(Contract.id == contract_id, Contract.organization_id == org_id)
        )
        contract = c_res.scalars().first()
        if not contract:
            raise ContractNotFoundError(str(contract_id))

        client = await session.get(Client, contract.client_id)
        pt_res = await session.execute(
            select(ContractPaymentTerm)
            .where(ContractPaymentTerm.contract_id == contract_id)
            .order_by(ContractPaymentTerm.seq.asc())
        )
        payment_terms = list(pt_res.scalars().all())

        response = format_contract_response(contract, client, payment_terms, await _fulfilment(session, contract.id))
        response.inclusions = await _inclusions(session, contract)
        response.amcs, response.amc_of = await amc_service.contract_amc_context(session, contract)
        return response

    @staticmethod
    async def add_amc(
        session: AsyncSession,
        org_id: uuid.UUID,
        contract_id: uuid.UUID,
        payload: AmcAddRequest,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> AmcResponse:
        sale_contract = await get_contract_in_org(session, org_id, contract_id)
        return await amc_service.add_amc_to_contract(
            session,
            org_id,
            sale_contract,
            payload,
            actor_user_id,
            next_contract_no_fn=_next_contract_no,
            log_fn=log_on_timeline,
        )

    @staticmethod
    async def activate_contract(
        session: AsyncSession,
        contract_id: uuid.UUID,
        org_id: uuid.UUID,
        if_match: Optional[str] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ContractResponse:
        contract = await get_contract_in_org(session, org_id, contract_id)

        if if_match is None:
            raise PreconditionRequiredError()
        expected_version = int(if_match.strip('"').replace("W/", ""))
        if contract.version != expected_version:
            raise VersionConflictError(contract.version)

        if contract.status not in SIGNABLE_STATUSES:
            raise InvalidStateTransitionError(contract.status, "activate")
        if contract.signed_document_id is None:
            raise SignedCopyRequiredError()

        await _activate_single_contract(session, contract, actor_user_id)
        await amc_service.on_contract_activated(session, contract, actor_user_id, _activate_single_contract)

        return await ContractService.get_contract(session, contract_id, org_id)

    @staticmethod
    async def correct_contract(
        session: AsyncSession,
        org_id: uuid.UUID,
        contract_id: uuid.UUID,
        payload: ContractUpdate,
        if_match: Optional[str],
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ContractResponse:
        """
        Fix the dates, payment terms or SLA tier of a contract before anything of it is invoiced.
        A running contract's planned payments are made again from the corrected dates and terms;
        refused while a payment is ready to bill. The customer's PO fields alone may change after
        invoicing too. A save that changes nothing changes nothing.
        """
        contract = await get_contract_in_org(session, org_id, contract_id)
        check_version(if_match, contract.version)
        if contract.contract_type == "amc":
            raise AmcContractManagedOnAmcError()
        if contract.status not in CORRECTABLE_STATUSES:
            raise InvalidStateTransitionError(contract.status, "correct")
        fields = payload.model_fields_set
        # The customer's PO changes no payment, so it may still be set once invoices exist.
        if fields - CUSTOMER_PO_FIELDS:
            await _ensure_not_billed(session, contract)

        start_date = payload.start_date if "start_date" in fields else contract.start_date
        end_date = payload.end_date if "end_date" in fields else contract.end_date
        sla_tier = payload.sla_tier if "sla_tier" in fields else contract.sla_tier
        if end_date is not None and end_date < start_date:
            raise ContractDatesInvalidError()

        changes: List[str] = []
        if start_date != contract.start_date:
            changes.append(f"start date {_day(contract.start_date)} → {_day(start_date)}")
        if end_date != contract.end_date:
            changes.append(f"end date {_day(contract.end_date)} → {_day(end_date)}")
        dates_changed = bool(changes)

        old_terms = list((await session.execute(
            select(ContractPaymentTerm).where(ContractPaymentTerm.contract_id == contract.id)
        )).scalars().all())
        new_terms: Optional[List[ContractPaymentTerm]] = None
        if payload.payment_terms is not None:
            quoted_items = await _quoted_items(session, contract.accepted_quotation_id)
            check_payment_terms(quoted_items, payload.payment_terms)
            candidate = _payment_term_rows(
                contract.id, _with_recurring_terms(payload.payment_terms, quoted_items, contract.currency)
            )
            if sorted(map(_row_key, candidate), key=repr) != sorted(map(_row_key, old_terms), key=repr):
                new_terms = candidate
                changes.append(f"payment terms {_terms_label(old_terms)} → {_terms_label(new_terms)}")
        if sla_tier != contract.sla_tier:
            changes.append(f"SLA tier {contract.sla_tier or 'none'} → {sla_tier or 'none'}")
        po_number = payload.customer_po_number if "customer_po_number" in fields else contract.customer_po_number
        po_date = payload.customer_po_date if "customer_po_date" in fields else contract.customer_po_date
        if po_number != contract.customer_po_number:
            changes.append(f"PO number {contract.customer_po_number or 'none'} → {po_number or 'none'}")
        if po_date != contract.customer_po_date:
            changes.append(f"PO date {_day(contract.customer_po_date)} → {_day(po_date)}")
        if not changes:
            return await ContractService.get_contract(session, contract_id, org_id)

        schedule = await _schedule_of(session, contract) if dates_changed or new_terms is not None else None
        skipped = set()
        if schedule is not None:
            ready = [line.id for line in await _schedule_lines(session, schedule) if line.status == "ready"]
            if ready:
                raise ContractPaymentReadyError(ready)
            skipped = await skipped_periods(session, schedule)

        contract.start_date, contract.end_date, contract.sla_tier = start_date, end_date, sla_tier
        contract.customer_po_number, contract.customer_po_date = po_number, po_date
        if new_terms is not None:
            old_recurring_ids = [t.id for t in old_terms if t.trigger_type == "recurring"]
            await session.execute(delete(ContractPaymentTerm).where(ContractPaymentTerm.contract_id == contract.id))
            session.add_all(new_terms)
            for old_id in old_recurring_ids:
                queue_contract_term_delete(session, contract.organization_id, old_id)
        contract.version += 1
        await session.flush()
        await queue_contract_terms(session, contract)
        if schedule is not None:
            await replan_schedule(session, schedule, contract, skipped)
        await log_on_timeline(
            session, contract, actor_user_id,
            f"Contract {contract.contract_no} corrected: " + "; ".join(changes) + ".", "corrected",
        )
        return await ContractService.get_contract(session, contract_id, org_id)

    @staticmethod
    async def cancel_contract(
        session: AsyncSession,
        org_id: uuid.UUID,
        contract_id: uuid.UUID,
        payload: ContractCancel,
        if_match: Optional[str],
        delivery: DeliveryClient,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ContractResponse:
        """
        Undo a contract made by mistake: nothing of it invoiced and no project linked to it. Its
        payments not yet billed are cancelled, and its quotation can be made into a contract again.
        """
        contract = await get_contract_in_org(session, org_id, contract_id)
        check_version(if_match, contract.version)
        if contract.status not in CORRECTABLE_STATUSES:
            raise InvalidStateTransitionError(contract.status, "cancel")
        await _ensure_not_billed(session, contract)
        try:
            project_ids = await delivery.contract_project_ids(org_id, contract.id)
        except DeliveryServiceUnavailableError as exc:
            # Never cancel unchecked: a project working on the contract would lose its billing.
            raise DeliveryServiceUnavailableError(
                "Projects could not be checked right now, so the contract wasn't cancelled. Try again shortly."
            ) from exc
        if project_ids:
            raise ContractHasProjectError(project_ids[0])

        await _cancel_single_contract(session, contract, payload.reason, actor_user_id)
        await amc_service.on_contract_cancelled(
            session, contract, payload.reason, actor_user_id, _cancel_single_contract
        )
        return await ContractService.get_contract(session, contract_id, org_id)

    @staticmethod
    async def set_signed_document(
        session: AsyncSession,
        contract_id: uuid.UUID,
        org_id: uuid.UUID,
        document_id: uuid.UUID,
        if_match: Optional[str],
        documents: DocumentsClient,
        authorization: str,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ContractResponse:
        """
        Record which uploaded document is the signed copy. The file itself lives in the
        documents service and must already be attached to this contract there.
        """
        contract = await get_contract_in_org(session, org_id, contract_id)

        if if_match is None:
            raise PreconditionRequiredError()
        if contract.version != int(if_match.strip('"').replace("W/", "")):
            raise VersionConflictError(contract.version)
        if contract.status not in SIGNABLE_STATUSES:
            raise InvalidStateTransitionError(contract.status, "attach signed copy")

        document = await documents.find_document(authorization, org_id, document_id)
        linked_here = document is not None and any(
            link["subject"]["type"] == "revenue.contract" and link["subject"]["id"] == str(contract_id)
            for link in document.get("links", [])
        )
        if not linked_here:
            raise DocumentNotLinkedError()

        contract.signed_document_id = document_id
        contract.signed_at = datetime.now(timezone.utc)
        contract.version += 1
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="contract",
            aggregate_id=contract.id,
            link_key=f"revenue.contract:{contract.id}:sign",
            outcome="signed",
            actor_user_id=actor_user_id,
        )
        await session.flush()
        file_name = (document.get("current_version") or {}).get("file_name")
        await log_on_timeline(
            session, contract, actor_user_id,
            f"Signed copy of contract {contract.contract_no} attached" + (f": {file_name}." if file_name else "."),
            "signed_copy",
        )

        return await ContractService.get_contract(session, contract_id, org_id)
