"""Tests for AMC plans (A2): versioning, offering & terms validation, settings in-use protection, If-Match, retire, isolation, guards."""

import uuid

import httpx
import pytest

from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.offering import Offering
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

BASE = "/api/revenue/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


async def _make_offering(
    db_session,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    code: str = "AMC-SVC",
    product_line: str = "amc",
    status: str = "active",
) -> Offering:
    off = Offering(
        organization_id=org_id,
        code=code,
        name=f"Offering {code}",
        sac_code="998719",
        tax_category_code="gst_18",
        unit="year",
        billing_model="recurring",
        list_price=12000,
        product_line=product_line,
        status=status,
    )
    db_session.add(off)
    await db_session.commit()
    return off


def _base_terms(**overrides) -> dict:
    terms = {
        "coverage_type": "comprehensive",
        "term_months": 12,
        "start_rule": {"type": "with_sale", "months": None},
        "billing_period": "year",
        "bill_timing": "advance",
        "covers": "devices",
        "pricing": {"type": "flat", "amount": {"amount": 15000, "currency": "INR"}, "percent": None},
        "service_hours": "business_hours",
        "service_levels": [
            {"priority": "critical", "response_hours": 4, "resolution_hours": 24, "on_site": True}
        ],
        "entitlements": [
            {
                "kind": "preventive_visit",
                "quantity": 4,
                "per": "term",
                "overage_price": {"amount": 1500, "currency": "INR"},
            },
            {"kind": "breakdown_call", "quantity": None, "per": "term", "overage_price": None},
        ],
        "exclusions": ["consumables", "physical_damage"],
        "extra_exclusions": ["Damage from lightning"],
        "renewal": {"reminder_days": 30, "uplift_percent": 5, "make_quotation": True},
        "notes": "Standard gold AMC",
    }
    terms.update(overrides)
    return terms


@pytest.mark.asyncio
async def test_create_edit_versioning_and_retire(async_client, db_session):
    amc_off = await _make_offering(db_session)

    created = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": "AMC-GOLD",
            "name": "Gold AMC",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(),
            "attributes": {"tier": "gold"},
        },
    )
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["code"] == "AMC-GOLD"
    assert plan["current_version"] == 1
    assert plan["version"] == 1
    assert plan["billed_as"]["sac_code"] == "998719"
    assert plan["terms"]["pricing"]["amount"]["amount"] == "15000.00"

    # Duplicate code refused
    dup = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": "amc-gold",
            "name": "Duplicate",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(),
        },
    )
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "DUPLICATE_CODE"

    # Edit only the name -> no new version, version bumps to 2
    name_edit = await async_client.put(
        f"{BASE}/amc-plans/{plan['id']}",
        headers={"If-Match": '"1"'},
        json={
            "name": "Gold AMC Plus",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(),
            "attributes": {"tier": "gold"},
        },
    )
    assert name_edit.status_code == 200, name_edit.text
    assert name_edit.json()["current_version"] == 1
    assert name_edit.json()["version"] == 2
    assert name_edit.json()["name"] == "Gold AMC Plus"

    # Edit terms -> creates version 2, version 1 remains readable
    terms_edit = await async_client.put(
        f"{BASE}/amc-plans/{plan['id']}",
        headers={"If-Match": '"2"'},
        json={
            "name": "Gold AMC Plus",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(
                pricing={"type": "flat", "amount": {"amount": 18000, "currency": "INR"}, "percent": None}
            ),
            "attributes": {"tier": "gold"},
        },
    )
    assert terms_edit.status_code == 200, terms_edit.text
    assert terms_edit.json()["current_version"] == 2
    assert terms_edit.json()["version"] == 3

    detail = await async_client.get(f"{BASE}/amc-plans/{plan['id']}")
    assert detail.status_code == 200
    assert [v["version_no"] for v in detail.json()["versions"]] == [2, 1]

    v1 = await async_client.get(f"{BASE}/amc-plans/{plan['id']}/versions/1")
    assert v1.status_code == 200
    assert v1.json()["terms"]["pricing"]["amount"]["amount"] == "15000.00"

    # List does not include versions
    listed = await async_client.get(f"{BASE}/amc-plans", params={"q": "Gold"})
    assert listed.status_code == 200
    assert len(listed.json()["data"]) == 1
    assert "versions" not in listed.json()["data"][0]

    # Stale If-Match / missing If-Match
    assert (
        await async_client.patch(
            f"{BASE}/amc-plans/{plan['id']}",
            json={"status": "retired"},
        )
    ).status_code == 428
    assert (
        await async_client.patch(
            f"{BASE}/amc-plans/{plan['id']}",
            headers={"If-Match": '"2"'},
            json={"status": "retired"},
        )
    ).status_code == 412

    # Retire and reactivate
    retired = await async_client.patch(
        f"{BASE}/amc-plans/{plan['id']}",
        headers={"If-Match": '"3"'},
        json={"status": "retired"},
    )
    assert retired.status_code == 200
    assert retired.json()["status"] == "retired"
    assert (
        await async_client.get(f"{BASE}/amc-plans", params={"status": "active"})
    ).json()["data"] == []

    # Setting keys used by the plan cannot be deleted or have unit/counted_by changed, only deactivated.
    del_in_use = await async_client.put(
        f"{BASE}/amc-settings/coverage-types",
        json={"items": [{"key": "labour_only", "label": "Labour only"}]},
    )
    assert del_in_use.status_code == 409
    assert del_in_use.json()["detail"]["code"] == "AMC_SETTING_IN_USE"
    assert "comprehensive" in del_in_use.json()["detail"]["meta"]["keys"]

    change_unit = await async_client.put(
        f"{BASE}/amc-settings/entitlement-kinds",
        json={
            "items": [
                {"key": "preventive_visit", "label": "Preventive visit", "unit": "hour", "counted_by": "visits"},
                {"key": "breakdown_call", "label": "Breakdown call", "unit": "call", "counted_by": "tickets"},
            ]
        },
    )
    assert change_unit.status_code == 409
    assert change_unit.json()["detail"]["code"] == "AMC_SETTING_IN_USE"
    assert "preventive_visit" in change_unit.json()["detail"]["meta"]["keys"]


@pytest.mark.asyncio
async def test_plan_offering_and_terms_validation(async_client, db_session):
    amc_off = await _make_offering(db_session, code="AMC-OK")
    hw_off = await _make_offering(db_session, code="HW-1", product_line="hardware")
    retired_off = await _make_offering(db_session, code="AMC-OLD", status="retired")
    other_org_off = await _make_offering(db_session, org_id=OTHER_ORG_ID, code="AMC-OTHER")

    for bad_off in (uuid.uuid4(), hw_off.id, retired_off.id, other_org_off.id):
        res = await async_client.post(
            f"{BASE}/amc-plans",
            json={
                "code": f"P-{uuid.uuid4().hex[:6]}",
                "name": "Bad Off",
                "billed_as_offering_id": str(bad_off),
                "terms": _base_terms(),
            },
        )
        assert res.status_code == 422
        assert res.json()["detail"]["code"] == "AMC_PLAN_OFFERING_INVALID"

    # Term months not divisible by billing period (14 months / year=12)
    bad_term = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": "BAD-TERM",
            "name": "Bad Term",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(term_months=14, billing_period="year"),
        },
    )
    assert bad_term.status_code == 422
    assert bad_term.json()["detail"]["code"] == "AMC_PLAN_TERMS_INVALID"
    assert bad_term.json()["detail"]["meta"]["field"] == "term_months"

    # Duplicate SLA priority
    dup_sla = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": "BAD-SLA",
            "name": "Bad SLA",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(
                service_levels=[
                    {"priority": "high", "response_hours": 4, "resolution_hours": 24, "on_site": True},
                    {"priority": "high", "response_hours": 8, "resolution_hours": 48, "on_site": False},
                ]
            ),
        },
    )
    assert dup_sla.status_code == 422
    assert dup_sla.json()["detail"]["code"] == "AMC_PLAN_TERMS_INVALID"

    # Deactivate a coverage type -> new plan using it is refused
    settings = (await async_client.get(f"{BASE}/amc-settings")).json()
    updated_cov = [{**item, "active": False} if item["key"] == "software_support" else item for item in settings["coverage_types"]]
    await async_client.put(f"{BASE}/amc-settings/coverage-types", json={"items": updated_cov})

    inactive_cov = await async_client.post(
        f"{BASE}/amc-plans",
        json={
            "code": "INACTIVE-COV",
            "name": "Inactive Cov",
            "billed_as_offering_id": str(amc_off.id),
            "terms": _base_terms(coverage_type="software_support"),
        },
    )
    assert inactive_cov.status_code == 422
    assert inactive_cov.json()["detail"]["code"] == "AMC_PLAN_TERMS_INVALID"
    assert inactive_cov.json()["detail"]["meta"]["field"] == "coverage_type"


@pytest.mark.asyncio
async def test_plan_tenant_isolation_and_permissions(db_session):
    amc_off = await _make_offering(db_session)
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            def as_user(*codes: str, org_id: uuid.UUID = TEST_ORG_ID) -> httpx.AsyncClient:
                acting["actor"] = Actor(
                    user_id=TEST_USER_ID,
                    organization_id=org_id,
                    user_type="employee",
                    name="Someone",
                    permissions=frozenset(codes),
                )
                return client

            mgr = as_user(permissions.AMC_PLAN_MANAGE, permissions.AMC_READ)
            created = await mgr.post(
                f"{BASE}/amc-plans",
                json={
                    "code": "AMC-SILVER",
                    "name": "Silver",
                    "billed_as_offering_id": str(amc_off.id),
                    "terms": _base_terms(),
                },
            )
            assert created.status_code == 201
            plan_id = created.json()["id"]

            # Offering reader can read AMC plans (needed on offerings / onboarding pages)
            off_reader = as_user("revenue.offering.read")
            assert (await off_reader.get(f"{BASE}/amc-plans")).status_code == 200
            assert (await off_reader.get(f"{BASE}/amc-plans/{plan_id}")).status_code == 200
            assert (await off_reader.get(f"{BASE}/amc-plans/{plan_id}/versions/1")).status_code == 200

            # Unrelated user gets 403
            unrelated = as_user(permissions.CLIENT_READ)
            assert (await unrelated.get(f"{BASE}/amc-plans")).status_code == 403
            assert (
                await unrelated.post(
                    f"{BASE}/amc-plans",
                    json={"code": "X", "name": "X", "billed_as_offering_id": str(amc_off.id), "terms": _base_terms()},
                )
            ).status_code == 403

            # Other org gets 404
            other_org = as_user(permissions.AMC_READ, org_id=OTHER_ORG_ID)
            assert (await other_org.get(f"{BASE}/amc-plans/{plan_id}")).status_code == 404
            assert (await other_org.get(f"{BASE}/amc-plans")).json()["data"] == []
    finally:
        app.dependency_overrides.clear()
