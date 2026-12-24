"""
Client-admin deletion for leads (DEL-6): impact preview and permanent cascade.

Deletes the lead, its history (`lead_events`), and timeline activities about it while keeping
any converted opportunity or customer (`opportunities.lead_id`, `lead_import_rows.lead_id` and a prospect's `lead_id`
are set to null; that prospect goes back to shortlisted). Cleans up linked records across peer services (including Delivery tasks
about the lead) before deleting local rows, failing closed with 503 if any peer fails.
"""

from collections.abc import Sequence
import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import LeadNotFoundError
from models.activity import Activity
from models.lead import Lead, LeadEnrichment, LeadEvent
from models.lead_import import LeadImport, LeadImportRow
from models.opportunity import Opportunity
from models.prospect import Prospect
from schemas.deletion import DeletionImpact, ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from services.prospect_service import release_prospects_of_leads
from services.subject_cleanup_client import UNKNOWN_IMPACT_ROW, SubjectCleanupClient

LEAD_ACTIVITY_ALIASES = ("commercial.lead", "revenue.lead", "lead")


def merge_impact_rows(local: Sequence[ImpactRow], remote: Sequence[ImpactRow]) -> list[ImpactRow]:
    counts: dict[tuple[str, str], int] = {}
    for row in (*local, *remote):
        if row.count > 0:
            key = (row.kind, row.label)
            counts[key] = counts.get(key, 0) + row.count
    return [ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in counts.items()]


async def load_lead_or_404(session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID) -> Lead:
    row = (
        await session.execute(select(Lead).where(Lead.id == lead_id, Lead.organization_id == org_id))
    ).scalar_one_or_none()
    if row is None:
        raise LeadNotFoundError(str(lead_id))
    return row


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def local_lead_impact_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    *,
    include_root_count: bool = False,
    include_opportunity_unlink: bool = True,
) -> tuple[list[ImpactRow], list[ImpactRow]]:
    if not lead_ids:
        return [], []
    deletes: list[ImpactRow] = []
    unlinks: list[ImpactRow] = []

    if include_root_count:
        deletes.append(ImpactRow(kind="leads", label="Leads", count=len(lead_ids)))

    events_count = await _count(
        session,
        select(func.count())
        .select_from(LeadEvent)
        .where(LeadEvent.organization_id == org_id, LeadEvent.lead_id.in_(lead_ids)),
    )
    if events_count > 0:
        deletes.append(ImpactRow(kind="lead_events", label="Lead history events", count=events_count))

    enrichment_count = await _count(
        session,
        select(func.count())
        .select_from(LeadEnrichment)
        .where(LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id.in_(lead_ids)),
    )
    if enrichment_count > 0:
        deletes.append(ImpactRow(kind="lead_enrichments", label="Lead enrichments", count=enrichment_count))

    activity_count = await _count(
        session,
        select(func.count())
        .select_from(Activity)
        .where(
            Activity.organization_id == org_id,
            Activity.subject_type.in_(LEAD_ACTIVITY_ALIASES),
            Activity.subject_id.in_(lead_ids),
        ),
    )
    if activity_count > 0:
        deletes.append(ImpactRow(kind="activities", label="Activities", count=activity_count))

    if include_opportunity_unlink:
        opp_count = await _count(
            session,
            select(func.count())
            .select_from(Opportunity)
            .where(Opportunity.organization_id == org_id, Opportunity.lead_id.in_(lead_ids)),
        )
        if opp_count > 0:
            unlinks.append(ImpactRow(kind="opportunities", label="Opportunities", count=opp_count))
        prospect_count = await _count(
            session,
            select(func.count())
            .select_from(Prospect)
            .where(Prospect.organization_id == org_id, Prospect.lead_id.in_(lead_ids)),
        )
        if prospect_count > 0:
            unlinks.append(ImpactRow(kind="prospects", label="Prospects (go back to shortlisted)", count=prospect_count))

    return deletes, unlinks


async def delete_leads_locally(
    session: AsyncSession,
    org_id: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
) -> None:
    if not lead_ids:
        return

    await session.execute(
        update(Opportunity)
        .where(Opportunity.organization_id == org_id, Opportunity.lead_id.in_(lead_ids))
        .values(lead_id=None)
    )
    await release_prospects_of_leads(session, org_id, lead_ids)
    org_imports = select(LeadImport.id).where(LeadImport.organization_id == org_id)
    await session.execute(
        update(LeadImportRow)
        .where(LeadImportRow.import_id.in_(org_imports), LeadImportRow.lead_id.in_(lead_ids))
        .values(lead_id=None)
    )
    await session.execute(
        delete(Activity).where(
            Activity.organization_id == org_id,
            Activity.subject_type.in_(LEAD_ACTIVITY_ALIASES),
            Activity.subject_id.in_(lead_ids),
        )
    )
    await session.execute(
        delete(LeadEnrichment).where(LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id.in_(lead_ids))
    )
    await session.execute(
        delete(LeadEvent).where(LeadEvent.organization_id == org_id, LeadEvent.lead_id.in_(lead_ids))
    )
    await session.execute(delete(Lead).where(Lead.organization_id == org_id, Lead.id.in_(lead_ids)))


async def lead_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    lead_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> DeletionImpact:
    lead = await load_lead_or_404(session, org_id, lead_id)
    local_deletes, local_unlinks = await local_lead_impact_rows(session, org_id, [lead.id])
    remote = await cleanup.get_impact(org_id, "lead", lead.id)

    deletes = merge_impact_rows(local_deletes, remote.deletes)
    unlinks = merge_impact_rows(local_unlinks, remote.unlinks)
    if remote.had_unavailable:
        deletes.append(UNKNOWN_IMPACT_ROW)

    return DeletionImpact(
        subject_type="lead",
        subject_id=lead.id,
        name=lead.name,
        can_delete=True,
        blockers=[],
        deletes=deletes,
        unlinks=unlinks,
    )


async def delete_lead(
    session: AsyncSession,
    actor: Actor,
    lead_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> None:
    org_id = actor.organization_id
    lead = await load_lead_or_404(session, org_id, lead_id)
    local_deletes, _ = await local_lead_impact_rows(session, org_id, [lead.id])

    await cleanup.delete_subject(org_id, "lead", lead.id)
    await delete_leads_locally(session, org_id, [lead.id])
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="lead.deleted",
        action="delete",
        subject_type="lead",
        subject_id=lead.id,
        subject_label=lead.name,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[(row.kind, row.count, 0) for row in local_deletes],
    )
