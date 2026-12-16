"""Tests for A3: AMC options on offerings and quotation AMC choices."""

import uuid

import httpx
import pytest

from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.client import Client
from models.offering import Offering
from models.opportunity import Opportunity
from models.quotation import Quotation, QuotationItem
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_amc_plans import _base_terms, _make_offering

BASE = "/api/revenue/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


async def _create_plan(client: httpx.AsyncClient, amc_offering_id: uuid.UUID, code: str, name: str, terms: dict) -> dict:
    res = await client.post(
        f"{BASE}/amc-plans",
        json={
            "code": code,
            "name": name,
            "billed_as_offering_id": str(amc_offering_id),
            "terms": terms,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


@pytest.mark.asyncio
async def test_offering_amc_options_rules_and_response(async_client, db_session):
    amc_off = await _make_offering(db_session, code="AMC-BILL")
    cctv_off = await _make_offering(db_session, code="CCTV-1", product_line="hardware")
    other_amc_off = await _make_offering(db_session, org_id=OTHER_ORG_ID, code="AMC-OTHER")

    gold = await _create_plan(async_client, amc_off.id, "AMC-GOLD", "Gold AMC", _base_terms())
    silver = await _create_plan(async_client, amc_off.id, "AMC-SILVER", "Silver AMC", _base_terms())
    retired_plan = await _create_plan(async_client, amc_off.id, "AMC-OLD", "Old AMC", _base_terms())
    await async_client.patch(
        f"{BASE}/amc-plans/{retired_plan['id']}",
        headers={"If-Match": '"1"'},
        json={"status": "retired"},
    )

    # Create a plan in other org directly via header
    other_plan = (
        await async_client.post(
            f"{BASE}/amc-plans",
            headers={"X-Organization-Id": str(OTHER_ORG_ID)},
            json={
                "code": "AMC-O",
                "name": "Other Plan",
                "billed_as_offering_id": str(other_amc_off.id),
                "terms": _base_terms(),
            },
        )
    ).json()

    # AMC offering itself cannot carry AMC options
    amc_self = await async_client.put(
        f"{BASE}/offerings/{amc_off.id}/amc-options",
        json={"requirement": "optional", "options": [{"plan_id": gold["id"], "is_default": True}]},
    )
    assert amc_self.status_code == 422
    assert amc_self.json()["detail"]["code"] == "AMC_OPTIONS_INVALID"

    # none with options refused
    none_with_opts = await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={"requirement": "none", "options": [{"plan_id": gold["id"], "is_default": False}]},
    )
    assert none_with_opts.status_code == 422
    assert none_with_opts.json()["detail"]["code"] == "AMC_OPTIONS_INVALID"

    # optional/required without options refused
    empty_req = await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={"requirement": "required", "options": []},
    )
    assert empty_req.status_code == 422
    assert empty_req.json()["detail"]["code"] == "AMC_OPTIONS_INVALID"

    # two defaults refused
    two_defaults = await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={
            "requirement": "optional",
            "options": [
                {"plan_id": gold["id"], "is_default": True},
                {"plan_id": silver["id"], "is_default": True},
            ],
        },
    )
    assert two_defaults.status_code == 422
    assert two_defaults.json()["detail"]["code"] == "AMC_OPTIONS_INVALID"

    # retired plan or other-org plan refused
    for bad_plan_id in (retired_plan["id"], other_plan["id"]):
        bad = await async_client.put(
            f"{BASE}/offerings/{cctv_off.id}/amc-options",
            json={"requirement": "optional", "options": [{"plan_id": bad_plan_id, "is_default": False}]},
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "AMC_OPTIONS_INVALID"

    # Valid save
    saved = await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={
            "requirement": "optional",
            "options": [
                {"plan_id": gold["id"], "is_default": True},
                {"plan_id": silver["id"], "is_default": False},
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    off_body = saved.json()
    assert off_body["amc_requirement"] == "optional"
    assert [(o["code"], o["is_default"]) for o in off_body["amc_options"]] == [
        ("AMC-GOLD", True),
        ("AMC-SILVER", False),
    ]

    # Plan now reports used_by_offerings == 1
    gold_detail = (await async_client.get(f"{BASE}/amc-plans/{gold['id']}")).json()
    assert gold_detail["used_by_offerings"] == 1

    # Clearing to none works
    cleared = await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={"requirement": "none", "options": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["amc_requirement"] == "none"
    assert cleared.json()["amc_options"] == []


@pytest.mark.asyncio
async def test_quotation_amc_choices_pricing_dates_and_retired_filtered(async_client, db_session):
    amc_off = await _make_offering(db_session, code="AMC-BILL-2")
    cctv_off = await _make_offering(db_session, code="CCTV-2", product_line="hardware")
    cable_off = await _make_offering(db_session, code="CABLE-1", product_line="hardware")

    flat_plan = await _create_plan(
        async_client,
        amc_off.id,
        "AMC-FLAT",
        "Flat AMC",
        _base_terms(
            start_rule={"type": "with_sale", "months": None},
            pricing={"type": "flat", "amount": {"amount": 10000, "currency": "INR"}, "percent": None},
        ),
    )
    per_item_plan = await _create_plan(
        async_client,
        amc_off.id,
        "AMC-ITEM",
        "Per Item AMC",
        _base_terms(
            start_rule={"type": "after_months", "months": 12},
            pricing={"type": "per_item", "amount": {"amount": 1200, "currency": "INR"}, "percent": None},
        ),
    )
    pct_plan = await _create_plan(
        async_client,
        amc_off.id,
        "AMC-PCT",
        "Percent AMC",
        _base_terms(
            term_months=24,
            billing_period="year",
            start_rule={"type": "after_months", "months": 6},
            pricing={"type": "percent_of_line", "amount": None, "percent": 5.0},
        ),
    )
    will_retire = await _create_plan(async_client, amc_off.id, "AMC-RET", "Will Retire", _base_terms())

    await async_client.put(
        f"{BASE}/offerings/{cctv_off.id}/amc-options",
        json={
            "requirement": "optional",
            "options": [
                {"plan_id": flat_plan["id"], "is_default": False},
                {"plan_id": per_item_plan["id"], "is_default": True},
                {"plan_id": pct_plan["id"], "is_default": False},
                {"plan_id": will_retire["id"], "is_default": False},
            ],
        },
    )
    # Retire will_retire AFTER attaching it — choices must omit it.
    await async_client.patch(
        f"{BASE}/amc-plans/{will_retire['id']}",
        headers={"If-Match": '"1"'},
        json={"status": "retired"},
    )

    client = Client(
        organization_id=TEST_ORG_ID,
        code="C-AMC-1",
        name="Acme Corp",
        client_type="company",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()
    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        name="CCTV Deal",
        status="open",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(opp)
    await db_session.flush()
    quote = Quotation(
        organization_id=TEST_ORG_ID,  # note: Quotation has no organization_id? Check model!
        opportunity_id=opp.id,
        client_id=client.id,
        quote_no="QT-2026-0001",
        revision_no=1,
        currency="INR",
        status="accepted",
    ) if hasattr(Quotation, "organization_id") else Quotation(
        opportunity_id=opp.id,
        client_id=client.id,
        quote_no="QT-2026-0001",
        revision_no=1,
        currency="INR",
        status="accepted",
    )
    db_session.add(quote)
    await db_session.flush()

    db_session.add_all(
        [
            QuotationItem(
                quotation_id=quote.id,
                offering_id=cctv_off.id,
                line_no=1,
                description="CCTV camera supply",
                quantity=16,
                unit="unit",
                unit_price=24000,
                discount_pct=0,
                gst_rate=18,
                net_price=384000,
                billing_model="one_time",
                line_total=453120,
            ),
            QuotationItem(
                quotation_id=quote.id,
                offering_id=cable_off.id,
                line_no=2,
                description="Cat6 cabling",
                quantity=100,
                unit="unit",
                unit_price=50,
                discount_pct=0,
                gst_rate=18,
                net_price=5000,
                billing_model="one_time",
                line_total=5900,
            ),
        ]
    )
    await db_session.commit()

    res = await async_client.get(
        f"{BASE}/quotations/{quote.id}/amc-choices",
        params={"start_date": "2026-12-16"},
    )
    assert res.status_code == 200, res.text
    lines = res.json()["lines"]
    # Line 2 (cable_off, amc_requirement == 'none') is left out
    assert len(lines) == 1
    line = lines[0]
    assert line["quotation_line_no"] == 1
    assert line["line_value"]["amount"] == "384000.00"
    assert [o["code"] for o in line["options"]] == ["AMC-FLAT", "AMC-ITEM", "AMC-PCT"]

    flat_opt, item_opt, pct_opt = line["options"]
    assert flat_opt["price"]["amount"] == "10000.00"
    assert (flat_opt["start_date"], flat_opt["end_date"]) == ("2026-12-16", "2027-12-15")
    assert "Comprehensive" in flat_opt["summary"]
    assert "4-hour response" in flat_opt["summary"]

    # 1200 * 16 = 19200, starts after 12 months
    assert item_opt["price"]["amount"] == "19200.00"
    assert (item_opt["start_date"], item_opt["end_date"]) == ("2027-12-16", "2028-12-15")

    # 5% of 384000 = 19200, starts after 6 months, 24-month term
    assert pct_opt["price"]["amount"] == "19200.00"
    assert (pct_opt["start_date"], pct_opt["end_date"]) == ("2027-06-16", "2029-06-15")

    # Tenant isolation
    other = await async_client.get(
        f"{BASE}/quotations/{quote.id}/amc-choices",
        headers={"X-Organization-Id": str(OTHER_ORG_ID)},
    )
    assert other.status_code == 404


@pytest.mark.asyncio
async def test_amc_options_and_choices_permissions(db_session):
    cctv_off = await _make_offering(db_session, code="CCTV-PERM", product_line="hardware")
    client = Client(
        organization_id=TEST_ORG_ID,
        code="C-PERM",
        name="Perm Client",
        client_type="company",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()
    quote = Quotation(
        opportunity_id=None,
        client_id=client.id,
        quote_no="QT-PERM",
        revision_no=1,
        currency="INR",
        status="accepted",
    )
    db_session.add(quote)
    await db_session.commit()

    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            def as_user(*codes: str) -> httpx.AsyncClient:
                acting["actor"] = Actor(
                    user_id=TEST_USER_ID,
                    organization_id=TEST_ORG_ID,
                    user_type="employee",
                    name="Someone",
                    permissions=frozenset(codes),
                )
                return http

            unrelated = as_user(permissions.CLIENT_READ)
            assert (
                await unrelated.put(
                    f"{BASE}/offerings/{cctv_off.id}/amc-options",
                    json={"requirement": "none", "options": []},
                )
            ).status_code == 403
            assert (await unrelated.get(f"{BASE}/quotations/{quote.id}/amc-choices")).status_code == 403

            contract_writer = as_user("revenue.contract.write")
            assert (await contract_writer.get(f"{BASE}/quotations/{quote.id}/amc-choices")).status_code == 200

            opp_reader = as_user("revenue.opportunity.read")
            assert (await opp_reader.get(f"{BASE}/quotations/{quote.id}/amc-choices")).status_code == 200

            manager = as_user(permissions.AMC_PLAN_MANAGE)
            assert (
                await manager.put(
                    f"{BASE}/offerings/{cctv_off.id}/amc-options",
                    json={"requirement": "none", "options": []},
                )
            ).status_code == 200
    finally:
        app.dependency_overrides.clear()
