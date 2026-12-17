import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientNotFoundError,
    InvalidStateTransitionError,
    OpportunityNotFoundError,
    PreconditionRequiredError,
    VersionConflictError,
)
from models.client import Client
from models.deal import Deal
from models.opportunity import Opportunity
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.opportunity import (
    ClientRef,
    OpportunityCreate,
    OpportunityDetailResponse,
    OpportunityLost,
    OpportunityUpdate,
    UserRef,
)
from services.list_search import contains, customer_matches, search_term
from services.outbox_tasks import queue_linked_task, queue_linked_task_close
from services.pagination import count_rows, page_offset


def format_opportunity_detail(opp: Opportunity, client_name: str) -> OpportunityDetailResponse:
    code = opp.name if opp.name.startswith("OP-") else f"OP-{str(opp.id)[:8].upper()}"
    exp_val = float(opp.expected_value) if opp.expected_value is not None else 0.0
    probability = opp.probability if opp.probability is not None else 50

    return OpportunityDetailResponse(
        id=opp.id,
        code=code,
        deal_id=opp.deal_id or opp.id,
        lead_id=opp.lead_id,
        client=ClientRef(id=opp.client_id, name=client_name),
        name=opp.name,
        stage=opp.status if opp.status in ("qualification", "proposal", "negotiation", "won", "lost") else "proposal",
        probability=probability,
        expected_value=Money(amount=exp_val, currency=opp.currency or "INR"),
        expected_close_date=opp.expected_close_date,
        owner=UserRef(id=opp.owner_user_id, name="Assigned Owner"),
        lost_reason=opp.loss_reason,
        version=opp.version,
    )


class OpportunityService:
    @staticmethod
    async def create_opportunity(
        session: AsyncSession,
        org_id: uuid.UUID,
        payload: OpportunityCreate,
        actor_user_id: uuid.UUID,
    ) -> OpportunityDetailResponse:
        """New business with an existing customer or prospect, without a lead; it starts at qualification."""
        client = (
            await session.execute(select(Client).where(Client.id == payload.client_id, Client.organization_id == org_id))
        ).scalars().first()
        if not client:
            raise ClientNotFoundError(str(payload.client_id))
        if client.status == "inactive":
            raise InvalidStateTransitionError(client.status, "add_opportunity")

        owner = payload.owner_user_id or actor_user_id
        deal = Deal(organization_id=org_id, name=payload.name, status="open", owner_user_id=owner)
        session.add(deal)
        await session.flush()
        opp = Opportunity(
            organization_id=org_id,
            client_id=client.id,
            deal_id=deal.id,
            name=payload.name,
            status="qualification",
            probability=50,
            expected_value=payload.expected_value.amount,
            currency=payload.expected_value.currency,
            expected_close_date=payload.expected_close_date,
            owner_user_id=owner,
            version=1,
            updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        session.add(opp)
        await session.flush()
        return format_opportunity_detail(opp, client.name)

    @staticmethod
    async def list_opportunities(
        session: AsyncSession,
        org_id: uuid.UUID,
        stage: Optional[str] = None,
        client_id: Optional[uuid.UUID] = None,
        owner_user_id: Optional[uuid.UUID] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        q: Optional[str] = None,
        expected_close_from: Optional[date] = None,
        expected_close_to: Optional[date] = None,
    ) -> PageResponse[OpportunityDetailResponse]:
        query = (
            select(Opportunity, Client.name.label("client_name"))
            .join(Client, Client.id == Opportunity.client_id)
            .where(Opportunity.organization_id == org_id)
        )

        if stage:
            query = query.where(Opportunity.status == stage)
        if client_id:
            query = query.where(Opportunity.client_id == client_id)
        if owner_user_id:
            query = query.where(Opportunity.owner_user_id == owner_user_id)
        term = search_term(q)
        if term:
            query = query.where(or_(contains(term, Opportunity.name), customer_matches(term)))
        if expected_close_from:
            query = query.where(Opportunity.expected_close_date >= expected_close_from)
        if expected_close_to:
            query = query.where(Opportunity.expected_close_date <= expected_close_to)

        total = None
        if page is not None:
            total = await count_rows(session, query)
            query = query.offset(page_offset(page, limit))
        elif cursor:
            c_data = decode_cursor(cursor)
            if "last_id" in c_data:
                query = query.where(Opportunity.id > uuid.UUID(c_data["last_id"]))

        query = query.order_by(Opportunity.id.asc()).limit(limit + 1)
        result = await session.execute(query)
        rows = list(result.all())

        has_more = len(rows) > limit
        data_rows = rows[:limit]

        next_cursor = None
        if has_more and data_rows:
            next_cursor = encode_cursor({"last_id": str(data_rows[-1][0].id)})

        return PageResponse(
            data=[format_opportunity_detail(opp, client_name) for opp, client_name in data_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    @staticmethod
    async def get_opportunity(
        session: AsyncSession,
        opportunity_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> OpportunityDetailResponse:
        query = (
            select(Opportunity, Client.name.label("client_name"))
            .join(Client, Client.id == Opportunity.client_id)
            .where(Opportunity.id == opportunity_id, Opportunity.organization_id == org_id)
        )
        res = await session.execute(query)
        row = res.first()
        if not row:
            raise OpportunityNotFoundError(str(opportunity_id))

        opp, client_name = row
        return format_opportunity_detail(opp, client_name)

    @staticmethod
    async def update_opportunity(
        session: AsyncSession,
        opportunity_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: OpportunityUpdate,
        if_match: Optional[str] = None,
    ) -> OpportunityDetailResponse:
        query = (
            select(Opportunity, Client.name.label("client_name"))
            .join(Client, Client.id == Opportunity.client_id)
            .where(Opportunity.id == opportunity_id, Opportunity.organization_id == org_id)
        )
        res = await session.execute(query)
        row = res.first()
        if not row:
            raise OpportunityNotFoundError(str(opportunity_id))

        opp, client_name = row

        if if_match is None:
            raise PreconditionRequiredError()
        expected_version = int(if_match.strip('"').replace("W/", ""))
        if opp.version != expected_version:
            raise VersionConflictError(opp.version)

        if opp.status in ("won", "lost"):
            raise InvalidStateTransitionError(opp.status, "update")

        if payload.stage is not None:
            prev_stage = opp.status
            opp.status = payload.stage
            if payload.stage == "proposal" and prev_stage != "proposal":
                queue_linked_task(
                    session,
                    org_id,
                    aggregate_type="opportunity",
                    aggregate_id=opp.id,
                    link_key=f"revenue.opportunity:{opp.id}:proposal",
                    event_key="revenue.opportunity.proposal",
                    title=f"Prepare proposal for {client_name}",
                    subject_type="revenue.opportunity",
                    subject_id=opp.id,
                    task_type_code="task",
                    assignee_user_id=opp.owner_user_id,
                    assignee_rule={"type": "record_owner"},
                    due_in_days=2,
                )

        if payload.probability is not None:
            opp.probability = payload.probability

        if payload.expected_value is not None:
            opp.expected_value = payload.expected_value.amount
            opp.currency = payload.expected_value.currency

        if payload.expected_close_date is not None:
            opp.expected_close_date = payload.expected_close_date

        opp.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        opp.version += 1
        await session.flush()
        return format_opportunity_detail(opp, client_name)

    @staticmethod
    async def mark_opportunity_lost(
        session: AsyncSession,
        opportunity_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: OpportunityLost,
        if_match: Optional[str] = None,
    ) -> OpportunityDetailResponse:
        query = (
            select(Opportunity, Client.name.label("client_name"))
            .join(Client, Client.id == Opportunity.client_id)
            .where(Opportunity.id == opportunity_id, Opportunity.organization_id == org_id)
        )
        res = await session.execute(query)
        row = res.first()
        if not row:
            raise OpportunityNotFoundError(str(opportunity_id))

        opp, client_name = row

        if if_match is None:
            raise PreconditionRequiredError()
        expected_version = int(if_match.strip('"').replace("W/", ""))
        if opp.version != expected_version:
            raise VersionConflictError(opp.version)

        if opp.status in ("won", "lost"):
            raise InvalidStateTransitionError(opp.status, "mark_lost")

        opp.status = "lost"
        loss_details = [payload.reason]
        if payload.competitor:
            loss_details.append(f"Competitor: {payload.competitor}")
        if payload.note:
            loss_details.append(f"Note: {payload.note}")
        opp.loss_reason = " | ".join(loss_details)
        queue_linked_task_close(
            session,
            org_id,
            aggregate_type="opportunity",
            aggregate_id=opp.id,
            link_key=f"revenue.opportunity:{opp.id}:proposal",
            outcome="lost",
        )
        opp.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        opp.version += 1
        await session.flush()
        return format_opportunity_detail(opp, client_name)
