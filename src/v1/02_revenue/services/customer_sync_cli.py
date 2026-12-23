"""Sync CRM clients to Money's customer copy (`POST /internal/customers`). Report-only by default."""
from dataclasses import dataclass, field
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.client import Client
from services.customer_sync import billing_view
from services.finance_client import FinanceClient


@dataclass
class OrgSyncCounts:
    organization_id: uuid.UUID
    total: int = 0
    already_current: int = 0
    would_send: int = 0
    sent: int = 0


@dataclass
class SyncReport:
    applied: bool
    orgs: list[OrgSyncCounts] = field(default_factory=list)


async def sync_customers(
    session_factory: async_sessionmaker[AsyncSession],
    finance: FinanceClient,
    *,
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> SyncReport:
    report = SyncReport(applied=apply)
    async with session_factory() as session:
        org_stmt = select(Client.organization_id).distinct()
        if organization_id is not None:
            org_stmt = org_stmt.where(Client.organization_id == organization_id)
        org_ids = sorted((await session.scalars(org_stmt)).all(), key=str)

        for org_id in org_ids:
            counts = OrgSyncCounts(organization_id=org_id)
            known = await finance.customer_versions(org_id)
            clients = (
                await session.scalars(
                    select(Client).where(Client.organization_id == org_id).order_by(Client.id)
                )
            ).all()
            counts.total = len(clients)
            to_send: list[dict] = []
            for client in clients:
                existing_version = known.get(str(client.id))
                client_version = int(client.version or 0)
                if existing_version is not None and existing_version >= client_version:
                    counts.already_current += 1
                    continue
                to_send.append(billing_view(client))
            counts.would_send = len(to_send)
            if apply:
                for body in to_send:
                    await finance.sync_customer(body)
                    counts.sent += 1
            report.orgs.append(counts)

    return report
