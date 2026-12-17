"""
Client-admin deletion for customers (`clients`) (DEL-7): impact preview and permanent cascade.

Blockers (D2): customers with any invoices, payments, collection cases, TDS receivables,
billing schedules, or signed/live contracts cannot be deleted (409 DELETE_BLOCKED).
When unblocked, cleans up peer services first (including Delivery's projects & tasks via
`client` + the customer's leads, failing closed with 503), then deletes Revenue rows in
strict RESTRICT-FK order inside one transaction before deleting the customer.
"""

from collections.abc import Sequence
from dataclasses import dataclass
import uuid

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ClientNotFoundError, DeleteBlockedError
from models.account_plan import AccountPlan, AccountReview
from models.activity import Activity
from models.amc import Amc, AmcCoveredItem, AmcDecline, AmcUsageEntry
from models.billing import BillingSchedule
from models.campaign import AdCampaign
from models.client import Client, ClientContact
from models.client_import import ClientImport, ClientImportRow
from models.client_service import ClientServiceRecord
from models.client_tax_profile import ClientTaxProfile
from models.collection import CollectionCase
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.deal import Deal
from models.document_tax import DocumentTaxLine
from models.invoice import Invoice
from models.lead import Lead
from models.opportunity import Opportunity
from models.payment import Payment
from models.proposal import Proposal, ProposalEvent, ProposalItem
from models.quotation import NegotiationNote, Quotation, QuotationEvent, QuotationItem
from models.receivables import TdsReceivable
from models.renewal import Renewal
from models.tender import Tender
from schemas.deletion import Blocker, DeletionImpact, ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from services.lead_deletion import delete_leads_locally, local_lead_impact_rows, merge_impact_rows
from services.subject_cleanup_client import UNKNOWN_IMPACT_ROW, SubjectCleanupClient

CLIENT_ACTIVITY_ALIASES = ("commercial.client", "revenue.client", "revenue.customer", "client", "customer")
OPP_ACTIVITY_ALIASES = ("commercial.opportunity", "revenue.opportunity", "opportunity")
CONTRACT_ACTIVITY_ALIASES = ("commercial.contract", "revenue.contract", "contract")
AMC_ACTIVITY_ALIASES = ("revenue.amc", "commercial.amc", "amc")
SIGNED_CONTRACT_STATUSES = ("active", "completed", "terminated", "expired")
SALES_DOC_CLEANUP_SERVICES = ("control", "documents", "communication")


@dataclass(frozen=True)
class ClientDeletionScope:
    client_id: uuid.UUID
    lead_ids: tuple[uuid.UUID, ...]
    opp_ids: tuple[uuid.UUID, ...]
    proposal_ids: tuple[uuid.UUID, ...]
    quotation_ids: tuple[uuid.UUID, ...]
    contract_ids: tuple[uuid.UUID, ...]
    amc_ids: tuple[uuid.UUID, ...]
    amc_decline_ids: tuple[uuid.UUID, ...]
    deal_ids: tuple[uuid.UUID, ...]
    client_service_ids: tuple[uuid.UUID, ...]
    account_plan_ids: tuple[uuid.UUID, ...]


async def load_client_or_404(session: AsyncSession, org_id: uuid.UUID, client_id: uuid.UUID) -> Client:
    row = (
        await session.execute(select(Client).where(Client.id == client_id, Client.organization_id == org_id))
    ).scalar_one_or_none()
    if row is None:
        raise ClientNotFoundError(str(client_id))
    return row


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def collect_client_blockers(
    session: AsyncSession,
    org_id: uuid.UUID,
    client_id: uuid.UUID,
) -> list[Blocker]:
    blockers: list[Blocker] = []

    inv_count = await _count(
        session,
        select(func.count())
        .select_from(Invoice)
        .where(Invoice.organization_id == org_id, Invoice.client_id == client_id),
    )
    if inv_count > 0:
        noun = "invoice" if inv_count == 1 else "invoices"
        blockers.append(
            Blocker(
                code="HAS_INVOICES",
                message=f"This customer has {inv_count} {noun}. Invoices are kept for tax records.",
                count=inv_count,
            )
        )

    pay_count = await _count(
        session,
        select(func.count())
        .select_from(Payment)
        .where(Payment.organization_id == org_id, Payment.client_id == client_id),
    )
    if pay_count > 0:
        noun = "payment" if pay_count == 1 else "payments"
        blockers.append(
            Blocker(
                code="HAS_PAYMENTS",
                message=f"This customer has {pay_count} {noun}. Payment receipts are kept for accounting records.",
                count=pay_count,
            )
        )

    coll_count = await _count(
        session,
        select(func.count())
        .select_from(CollectionCase)
        .where(CollectionCase.organization_id == org_id, CollectionCase.client_id == client_id),
    )
    if coll_count > 0:
        noun = "case" if coll_count == 1 else "cases"
        blockers.append(
            Blocker(
                code="HAS_COLLECTIONS",
                message=f"This customer has {coll_count} collections {noun}.",
                count=coll_count,
            )
        )

    tds_count = await _count(
        session,
        select(func.count())
        .select_from(TdsReceivable)
        .where(TdsReceivable.organization_id == org_id, TdsReceivable.client_id == client_id),
    )
    if tds_count > 0:
        noun = "receivable" if tds_count == 1 else "receivables"
        blockers.append(
            Blocker(
                code="HAS_RECEIVABLES",
                message=f"This customer has {tds_count} TDS {noun} kept for tax records.",
                count=tds_count,
            )
        )

    sched_count = await _count(
        session,
        select(func.count())
        .select_from(BillingSchedule)
        .where(BillingSchedule.organization_id == org_id, BillingSchedule.client_id == client_id),
    )
    if sched_count > 0:
        noun = "schedule" if sched_count == 1 else "schedules"
        blockers.append(
            Blocker(
                code="HAS_BILLING_SCHEDULES",
                message=f"This customer has {sched_count} billing {noun}.",
                count=sched_count,
            )
        )

    signed_contract_count = await _count(
        session,
        select(func.count())
        .select_from(Contract)
        .where(
            Contract.organization_id == org_id,
            Contract.client_id == client_id,
            or_(
                Contract.status.in_(SIGNED_CONTRACT_STATUSES),
                Contract.signed_at.is_not(None),
            ),
        ),
    )
    if signed_contract_count > 0:
        noun = "contract" if signed_contract_count == 1 else "contracts"
        blockers.append(
            Blocker(
                code="HAS_SIGNED_CONTRACT",
                message=f"This customer has {signed_contract_count} signed {noun} kept for legal records.",
                count=signed_contract_count,
            )
        )

    return blockers


async def collect_client_scope(
    session: AsyncSession,
    org_id: uuid.UUID,
    client_id: uuid.UUID,
) -> ClientDeletionScope:
    lead_ids = tuple(
        (
            await session.execute(
                select(Lead.id).where(Lead.organization_id == org_id, Lead.client_id == client_id)
            )
        )
        .scalars()
        .all()
    )
    opp_rows = (
        await session.execute(
            select(Opportunity.id, Opportunity.deal_id).where(
                Opportunity.organization_id == org_id, Opportunity.client_id == client_id
            )
        )
    ).all()
    opp_ids = tuple(row[0] for row in opp_rows)
    deal_candidates: set[uuid.UUID] = {row[1] for row in opp_rows if row[1] is not None}

    contract_rows = (
        await session.execute(
            select(Contract.id, Contract.deal_id).where(
                Contract.organization_id == org_id, Contract.client_id == client_id
            )
        )
    ).all()
    contract_ids = tuple(row[0] for row in contract_rows)
    deal_candidates.update(row[1] for row in contract_rows if row[1] is not None)

    prop_cond = (
        or_(Proposal.client_id == client_id, Proposal.opportunity_id.in_(opp_ids))
        if opp_ids
        else Proposal.client_id == client_id
    )
    proposal_ids = tuple(
        (
            await session.execute(
                select(Proposal.id).where(Proposal.organization_id == org_id, prop_cond)
            )
        )
        .scalars()
        .all()
    )

    quote_cond = (
        or_(Quotation.client_id == client_id, Quotation.opportunity_id.in_(opp_ids))
        if opp_ids
        else Quotation.client_id == client_id
    )
    quotation_ids = tuple((await session.execute(select(Quotation.id).where(quote_cond))).scalars().all())

    cs_ids = tuple(
        (
            await session.execute(
                select(ClientServiceRecord.id).where(
                    ClientServiceRecord.organization_id == org_id,
                    ClientServiceRecord.client_id == client_id,
                )
            )
        )
        .scalars()
        .all()
    )

    amc_cond = (
        or_(Amc.client_id == client_id, Amc.amc_contract_id.in_(contract_ids))
        if contract_ids
        else Amc.client_id == client_id
    )
    amc_ids = tuple(
        (await session.execute(select(Amc.id).where(Amc.organization_id == org_id, amc_cond))).scalars().all()
    )
    amc_decline_ids = tuple(
        (
            await session.execute(
                select(AmcDecline.id).where(AmcDecline.organization_id == org_id, AmcDecline.client_id == client_id)
            )
        )
        .scalars()
        .all()
    )
    account_plan_ids = tuple(
        (
            await session.execute(
                select(AccountPlan.id).where(AccountPlan.organization_id == org_id, AccountPlan.client_id == client_id)
            )
        )
        .scalars()
        .all()
    )

    return ClientDeletionScope(
        client_id=client_id,
        lead_ids=lead_ids,
        opp_ids=opp_ids,
        proposal_ids=proposal_ids,
        quotation_ids=quotation_ids,
        contract_ids=contract_ids,
        amc_ids=amc_ids,
        amc_decline_ids=amc_decline_ids,
        deal_ids=tuple(deal_candidates),
        client_service_ids=cs_ids,
        account_plan_ids=account_plan_ids,
    )


async def local_client_impact_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    scope: ClientDeletionScope,
) -> tuple[list[ImpactRow], list[ImpactRow]]:
    deletes: list[ImpactRow] = []
    unlinks: list[ImpactRow] = []

    def _add_del(kind: str, label: str, count: int) -> None:
        if count > 0:
            deletes.append(ImpactRow(kind=kind, label=label, count=count))

    def _add_unlink(kind: str, label: str, count: int) -> None:
        if count > 0:
            unlinks.append(ImpactRow(kind=kind, label=label, count=count))

    lead_deletes, _ = await local_lead_impact_rows(
        session,
        org_id,
        scope.lead_ids,
        include_root_count=True,
        include_opportunity_unlink=False,
    )
    deletes.extend(lead_deletes)

    _add_del("opportunities", "Opportunities", len(scope.opp_ids))
    _add_del("proposals", "Proposals", len(scope.proposal_ids))
    _add_del("quotations", "Quotations", len(scope.quotation_ids))
    _add_del("contracts", "Contracts", len(scope.contract_ids))
    _add_del("amcs", "AMCs", len(scope.amc_ids))
    _add_del("amc_declines", "Declined AMCs", len(scope.amc_decline_ids))

    if scope.contract_ids:
        _add_del(
            "renewals",
            "Contract renewals",
            await _count(
                session,
                select(func.count()).select_from(Renewal).where(Renewal.contract_id.in_(scope.contract_ids)),
            ),
        )

    _add_del(
        "contacts",
        "Contacts",
        await _count(
            session, select(func.count()).select_from(ClientContact).where(ClientContact.client_id == scope.client_id)
        ),
    )
    _add_del("client_services", "Client services", len(scope.client_service_ids))
    _add_del("account_plans", "Account plans", len(scope.account_plan_ids))
    if scope.account_plan_ids:
        _add_del(
            "account_reviews",
            "Account reviews",
            await _count(
                session,
                select(func.count())
                .select_from(AccountReview)
                .where(AccountReview.account_plan_id.in_(scope.account_plan_ids)),
            ),
        )

    tender_cond = (
        or_(Tender.client_id == scope.client_id, Tender.opportunity_id.in_(scope.opp_ids))
        if scope.opp_ids
        else Tender.client_id == scope.client_id
    )
    _add_unlink(
        "tenders",
        "Tenders",
        await _count(
            session,
            select(func.count()).select_from(Tender).where(Tender.organization_id == org_id, tender_cond),
        ),
    )

    camp_cond = (
        or_(AdCampaign.client_id == scope.client_id, AdCampaign.client_service_id.in_(scope.client_service_ids))
        if scope.client_service_ids
        else AdCampaign.client_id == scope.client_id
    )
    _add_unlink(
        "campaigns",
        "Ad campaigns",
        await _count(
            session,
            select(func.count())
            .select_from(AdCampaign)
            .where(AdCampaign.organization_id == org_id, camp_cond),
        ),
    )

    return deletes, unlinks


async def delete_client_locally(
    session: AsyncSession,
    org_id: uuid.UUID,
    scope: ClientDeletionScope,
) -> None:
    cid = scope.client_id

    # 1. Unlink set-null / cross-ref records pointing at customer, opportunities, or client services.
    tender_cond = (
        or_(Tender.client_id == cid, Tender.opportunity_id.in_(scope.opp_ids))
        if scope.opp_ids
        else Tender.client_id == cid
    )
    await session.execute(
        update(Tender)
        .where(Tender.organization_id == org_id, tender_cond)
        .values(client_id=None, opportunity_id=None)
    )

    camp_cond = (
        or_(AdCampaign.client_id == cid, AdCampaign.client_service_id.in_(scope.client_service_ids))
        if scope.client_service_ids
        else AdCampaign.client_id == cid
    )
    await session.execute(
        update(AdCampaign)
        .where(AdCampaign.organization_id == org_id, camp_cond)
        .values(client_id=None, client_service_id=None)
    )

    org_imports = select(ClientImport.id).where(ClientImport.organization_id == org_id)
    await session.execute(
        update(ClientImportRow)
        .where(ClientImportRow.import_id.in_(org_imports), ClientImportRow.client_id == cid)
        .values(client_id=None)
    )

    # 2. Delete customer's leads (and lead events + lead activities; unlinks opp.lead_id cleanly).
    await delete_leads_locally(session, org_id, scope.lead_ids)

    # 3. Delete sales timeline activities on customer, its opportunities, and its contracts.
    act_conds = [and_cond for and_cond in [
        (Activity.subject_type.in_(CLIENT_ACTIVITY_ALIASES) & (Activity.subject_id == cid)),
    ]]
    if scope.opp_ids:
        act_conds.append(Activity.subject_type.in_(OPP_ACTIVITY_ALIASES) & Activity.subject_id.in_(scope.opp_ids))
    if scope.contract_ids:
        act_conds.append(
            Activity.subject_type.in_(CONTRACT_ACTIVITY_ALIASES) & Activity.subject_id.in_(scope.contract_ids)
        )
    if scope.amc_ids:
        act_conds.append(Activity.subject_type.in_(AMC_ACTIVITY_ALIASES) & Activity.subject_id.in_(scope.amc_ids))
    await session.execute(delete(Activity).where(Activity.organization_id == org_id, or_(*act_conds)))

    # 3b. Delete AMC declines & AMCs (RESTRICT -> clients.id and contracts.id) BEFORE contracts.
    if scope.amc_decline_ids:
        await session.execute(delete(AmcDecline).where(AmcDecline.id.in_(scope.amc_decline_ids)))
    if scope.amc_ids:
        await session.execute(delete(AmcUsageEntry).where(AmcUsageEntry.amc_id.in_(scope.amc_ids)))
        await session.execute(delete(AmcCoveredItem).where(AmcCoveredItem.amc_id.in_(scope.amc_ids)))
        await session.execute(
            update(Amc)
            .where(Amc.id.in_(scope.amc_ids))
            .values(previous_amc_id=None, renewed_by_amc_id=None)
        )
        await session.execute(delete(Amc).where(Amc.id.in_(scope.amc_ids)))

    # 4. Delete renewals & contracts (RESTRICT on renewals.contract_id & contracts.client_id).
    if scope.contract_ids:
        await session.execute(delete(Renewal).where(Renewal.contract_id.in_(scope.contract_ids)))
        await session.execute(delete(ContractPaymentTerm).where(ContractPaymentTerm.contract_id.in_(scope.contract_ids)))
        await session.execute(delete(ContractTerm).where(ContractTerm.contract_id.in_(scope.contract_ids)))
        await session.execute(
            update(Contract).where(Contract.id.in_(scope.contract_ids)).values(parent_contract_id=None)
        )
        await session.execute(delete(Contract).where(Contract.id.in_(scope.contract_ids)))

    # 5. Delete quotations & children BEFORE proposals and opportunities.
    if scope.quotation_ids:
        await session.execute(delete(NegotiationNote).where(NegotiationNote.quotation_id.in_(scope.quotation_ids)))
        await session.execute(delete(QuotationEvent).where(QuotationEvent.quotation_id.in_(scope.quotation_ids)))
        await session.execute(delete(QuotationItem).where(QuotationItem.quotation_id.in_(scope.quotation_ids)))
        await session.execute(
            delete(DocumentTaxLine).where(
                DocumentTaxLine.organization_id == org_id,
                DocumentTaxLine.document_type == "quotation",
                DocumentTaxLine.document_id.in_(scope.quotation_ids),
            )
        )
        await session.execute(
            update(Quotation)
            .where(Quotation.id.in_(scope.quotation_ids))
            .values(previous_revision_id=None, proposal_id=None)
        )
        await session.execute(delete(Quotation).where(Quotation.id.in_(scope.quotation_ids)))

    # 6. Delete proposals & children BEFORE opportunities.
    if scope.proposal_ids:
        await session.execute(delete(ProposalEvent).where(ProposalEvent.proposal_id.in_(scope.proposal_ids)))
        await session.execute(delete(ProposalItem).where(ProposalItem.proposal_id.in_(scope.proposal_ids)))
        await session.execute(
            update(Proposal).where(Proposal.id.in_(scope.proposal_ids)).values(previous_version_id=None)
        )
        await session.execute(delete(Proposal).where(Proposal.id.in_(scope.proposal_ids)))

    # 7. Delete opportunities (RESTRICT -> clients.id), then orphan deals if unused elsewhere.
    if scope.opp_ids:
        await session.execute(delete(Opportunity).where(Opportunity.id.in_(scope.opp_ids)))

    if scope.deal_ids:
        still_used = set(
            (
                await session.execute(
                    select(Opportunity.deal_id).where(Opportunity.deal_id.in_(scope.deal_ids))
                )
            )
            .scalars()
            .all()
        )
        still_used.update(
            (await session.execute(select(Contract.deal_id).where(Contract.deal_id.in_(scope.deal_ids))))
            .scalars()
            .all()
        )
        removable_deals = [did for did in scope.deal_ids if did not in still_used]
        if removable_deals:
            await session.execute(delete(Deal).where(Deal.organization_id == org_id, Deal.id.in_(removable_deals)))

    # 8. Delete customer children and the customer itself.
    if scope.account_plan_ids:
        await session.execute(delete(AccountReview).where(AccountReview.account_plan_id.in_(scope.account_plan_ids)))
        await session.execute(delete(AccountPlan).where(AccountPlan.id.in_(scope.account_plan_ids)))
    await session.execute(delete(ClientContact).where(ClientContact.client_id == cid))
    await session.execute(delete(ClientTaxProfile).where(ClientTaxProfile.client_id == cid))
    await session.execute(delete(ClientServiceRecord).where(ClientServiceRecord.client_id == cid))
    await session.execute(delete(Client).where(Client.organization_id == org_id, Client.id == cid))


def _peer_subjects(scope: ClientDeletionScope) -> list[tuple[str, uuid.UUID]]:
    return [("client", scope.client_id), *[("lead", lid) for lid in scope.lead_ids]]


def _sales_doc_subjects(scope: ClientDeletionScope) -> list[tuple[str, uuid.UUID]]:
    subjects: list[tuple[str, uuid.UUID]] = []
    subjects.extend(("revenue.opportunity", oid) for oid in scope.opp_ids)
    subjects.extend(("revenue.proposal", pid) for pid in scope.proposal_ids)
    subjects.extend(("revenue.quotation", qid) for qid in scope.quotation_ids)
    subjects.extend(("revenue.contract", cid) for cid in scope.contract_ids)
    return subjects


async def client_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    client_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> DeletionImpact:
    client = await load_client_or_404(session, org_id, client_id)
    blockers = await collect_client_blockers(session, org_id, client.id)
    scope = await collect_client_scope(session, org_id, client.id)
    local_deletes, local_unlinks = await local_client_impact_rows(session, org_id, scope)

    remote_main = await cleanup.get_impacts_for_subjects(org_id, _peer_subjects(scope))
    sales_subjects = _sales_doc_subjects(scope)
    remote_docs = (
        await cleanup.get_impacts_for_subjects(org_id, sales_subjects, services=SALES_DOC_CLEANUP_SERVICES)
        if sales_subjects
        else None
    )

    deletes = merge_impact_rows(
        local_deletes,
        [*remote_main.deletes, *(remote_docs.deletes if remote_docs else [])],
    )
    unlinks = merge_impact_rows(
        local_unlinks,
        [*remote_main.unlinks, *(remote_docs.unlinks if remote_docs else [])],
    )
    if remote_main.had_unavailable or (remote_docs and remote_docs.had_unavailable):
        deletes.append(UNKNOWN_IMPACT_ROW)

    return DeletionImpact(
        subject_type="client",
        subject_id=client.id,
        name=client.name,
        can_delete=not blockers,
        blockers=blockers,
        deletes=deletes,
        unlinks=unlinks,
    )


async def delete_client(
    session: AsyncSession,
    actor: Actor,
    client_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> None:
    org_id = actor.organization_id
    client = await load_client_or_404(session, org_id, client_id)
    blockers = await collect_client_blockers(session, org_id, client.id)
    if blockers:
        raise DeleteBlockedError(blockers)

    scope = await collect_client_scope(session, org_id, client.id)
    local_deletes, _ = await local_client_impact_rows(session, org_id, scope)

    await cleanup.delete_subjects(org_id, _peer_subjects(scope))
    sales_subjects = _sales_doc_subjects(scope)
    if sales_subjects:
        await cleanup.delete_subjects(org_id, sales_subjects, services=SALES_DOC_CLEANUP_SERVICES)

    await delete_client_locally(session, org_id, scope)
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="client.deleted",
        action="delete",
        subject_type="client",
        subject_id=client.id,
        subject_label=client.name,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[(row.kind, row.count, 0) for row in local_deletes],
    )
