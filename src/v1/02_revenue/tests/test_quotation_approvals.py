"""Quotation discounts approved through control (gap plan C4.4; decisions A2-A4, A10, A11, A13; R5)."""
import uuid

import httpx
import pytest

from exceptions import RevenueServiceError
from models.quotation import Quotation
from services.identity_client import Person
from tests.conftest import APPROVER_USER_ID, AS_APPROVER, TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import BASE, _act, _qualified_lead, _quotation

pytestmark = pytest.mark.asyncio

SECOND_APPROVER = {"X-Test-User-Id": str(uuid.uuid4())}


async def _held(client: httpx.AsyncClient, discount_pct: float = 15) -> dict:
    converted = await _qualified_lead(client)
    quote = await _quotation(client, converted["opportunity"]["id"], discount_pct=discount_pct)
    res = await _act(client, quote, "submit")
    assert res.status_code == 200, res.text
    return res.json()


async def test_submitting_over_the_limit_raises_a_control_request(async_client, fake_control, fake_identity):
    sales_unit = uuid.uuid4()
    fake_identity.allowed = {TEST_USER_ID: "Test Admin"}
    original_people = fake_identity.people

    async def people_with_unit(organization_id, permission, user_id=None):
        found = await original_people(organization_id, permission, user_id)
        return [Person(id=p.id, name=p.name, home_unit_id=sales_unit) for p in found]

    fake_identity.people = people_with_unit
    held = await _held(async_client, discount_pct=15)  # over the default 10%

    assert held["status"] == "pending_approval"
    [raised] = fake_control.raised
    assert held["approval_request_id"] == str(raised["id"])
    assert raised["request_type"] == "discount"
    assert raised["subject_version"] == str(held["version"])
    assert raised["context"]["discount_pct"] == 15
    assert raised["context"]["unit_id"] == str(sales_unit)  # the opportunity owner's unit
    # A10: neither the submitter nor the opportunity owner (here the same person) approves it.
    assert raised["context"]["no_approve_user_ids"] == [str(TEST_USER_ID)]


async def test_at_or_under_the_limit_no_request_is_raised(async_client, fake_control):
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"], discount_pct=10)
    res = await _act(async_client, quote, "submit")
    assert res.json()["status"] == "approved"
    assert fake_control.raised == []


async def test_the_limit_is_the_organizations_setting(async_client, fake_control):
    current = await async_client.get(f"{BASE}/finance-settings")
    assert current.json()["quotation_approval_discount_pct"] == 10
    changed = await async_client.patch(
        f"{BASE}/finance-settings", json={"quotation_approval_discount_pct": 25},
        headers={"If-Match": f'"{current.json()["version"]}"'},
    )
    assert changed.status_code == 200, changed.text
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"], discount_pct=20)
    assert (await _act(async_client, quote, "submit")).json()["status"] == "approved"
    assert fake_control.raised == []


async def test_approving_records_the_decision_in_control(async_client, fake_control):
    held = await _held(async_client)
    approved = await _act(async_client, held, "approve", headers=AS_APPROVER)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    [decision] = fake_control.decisions
    assert (decision["actor"], decision["decision"], decision["subject_version"]) == (
        APPROVER_USER_ID, "approve", str(held["version"])
    )


async def test_a_two_step_policy_needs_both_approvals(async_client, fake_control):
    held = await _held(async_client, discount_pct=30)
    fake_control.steps_left = 1
    first = await _act(async_client, held, "approve", headers=AS_APPROVER)
    assert first.status_code == 200
    assert first.json()["status"] == "pending_approval"
    assert first.json()["version"] == held["version"]  # unchanged: the same request goes on
    second = await _act(async_client, first.json(), "approve", headers=SECOND_APPROVER)
    assert second.json()["status"] == "approved"
    events = (await async_client.get(f"{BASE}/quotations/{held['id']}/events")).json()
    assert {"approval_step", "approved"} <= {e["event"] for e in (events["data"] if isinstance(events, dict) else events)}


async def test_control_refusing_the_approver_is_passed_on(async_client, fake_control):
    held = await _held(async_client)
    fake_control.refuse = RevenueServiceError(403, "NOT_ALLOWED_TO_DECIDE", "You are not an approver of this request.")
    refused = await _act(async_client, held, "approve", headers=AS_APPROVER)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"
    assert (await async_client.get(f"{BASE}/quotations/{held['id']}")).json()["status"] == "pending_approval"


async def test_the_opportunity_owner_cannot_approve(async_client, fake_control):
    """A10: someone else submitted it, but the owner (the test user) still may not approve it."""
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"], discount_pct=30)
    held = (await _act(async_client, quote, "submit", headers=AS_APPROVER)).json()
    refused = await _act(async_client, held, "approve")
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "SELF_APPROVAL_NOT_ALLOWED"
    assert fake_control.decisions == []


async def test_control_down_on_submit_changes_nothing(async_client, fake_control):
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"], discount_pct=30)
    fake_control.down = True
    res = await _act(async_client, quote, "submit")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "APPROVALS_UNAVAILABLE"
    assert (await async_client.get(f"{BASE}/quotations/{quote['id']}")).json()["status"] == "draft"


async def test_sending_back_returns_it_to_draft_with_the_reason(async_client, fake_control):
    held = await _held(async_client)
    no_reason = await _act(async_client, held, "send-back", headers=AS_APPROVER, json={"reason": "  "})
    assert no_reason.status_code == 422

    back = await _act(async_client, held, "send-back", headers=AS_APPROVER, json={"reason": "Cap the discount at 10%"})
    assert back.status_code == 200, back.text
    body = back.json()
    assert (body["status"], body["status_note"], body["approval_request_id"]) == ("draft", "Cap the discount at 10%", None)
    assert fake_control.decisions[-1]["decision"] == "request_revision"
    assert fake_control.decisions[-1]["comment"] == "Cap the discount at 10%"

    # Submitting again asks afresh: a new request.
    again = await _act(async_client, body, "submit")
    assert again.json()["status"] == "pending_approval"
    assert len(fake_control.raised) == 2


async def test_the_submitter_cannot_send_it_back(async_client):
    held = await _held(async_client)
    refused = await _act(async_client, held, "send-back", json={"reason": "Mine"})
    assert refused.status_code == 403


async def test_a_quotation_waiting_from_before_control_gets_its_request_on_first_decision(async_client, fake_control, db_session):
    held = await _held(async_client)
    legacy_id = uuid.uuid4()  # what submit stored before C4.4: an id control never saw
    quote = await db_session.get(Quotation, uuid.UUID(held["id"]))
    quote.approved_request_id = legacy_id
    await db_session.commit()

    approved = await _act(async_client, held, "approve", headers=AS_APPROVER)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert len(fake_control.raised) == 2  # the submit's, and the one raised for the old wait
    assert approved.json()["approval_request_id"] == str(fake_control.raised[-1]["id"])


async def test_the_list_carries_each_quotations_version(async_client):
    held = await _held(async_client)
    rows = (await async_client.get(f"{BASE}/quotations", params={"status": "pending_approval"})).json()["data"]
    assert [(r["id"], r["version"]) for r in rows] == [(held["id"], held["version"])]
