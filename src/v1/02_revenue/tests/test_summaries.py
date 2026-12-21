"""GET /<resource>/summary: the overview's counts and money, its permissions, and its org scope.
Invoice and payment summaries moved to Money (`11_finance/tests/test_billing_summaries.py`)."""
import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from services.summary_service import SummaryService
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_permissions import client_as  # noqa: F401  (fixture)

BASE = "/api/revenue/v1"
OTHER_ORG = uuid.uuid4()
OTHER_USER = uuid.uuid4()
TODAY = date(2026, 11, 15)


def _client(org=TEST_ORG_ID, name="Acme") -> Client:
    return Client(organization_id=org, code=f"C-{uuid.uuid4().hex[:6]}", name=name, client_type="company", owner_user_id=TEST_USER_ID)


@pytest.mark.asyncio
async def test_lead_summary_counts_by_status_source_owner_and_month(db_session: AsyncSession):
    leads = [
        ("new", "website", TEST_USER_ID, datetime(2026, 11, 2)),
        ("contacted", "website", TEST_USER_ID, datetime(2026, 10, 20)),
        ("qualified", "referral", OTHER_USER, datetime(2026, 9, 1)),
        ("converted", "referral", OTHER_USER, datetime(2026, 9, 3)),
        ("disqualified", None, TEST_USER_ID, datetime(2025, 1, 1)),
    ]
    for status, source, owner, created in leads:
        db_session.add(Lead(organization_id=TEST_ORG_ID, name="L", status=status, source=source, owner_user_id=owner, created_at=created))
    db_session.add(Lead(organization_id=OTHER_ORG, name="Elsewhere", status="new", owner_user_id=TEST_USER_ID))
    await db_session.commit()

    summary = await SummaryService.leads(db_session, TEST_ORG_ID, months=3, today=TODAY)

    assert summary.total == 5
    assert [(b.key, b.count) for b in summary.by_status] == [
        ("new", 1), ("contacted", 1), ("qualified", 1), ("converted", 1), ("disqualified", 1),
    ]
    assert {b.key: b.count for b in summary.by_source} == {"website": 2, "referral": 2, "unknown": 1}
    # Only open leads (new, contacted, qualified) count against an owner.
    assert {o.user_id: o.count for o in summary.by_owner} == {TEST_USER_ID: 2, OTHER_USER: 1}
    assert [(b.key, b.count) for b in summary.created_by_month] == [("2026-09", 2), ("2026-10", 1), ("2026-11", 1)]


@pytest.mark.asyncio
async def test_opportunity_summary_values_stages_weighted_and_owners(db_session: AsyncSession):
    client = _client()
    db_session.add(client)
    await db_session.flush()
    rows = [
        ("qualification", 100_000, 20, TEST_USER_ID),
        ("negotiation", 50_000, 80, TEST_USER_ID),
        ("open", 10_000, 50, OTHER_USER),  # an older status: shown as proposal
        ("won", 70_000, 100, OTHER_USER),
        ("lost", 30_000, 0, TEST_USER_ID),
    ]
    for status, value, probability, owner in rows:
        db_session.add(Opportunity(
            organization_id=TEST_ORG_ID, client_id=client.id, name="O", status=status,
            expected_value=value, probability=probability, owner_user_id=owner,
        ))
    await db_session.commit()

    summary = await SummaryService.opportunities(db_session, TEST_ORG_ID)

    stages = {s.stage: (s.count, s.value.amount) for s in summary.by_stage}
    assert stages == {
        "qualification": (1, 100_000), "proposal": (1, 10_000), "negotiation": (1, 50_000), "won": (1, 70_000), "lost": (1, 30_000),
    }
    assert summary.open_value.amount == 160_000
    assert summary.weighted_value.amount == 20_000 + 40_000 + 5_000
    owners = {o.user_id: (o.open_count, o.open_value.amount, o.won_count, o.won_value.amount) for o in summary.by_owner}
    assert owners == {TEST_USER_ID: (2, 150_000, 0, 0), OTHER_USER: (1, 10_000, 1, 70_000)}


@pytest.mark.asyncio
async def test_contract_summary_and_empty_organization(db_session: AsyncSession):
    client = _client()
    db_session.add(client)
    await db_session.flush()
    for status, value in [("active", 120_000), ("active", 30_000), ("draft", 5_000)]:
        db_session.add(Contract(
            organization_id=TEST_ORG_ID, client_id=client.id, contract_no=f"K-{uuid.uuid4().hex[:6]}", contract_type="retainer",
            status=status, start_date=date(2026, 1, 1), total_value=value,
        ))
    await db_session.commit()

    summary = await SummaryService.contracts(db_session, TEST_ORG_ID)
    assert [(s.status, s.count, s.value.amount) for s in summary.by_status] == [("draft", 1, 5_000), ("active", 2, 150_000)]
    assert summary.active_value.amount == 150_000


@pytest.mark.asyncio
async def test_summary_routes_answer_and_serialize_money_as_strings(async_client):
    for path in ("/leads/summary", "/opportunities/summary", "/contracts/summary"):
        res = await async_client.get(f"{BASE}{path}")
        assert res.status_code == 200, path


SUMMARY_ROUTES = [
    ("/leads/summary", "revenue.lead.read"),
    ("/opportunities/summary", "revenue.opportunity.read"),
    ("/contracts/summary", "revenue.contract.read"),
    ("/summaries/revenue?from=2026-11-01&to=2026-11-30", "revenue.summary.read"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "code"), SUMMARY_ROUTES)
async def test_each_summary_needs_its_resources_read_permission(client_as, path: str, code: str):
    unrelated = client_as("revenue.client.read")
    res = await unrelated.get(f"{BASE}{path}")
    assert res.status_code == 403
    assert res.json()["detail"]["meta"]["required_permission"] == code
    assert (await client_as(code).get(f"{BASE}{path}")).status_code == 200


# --------------------------------------------------------------------------- business summary


@pytest.mark.asyncio
async def test_business_summary_revenue_is_net_of_tax_with_credit_notes_negative(db_session: AsyncSession, fake_finance):
    from models.offering import Offering
    from models.renewal import Renewal
    from services.business_summary import BusinessSummaryService

    vertical = uuid.uuid4()
    acme = _client(name="Acme")
    acme.status = "prospect"
    govt = Client(organization_id=TEST_ORG_ID, code="G-1", name="State", client_type="government", owner_user_id=TEST_USER_ID, status="active")
    elsewhere = _client(org=OTHER_ORG)
    db_session.add_all([acme, govt, elsewhere])
    await db_session.flush()
    offering = Offering(organization_id=TEST_ORG_ID, vertical_id=vertical, code="AMC", name="AMC", billing_model="fixed")
    amc = Contract(
        organization_id=TEST_ORG_ID, client_id=govt.id, contract_no="K-1", contract_type="amc", status="active",
        start_date=date(2026, 1, 1), total_value=120_000,
    )
    db_session.add_all([offering, amc])
    await db_session.flush()
    db_session.add(Renewal(contract_id=amc.id, date=TODAY + timedelta(days=10), status="pending", owner_user_id=TEST_USER_ID))
    db_session.add(Opportunity(organization_id=TEST_ORG_ID, client_id=acme.id, name="Open", status="proposal",
                               expected_value=40_000, owner_user_id=TEST_USER_ID))
    db_session.add(Opportunity(organization_id=TEST_ORG_ID, client_id=acme.id, name="Won", status="won",
                               expected_value=70_000, owner_user_id=TEST_USER_ID))
    await db_session.commit()

    # In the period: 1000 + 500 (AMC, state 27) - 200 credit note = 1300 net. Tax is never revenue.
    fake_finance.add_invoice(
        client_id=acme.id, status="paid", grand_total=1180, balance_due=0, issue_date=date(2026, 10, 5),
        taxable_total=1000, lines=[{"offering_id": None, "quantity": 1, "taxable_value": 1000}],
    )
    fake_finance.add_invoice(
        client_id=govt.id, status="issued", grand_total=590, balance_due=590, due_date=TODAY - timedelta(days=3),
        issue_date=date(2026, 11, 2), taxable_total=500, contract_id=amc.id, place_of_supply="27",
        lines=[{"offering_id": offering.id, "quantity": 1, "taxable_value": 500}],
    )
    fake_finance.add_invoice(
        client_id=acme.id, status="issued", grand_total=236, balance_due=0, issue_date=date(2026, 11, 3),
        taxable_total=200, doc_type="credit_note",
    )
    fake_finance.add_invoice(
        client_id=acme.id, status="paid", grand_total=118, balance_due=0, issue_date=date(2026, 8, 20), taxable_total=100,
    )
    fake_finance.add_invoice(
        client_id=acme.id, status="draft", grand_total=9999, balance_due=9999, issue_date=date(2026, 11, 4), taxable_total=9000,
    )
    fake_finance.add_invoice(
        organization_id=OTHER_ORG, client_id=elsewhere.id, status="issued", grand_total=5000, balance_due=5000,
        issue_date=date(2026, 11, 4), taxable_total=4000,
    )

    summary = await BusinessSummaryService.revenue(db_session, TEST_ORG_ID, date(2026, 10, 1), date(2026, 11, 30), today=TODAY)

    assert summary.billing_available is True
    assert summary.revenue.amount == 1300
    assert (summary.previous_period.from_date, summary.previous_period.to_date) == (date(2026, 8, 1), date(2026, 9, 30))
    assert summary.revenue_previous.amount == 100
    assert summary.receivables.amount == 590
    assert summary.overdue.amount == 590
    assert summary.pipeline.amount == 40_000
    assert (summary.clients.total, summary.clients.active) == (2, 1)
    assert [(m.month, m.amount.amount) for m in summary.revenue_by_month] == [("2026-10", 1000), ("2026-11", 300)]
    assert {b.key: b.amount.amount for b in summary.revenue_by_vertical} == {str(vertical): 500, "none": 1000}
    assert {b.key: b.amount.amount for b in summary.revenue_by_state} == {"29": 800, "27": 500}
    assert {b.key: b.amount.amount for b in summary.revenue_by_client_type} == {"company": 800, "government": 500}
    assert {b.key: b.amount.amount for b in summary.revenue_by_contract_type} == {"none": 800, "amc": 500}
    assert (summary.amc.active_contracts, summary.amc.clients, summary.amc.renewals_due) == (1, 1, 1)
    assert summary.amc.active_value.amount == 120_000
    assert summary.amc.revenue.amount == 500
    assert summary.revenue_by_work_unit == []


@pytest.mark.asyncio
async def test_business_summary_marks_billing_unavailable_when_money_is_down(db_session: AsyncSession, fake_finance):
    from services.business_summary import BusinessSummaryService

    acme = _client(name="Acme")
    acme.status = "active"
    db_session.add(acme)
    await db_session.flush()
    db_session.add(Opportunity(organization_id=TEST_ORG_ID, client_id=acme.id, name="Open", status="proposal",
                               expected_value=25_000, owner_user_id=TEST_USER_ID))
    await db_session.commit()
    fake_finance.down = True

    summary = await BusinessSummaryService.revenue(db_session, TEST_ORG_ID, date(2026, 10, 1), date(2026, 11, 30), today=TODAY)

    assert summary.billing_available is False
    assert summary.revenue is None and summary.revenue_previous is None
    assert summary.receivables is None and summary.overdue is None
    assert summary.amc.revenue is None and summary.hardware_units is None
    assert summary.pipeline.amount == 25_000
    assert summary.clients.total == 1


@pytest.mark.asyncio
async def test_business_summary_refuses_a_backwards_or_too_long_period(client_as):
    reader = client_as("revenue.summary.read")
    assert (await reader.get(f"{BASE}/summaries/revenue?from=2026-11-30&to=2026-11-01")).status_code == 422
    assert (await reader.get(f"{BASE}/summaries/revenue?from=2020-01-01&to=2026-11-01")).status_code == 422


@pytest.mark.asyncio
async def test_business_summary_splits_by_segment_product_line_and_state(db_session: AsyncSession, fake_finance):
    from models.offering import Offering
    from services.business_summary import BusinessSummaryService

    private_in = Client(organization_id=TEST_ORG_ID, code="P-1", name="Acme", client_type="company",
                        owner_user_id=TEST_USER_ID, country="IN", state_code="29")
    govt_in = Client(organization_id=TEST_ORG_ID, code="G-1", name="State", client_type="government",
                     owner_user_id=TEST_USER_ID, country="IN", state_code="27")
    abroad = Client(organization_id=TEST_ORG_ID, code="X-1", name="Overseas", client_type="company",
                    owner_user_id=TEST_USER_ID, country="IN", state_code=None)
    db_session.add_all([private_in, govt_in, abroad])
    await db_session.flush()
    hardware = Offering(organization_id=TEST_ORG_ID, code="CAM", name="Camera", billing_model="one_time", product_line="hardware")
    amc = Offering(organization_id=TEST_ORG_ID, code="AMC", name="AMC", billing_model="recurring", product_line="amc")
    db_session.add_all([hardware, amc])
    await db_session.commit()

    issued = date(2026, 11, 2)
    project = uuid.uuid4()
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", grand_total=1180, balance_due=1180, issue_date=issued,
        taxable_total=1000, work_unit_id=project, country="IN",
        lines=[{"offering_id": hardware.id, "quantity": 1, "taxable_value": 1000}],
    )
    fake_finance.add_invoice(
        client_id=govt_in.id, status="issued", grand_total=590, balance_due=590, issue_date=issued,
        taxable_total=500, country="IN",
        lines=[{"offering_id": amc.id, "quantity": 1, "taxable_value": 500}],
    )
    # Money supplies the tax profile's country ("US"), which wins over the customer's address for revenue.
    fake_finance.add_invoice(
        client_id=abroad.id, status="issued", grand_total=300, balance_due=300, issue_date=issued,
        taxable_total=300, country="US",
        lines=[{"offering_id": None, "quantity": 1, "taxable_value": 300}],
    )

    summary = await BusinessSummaryService.revenue(db_session, TEST_ORG_ID, date(2026, 11, 1), date(2026, 11, 30), today=TODAY)

    assert {(s.sector, s.market): s.amount.amount for s in summary.revenue_by_segment} == {
        ("private", "india"): 1000, ("government", "india"): 500, ("private", "international"): 300,
    }
    assert {b.key: b.amount.amount for b in summary.revenue_by_product_line} == {"hardware": 1000, "amc": 500, "none": 300}
    # clients_by_segment reads Client.country only (tax profiles live in Money).
    assert {(s.sector, s.market): s.count for s in summary.clients_by_segment} == {
        ("private", "india"): 2, ("government", "india"): 1,
    }
    assert {s.key: s.count for s in summary.clients_by_state} == {"29": 1, "27": 1, "none": 1}
    assert {b.key: b.amount.amount for b in summary.revenue_by_work_unit} == {str(project): 1000}


@pytest.mark.asyncio
async def test_customer_location_follows_the_billing_address(async_client):
    address = {"line1": "1 MG Road", "city": "Mumbai", "state": "Maharashtra", "state_code": "27", "postal_code": "400001"}
    created = await async_client.post(f"{BASE}/clients", json={
        "name": "Loc Co", "legal_name": "Loc Co Pvt Ltd", "billing_address": address, "owner_user_id": str(TEST_USER_ID),
    })
    assert created.status_code == 201, created.text
    client_id = created.json()["id"]
    from sqlalchemy import select
    from database.session import get_db_session
    from main import app

    session_gen = app.dependency_overrides[get_db_session]()
    session = await session_gen.__anext__()
    stored = (await session.execute(select(Client).where(Client.id == uuid.UUID(client_id)))).scalar_one()
    assert (stored.country, stored.state_code) == ("IN", "27")

    moved = {**address, "state": "Karnataka", "state_code": "29", "country": "in"}
    res = await async_client.patch(f"{BASE}/clients/{client_id}", json={"billing_address": moved}, headers={"If-Match": '"1"'})
    assert res.status_code == 200, res.text
    await session.refresh(stored)
    assert (stored.country, stored.state_code) == ("IN", "29")


@pytest.mark.asyncio
async def test_offering_product_line_is_set_changed_and_cleared(async_client):
    created = await async_client.post(f"{BASE}/offerings", json={
        "code": "CAM-1", "name": "Camera", "vertical_id": str(uuid.uuid4()), "gst_rate": 18,
        "list_price": {"amount": "1000.00", "currency": "INR"}, "product_line": "hardware",
    })
    assert created.status_code == 201, created.text
    assert created.json()["product_line"] == "hardware"
    offering_id = created.json()["id"]
    assert (await async_client.post(f"{BASE}/offerings", json={
        "code": "BAD-1", "name": "Bad", "vertical_id": str(uuid.uuid4()), "gst_rate": 18,
        "list_price": {"amount": "1.00", "currency": "INR"}, "product_line": "furniture",
    })).status_code == 422
    changed = await async_client.patch(f"{BASE}/offerings/{offering_id}", json={"product_line": "amc"})
    assert changed.status_code == 200 and changed.json()["product_line"] == "amc"
    untouched = await async_client.patch(f"{BASE}/offerings/{offering_id}", json={"fulfilment": "service"})
    assert untouched.json()["product_line"] == "amc"
    cleared = await async_client.patch(f"{BASE}/offerings/{offering_id}", json={"product_line": None})
    assert cleared.json()["product_line"] is None


@pytest.mark.asyncio
async def test_business_summary_previous_period_units_top_products_and_business_segments(db_session: AsyncSession, fake_finance):
    from models.offering import Offering
    from services.business_summary import BusinessSummaryService

    private_in = Client(organization_id=TEST_ORG_ID, code="P-1", name="Acme", client_type="company",
                        owner_user_id=TEST_USER_ID, country="IN", state_code="29")
    govt_abroad = Client(organization_id=TEST_ORG_ID, code="G-1", name="Embassy", client_type="government",
                         owner_user_id=TEST_USER_ID, country="IN", state_code="07")
    db_session.add_all([private_in, govt_abroad])
    await db_session.flush()
    camera = Offering(organization_id=TEST_ORG_ID, code="CAM", name="Camera", billing_model="one_time", product_line="hardware")
    support = Offering(organization_id=TEST_ORG_ID, code="SUP", name="Support", billing_model="recurring", product_line="services")
    amc = Contract(organization_id=TEST_ORG_ID, client_id=private_in.id, contract_no="K-1", contract_type="amc",
                   status="active", start_date=date(2026, 1, 1), total_value=10_000)
    db_session.add_all([camera, support, amc])
    await db_session.commit()

    project = uuid.uuid4()
    november, september = date(2026, 11, 2), date(2026, 9, 5)
    # This period: 3 cameras sold (1500) on a project, 1 returned (-500); an AMC invoice with a camera
    # (400) and support (600); support to a government customer abroad (200).
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", issue_date=november, taxable_total=1500, work_unit_id=project,
        place_of_supply="29", country="IN", lines=[{"offering_id": camera.id, "quantity": 3, "taxable_value": 1500}],
    )
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", issue_date=november, taxable_total=500, doc_type="credit_note",
        place_of_supply="29", country="IN", lines=[{"offering_id": camera.id, "quantity": 1, "taxable_value": 500}],
    )
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", issue_date=november, taxable_total=1000, contract_id=amc.id,
        place_of_supply="29", country="IN",
        lines=[
            {"offering_id": camera.id, "quantity": 1, "taxable_value": 400},
            {"offering_id": support.id, "quantity": 1, "taxable_value": 600},
        ],
    )
    fake_finance.add_invoice(
        client_id=govt_abroad.id, status="issued", issue_date=november, taxable_total=200,
        place_of_supply="96", country="AE", lines=[{"offering_id": support.id, "quantity": 1, "taxable_value": 200}],
    )
    # Previous period: 2 cameras (800) to state 27, and AMC support (300).
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", issue_date=september, taxable_total=800, place_of_supply="27", country="IN",
        lines=[{"offering_id": camera.id, "quantity": 2, "taxable_value": 800}],
    )
    fake_finance.add_invoice(
        client_id=private_in.id, status="issued", issue_date=september, taxable_total=300, contract_id=amc.id,
        place_of_supply="29", country="IN", lines=[{"offering_id": support.id, "quantity": 1, "taxable_value": 300}],
    )

    summary = await BusinessSummaryService.revenue(db_session, TEST_ORG_ID, date(2026, 10, 1), date(2026, 11, 30), today=TODAY)

    def with_previous(buckets):
        return {b.key: (b.amount.amount, b.previous.amount) for b in buckets}

    # A state only the previous period had still shows, at 0 now.
    assert with_previous(summary.revenue_by_state) == {"29": (2000, 300), "96": (200, 0), "27": (0, 800)}
    assert with_previous(summary.revenue_by_product_line) == {"hardware": (1400, 800), "services": (800, 300)}
    assert (summary.amc.revenue.amount, summary.amc.revenue_previous.amount) == (1000, 300)
    assert (summary.hardware_units.amount, summary.hardware_units.previous) == (3, 2)
    assert [(p.name, p.units, p.revenue.amount) for p in summary.top_products] == [("Camera", 3, 1400), ("Support", 2, 800)]
    assert {b.key: b.amount.amount for b in summary.revenue_by_business_segment} == {
        "hardware_sales": 1000, "amc_services": 600, "amc_hardware": 400, "government_international": 200,
    }
    assert [(s.work_unit_id, s.key, s.amount.amount) for s in summary.business_segments_by_work_unit] == [
        (project, "hardware_sales", 1500),
    ]


def test_each_invoice_line_lands_in_the_first_business_segment_it_matches():
    from services.business_summary import business_segment

    assert business_segment("amc", "hardware", "government", "india") == "amc_hardware"
    assert business_segment("amc", None, "private", "india") == "amc_services"
    assert business_segment("fixed", "hardware", "government", "india") == "hardware_sales"
    assert business_segment(None, "software", "government", "international") == "government_international"
    assert business_segment(None, None, "private", "india") == "private_india"
    assert business_segment(None, "services", None, "india") == "other"
