"""Tests for A4: AMC chosen at onboarding, activation, cancellation, billing, retainers, journey, Add AMC later."""

from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from database.session import get_db_session
from dependencies import get_actor, get_control_client, get_delivery_client, get_documents_client, get_identity_client
from main import app
from models.amc import Amc, AmcCoveredItem, AmcDecline
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.offering import Offering
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_amc_plans import _base_terms
from tests.test_finance_flow import TODAY, key
from tests.test_sales_flow import BASE, _accepted_proposal, _act, _qualified_lead

OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


async def _setup_catalog(client: httpx.AsyncClient, db_session):
    await client.post(f"{BASE}/tax/pack-applications", json={"pack": "in_gst", "version": 2})

    async def make_off(payload: dict) -> dict:
        res = await client.post(f"{BASE}/offerings", json=payload)
        assert res.status_code == 201, res.text
        return res.json()

    amc_off = await make_off(
        {
            "code": f"AMC-SVC-{uuid.uuid4().hex[:6]}",
            "name": "Annual Maintenance Service",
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
            "name": "CCTV Camera Supply",
            "vertical_id": str(uuid.uuid4()),
            "sac_code": "8525",
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 24000, "currency": "INR"},
            "product_line": "hardware",
        }
    )
    nvr_off = await make_off(
        {
            "code": f"NVR-{uuid.uuid4().hex[:6]}",
            "name": "NVR Setup",
            "vertical_id": str(uuid.uuid4()),
            "sac_code": "8521",
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 50000, "currency": "INR"},
            "product_line": "hardware",
        }
    )
    plain_off = await make_off(
        {
            "code": f"CABLE-{uuid.uuid4().hex[:6]}",
            "name": "Cabling",
            "vertical_id": str(uuid.uuid4()),
            "tax_category_code": "SVC_18",
            "unit": "unit",
            "billing_model": "one_time",
            "list_price": {"amount": 5000, "currency": "INR"},
            "product_line": "hardware",
        }
    )

    gold_plan = (
        await client.post(
            f"{BASE}/amc-plans",
            json={
                "code": f"GOLD-{uuid.uuid4().hex[:5]}",
                "name": "Gold AMC",
                "billed_as_offering_id": amc_off["id"],
                "terms": _base_terms(
                    term_months=12,
                    billing_period="quarter",
                    start_rule={"type": "with_sale", "months": None},
                    pricing={"type": "per_item", "amount": {"amount": 1200, "currency": "INR"}, "percent": None},
                    covers="devices",
                ),
            },
        )
    ).json()
    site_plan = (
        await client.post(
            f"{BASE}/amc-plans",
            json={
                "code": f"SITE-{uuid.uuid4().hex[:5]}",
                "name": "Site AMC",
                "billed_as_offering_id": amc_off["id"],
                "terms": _base_terms(
                    term_months=12,
                    billing_period="year",
                    start_rule={"type": "after_months", "months": 12},
                    pricing={"type": "flat", "amount": {"amount": 10000, "currency": "INR"}, "percent": None},
                    covers="sites",
                ),
            },
        )
    ).json()
    unoffered_plan = (
        await client.post(
            f"{BASE}/amc-plans",
            json={
                "code": f"OTHER-{uuid.uuid4().hex[:5]}",
                "name": "Other Plan",
                "billed_as_offering_id": amc_off["id"],
                "terms": _base_terms(),
            },
        )
    ).json()

    await client.put(
        f"{BASE}/offerings/{cctv_off['id']}/amc-options",
        json={"requirement": "required", "options": [{"plan_id": gold_plan["id"], "is_default": True}]},
    )
    await client.put(
        f"{BASE}/offerings/{nvr_off['id']}/amc-options",
        json={"requirement": "optional", "options": [{"plan_id": site_plan["id"], "is_default": False}]},
    )
    return {
        "amc_off": amc_off,
        "cctv_off": cctv_off,
        "nvr_off": nvr_off,
        "plain_off": plain_off,
        "gold_plan": gold_plan,
        "site_plan": site_plan,
        "unoffered_plan": unoffered_plan,
    }


async def _make_accepted_quote(client: httpx.AsyncClient, cat: dict) -> tuple[str, dict]:
    lead_res = await _qualified_lead(client)
    opp_id = lead_res["opportunity"]["id"]
    await _accepted_proposal(client, opp_id)
    quote_res = await client.post(
        f"{BASE}/opportunities/{opp_id}/quotations",
        json={
            "valid_until": (TODAY + timedelta(days=30)).isoformat(),
            "items": [
                {"offering_id": cat["cctv_off"]["id"], "description": "Dome Camera", "quantity": 4},
                {"offering_id": cat["nvr_off"]["id"], "description": "HQ Server Room", "quantity": 1},
                {"offering_id": cat["plain_off"]["id"], "description": "Cat6 Cable", "quantity": 10},
            ],
        },
    )
    assert quote_res.status_code == 201, quote_res.text
    quote = quote_res.json()
    for action in ("submit", "send", "accept"):
        quote = (await _act(client, quote, action)).json()
    return opp_id, quote


@pytest.mark.asyncio
async def test_onboarding_creates_amc_contract_schedule_invoice_and_declines(async_client, db_session, fake_documents):
    cat = await _setup_catalog(async_client, db_session)
    opp_id, quote = await _make_accepted_quote(async_client, cat)

    start = TODAY.replace(day=1)
    created = await async_client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": quote["id"],
            "contract_type": "project",
            "start_date": start.isoformat(),
            "customer_po_number": "PO-901",
            "customer_po_date": start.isoformat(),
            "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
            "amcs": [
                {"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]},
                {"quotation_line_no": 2, "declined": True, "decline_reason": "Covered under OEM"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    sale = created.json()
    assert len(sale["amcs"]) == 1
    amc_summary = sale["amcs"][0]
    assert amc_summary["amc_no"].startswith(f"AMC-{TODAY.year}-")
    assert amc_summary["status"] == "pending_signature"
    assert amc_summary["price"]["amount"] == "4800.00"  # 1200 * 4
    assert amc_summary["quotation_line_no"] == 1

    # Inspect created AMC contract, term, payment term, covered items, decline
    amc_contract = (await async_client.get(f"{BASE}/contracts/{amc_summary['amc_contract_id']}")).json()
    assert amc_contract["contract_type"] == "amc"
    assert amc_contract["status"] == "pending_signature"
    assert amc_contract["accepted_quotation_id"] is None
    assert amc_contract["opportunity_id"] is None
    assert amc_contract["customer_po_number"] == "PO-901"
    assert amc_contract["amc_of"]["amc_id"] == amc_summary["id"]
    assert amc_contract["amc_of"]["sale_contract_id"] == sale["id"]
    assert len(amc_contract["payment_terms"]) == 1
    pt = amc_contract["payment_terms"][0]
    assert pt["trigger_type"] == "recurring"
    assert pt["billing_period"] == "quarter"
    assert pt["prorate"] is False
    assert pt["quotation_line_no"] is None
    assert pt["amount"]["amount"] == "1200.00"  # 4800 / 4 quarters

    c_term = (
        await db_session.execute(select(ContractTerm).where(ContractTerm.contract_id == uuid.UUID(amc_contract["id"])))
    ).scalar_one()
    assert c_term.offering_id == uuid.UUID(cat["amc_off"]["id"])
    assert "Gold AMC for Dome Camera × 4" == c_term.description

    items = (
        await db_session.execute(
            select(AmcCoveredItem).where(AmcCoveredItem.amc_id == uuid.UUID(amc_summary["id"])).order_by(AmcCoveredItem.name)
        )
    ).scalars().all()
    assert len(items) == 4
    assert [i.name for i in items] == [f"CCTV Camera Supply #{n}" for n in range(1, 5)]

    decline = (
        await db_session.execute(select(AmcDecline).where(AmcDecline.sale_contract_id == uuid.UUID(sale["id"])))
    ).scalar_one()
    assert decline.quotation_line_no == 2
    assert decline.reason == "Covered under OEM"
    assert decline.converted_amc_id is None

    # Journey of the opportunity still shows only the sale contract
    journey = (await async_client.get(f"{BASE}/opportunities/{opp_id}/journey")).json()
    assert [c["id"] for c in journey["contracts"]] == [sale["id"]]

    # Activating the sale activates the onboarding AMC contract & builds its schedule
    signed_doc = fake_documents.add_linked("revenue.contract", sale["id"])
    attached = await async_client.put(
        f"{BASE}/contracts/{sale['id']}/signed-document",
        json={"document_id": signed_doc},
        headers={"If-Match": created.headers["ETag"]},
    )
    activated = await async_client.post(
        f"{BASE}/contracts/{sale['id']}/activate",
        headers={"If-Match": attached.headers["ETag"]},
    )
    assert activated.status_code == 200, activated.text
    sale_after = activated.json()
    assert sale_after["amcs"][0]["status"] == ("scheduled" if start > date.today() else "active")

    amc_contract_after = (await async_client.get(f"{BASE}/contracts/{amc_contract['id']}")).json()
    assert amc_contract_after["status"] == "active"

    # AMC contract's billing schedule drafts an invoice with the AMC offering's tax category & SAC (998719)
    [amc_sched] = (
        await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": amc_contract["id"]})
    ).json()
    assert len(amc_sched["lines"]) >= 1
    first_line = amc_sched["lines"][0]
    inv_res = await async_client.post(
        f"{BASE}/billing-schedules/{amc_sched['id']}/lines/{first_line['id']}/invoices",
        headers=key(),
    )
    assert inv_res.status_code == 201, inv_res.text
    inv_line = inv_res.json()["lines"][0]
    assert inv_line["tax_category_code"] == "SVC_18"
    assert inv_line["sac_code"] == "998719"

    # AMC contract is excluded from Retainers / MRR
    retainers_res = await async_client.get(f"{BASE}/retainers", params={"month": start.strftime("%Y-%m")})
    assert retainers_res.status_code == 200
    assert all(r["contract_id"] != amc_contract["id"] for r in retainers_res.json()["data"])
    assert float(retainers_res.json()["summary"]["mrr"]["amount"]) == 0.0

    # Add AMC later for declined line 2
    added = await async_client.post(
        f"{BASE}/contracts/{sale['id']}/amcs",
        json={"quotation_line_no": 2, "plan_id": cat["site_plan"]["id"]},
    )
    assert added.status_code == 201, added.text
    added_amc = added.json()
    assert added_amc["status"] == "pending_signature"
    assert added_amc["price"]["amount"] == "10000.00"
    assert added_amc["covered_items"] == 1

    await db_session.refresh(decline)
    assert decline.converted_amc_id == uuid.UUID(added_amc["id"])

    # Duplicate Add AMC refused -> 409 AMC_ALREADY_EXISTS
    dup_add = await async_client.post(
        f"{BASE}/contracts/{sale['id']}/amcs",
        json={"quotation_line_no": 2, "plan_id": cat["site_plan"]["id"]},
    )
    assert dup_add.status_code == 409
    assert dup_add.json()["detail"]["code"] == "AMC_ALREADY_EXISTS"


@pytest.mark.asyncio
async def test_onboarding_refusals_leave_nothing_written(async_client, db_session):
    cat = await _setup_catalog(async_client, db_session)
    _, quote = await _make_accepted_quote(async_client, cat)
    before_contracts = (await db_session.execute(select(func.count(Contract.id)))).scalar_one()

    bad_payloads = [
        # Missing line 2
        ([{"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]}], "AMC_CHOICE_MISSING"),
        # Line 3 has no AMC options
        (
            [
                {"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]},
                {"quotation_line_no": 2, "declined": True},
                {"quotation_line_no": 3, "declined": True},
            ],
            "AMC_CHOICE_INVALID",
        ),
        # Line 1 is required
        (
            [
                {"quotation_line_no": 1, "declined": True},
                {"quotation_line_no": 2, "declined": True},
            ],
            "AMC_REQUIRED",
        ),
        # Plan not offered for line 1
        (
            [
                {"quotation_line_no": 1, "plan_id": cat["unoffered_plan"]["id"]},
                {"quotation_line_no": 2, "declined": True},
            ],
            "AMC_PLAN_NOT_OFFERED",
        ),
    ]
    for amcs, expected_code in bad_payloads:
        res = await async_client.post(
            f"{BASE}/contracts",
            json={
                "quotation_id": quote["id"],
                "contract_type": "project",
                "start_date": TODAY.isoformat(),
                "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
                "amcs": amcs,
            },
        )
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == expected_code

    after_contracts = (await db_session.execute(select(func.count(Contract.id)))).scalar_one()
    assert after_contracts == before_contracts


@pytest.mark.asyncio
async def test_cancel_cascades_and_onboarding_permission_guard(
    db_session, fake_documents, fake_identity, fake_control, fake_delivery
):
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_documents_client] = lambda: fake_documents
    app.dependency_overrides[get_identity_client] = lambda: fake_identity
    app.dependency_overrides[get_control_client] = lambda: fake_control
    app.dependency_overrides[get_delivery_client] = lambda: fake_delivery

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as http:
            def as_user(*codes: str, org_id: uuid.UUID = TEST_ORG_ID) -> httpx.AsyncClient:
                acting["actor"] = Actor(
                    user_id=TEST_USER_ID,
                    organization_id=org_id,
                    user_type="employee",
                    name="User",
                    permissions=frozenset(codes),
                )
                return http

            admin = as_user(
                permissions.TAX_MANAGE,
                permissions.TAX_READ,
                "revenue.offering.read",
                "revenue.offering.write",
                permissions.AMC_PLAN_MANAGE,
                permissions.AMC_READ,
                permissions.AMC_WRITE,
                "revenue.lead.read",
                "revenue.lead.write",
                "revenue.opportunity.read",
                "revenue.opportunity.write",
                "revenue.quotation.approve",
                "revenue.contract.read",
                "revenue.contract.write",
                "revenue.client.read",
                "revenue.client.write",
            )
            cat = await _setup_catalog(admin, db_session)
            _, quote = await _make_accepted_quote(admin, cat)

            # Missing revenue.amc.write when amcs non-empty -> 403, nothing written
            contract_only = as_user("revenue.contract.write", "revenue.contract.read")
            before = (await db_session.execute(select(func.count(Contract.id)))).scalar_one()
            denied = await contract_only.post(
                f"{BASE}/contracts",
                json={
                    "quotation_id": quote["id"],
                    "contract_type": "project",
                    "start_date": TODAY.isoformat(),
                    "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
                    "amcs": [
                        {"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]},
                        {"quotation_line_no": 2, "declined": True},
                    ],
                },
            )
            assert denied.status_code == 403
            assert denied.json()["detail"]["meta"]["required_permission"] == permissions.AMC_WRITE
            assert (await db_session.execute(select(func.count(Contract.id)))).scalar_one() == before

            # Create with permission, then cancel sale contract -> cascades to unactivated AMC
            as_user(
                permissions.AMC_WRITE,
                permissions.AMC_READ,
                "revenue.contract.write",
                "revenue.contract.read",
            )
            made = await http.post(
                f"{BASE}/contracts",
                json={
                    "quotation_id": quote["id"],
                    "contract_type": "project",
                    "start_date": TODAY.isoformat(),
                    "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
                    "amcs": [
                        {"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]},
                        {"quotation_line_no": 2, "declined": True},
                    ],
                },
            )
            assert made.status_code == 201, made.text
            sale = made.json()
            amc_id = sale["amcs"][0]["id"]
            amc_contract_id = sale["amcs"][0]["amc_contract_id"]

            cancelled = await http.post(
                f"{BASE}/contracts/{sale['id']}/cancel",
                headers={"If-Match": made.headers["ETag"]},
                json={"reason": "Customer postponed"},
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["amcs"][0]["status"] == "cancelled"

            amc_contract = (await http.get(f"{BASE}/contracts/{amc_contract_id}")).json()
            assert amc_contract["status"] == "cancelled"
            assert amc_contract["end_reason"] == "Customer postponed"

            amc_row = await db_session.get(Amc, uuid.UUID(amc_id))
            assert amc_row.status == "cancelled"

            # Tenant isolation on POST /contracts/{id}/amcs
            other_org = as_user(permissions.AMC_WRITE, org_id=OTHER_ORG_ID)
            iso = await other_org.post(
                f"{BASE}/contracts/{sale['id']}/amcs",
                json={"quotation_line_no": 2, "plan_id": cat["site_plan"]["id"]},
            )
            assert iso.status_code == 404
    finally:
        app.dependency_overrides.clear()
