import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ContractNotFoundError,
    DocumentNotLinkedError,
    InvalidStateTransitionError,
    OneTimeTermsNotNeededError,
    PaymentTermsTotalError,
    PreconditionRequiredError,
    QuotationNotAcceptedError,
    SignedCopyRequiredError,
    VersionConflictError,
)
from models.activity import Activity
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.offering import Offering
from models.quotation import QuotationItem
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.contract import (
    ContractInclusion,
    PaymentTermInput,
    ContractCreate,
    ContractResponse,
    PaymentTermResponse,
)
from schemas.opportunity import ClientRef
from services.list_search import contains, customer_matches, opportunity_ids_matching, search_term
from services.billing_schedule_service import build_schedule
from services.documents_client import DocumentsClient
from services.outbox_tasks import queue_linked_task_close
from services.pagination import count_rows, page_offset
from services.quotation_service import get_quote_in_org

# Statuses in which the signed copy can still be (re)attached.
SIGNABLE_STATUSES = ("draft", "pending_signature")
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
        status=contract.status if contract.status in ("draft", "pending_signature", "active", "completed", "terminated", "expired") else "active",
        start_date=contract.start_date,
        end_date=contract.end_date,
        total_value=Money(amount=float(contract.total_value), currency=contract.currency),
        payment_terms=payment_terms,
        signed_at=contract.signed_at,
        signed_document_id=contract.signed_document_id,
        version=contract.version,
        notice_given_on=contract.notice_given_on,
        end_reason=contract.end_reason,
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

        quoted_items = list((await session.execute(
            select(QuotationItem).where(QuotationItem.quotation_id == quote.id).order_by(QuotationItem.line_no)
        )).scalars().all())
        recurring_items = [item for item in quoted_items if item.terms]
        has_one_time = any(not item.terms for item in quoted_items) or not quoted_items
        one_time_terms = [pt for pt in payload.payment_terms if pt.trigger_type != "recurring"]
        if one_time_terms and not has_one_time:
            raise OneTimeTermsNotNeededError()
        if has_one_time and not payload.payment_terms:
            raise PaymentTermsTotalError(0)

        # Validate payment term percentages total 100
        percent_terms = [pt.percent for pt in payload.payment_terms if pt.percent is not None]
        if percent_terms:
            total_pct = sum(percent_terms)
            if abs(total_pct - 100.0) > 0.01:
                raise PaymentTermsTotalError(total_pct)

        client = await session.get(Client, quote.client_id)

        current_year = datetime.now(timezone.utc).year
        count_res = await session.execute(
            select(func.count(Contract.id)).where(Contract.organization_id == org_id)
        )
        c_count = (count_res.scalar_one() or 0) + 1
        contract_no = f"CT-{current_year}-{c_count:04d}"

        contract = Contract(
            organization_id=org_id,
            client_id=client.id,
            accepted_quotation_id=quote.id,
            opportunity_id=quote.opportunity_id,
            contract_no=contract_no,
            contract_type=payload.contract_type,
            status="pending_signature",
            sla_tier=payload.sla_tier,
            start_date=payload.start_date,
            end_date=payload.end_date,
            total_value=quote.grand_total,
            currency=quote.currency,
            version=1,
        )
        session.add(contract)
        await session.flush()

        # Add payment terms; each recurring line gets its own unless recurring terms were given.
        terms_in = list(payload.payment_terms)
        if not any(pt.trigger_type == "recurring" for pt in terms_in):
            terms_in += [_recurring_term_for(item, len(terms_in) + index, quote.currency) for index, item in enumerate(recurring_items, start=1)]
        persisted_terms = []
        for pt in terms_in:
            c_pt = ContractPaymentTerm(
                contract_id=contract.id,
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
            session.add(c_pt)
            persisted_terms.append(c_pt)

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
        return format_contract_response(contract, client, persisted_terms, await _fulfilment(session, contract.id))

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
        return response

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

        contract.status = "active"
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
        # Staged billing: the contract's money is invoiced line by line from its schedule.
        await build_schedule(session, contract)
        await log_on_timeline(session, contract, actor_user_id, f"Contract {contract.contract_no} activated.", "activated")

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
