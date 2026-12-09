"""IT infrastructure inventory (domains, SSL, hosting, servers), expiry alerts, and IT help-desk tickets."""

from datetime import date, datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AssetNotFoundError,
    InfraResourceNotFoundError,
    InvalidStateTransitionError,
    ItTicketNotFoundError,
    VendorAccountNotFoundError,
)
from models.asset import Asset, AssetType, Vendor, VendorAccount
from models.infra import InfraResource, ItHelpdeskTicket
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.infra import (
    InfraExpiryAlertResponse,
    InfraResourceCreate,
    InfraResourceRenew,
    InfraResourceResponse,
    InfraResourceUpdate,
    InfraSummaryResponse,
    ItTicketAssign,
    ItTicketCreate,
    ItTicketResolve,
    ItTicketResponse,
    ItTicketUpdate,
)
from services.codes import next_number
from services.pagination import paginate


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _compute_status(expires_at: Optional[date], notice_days: int, current_status: str, today: date) -> str:
    if current_status == "decommissioned":
        return "decommissioned"
    if expires_at is None:
        return "active"
    if expires_at < today:
        return "expired"
    if (expires_at - today).days <= notice_days:
        return "expiring_soon"
    return "active"


def _to_resource_response(row: InfraResource, today: Optional[date] = None) -> InfraResourceResponse:
    ref_day = today or _today_utc()
    status_val = _compute_status(row.expires_at, row.renewal_notice_days, row.status, ref_day)
    days_left = (row.expires_at - ref_day).days if row.expires_at is not None else None
    return InfraResourceResponse(
        id=row.id,
        code=row.code,
        name=row.name,
        resource_type=row.resource_type,
        environment=row.environment,
        provider_name=row.provider_name,
        vendor_account_id=row.vendor_account_id,
        asset_id=row.asset_id,
        hostname_or_domain=row.hostname_or_domain,
        ip_address=row.ip_address,
        region=row.region,
        registrar_or_issuer=row.registrar_or_issuer,
        owner_user_id=row.owner_user_id,
        owner_unit_id=row.owner_unit_id,
        expires_at=row.expires_at,
        auto_renew=row.auto_renew,
        renewal_notice_days=row.renewal_notice_days,
        status=status_val,
        days_until_expiry=days_left,
        notes=row.notes,
        metadata_json=row.metadata_json or {},
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _validate_links(
    session: AsyncSession,
    org_id: uuid.UUID,
    vendor_account_id: Optional[uuid.UUID] = None,
    asset_id: Optional[uuid.UUID] = None,
    infra_resource_id: Optional[uuid.UUID] = None,
) -> None:
    if vendor_account_id is not None:
        va = (
            await session.execute(
                select(VendorAccount.id)
                .join(Vendor, VendorAccount.vendor_id == Vendor.id)
                .where(
                    VendorAccount.id == vendor_account_id,
                    Vendor.organization_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if va is None:
            raise VendorAccountNotFoundError(str(vendor_account_id))
    if asset_id is not None:
        asset = (
            await session.execute(
                select(Asset.id).where(Asset.id == asset_id, Asset.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if asset is None:
            raise AssetNotFoundError(str(asset_id))
    if infra_resource_id is not None:
        infra = (
            await session.execute(
                select(InfraResource.id).where(
                    InfraResource.id == infra_resource_id,
                    InfraResource.organization_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if infra is None:
            raise InfraResourceNotFoundError(str(infra_resource_id))


async def _get_resource(session: AsyncSession, org_id: uuid.UUID, resource_id: uuid.UUID) -> InfraResource:
    row = (
        await session.execute(
            select(InfraResource).where(
                InfraResource.id == resource_id,
                InfraResource.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise InfraResourceNotFoundError(str(resource_id))
    return row


async def _get_ticket(session: AsyncSession, org_id: uuid.UUID, ticket_id: uuid.UUID) -> ItHelpdeskTicket:
    row = (
        await session.execute(
            select(ItHelpdeskTicket).where(
                ItHelpdeskTicket.id == ticket_id,
                ItHelpdeskTicket.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ItTicketNotFoundError(str(ticket_id))
    return row


# --- Infra Resources ---------------------------------------------------------


async def list_resources(
    session: AsyncSession,
    org_id: uuid.UUID,
    resource_type: Optional[str] = None,
    status_filter: Optional[str] = None,
    environment: Optional[str] = None,
    expiring_within_days: Optional[int] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[InfraResourceResponse]:
    today = _today_utc()
    query = select(InfraResource).where(InfraResource.organization_id == org_id)
    if resource_type:
        query = query.where(InfraResource.resource_type == resource_type)
    if environment:
        query = query.where(InfraResource.environment == environment)
    if q:
        pattern = f"%{q.strip()}%"
        query = query.where(
            InfraResource.name.ilike(pattern)
            | InfraResource.code.ilike(pattern)
            | InfraResource.hostname_or_domain.ilike(pattern)
        )
    if expiring_within_days is not None:
        cutoff = today + timedelta(days=expiring_within_days)
        query = query.where(
            InfraResource.expires_at.is_not(None),
            InfraResource.expires_at <= cutoff,
            InfraResource.status != "decommissioned",
        )
    if status_filter:
        if status_filter == "decommissioned":
            query = query.where(InfraResource.status == "decommissioned")
        elif status_filter == "expired":
            query = query.where(
                InfraResource.status != "decommissioned",
                InfraResource.expires_at.is_not(None),
                InfraResource.expires_at < today,
            )
        elif status_filter == "active":
            query = query.where(InfraResource.status != "decommissioned")
        else:
            # Filter expiring_soon cleanly using row evaluation below when exact notice_days varies
            pass

    if status_filter in {"expiring_soon", "active"}:
        all_rows = (
            await session.execute(query.order_by(InfraResource.created_at.desc(), InfraResource.id.desc()))
        ).scalars().all()
        filtered = [
            r for r in all_rows
            if _compute_status(r.expires_at, r.renewal_notice_days, r.status, today) == status_filter
        ]
        # Keyset cursor slice over computed expiry status
        if cursor:
            decoded = decode_cursor(cursor)
            last_id = decoded.get("id")
            if last_id:
                for idx, item in enumerate(filtered):
                    if str(item.id) == last_id:
                        filtered = filtered[idx + 1 :]
                        break
        page_rows = filtered[:limit]
        has_more = len(filtered) > limit
        next_cursor = (
            encode_cursor({"id": str(page_rows[-1].id)}) if has_more and page_rows else None
        )
        return PageResponse(
            data=[_to_resource_response(r, today) for r in page_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    rows, page = await paginate(
        session,
        query,
        InfraResource,
        limit,
        cursor,
        order_by=InfraResource.created_at,
        descending=True,
    )
    return PageResponse(data=[_to_resource_response(r, today) for r in rows], page=page)


async def create_resource(
    session: AsyncSession,
    org_id: uuid.UUID,
    payload: InfraResourceCreate,
) -> InfraResourceResponse:
    await _validate_links(
        session,
        org_id,
        vendor_account_id=payload.vendor_account_id,
        asset_id=payload.asset_id,
    )
    num = await next_number(session, org_id, sequence_key="INFRA", period_key="ALL", prefix="INF")
    today = _today_utc()
    now = _utc_now()
    computed = _compute_status(payload.expires_at, payload.renewal_notice_days, "active", today)
    row = InfraResource(
        organization_id=org_id,
        code=f"INF-{num:04d}",
        name=payload.name.strip(),
        resource_type=payload.resource_type,
        environment=payload.environment,
        provider_name=payload.provider_name,
        vendor_account_id=payload.vendor_account_id,
        asset_id=payload.asset_id,
        hostname_or_domain=payload.hostname_or_domain,
        ip_address=payload.ip_address,
        region=payload.region,
        registrar_or_issuer=payload.registrar_or_issuer,
        owner_user_id=payload.owner_user_id,
        owner_unit_id=payload.owner_unit_id,
        expires_at=payload.expires_at,
        auto_renew=payload.auto_renew,
        renewal_notice_days=payload.renewal_notice_days,
        status=computed,
        notes=payload.notes,
        metadata_json=dict(payload.metadata_json),
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return _to_resource_response(row, today)


async def get_resource(
    session: AsyncSession,
    org_id: uuid.UUID,
    resource_id: uuid.UUID,
) -> InfraResourceResponse:
    return _to_resource_response(await _get_resource(session, org_id, resource_id))


async def update_resource(
    session: AsyncSession,
    org_id: uuid.UUID,
    resource_id: uuid.UUID,
    payload: InfraResourceUpdate,
) -> InfraResourceResponse:
    row = await _get_resource(session, org_id, resource_id)
    data = payload.model_dump(exclude_unset=True)
    await _validate_links(
        session,
        org_id,
        vendor_account_id=data.get("vendor_account_id"),
        asset_id=data.get("asset_id"),
    )
    for field, value in data.items():
        if field == "name" and value is not None:
            value = value.strip()
        setattr(row, field, value)
    today = _today_utc()
    manual_status = data.get("status", row.status)
    row.status = _compute_status(row.expires_at, row.renewal_notice_days, manual_status, today)
    row.updated_at = _utc_now()
    await session.flush()
    return _to_resource_response(row, today)


async def renew_resource(
    session: AsyncSession,
    org_id: uuid.UUID,
    resource_id: uuid.UUID,
    payload: InfraResourceRenew,
) -> InfraResourceResponse:
    row = await _get_resource(session, org_id, resource_id)
    if row.status == "decommissioned":
        raise InvalidStateTransitionError("decommissioned", "renew")
    row.expires_at = payload.expires_at
    if payload.auto_renew is not None:
        row.auto_renew = payload.auto_renew
    if payload.notes is not None:
        row.notes = payload.notes
    today = _today_utc()
    row.status = _compute_status(row.expires_at, row.renewal_notice_days, "active", today)
    row.updated_at = _utc_now()
    await session.flush()
    return _to_resource_response(row, today)


async def list_expiry_alerts(
    session: AsyncSession,
    org_id: uuid.UUID,
    within_days: int = 30,
) -> list[InfraExpiryAlertResponse]:
    today = _today_utc()
    cutoff = today + timedelta(days=within_days)
    alerts: list[InfraExpiryAlertResponse] = []

    infra_rows = (
        await session.execute(
            select(InfraResource).where(
                InfraResource.organization_id == org_id,
                InfraResource.status != "decommissioned",
                InfraResource.expires_at.is_not(None),
                InfraResource.expires_at <= cutoff,
            )
        )
    ).scalars().all()
    for row in infra_rows:
        days_left = (row.expires_at - today).days
        severity = "expired" if days_left < 0 else ("critical" if days_left <= 7 else "warning")
        alerts.append(
            InfraExpiryAlertResponse(
                source="infra",
                id=row.id,
                code=row.code,
                name=row.name,
                resource_type=row.resource_type,
                expires_at=row.expires_at,
                days_remaining=days_left,
                severity=severity,
                auto_renew=row.auto_renew,
            )
        )

    asset_rows = (
        await session.execute(
            select(Asset, AssetType.code)
            .join(AssetType, Asset.asset_type_id == AssetType.id)
            .where(
                Asset.organization_id == org_id,
                Asset.status != "disposed",
                Asset.expires_at.is_not(None),
                Asset.expires_at <= cutoff,
            )
        )
    ).all()
    for asset, type_code in asset_rows:
        days_left = (asset.expires_at - today).days
        severity = "expired" if days_left < 0 else ("critical" if days_left <= 7 else "warning")
        alerts.append(
            InfraExpiryAlertResponse(
                source="asset",
                id=asset.id,
                code=asset.asset_tag,
                name=asset.name,
                resource_type=type_code,
                expires_at=asset.expires_at,
                days_remaining=days_left,
                severity=severity,
                auto_renew=asset.auto_renew,
            )
        )

    alerts.sort(key=lambda a: (a.expires_at, a.code))
    return alerts


# --- IT Helpdesk Tickets -----------------------------------------------------


async def list_tickets(
    session: AsyncSession,
    org_id: uuid.UUID,
    status_filter: Optional[str] = None,
    priority: Optional[str] = None,
    category: Optional[str] = None,
    requester_user_id: Optional[uuid.UUID] = None,
    assignee_user_id: Optional[uuid.UUID] = None,
    asset_id: Optional[uuid.UUID] = None,
    infra_resource_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[ItTicketResponse]:
    query = select(ItHelpdeskTicket).where(ItHelpdeskTicket.organization_id == org_id)
    if status_filter:
        query = query.where(ItHelpdeskTicket.status == status_filter)
    if priority:
        query = query.where(ItHelpdeskTicket.priority == priority)
    if category:
        query = query.where(ItHelpdeskTicket.category == category)
    if requester_user_id:
        query = query.where(ItHelpdeskTicket.requester_user_id == requester_user_id)
    if assignee_user_id:
        query = query.where(ItHelpdeskTicket.assignee_user_id == assignee_user_id)
    if asset_id:
        query = query.where(ItHelpdeskTicket.asset_id == asset_id)
    if infra_resource_id:
        query = query.where(ItHelpdeskTicket.infra_resource_id == infra_resource_id)

    rows, page = await paginate(
        session,
        query,
        ItHelpdeskTicket,
        limit,
        cursor,
        order_by=ItHelpdeskTicket.created_at,
        descending=True,
    )
    return PageResponse(data=[ItTicketResponse.model_validate(r) for r in rows], page=page)


async def create_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_user_id: uuid.UUID,
    payload: ItTicketCreate,
) -> ItTicketResponse:
    await _validate_links(
        session,
        org_id,
        asset_id=payload.asset_id,
        infra_resource_id=payload.infra_resource_id,
    )
    now = _utc_now()
    num = await next_number(
        session,
        org_id,
        sequence_key="IT_TICKET",
        period_key=str(now.year),
        prefix="IT",
    )
    row = ItHelpdeskTicket(
        organization_id=org_id,
        ticket_no=f"IT-{now.year}-{num:04d}",
        title=payload.title.strip(),
        description=payload.description,
        category=payload.category,
        priority=payload.priority,
        status="open",
        requester_user_id=requester_user_id,
        asset_id=payload.asset_id,
        infra_resource_id=payload.infra_resource_id,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return ItTicketResponse.model_validate(row)


async def get_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> ItTicketResponse:
    return ItTicketResponse.model_validate(await _get_ticket(session, org_id, ticket_id))


async def update_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    payload: ItTicketUpdate,
) -> ItTicketResponse:
    row = await _get_ticket(session, org_id, ticket_id)
    if row.status == "closed":
        raise InvalidStateTransitionError("closed", "update")
    data = payload.model_dump(exclude_unset=True)
    await _validate_links(
        session,
        org_id,
        asset_id=data.get("asset_id"),
        infra_resource_id=data.get("infra_resource_id"),
    )
    for field, value in data.items():
        if field == "title" and value is not None:
            value = value.strip()
        setattr(row, field, value)
    row.updated_at = _utc_now()
    await session.flush()
    return ItTicketResponse.model_validate(row)


async def assign_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    payload: ItTicketAssign,
) -> ItTicketResponse:
    row = await _get_ticket(session, org_id, ticket_id)
    if row.status in {"resolved", "closed"}:
        raise InvalidStateTransitionError(row.status, "assign")
    row.assignee_user_id = payload.assignee_user_id
    if row.status == "open":
        row.status = "in_progress"
    row.updated_at = _utc_now()
    await session.flush()
    return ItTicketResponse.model_validate(row)


async def resolve_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    payload: ItTicketResolve,
) -> ItTicketResponse:
    row = await _get_ticket(session, org_id, ticket_id)
    if row.status == "closed":
        raise InvalidStateTransitionError("closed", "resolve")
    now = _utc_now()
    row.status = "resolved"
    row.resolution_notes = payload.resolution_notes.strip()
    row.resolved_at = now
    row.updated_at = now
    await session.flush()
    return ItTicketResponse.model_validate(row)


async def close_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> ItTicketResponse:
    row = await _get_ticket(session, org_id, ticket_id)
    if row.status == "closed":
        raise InvalidStateTransitionError("closed", "close")
    now = _utc_now()
    row.status = "closed"
    row.closed_at = now
    row.updated_at = now
    await session.flush()
    return ItTicketResponse.model_validate(row)


async def get_infra_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
) -> InfraSummaryResponse:
    today = _today_utc()
    resources = (
        await session.execute(select(InfraResource).where(InfraResource.organization_id == org_id))
    ).scalars().all()
    by_type: dict[str, int] = {}
    counts = {"active": 0, "expiring_soon": 0, "expired": 0, "decommissioned": 0}
    for row in resources:
        by_type[row.resource_type] = by_type.get(row.resource_type, 0) + 1
        st = _compute_status(row.expires_at, row.renewal_notice_days, row.status, today)
        counts[st] = counts.get(st, 0) + 1

    tickets = (
        await session.execute(select(ItHelpdeskTicket).where(ItHelpdeskTicket.organization_id == org_id))
    ).scalars().all()
    t_open = sum(1 for t in tickets if t.status == "open")
    t_in_prog = sum(1 for t in tickets if t.status in {"in_progress", "waiting_on_requester"})
    t_resolved = sum(1 for t in tickets if t.status == "resolved")
    t_closed = sum(1 for t in tickets if t.status == "closed")
    t_crit = sum(1 for t in tickets if t.priority == "critical" and t.status not in {"resolved", "closed"})

    return InfraSummaryResponse(
        resources_total=len(resources),
        by_type=by_type,
        active=counts["active"],
        expiring_soon=counts["expiring_soon"],
        expired=counts["expired"],
        decommissioned=counts["decommissioned"],
        tickets_total=len(tickets),
        tickets_open=t_open,
        tickets_in_progress=t_in_prog,
        tickets_resolved=t_resolved,
        tickets_closed=t_closed,
        tickets_critical_open=t_crit,
    )
