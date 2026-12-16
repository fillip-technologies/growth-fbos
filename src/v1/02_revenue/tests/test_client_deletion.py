"""Tests for DEL-7: client-admin customer deletion, RESTRICT-FK ordering (PRAGMA foreign_keys=ON), and blockers."""

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import httpx
import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db_session
from dependencies import get_actor, get_control_client, get_delivery_client, get_documents_client, get_identity_client
from main import app
from models.activity import Activity
from models.amc import Amc, AmcCoveredItem, AmcDecline, AmcPlan, AmcPlanVersion, AmcUsageEntry
from models.billing import BillingSchedule
from models.campaign import AdCampaign
from models.client import Client, ClientContact
from models.client_import import ClientImport, ClientImportRow
from models.client_service import ClientServiceRecord, ServiceProvider
from models.client_tax_profile import ClientTaxProfile
from models.collection import CollectionCase
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.deal import Deal
from models.document_tax import DocumentTaxLine
from models.invoice import Invoice
from models.lead import Lead, LeadEvent
from models.offering import Offering
from models.opportunity import Opportunity
from models.payment import Payment
from models.proposal import Proposal, ProposalEvent, ProposalItem
from models.quotation import NegotiationNote, Quotation, QuotationEvent, QuotationItem
from models.receivables import TdsReceivable
from models.renewal import Renewal
from models.tender import Tender
import permissions
from schemas.deletion import ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_SUPPLIER_GSTIN, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def _seed_rich_client_graph(db: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID) -> dict[str, uuid.UUID]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date(2026, 5, 1)

    offering = Offering(
        organization_id=org_id,
        code=f"OFF-{uuid.uuid4().hex[:6]}",
        name="SEO Retainer",
        billing_model="recurring",
    )
    provider = ServiceProvider(organization_id=org_id, name="Cloudflare", created_at=now)
    client = Client(
        organization_id=org_id,
        code=f"CUST-{uuid.uuid4().hex[:6]}",
        name="Acme Corp",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    other_client = Client(
        organization_id=org_id,
        code=f"CUST-{uuid.uuid4().hex[:6]}",
        name="Bystander Co",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    deal_exclusive = Deal(organization_id=org_id, name="Acme Deal", owner_user_id=TEST_USER_ID)
    deal_shared = Deal(organization_id=org_id, name="Shared Group Deal", owner_user_id=TEST_USER_ID)
    db.add_all([offering, provider, client, other_client, deal_exclusive, deal_shared])
    await db.flush()

    contact = ClientContact(client_id=client.id, name="Jane Doe", email="jane@acme.com", is_primary=True)
    tax_profile = ClientTaxProfile(client_id=client.id, organization_id=org_id, registration_type="registered")
    cs = ClientServiceRecord(
        organization_id=org_id, client_id=client.id, provider_id=provider.id, name="acme.com DNS", created_at=now
    )
    imp = ClientImport(organization_id=org_id, file_name="clients.csv", total_rows=1, started_by=TEST_USER_ID)
    lead = Lead(organization_id=org_id, client_id=client.id, name="Acme Lead", owner_user_id=TEST_USER_ID)
    db.add_all([contact, tax_profile, cs, imp, lead])
    await db.flush()

    imp_row = ClientImportRow(
        import_id=imp.id, row_no=2, data={"name": "Acme Corp"}, action="create", outcome="created", client_id=client.id
    )
    lead_event = LeadEvent(organization_id=org_id, lead_id=lead.id, event="created", occurred_at=now)
    opp = Opportunity(
        organization_id=org_id,
        client_id=client.id,
        deal_id=deal_exclusive.id,
        lead_id=lead.id,
        name="Acme Opp",
        owner_user_id=TEST_USER_ID,
    )
    other_opp = Opportunity(
        organization_id=org_id,
        client_id=other_client.id,
        deal_id=deal_shared.id,
        name="Bystander Opp",
        owner_user_id=TEST_USER_ID,
    )
    db.add_all([imp_row, lead_event, opp, other_opp])
    await db.flush()

    prop1 = Proposal(
        organization_id=org_id,
        opportunity_id=opp.id,
        client_id=client.id,
        proposal_no=f"P-{uuid.uuid4().hex[:6]}",
        version_no=1,
        title="v1",
    )
    db.add(prop1)
    await db.flush()
    prop2 = Proposal(
        organization_id=org_id,
        opportunity_id=opp.id,
        client_id=client.id,
        proposal_no=prop1.proposal_no,
        version_no=2,
        previous_version_id=prop1.id,
        title="v2",
    )
    db.add(prop2)
    await db.flush()
    db.add(ProposalItem(proposal_id=prop2.id, offering_id=offering.id, line_no=1, quantity=1, unit_price=100))
    db.add(ProposalEvent(organization_id=org_id, proposal_id=prop2.id, event="created", occurred_at=now))

    q1 = Quotation(
        opportunity_id=opp.id,
        client_id=client.id,
        proposal_id=prop2.id,
        quote_no=f"Q-{uuid.uuid4().hex[:6]}",
        revision_no=1,
    )
    db.add(q1)
    await db.flush()
    q2 = Quotation(
        opportunity_id=opp.id,
        client_id=client.id,
        previous_revision_id=q1.id,
        proposal_id=prop2.id,
        quote_no=q1.quote_no,
        revision_no=2,
    )
    db.add(q2)
    await db.flush()
    db.add(QuotationItem(quotation_id=q2.id, offering_id=offering.id, line_no=1, unit_price=100, billing_model="recurring", net_price=100, line_total=100))
    db.add(QuotationEvent(organization_id=org_id, quotation_id=q2.id, event="created", occurred_at=now))
    db.add(NegotiationNote(quotation_id=q1.id, resulting_revision_id=q2.id, round_no=1, summary="Lower rate"))
    db.add(
        DocumentTaxLine(
            organization_id=org_id,
            document_type="quotation",
            document_id=q2.id,
            line_no=1,
            component_code="CGST",
            label="CGST 9%",
            behaviour="added",
            rate_percent=Decimal("9.0"),
            base_amount=Decimal("100.0"),
            tax_amount=Decimal("9.0"),
            rule_code="GST",
        )
    )

    # Un-signed draft & cancelled contracts should NOT block and must delete cleanly (incl. self-ref + renewals).
    c_parent = Contract(
        organization_id=org_id,
        client_id=client.id,
        accepted_quotation_id=q2.id,
        opportunity_id=opp.id,
        deal_id=deal_shared.id,
        contract_no=f"C-{uuid.uuid4().hex[:6]}",
        contract_type="retainer",
        status="draft",
        start_date=today,
    )
    db.add(c_parent)
    await db.flush()
    c_child = Contract(
        organization_id=org_id,
        client_id=client.id,
        parent_contract_id=c_parent.id,
        contract_no=f"C-{uuid.uuid4().hex[:6]}",
        contract_type="retainer",
        status="pending_signature",
        start_date=today,
    )
    db.add(c_child)
    await db.flush()
    db.add(ContractTerm(contract_id=c_parent.id, offering_id=offering.id, unit_price=100, billing_model="recurring"))
    db.add(ContractPaymentTerm(contract_id=c_parent.id, seq=1, trigger_type="advance", amount=100))
    db.add(Renewal(contract_id=c_parent.id, new_opportunity_id=opp.id, owner_user_id=TEST_USER_ID))

    amc_plan = AmcPlan(
        organization_id=org_id,
        code=f"PLAN-{uuid.uuid4().hex[:6]}",
        name="Gold AMC",
        billed_as_offering_id=offering.id,
    )
    db.add(amc_plan)
    await db.flush()
    db.add(AmcPlanVersion(plan_id=amc_plan.id, version_no=1, terms={"term_months": 12}))
    amc = Amc(
        organization_id=org_id,
        amc_no=f"AMC-{uuid.uuid4().hex[:6]}",
        client_id=client.id,
        sale_contract_id=c_parent.id,
        quotation_line_no=1,
        amc_contract_id=c_child.id,
        plan_id=amc_plan.id,
        plan_version_no=1,
        terms={"term_months": 12},
        start_date=today,
        end_date=today,
        price=100,
        status="pending_signature",
        owner_user_id=TEST_USER_ID,
    )
    db.add(amc)
    await db.flush()
    db.add(AmcCoveredItem(organization_id=org_id, amc_id=amc.id, name="Firewall 1", added_on=today))
    db.add(
        AmcUsageEntry(
            organization_id=org_id,
            amc_id=amc.id,
            kind="preventive_visit",
            quantity=1,
            source="manual",
            used_on=today,
            period_start=today,
        )
    )
    db.add(
        AmcDecline(
            organization_id=org_id,
            client_id=client.id,
            sale_contract_id=c_parent.id,
            quotation_line_no=2,
            offering_id=offering.id,
            declined_on=today,
            declined_by=TEST_USER_ID,
        )
    )

    tender = Tender(
        organization_id=org_id,
        tender_no=f"TD-{uuid.uuid4().hex[:6]}",
        reference_no="REF-1",
        title="Gov RFP",
        authority_name="Govt",
        client_id=client.id,
        opportunity_id=opp.id,
    )
    camp = AdCampaign(
        organization_id=org_id,
        campaign_no=f"CM-{uuid.uuid4().hex[:6]}",
        name="Brand Campaign",
        platform="meta",
        client_id=client.id,
        client_service_id=cs.id,
    )
    act_c = Activity(
        organization_id=org_id,
        subject_type="commercial.client",
        subject_id=client.id,
        activity_type="note",
        owner_user_id=TEST_USER_ID,
    )
    act_o = Activity(
        organization_id=org_id,
        subject_type="commercial.opportunity",
        subject_id=opp.id,
        activity_type="note",
        owner_user_id=TEST_USER_ID,
    )
    act_ct = Activity(
        organization_id=org_id,
        subject_type="commercial.contract",
        subject_id=c_parent.id,
        activity_type="note",
        owner_user_id=TEST_USER_ID,
    )
    db.add_all([tender, camp, act_c, act_o, act_ct])
    await db.commit()
    return {
        "client_id": client.id,
        "other_client_id": other_client.id,
        "lead_id": lead.id,
        "opp_id": opp.id,
        "prop_id": prop2.id,
        "quote_id": q2.id,
        "contract_id": c_parent.id,
        "deal_exclusive_id": deal_exclusive.id,
        "deal_shared_id": deal_shared.id,
        "tender_id": tender.id,
        "camp_id": camp.id,
        "imp_row_id": imp_row.id,
    }


async def test_client_deletion_enforces_restrict_fks_on_sqlite_and_cascades_in_order(
    fake_documents, fake_identity, fake_delivery, fake_control, fake_subject_cleanup, monkeypatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as fk_session:
        assert (await fk_session.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
        seeded = await _seed_rich_client_graph(fk_session)
        cid = seeded["client_id"]

        # Prove SQLite RESTRICT FKs actively refuse naive direct deletion of Client.
        try:
            async with fk_session.begin_nested():
                await fk_session.execute(delete(Client).where(Client.id == cid))
                await fk_session.flush()
            pytest.fail("Expected IntegrityError from PRAGMA foreign_keys=ON when deleting Client directly")
        except IntegrityError:
            pass

        async def override_get_db():
            yield fk_session

        async def override_get_actor() -> Actor:
            return Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="client_admin",
                name="Test Admin",
                is_superuser=True,
            )

        app.dependency_overrides[get_db_session] = override_get_db
        app.dependency_overrides[get_actor] = override_get_actor
        app.dependency_overrides[get_documents_client] = lambda: fake_documents
        app.dependency_overrides[get_identity_client] = lambda: fake_identity
        app.dependency_overrides[get_delivery_client] = lambda: fake_delivery
        app.dependency_overrides[get_control_client] = lambda: fake_control
        try:
            audit_events: list[dict] = []
            monkeypatch.setattr(audit_client, "record", lambda *a, **kw: audit_events.append({"args": a, "kw": kw}))

            fake_subject_cleanup.add_impact(
                "delivery",
                "client",
                cid,
                deletes=[ImpactRow(kind="work_units", label="Projects", count=2)],
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer test"},
            ) as client:
                imp_res = await client.get(f"{BASE}/clients/{cid}/deletion-impact")
                assert imp_res.status_code == 200
                imp = imp_res.json()
                assert imp["can_delete"] is True
                assert imp["blockers"] == []
                deletes = {r["kind"]: r["count"] for r in imp["deletes"]}
                unlinks = {r["kind"]: r["count"] for r in imp["unlinks"]}
                assert deletes["work_units"] == 2
                assert deletes["leads"] == 1
                assert deletes["opportunities"] == 1
                assert deletes["proposals"] == 2
                assert deletes["quotations"] == 2
                assert deletes["contracts"] == 2
                assert deletes["amcs"] == 1
                assert deletes["amc_declines"] == 1
                assert deletes["renewals"] == 1
                assert deletes["contacts"] == 1
                assert deletes["client_services"] == 1
                assert unlinks == {"tenders": 1, "campaigns": 1}

                del_res = await client.delete(f"{BASE}/clients/{cid}")
                assert del_res.status_code == 204
                assert (await client.delete(f"{BASE}/clients/{cid}")).status_code == 404

            assert (await fk_session.get(Client, cid)) is None
            assert (await fk_session.get(Client, seeded["other_client_id"])) is not None
            assert (await fk_session.get(Deal, seeded["deal_exclusive_id"])) is None
            # Shared deal still referenced by bystander opportunity is preserved!
            assert (await fk_session.get(Deal, seeded["deal_shared_id"])) is not None

            for cls in (Lead, LeadEvent, Proposal, ProposalItem, ProposalEvent, Quotation, QuotationItem, QuotationEvent, NegotiationNote, Contract, ContractTerm, ContractPaymentTerm, Renewal, Amc, AmcDecline, Opportunity, ClientContact, ClientTaxProfile, ClientServiceRecord):
                if cls is Client:
                    continue
                if hasattr(cls, "client_id"):
                    assert (
                        await fk_session.execute(select(func.count()).select_from(cls).where(cls.client_id == cid))
                    ).scalar_one() == 0
            assert (await fk_session.execute(select(func.count()).select_from(AmcCoveredItem))).scalar_one() == 0
            assert (await fk_session.execute(select(func.count()).select_from(AmcUsageEntry))).scalar_one() == 0

            tender = await fk_session.get(Tender, seeded["tender_id"])
            assert tender is not None and tender.client_id is None and tender.opportunity_id is None

            camp = await fk_session.get(AdCampaign, seeded["camp_id"])
            assert camp is not None and camp.client_id is None and camp.client_service_id is None

            imp_row = await fk_session.get(ClientImportRow, seeded["imp_row_id"])
            assert imp_row is not None and imp_row.client_id is None

            assert (
                await fk_session.execute(
                    select(func.count()).select_from(DocumentTaxLine).where(DocumentTaxLine.document_id == seeded["quote_id"])
                )
            ).scalar_one() == 0
            assert (
                await fk_session.execute(
                    select(func.count()).select_from(Activity).where(Activity.subject_id == cid)
                )
            ).scalar_one() == 0

            called = {(st, sid) for _, st, sid, _ in fake_subject_cleanup.delete_calls}
            assert ("client", cid) in called
            assert ("lead", seeded["lead_id"]) in called
            assert ("revenue.quotation", seeded["quote_id"]) in called
            assert ("revenue.proposal", seeded["prop_id"]) in called
            assert ("revenue.contract", seeded["contract_id"]) in called
            assert ("revenue.opportunity", seeded["opp_id"]) in called

            assert len(audit_events) == 1
            assert audit_events[0]["kw"]["event_type"] == "client.deleted"
        finally:
            app.dependency_overrides.clear()
    await engine.dispose()


async def _make_client(db: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID) -> Client:
    c = Client(
        organization_id=org_id,
        code=f"BLK-{uuid.uuid4().hex[:6]}",
        name="Blocked Co",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    db.add(c)
    await db.flush()
    return c


async def test_all_customer_deletion_blockers(async_client, db_session: AsyncSession, fake_subject_cleanup):
    today = date(2026, 5, 1)

    c_inv = await _make_client(db_session)
    db_session.add(
        Invoice(
            organization_id=TEST_ORG_ID,
            doc_type="invoice",
            client_id=c_inv.id,
            supplier_gstin=TEST_SUPPLIER_GSTIN,
            place_of_supply="29",
        )
    )

    c_pay = await _make_client(db_session)
    pay = Payment(
        organization_id=TEST_ORG_ID,
        client_id=c_pay.id,
        receipt_no=f"REC-{uuid.uuid4().hex[:6]}",
        amount=1000,
        method="bank_transfer",
        recorded_by=TEST_USER_ID,
    )
    db_session.add(pay)
    await db_session.flush()

    c_tds = await _make_client(db_session)
    db_session.add(
        TdsReceivable(
            organization_id=TEST_ORG_ID,
            client_id=c_tds.id,
            payment_id=pay.id,
            amount=Decimal("100.00"),
            deducted_on=today,
            fiscal_year="2026-27",
            quarter=1,
        )
    )

    c_coll = await _make_client(db_session)
    db_session.add(CollectionCase(organization_id=TEST_ORG_ID, client_id=c_coll.id, owner_user_id=TEST_USER_ID))

    c_sched = await _make_client(db_session)
    db_session.add(
        BillingSchedule(organization_id=TEST_ORG_ID, context_id=uuid.uuid4(), client_id=c_sched.id)
    )

    c_active_contract = await _make_client(db_session)
    db_session.add(
        Contract(
            organization_id=TEST_ORG_ID,
            client_id=c_active_contract.id,
            contract_no=f"C-{uuid.uuid4().hex[:6]}",
            contract_type="project",
            status="active",
            start_date=today,
        )
    )

    c_signed_draft = await _make_client(db_session)
    db_session.add(
        Contract(
            organization_id=TEST_ORG_ID,
            client_id=c_signed_draft.id,
            contract_no=f"C-{uuid.uuid4().hex[:6]}",
            contract_type="project",
            status="draft",
            signed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            start_date=today,
        )
    )

    await db_session.commit()

    expected = [
        (c_inv.id, "HAS_INVOICES"),
        (c_pay.id, "HAS_PAYMENTS"),
        (c_coll.id, "HAS_COLLECTIONS"),
        (c_tds.id, "HAS_RECEIVABLES"),
        (c_sched.id, "HAS_BILLING_SCHEDULES"),
        (c_active_contract.id, "HAS_SIGNED_CONTRACT"),
        (c_signed_draft.id, "HAS_SIGNED_CONTRACT"),
    ]
    for cid, code in expected:
        imp = await async_client.get(f"{BASE}/clients/{cid}/deletion-impact")
        assert imp.status_code == 200
        assert imp.json()["can_delete"] is False
        assert code in [b["code"] for b in imp.json()["blockers"]]

        res = await async_client.delete(f"{BASE}/clients/{cid}")
        assert res.status_code == 409
        body = res.json()["detail"]
        assert body["code"] == "DELETE_BLOCKED"
        assert code in [b["code"] for b in body["meta"]["blockers"]]
        assert (await db_session.get(Client, cid)) is not None

    # Blocked delete must never trigger peer cleanups.
    assert fake_subject_cleanup.delete_calls == []


async def test_client_delete_fails_closed_when_peer_cleanup_fails(
    async_client, db_session: AsyncSession, fake_subject_cleanup
):
    c = await _make_client(db_session)
    await db_session.commit()

    fake_subject_cleanup.fail_on_delete = True
    res = await async_client.delete(f"{BASE}/clients/{c.id}")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELETE_INCOMPLETE"
    assert (await db_session.get(Client, c.id)) is not None


async def test_client_delete_other_org_404_and_non_admin_403(db_session: AsyncSession):
    other_org = uuid.uuid4()
    c_other = await _make_client(db_session, org_id=other_org)
    c_mine = await _make_client(db_session, org_id=TEST_ORG_ID)
    await db_session.commit()

    all_perms = frozenset(
        v for k, v in vars(permissions).items() if k.isupper() and isinstance(v, str)
    )
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            acting["actor"] = Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="Full Perms User",
                is_superuser=False,
                permissions=all_perms,
            )
            assert (await client.get(f"{BASE}/clients/{c_mine.id}/deletion-impact")).status_code == 403
            r_del = await client.delete(f"{BASE}/clients/{c_mine.id}")
            assert r_del.status_code == 403
            assert r_del.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"

            acting["actor"] = Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="client_admin",
                name="Admin",
                is_superuser=True,
            )
            assert (await client.get(f"{BASE}/clients/{c_other.id}/deletion-impact")).status_code == 404
            assert (await client.delete(f"{BASE}/clients/{c_other.id}")).status_code == 404
    finally:
        app.dependency_overrides.clear()
