"""Tests for A8: daily AMC renewal transitions, idempotency, renewal quotation, CEO renewals_due, and POST /amcs/{id}/renew."""

from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy import select

from models.amc import Amc, AmcPlan
from models.client import Client
from models.contract import Contract
from models.opportunity import Opportunity
from models.outbox import Outbox
from models.quotation import Quotation, QuotationItem
from models.renewal import Renewal
from services.amc_renewals import (
    SYSTEM_USER_ID,
    _resolve_renewal_owner,
    process_amc_renewals,
    renewal_link_key,
)
from services.business_summary import BusinessSummaryService
from services.outbox_tasks import CLOSE_EVENT, UPSERT_EVENT
from tests.conftest import TEST_ORG_ID
from tests.test_amc_onboarding import _make_accepted_quote, _setup_catalog
from tests.test_amc_plans import _base_terms
from tests.test_amcs import _onboard_with_amc
from tests.test_finance_flow import TODAY
from tests.test_sales_flow import BASE, _act


@pytest.mark.asyncio
async def test_daily_renewal_transitions_idempotency_quote_and_ceo_count(
    async_client, db_session, fake_documents
):
    future_start = TODAY + timedelta(days=5)
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=future_start)
    amc_id = uuid.UUID(amc_sum["id"])

    # Set deterministic renewal rules: reminder 30 days, uplift 10%, make_quotation True.
    amc = await db_session.get(Amc, amc_id)
    assert amc is not None
    assert amc.status == "scheduled"
    terms = dict(amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 10, "make_quotation": True}
    amc.terms = terms
    await db_session.commit()

    # Before start_date -> stays scheduled.
    c0 = await process_amc_renewals(db_session, today=future_start - timedelta(days=1))
    await db_session.commit()
    assert c0 == {"activated": 0, "expiring": 0, "expired": 0}
    await db_session.refresh(amc)
    assert amc.status == "scheduled"

    # On start_date -> becomes active.
    c1 = await process_amc_renewals(db_session, today=future_start)
    await db_session.commit()
    assert c1["activated"] == 1
    await db_session.refresh(amc)
    assert amc.status == "active"

    # Inside reminder_days window (10 days before end_date) -> becomes expiring, creates Renewal, task, draft quote.
    window_day = amc.end_date - timedelta(days=10)
    c2 = await process_amc_renewals(db_session, today=window_day)
    await db_session.commit()
    assert c2["expiring"] == 1
    await db_session.refresh(amc)
    assert amc.status == "expiring"

    renewals = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == amc.amc_contract_id))
    ).scalars().all()
    assert len(renewals) == 1
    ren = renewals[0]
    assert ren.status == "pending"
    assert ren.date == amc.end_date
    assert ren.new_opportunity_id is not None

    quotes = (
        await db_session.execute(select(Quotation).where(Quotation.opportunity_id == ren.new_opportunity_id))
    ).scalars().all()
    assert len(quotes) == 1
    quote = quotes[0]
    assert quote.status == "draft"
    q_items = (
        await db_session.execute(select(QuotationItem).where(QuotationItem.quotation_id == quote.id))
    ).scalars().all()
    assert len(q_items) == 1
    expected_price = round(float(amc.price) * 1.10, 2)
    assert float(q_items[0].unit_price) == expected_price
    assert q_items[0].offering_id == uuid.UUID(cat["amc_off"]["id"])
    assert q_items[0].description == f"Renewal of {amc.amc_no} ({cat['gold_plan']['name']})"

    outbox_rows = (
        await db_session.execute(
            select(Outbox).where(
                Outbox.aggregate_type == "amc",
                Outbox.aggregate_id == amc.id,
                Outbox.event_type == UPSERT_EVENT,
            )
        )
    ).scalars().all()
    assert len(outbox_rows) == 1
    assert outbox_rows[0].payload["link_key"] == renewal_link_key(amc.id)

    # GET /amcs/{id} exposes the renewal quotation link for the website banner.
    detail = await async_client.get(f"{BASE}/amcs/{amc.id}")
    assert detail.status_code == 200
    assert detail.json()["renewal_quotation_id"] == str(quote.id)
    assert detail.json()["renewal_quotation_no"] == quote.quote_no

    # CEO business summary counts this pending renewal as due.
    summary = await BusinessSummaryService.revenue(
        db_session, TEST_ORG_ID, window_day - timedelta(days=30), window_day, today=window_day
    )
    assert summary.amc.renewals_due == 1

    # Second run on the next day inside the window is idempotent: no duplicates created.
    c3 = await process_amc_renewals(db_session, today=window_day + timedelta(days=1))
    await db_session.commit()
    assert c3 == {"activated": 0, "expiring": 0, "expired": 0}
    assert len((await db_session.execute(select(Renewal).where(Renewal.contract_id == amc.amc_contract_id))).scalars().all()) == 1
    assert len((await db_session.execute(select(Outbox).where(Outbox.aggregate_id == amc.id))).scalars().all()) == 1

    # Past end_date with no renewal -> expires.
    after_end = amc.end_date + timedelta(days=1)
    c4 = await process_amc_renewals(db_session, today=after_end)
    await db_session.commit()
    assert c4["expired"] == 1
    await db_session.refresh(amc)
    assert amc.status == "expired"


@pytest.mark.asyncio
async def test_renewal_skips_quotation_when_disabled_in_terms(async_client, db_session, fake_documents):
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    amc = await db_session.get(Amc, uuid.UUID(amc_sum["id"]))
    assert amc is not None
    terms = dict(amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 0, "make_quotation": False}
    amc.terms = terms
    await db_session.commit()

    await process_amc_renewals(db_session, today=amc.end_date - timedelta(days=5))
    await db_session.commit()
    await db_session.refresh(amc)
    assert amc.status == "expiring"

    ren = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == amc.amc_contract_id))
    ).scalars().one()
    assert ren.new_opportunity_id is None


@pytest.mark.asyncio
async def test_post_amc_renew_creates_linked_amc_copies_items_and_wins_renewal(
    async_client, db_session, fake_documents
):
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    old_id = uuid.UUID(amc_sum["id"])
    dev_id = uuid.uuid4()

    # Add a specific covered device with inventory_device_id + serial_no, and another removed item.
    added_dev = await async_client.post(
        f"{BASE}/amcs/{old_id}/items",
        json={"kind": "device", "inventory_device_id": str(dev_id), "name": "Lobby NVR", "serial_no": "SN-900"},
    )
    assert added_dev.status_code == 201
    removed_dev = await async_client.post(
        f"{BASE}/amcs/{old_id}/items",
        json={"kind": "device", "name": "Decommissioned Cam"},
    )
    assert removed_dev.status_code == 201
    await async_client.delete(f"{BASE}/amcs/{old_id}/items/{removed_dev.json()['id']}")

    # Configure 15% uplift and enter expiring state so Renewal row is created.
    old_amc = await db_session.get(Amc, old_id)
    assert old_amc is not None
    terms = dict(old_amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 15, "make_quotation": False}
    old_amc.terms = terms
    await db_session.commit()

    window_day = old_amc.end_date - timedelta(days=5)
    await process_amc_renewals(db_session, today=window_day)
    await db_session.commit()

    summary_before = await BusinessSummaryService.revenue(
        db_session, TEST_ORG_ID, window_day - timedelta(days=10), window_day, today=window_day
    )
    assert summary_before.amc.renewals_due == 1

    # Default renew: same plan current version, start = old end + 1 day, price = old * 1.15.
    res = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert res.status_code == 201, res.text
    new_amc = res.json()
    assert new_amc["status"] == "pending_signature"
    assert new_amc["previous_amc_id"] == str(old_id)
    assert new_amc["amc_contract_id"] != str(old_amc.amc_contract_id)
    assert date.fromisoformat(new_amc["start_date"]) == old_amc.end_date + timedelta(days=1)
    assert float(new_amc["price"]["amount"]) == round(float(old_amc.price) * 1.15, 2)

    # Covered items carried over (only active ones, preserving inventory_device_id).
    new_items = await async_client.get(f"{BASE}/amcs/{new_amc['id']}/items")
    assert new_items.status_code == 200
    names = {i["name"] for i in new_items.json()}
    assert "Lobby NVR" in names
    assert "Decommissioned Cam" not in names

    # Old AMC marked renewed + linked; Renewal marked won; CEO renewals_due drops to 0; outbox close queued.
    old_detail = await async_client.get(f"{BASE}/amcs/{old_id}")
    assert old_detail.json()["status"] == "renewed"
    assert old_detail.json()["renewed_by_amc_id"] == new_amc["id"]

    ren = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == old_amc.amc_contract_id))
    ).scalars().one()
    assert ren.status == "won"

    summary_after = await BusinessSummaryService.revenue(
        db_session, TEST_ORG_ID, window_day - timedelta(days=10), window_day, today=window_day
    )
    assert summary_after.amc.renewals_due == 0

    close_events = (
        await db_session.execute(
            select(Outbox).where(Outbox.aggregate_id == old_id, Outbox.event_type == CLOSE_EVENT)
        )
    ).scalars().all()
    assert len(close_events) == 1

    # Cannot renew an already renewed AMC again.
    again = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert again.status_code == 409

    # New AMC can later be renewed with explicit overrides (another plan, date, price) once active.
    other_plan = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": f"SIL-{uuid.uuid4().hex[:5]}",
            "name": "Silver Care",
            "billed_as_offering_id": cat["amc_off"]["id"],
            "terms": _base_terms(),
        },
    )
    assert other_plan.status_code == 201
    new_row = await db_session.get(Amc, uuid.UUID(new_amc["id"]))
    assert new_row is not None
    new_row.status = "active"
    await db_session.commit()

    custom_start = date(2028, 1, 1)
    override_res = await async_client.post(
        f"{BASE}/amcs/{new_amc['id']}/renew",
        json={
            "plan_id": other_plan.json()["id"],
            "start_date": custom_start.isoformat(),
            "price": {"amount": 25000, "currency": "INR"},
        },
    )
    assert override_res.status_code == 201, override_res.text
    ov = override_res.json()
    assert ov["plan"]["id"] == other_plan.json()["id"]
    assert ov["start_date"] == custom_start.isoformat()
    assert float(ov["price"]["amount"]) == 25000.0


@pytest.mark.asyncio
async def test_accepting_renewal_quotation_onboards_as_amc_renewal_with_one_contract(
    async_client, db_session, fake_documents
):
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    old_id = uuid.UUID(amc_sum["id"])
    old_amc = await db_session.get(Amc, old_id)
    assert old_amc is not None
    terms = dict(old_amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 10, "make_quotation": True}
    old_amc.terms = terms
    await db_session.commit()

    await process_amc_renewals(db_session, today=old_amc.end_date - timedelta(days=5))
    await db_session.commit()

    old_detail = (await async_client.get(f"{BASE}/amcs/{old_id}")).json()
    quote_id = old_detail["renewal_quotation_id"]
    assert quote_id is not None

    q_res = await async_client.get(f"{BASE}/quotations/{quote_id}")
    quote = q_res.json()
    for action in ("submit", "send", "accept"):
        quote = (await _act(async_client, quote, action)).json()

    contracts_before = len((await db_session.execute(select(Contract))).scalars().all())
    next_start = old_amc.end_date + timedelta(days=1)
    created = await async_client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": quote["id"],
            "contract_type": "project",
            "start_date": next_start.isoformat(),
        },
    )
    assert created.status_code == 201, created.text
    contract = created.json()
    assert contract["contract_type"] == "amc"
    assert contract["amc_of"] is not None

    contracts_after = len((await db_session.execute(select(Contract))).scalars().all())
    assert contracts_after == contracts_before + 1

    new_amc_id = contract["amc_of"]["amc_id"]
    new_amc = (await async_client.get(f"{BASE}/amcs/{new_amc_id}")).json()
    assert new_amc["previous_amc_id"] == str(old_id)
    assert new_amc["amc_contract_id"] == contract["id"]

    old_after = (await async_client.get(f"{BASE}/amcs/{old_id}")).json()
    assert old_after["status"] == "renewed"
    assert old_after["renewed_by_amc_id"] == new_amc_id

    ren = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == old_amc.amc_contract_id))
    ).scalars().one()
    assert ren.status == "won"

    # Direct renew endpoint cannot create a duplicate renewal once onboarded.
    second = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_direct_renew_withdraws_open_renewal_quotation_and_makes_one_contract(
    async_client, db_session, fake_documents
):
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    old_id = uuid.UUID(amc_sum["id"])
    old_amc = await db_session.get(Amc, old_id)
    assert old_amc is not None
    terms = dict(old_amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 10, "make_quotation": True}
    old_amc.terms = terms
    await db_session.commit()

    await process_amc_renewals(db_session, today=old_amc.end_date - timedelta(days=5))
    await db_session.commit()

    quote_id = (await async_client.get(f"{BASE}/amcs/{old_id}")).json()["renewal_quotation_id"]
    assert quote_id is not None

    contracts_before = len((await db_session.execute(select(Contract))).scalars().all())
    renewed = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert renewed.status_code == 201, renewed.text
    assert len((await db_session.execute(select(Contract))).scalars().all()) == contracts_before + 1

    quote_after = await db_session.get(Quotation, uuid.UUID(quote_id))
    assert quote_after is not None and quote_after.status == "withdrawn"
    old_after = (await async_client.get(f"{BASE}/amcs/{old_id}")).json()
    assert old_after["renewal_quotation_id"] is None


@pytest.mark.asyncio
async def test_failing_amc_uses_savepoint_and_does_not_stop_other_renewals(
    async_client, db_session, fake_documents, caplog
):
    cat1, _, bad_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    bad_amc = await db_session.get(Amc, uuid.UUID(bad_sum["id"]))
    assert bad_amc is not None
    bad_terms = dict(bad_amc.terms)
    bad_terms["renewal"] = {"reminder_days": 30, "uplift_percent": 0, "make_quotation": True}
    bad_amc.terms = bad_terms

    # Second AMC with its own valid plan/offering enters the same renewal window cleanly.
    _, _, good_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    good_amc = await db_session.get(Amc, uuid.UUID(good_sum["id"]))
    assert good_amc is not None
    good_terms = dict(good_amc.terms)
    good_terms["renewal"] = {"reminder_days": 30, "uplift_percent": 0, "make_quotation": True}
    good_amc.terms = good_terms

    # Remove bad_amc's billed-as offering so creating its renewal quotation raises OfferingNotFoundError.
    bad_plan = await db_session.get(AmcPlan, bad_amc.plan_id)
    assert bad_plan is not None
    bad_plan.billed_as_offering_id = uuid.uuid4()
    await db_session.commit()

    window_day = good_amc.end_date - timedelta(days=5)
    bad_amc_no = bad_amc.amc_no
    with caplog.at_level("WARNING"):
        counts = await process_amc_renewals(db_session, today=window_day)
    await db_session.commit()

    assert counts["expiring"] == 1
    assert bad_amc_no in caplog.text

    await db_session.refresh(bad_amc)
    await db_session.refresh(good_amc)
    assert bad_amc.status == "active"
    assert good_amc.status == "expiring"

    # Bad AMC's partial opportunity from inside its savepoint was rolled back.
    bad_opps = (
        await db_session.execute(select(Opportunity).where(Opportunity.name == f"Renewal of {bad_amc_no}"))
    ).scalars().all()
    assert bad_opps == []


@pytest.mark.asyncio
async def test_amc_with_invalid_stored_terms_does_not_stop_the_sweep(
    async_client, db_session, fake_documents, caplog
):
    """S4: an AMC whose stored terms no longer validate is skipped and logged; the others still move on."""
    _, _, bad_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    bad_amc = await db_session.get(Amc, uuid.UUID(bad_sum["id"]))
    bad_amc.terms = {**bad_amc.terms, "term_months": "not a number"}

    _, _, good_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    good_amc = await db_session.get(Amc, uuid.UUID(good_sum["id"]))
    good_amc.terms = {**good_amc.terms, "renewal": {"reminder_days": 30, "uplift_percent": 0, "make_quotation": False}}
    await db_session.commit()

    bad_amc_no = bad_amc.amc_no
    with caplog.at_level("WARNING"):
        counts = await process_amc_renewals(db_session, today=good_amc.end_date - timedelta(days=5))
    await db_session.commit()

    assert counts["expiring"] == 1
    assert bad_amc_no in caplog.text
    await db_session.refresh(bad_amc)
    await db_session.refresh(good_amc)
    assert bad_amc.status == "active"
    assert good_amc.status == "expiring"


@pytest.mark.asyncio
async def test_unowned_amc_renewal_never_uses_customer_id_as_owner(
    async_client, db_session, fake_documents
):
    _, _, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    amc = await db_session.get(Amc, uuid.UUID(amc_sum["id"]))
    assert amc is not None
    client = await db_session.get(Client, amc.client_id)
    assert client is not None

    # Remove user owners from both AMC and customer record.
    amc.owner_user_id = None
    client.owner_user_id = SYSTEM_USER_ID
    terms = dict(amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 0, "make_quotation": True}
    amc.terms = terms
    await db_session.commit()

    assert _resolve_renewal_owner(amc, None) == (None, SYSTEM_USER_ID)
    assert _resolve_renewal_owner(amc, client) == (None, SYSTEM_USER_ID)

    await process_amc_renewals(db_session, today=amc.end_date - timedelta(days=5))
    await db_session.commit()

    ren = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == amc.amc_contract_id))
    ).scalars().one()
    assert ren.owner_user_id == SYSTEM_USER_ID
    assert ren.owner_user_id != amc.client_id

    opp = await db_session.get(Opportunity, ren.new_opportunity_id)
    assert opp is not None
    assert opp.owner_user_id == SYSTEM_USER_ID
    assert opp.owner_user_id != amc.client_id

    task_outbox = (
        await db_session.execute(
            select(Outbox).where(
                Outbox.aggregate_type == "amc",
                Outbox.aggregate_id == amc.id,
                Outbox.event_type == UPSERT_EVENT,
            )
        )
    ).scalars().one()
    assert task_outbox.payload.get("assignee_user_id") is None
    assert task_outbox.payload["assignee_rule"] == {"type": "record_owner"}


async def _accept_renewal_quote(async_client, db_session, fake_documents, *, offering=None, plan_period=None):
    """Onboard an AMC, run the sweep so it drafts a renewal quotation, and accept that quotation.

    `offering` overrides the AMC offering's billing fields before the renewal quotation copies them; `plan_period`
    changes the plan's current billing period. Returns the old AMC and the accepted renewal quotation.
    """
    from models.amc import AmcPlanVersion
    from models.offering import Offering

    _cat, _sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    old_amc = await db_session.get(Amc, uuid.UUID(amc_sum["id"]))
    terms = dict(old_amc.terms)
    terms["renewal"] = {"reminder_days": 30, "uplift_percent": 10, "make_quotation": True}
    old_amc.terms = terms
    plan = await db_session.get(AmcPlan, old_amc.plan_id)
    if offering:
        off = await db_session.get(Offering, plan.billed_as_offering_id)
        for field, value in offering.items():
            setattr(off, field, value)
    if plan_period:
        version = (
            await db_session.execute(
                select(AmcPlanVersion).where(
                    AmcPlanVersion.plan_id == plan.id, AmcPlanVersion.version_no == plan.current_version
                )
            )
        ).scalar_one()
        version.terms = {**version.terms, "billing_period": plan_period}
    await db_session.commit()

    await process_amc_renewals(db_session, today=old_amc.end_date - timedelta(days=5))
    await db_session.commit()

    quote_id = (await async_client.get(f"{BASE}/amcs/{old_amc.id}")).json()["renewal_quotation_id"]
    quote = (await async_client.get(f"{BASE}/quotations/{quote_id}")).json()
    for action in ("submit", "send", "accept"):
        quote = (await _act(async_client, quote, action)).json()
    return old_amc, quote


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offering", "plan_period"),
    [
        ({"billing_model": "recurring", "billing_period": "month"}, None),
        ({"billing_model": "one_time", "billing_period": None}, None),
        (None, "year"),
        (None, "month"),
    ],
    ids=["monthly-recurring-offering", "one-time-offering", "yearly-plan", "monthly-plan"],
)
async def test_renewal_quotation_contract_bills_on_the_plan_fee_term(
    async_client, db_session, fake_documents, offering, plan_period
):
    """S1: the renewal contract bills the AMC price once per term, split by the plan's period, whatever the
    offering's own billing terms are and whatever payment terms the request sends."""
    from models.amc import AmcPlanVersion
    from models.contract import ContractPaymentTerm
    from services.amc_plans import PERIOD_MONTHS

    old_amc, quote = await _accept_renewal_quote(
        async_client, db_session, fake_documents, offering=offering, plan_period=plan_period
    )
    line = (
        await db_session.execute(select(QuotationItem).where(QuotationItem.quotation_id == uuid.UUID(quote["id"])))
    ).scalars().one()

    created = await async_client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": quote["id"],
            "contract_type": "project",
            "start_date": (old_amc.end_date + timedelta(days=1)).isoformat(),
            "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
        },
    )
    assert created.status_code == 201, created.text
    contract = created.json()
    assert contract["contract_type"] == "amc"

    terms = (
        await db_session.execute(
            select(ContractPaymentTerm).where(ContractPaymentTerm.contract_id == uuid.UUID(contract["id"]))
        )
    ).scalars().all()
    plan = await db_session.get(AmcPlan, old_amc.plan_id)
    plan_terms = (
        await db_session.execute(
            select(AmcPlanVersion.terms).where(
                AmcPlanVersion.plan_id == plan.id, AmcPlanVersion.version_no == plan.current_version
            )
        )
    ).scalar_one()
    period = plan_terms["billing_period"]
    assert period == (plan_period or period)
    periods = plan_terms["term_months"] // PERIOD_MONTHS[period]

    assert len(terms) == 1
    term = terms[0]
    assert term.trigger_type == "recurring"
    assert term.billing_period == period
    assert term.quotation_line_no == line.line_no
    assert term.prorate is False
    assert float(term.amount) == pytest.approx(round(float(line.net_price) / periods, 2))

    new_amc = (await async_client.get(f"{BASE}/amcs/{contract['amc_of']['amc_id']}")).json()
    assert float(new_amc["price"]["amount"]) == pytest.approx(float(line.net_price))


@pytest.mark.asyncio
async def test_renewal_quotation_with_extra_lines_is_refused(async_client, db_session, fake_documents):
    """S1: only the AMC line can be billed on the plan's fee, so a renewal quotation with more lines is refused."""
    old_amc, quote = await _accept_renewal_quote(async_client, db_session, fake_documents)
    line = (
        await db_session.execute(select(QuotationItem).where(QuotationItem.quotation_id == uuid.UUID(quote["id"])))
    ).scalars().one()
    db_session.add(
        QuotationItem(
            quotation_id=line.quotation_id,
            offering_id=line.offering_id,
            line_no=line.line_no + 1,
            description="Extra",
            quantity=1,
            unit_price=100,
            discount_pct=0,
            gst_rate=0,
            net_price=100,
            billing_model="one_time",
            line_total=100,
        )
    )
    await db_session.commit()

    contracts_before = len((await db_session.execute(select(Contract))).scalars().all())
    res = await async_client.post(
        f"{BASE}/contracts",
        json={"quotation_id": quote["id"], "contract_type": "project", "start_date": old_amc.end_date.isoformat()},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"]["code"] == "AMC_CHOICE_INVALID"
    assert len((await db_session.execute(select(Contract))).scalars().all()) == contracts_before
