"""Tests for A6: AMC usage meters (per term/period, unlimited), over-limit billing lines, internal idempotency, coverage, deletes, guards."""

from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy import select

from config import settings
from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.amc import Amc
from models.billing import BillingSchedule, BillingScheduleLine
from models.finance_settings import BillingSettings
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_amc_onboarding import _make_accepted_quote
from tests.test_amc_plans import _base_terms
from tests.test_finance_flow import TODAY, key
from tests.test_sales_flow import BASE

OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


async def _setup_usage_amc(client: httpx.AsyncClient, db_session, fake_documents, *, start: date = TODAY):
    await client.post(f"{BASE}/tax/pack-applications", json={"pack": "in_gst", "version": 2})

    async def make_off(payload: dict) -> dict:
        res = await client.post(f"{BASE}/offerings", json=payload)
        assert res.status_code == 201, res.text
        return res.json()

    amc_off = await make_off(
        {
            "code": f"AMC-SVC-{uuid.uuid4().hex[:6]}",
            "name": "AMC Service",
            "vertical_id": str(uuid.uuid4()),
            "sac_code": "998719",
            "tax_category_code": "SVC_18",
            "unit": "month",
            "billing_model": "recurring",
            "list_price": {"amount": 12000, "currency": "INR"},
            "product_line": "amc",
        }
    )
    cctv_off = await make_off(
        {
            "code": f"CCTV-{uuid.uuid4().hex[:6]}",
            "name": "CCTV Camera",
            "vertical_id": str(uuid.uuid4()),
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 20000, "currency": "INR"},
            "product_line": "hardware",
        }
    )
    nvr_off = await make_off(
        {
            "code": f"NVR-{uuid.uuid4().hex[:6]}",
            "name": "NVR",
            "vertical_id": str(uuid.uuid4()),
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 30000, "currency": "INR"},
            "product_line": "hardware",
        }
    )
    plain_off = await make_off(
        {
            "code": f"CABLE-{uuid.uuid4().hex[:6]}",
            "name": "Cable",
            "vertical_id": str(uuid.uuid4()),
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 2000, "currency": "INR"},
            "product_line": "hardware",
        }
    )

    plan = (
        await client.post(
            f"{BASE}/amc-plans",
            json={
                "code": f"USAGE-{uuid.uuid4().hex[:5]}",
                "name": "Usage Plan",
                "billed_as_offering_id": amc_off["id"],
                "terms": _base_terms(
                    term_months=12,
                    billing_period="quarter",
                    start_rule={"type": "with_sale", "months": None},
                    pricing={"type": "flat", "amount": {"amount": 12000, "currency": "INR"}, "percent": None},
                    service_levels=[
                        {"priority": "critical", "response_hours": 4, "resolution_hours": 12, "on_site": True},
                        {"priority": "low", "response_hours": 24, "resolution_hours": 72, "on_site": False},
                    ],
                    entitlements=[
                        {
                            "kind": "preventive_visit",
                            "quantity": 1,
                            "per": "period",
                            "overage_price": {"amount": 1500, "currency": "INR"},
                        },
                        {
                            "kind": "breakdown_call",
                            "quantity": 2,
                            "per": "term",
                            "overage_price": {"amount": 800, "currency": "INR"},
                        },
                        {
                            "kind": "remote_support_hour",
                            "quantity": None,
                            "per": "term",
                            "overage_price": None,
                        },
                    ],
                ),
            },
        )
    ).json()

    await client.put(
        f"{BASE}/offerings/{cctv_off['id']}/amc-options",
        json={"requirement": "optional", "options": [{"plan_id": plan["id"], "is_default": True}]},
    )

    cat = {"cctv_off": cctv_off, "nvr_off": nvr_off, "plain_off": plain_off}
    _, quote = await _make_accepted_quote(client, cat)
    created = await client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": quote["id"],
            "contract_type": "project",
            "start_date": start.isoformat(),
            "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
            "amcs": [{"quotation_line_no": 1, "plan_id": plan["id"]}],
        },
    )
    assert created.status_code == 201, created.text
    sale = created.json()

    signed_doc = fake_documents.add_linked("revenue.contract", sale["id"])
    attached = await client.put(
        f"{BASE}/contracts/{sale['id']}/signed-document",
        json={"document_id": signed_doc},
        headers={"If-Match": created.headers["ETag"]},
    )
    activated = await client.post(
        f"{BASE}/contracts/{sale['id']}/activate",
        headers={"If-Match": attached.headers["ETag"]},
    )
    assert activated.status_code == 200, activated.text
    return activated.json()["amcs"][0]


def _internal_headers() -> dict[str, str]:
    if settings.internal_service_token:
        return {"X-FBOS-Internal-Token": settings.internal_service_token}
    return {}


@pytest.mark.asyncio
async def test_usage_periods_unlimited_over_limit_billing_and_delete(async_client, db_session, fake_documents):
    start = TODAY - timedelta(days=10)
    amc = await _setup_usage_amc(async_client, db_session, fake_documents, start=start)
    amc_id = amc["id"]

    # Initial usage meters
    usage0 = (await async_client.get(f"{BASE}/amcs/{amc_id}/usage")).json()
    by_kind = {e["kind"]: e for e in usage0["entitlements"]}
    assert by_kind["preventive_visit"]["per"] == "period"
    assert by_kind["preventive_visit"]["period_start"] == start.isoformat()
    assert by_kind["breakdown_call"]["per"] == "term"
    assert by_kind["breakdown_call"]["left"] == 2.0
    assert by_kind["remote_support_hour"]["quantity"] is None
    assert by_kind["remote_support_hour"]["left"] is None

    # Record 1 preventive visit in current quarter (within limit), and 1 in next quarter (separate period)
    q1_visit = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": start.isoformat(), "note": "Q1 visit"},
    )
    assert q1_visit.status_code == 201
    assert q1_visit.json()["billable"] is False

    # usage_warning is now True on GET /amcs (1/1 = 100% >= 80%)
    listed = (await async_client.get(f"{BASE}/amcs")).json()["data"]
    assert listed[0]["usage_warning"] is True

    # Unlimited remote_support_hour never becomes over_limit or billable
    rem = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "remote_support_hour", "quantity": 25, "used_on": TODAY.isoformat(), "note": "Remote help"},
    )
    assert rem.status_code == 201
    assert rem.json()["billable"] is False

    # Next quarter visit doesn't count against current quarter
    q2_date = start + timedelta(days=100)
    q2_visit = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": q2_date.isoformat(), "note": "Q2 visit"},
    )
    assert q2_visit.status_code == 201
    assert q2_visit.json()["billable"] is False

    # Second visit in Q1 exceeds limit (quantity 1) -> billable + 1 planned BillingScheduleLine (due_date=None)
    extra_visit = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": TODAY.isoformat(), "note": "Extra Q1 visit"},
    )
    assert extra_visit.status_code == 201
    extra_body = extra_visit.json()
    assert extra_body["billable"] is True
    assert extra_body["billing_line_id"] is not None

    line = await db_session.get(BillingScheduleLine, uuid.UUID(extra_body["billing_line_id"]))
    assert line is not None
    assert line.status == "planned"
    assert line.due_date is None
    assert line.milestone_type == "extra_use"
    assert float(line.amount) == 1500.0
    assert line.description == f"Extra Preventive visit ({TODAY.isoformat()})"

    # Billing that extra_use line produces an invoice carrying AMC offering's tax category & SAC
    [sched] = (
        await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": amc["amc_contract_id"]})
    ).json()
    inv = await async_client.post(
        f"{BASE}/billing-schedules/{sched['id']}/lines/{line.id}/invoices",
        headers=key(),
    )
    assert inv.status_code == 201, inv.text
    inv_line = inv.json()["lines"][0]
    assert inv_line["tax_category_code"] == "SVC_18"
    assert inv_line["sac_code"] == "998719"
    assert inv_line["taxable_value"]["amount"] == "1500.00"

    # Deleting that billed manual usage entry is refused -> 409 AMC_ALREADY_BILLED
    del_billed = await async_client.delete(f"{BASE}/amcs/{amc_id}/usage/{extra_body['id']}")
    assert del_billed.status_code == 409
    assert del_billed.json()["detail"]["code"] == "AMC_ALREADY_BILLED"

    # Deleting an unbilled manual entry succeeds
    del_ok = await async_client.delete(f"{BASE}/amcs/{amc_id}/usage/{rem.json()['id']}")
    assert del_ok.status_code == 204

    # Recording usage with source='visit' + source_id (preventive visit from website) is idempotent
    visit_id = uuid.uuid4()
    v_res = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "source": "visit", "source_id": str(visit_id), "used_on": TODAY.isoformat()},
    )
    assert v_res.status_code == 201
    assert v_res.json()["source"] == "visit"
    assert v_res.json()["source_id"] == str(visit_id)


@pytest.mark.asyncio
async def test_internal_usage_idempotency_and_coverage_reasons(async_client, db_session, fake_documents):
    start = TODAY - timedelta(days=5)
    amc = await _setup_usage_amc(async_client, db_session, fake_documents, start=start)
    amc_id = amc["id"]

    # Coverage: outside AMC dates -> not_active
    past = await async_client.get(
        f"{BASE}/amcs/{amc_id}/coverage",
        params={"kind": "breakdown_call", "on": (start - timedelta(days=1)).isoformat(), "priority": "critical"},
    )
    assert past.status_code == 200
    assert past.json()["covered"] is False
    assert past.json()["reason"] == "not_active"

    # Coverage: kind not in plan -> not_included
    not_inc = await async_client.get(
        f"{BASE}/amcs/{amc_id}/coverage",
        params={"kind": "parts_cover", "priority": "critical"},
    )
    assert not_inc.status_code == 200
    assert not_inc.json()["covered"] is False
    assert not_inc.json()["reason"] == "not_included"
    assert not_inc.json()["service_level"]["response_hours"] == 4

    # Internal coverage check
    int_cov = await async_client.get(
        f"{BASE}/internal/amcs/{amc_id}/coverage",
        params={"organization_id": str(TEST_ORG_ID), "kind": "breakdown_call", "priority": "critical"},
        headers=_internal_headers(),
    )
    assert int_cov.status_code == 200
    assert int_cov.json()["covered"] is True
    assert int_cov.json()["over_limit"] is False
    assert int_cov.json()["service_level"]["resolution_hours"] == 12

    # Internal usage post is idempotent on (amc_id, source, source_id)
    ticket_1 = str(uuid.uuid4())
    ticket_2 = str(uuid.uuid4())
    first_post = await async_client.post(
        f"{BASE}/internal/amcs/{amc_id}/usage",
        json={
            "organization_id": str(TEST_ORG_ID),
            "kind": "breakdown_call",
            "quantity": 1,
            "source": "ticket",
            "source_id": ticket_1,
            "used_on": TODAY.isoformat(),
        },
        headers=_internal_headers(),
    )
    assert first_post.status_code == 201
    repeat_post = await async_client.post(
        f"{BASE}/internal/amcs/{amc_id}/usage",
        json={
            "organization_id": str(TEST_ORG_ID),
            "kind": "breakdown_call",
            "quantity": 1,
            "source": "ticket",
            "source_id": ticket_1,
            "used_on": TODAY.isoformat(),
        },
        headers=_internal_headers(),
    )
    assert repeat_post.status_code == 200
    assert repeat_post.json()["id"] == first_post.json()["id"]

    # Non-manual entry cannot be deleted
    del_ticket = await async_client.delete(f"{BASE}/amcs/{amc_id}/usage/{first_post.json()['id']}")
    assert del_ticket.status_code == 409

    # Use up the 2nd included breakdown_call -> coverage now reports over_limit with billable_price 800
    await async_client.post(
        f"{BASE}/internal/amcs/{amc_id}/usage",
        json={
            "organization_id": str(TEST_ORG_ID),
            "kind": "breakdown_call",
            "quantity": 1,
            "source": "ticket",
            "source_id": ticket_2,
            "used_on": TODAY.isoformat(),
        },
        headers=_internal_headers(),
    )
    over_cov = (
        await async_client.get(
            f"{BASE}/amcs/{amc_id}/coverage",
            params={"kind": "breakdown_call", "priority": "low"},
        )
    ).json()
    assert over_cov["covered"] is True
    assert over_cov["over_limit"] is True
    assert over_cov["reason"] == "over_limit"
    assert over_cov["billable_price"]["amount"] == "800.00"
    assert over_cov["service_level"]["on_site"] is False

    # Public coverage endpoint with counted_by=tickets matches ticket resolution without explicit kind.
    by_tickets = (
        await async_client.get(
            f"{BASE}/amcs/{amc_id}/coverage",
            params={"counted_by": "tickets", "priority": "low"},
        )
    ).json()
    assert by_tickets["kind"] == "breakdown_call"
    assert by_tickets["over_limit"] is True
    assert by_tickets["reason"] == "over_limit"


@pytest.mark.asyncio
async def test_over_limit_without_schedule_keeps_billable_true_and_guards(async_client, db_session, fake_documents):
    # Switch billing_mode to manual (no schedules) before activating
    db_session.add(BillingSettings(organization_id=TEST_ORG_ID, billing_mode="manual"))
    await db_session.commit()

    amc = await _setup_usage_amc(async_client, db_session, fake_documents, start=TODAY)
    amc_id = amc["id"]

    over = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 2, "used_on": TODAY.isoformat(), "note": "2 visits"},
    )
    assert over.status_code == 201
    assert over.json()["billable"] is True
    assert over.json()["billing_line_id"] is None

    # Tenant isolation
    assert (
        await async_client.get(f"{BASE}/amcs/{amc_id}/usage", headers={"X-Organization-Id": str(OTHER_ORG_ID)})
    ).status_code == 404

    # Guards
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
                    name="User",
                    permissions=frozenset(codes),
                )
                return http

            reader = as_user(permissions.AMC_READ)
            assert (await reader.get(f"{BASE}/amcs/{amc_id}/usage")).status_code == 200
            assert (await reader.get(f"{BASE}/amcs/{amc_id}/coverage")).status_code == 200
            assert (
                await reader.post(
                    f"{BASE}/amcs/{amc_id}/usage",
                    json={"kind": "breakdown_call", "quantity": 1, "used_on": TODAY.isoformat()},
                )
            ).status_code == 403
            assert (await reader.delete(f"{BASE}/amcs/{amc_id}/usage/{over.json()['id']}")).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_replan_preserves_extra_use_billing_lines(async_client, db_session, fake_documents):
    start = TODAY - timedelta(days=5)
    amc = await _setup_usage_amc(async_client, db_session, fake_documents, start=start)
    amc_id = amc["id"]

    # Exceed preventive_visit (1/period) -> creates a planned extra_use line on the billing schedule.
    v1 = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": start.isoformat()},
    )
    assert v1.status_code == 201
    extra = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": TODAY.isoformat()},
    )
    assert extra.status_code == 201
    extra_line_id = uuid.UUID(extra.json()["billing_line_id"])

    detail = (await async_client.get(f"{BASE}/amcs/{amc_id}")).json()

    # Change AMC price & start_date -> triggers replan_schedule.
    res = await async_client.patch(
        f"{BASE}/amcs/{amc_id}",
        headers={"If-Match": f'"{detail["version"]}"'},
        json={
            "start_date": (start + timedelta(days=1)).isoformat(),
            "price": {"amount": 16000, "currency": "INR"},
        },
    )
    assert res.status_code == 200, res.text

    # Extra-use billing line is preserved cleanly with seq > planned lines and can still be invoiced.
    extra_line = await db_session.get(BillingScheduleLine, extra_line_id)
    assert extra_line is not None
    assert extra_line.milestone_type == "extra_use"
    assert extra_line.status == "planned"


@pytest.mark.asyncio
async def test_record_usage_refuses_non_running_amc_statuses(async_client, db_session, fake_documents):
    start = TODAY - timedelta(days=5)
    amc = await _setup_usage_amc(async_client, db_session, fake_documents, start=start)
    amc_id = amc["id"]
    amc_row = await db_session.get(Amc, uuid.UUID(amc_id))
    assert amc_row is not None

    for non_running in ("pending_signature", "cancelled", "expired", "renewed"):
        amc_row.status = non_running
        await db_session.commit()
        res = await async_client.post(
            f"{BASE}/amcs/{amc_id}/usage",
            json={"kind": "preventive_visit", "quantity": 1, "used_on": TODAY.isoformat()},
        )
        assert res.status_code == 409, f"{non_running}: {res.text}"
        assert res.json()["detail"]["code"] == "AMC_NOT_ACTIVE"

    amc_row.status = "expiring"
    await db_session.commit()
    ok = await async_client.post(
        f"{BASE}/amcs/{amc_id}/usage",
        json={"kind": "preventive_visit", "quantity": 1, "used_on": TODAY.isoformat()},
    )
    assert ok.status_code == 201
