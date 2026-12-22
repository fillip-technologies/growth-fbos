"""Expenses approved through control (gap plan C4.2; decisions A1, A11)."""
import uuid

import pytest

import permissions
from models.finance import Expense
from tests.conftest import BASE, TEST_USER_ID
from tests.test_expenses import APPROVER_ID, category_id, record

pytestmark = pytest.mark.asyncio

UNIT = uuid.uuid4()
UNIT_HEAD = uuid.uuid4()


async def _waiting(client_as, admin, **overrides) -> dict:
    await admin.patch(f"{BASE}/settings", json={"expense_approval_threshold": "10000"})
    expense = await record(client_as(*permissions.ALL), org_unit_id=str(UNIT), **overrides)
    assert expense["approval_status"] == "pending_approval"
    return expense


async def test_an_expense_over_the_threshold_raises_a_control_request(client_as, admin, control):
    expense = await _waiting(client_as, admin)
    [raised] = control.raised
    assert expense["approval_request_id"] == str(raised["id"])
    assert raised["requester"] == TEST_USER_ID
    assert raised["subject_version"] == "1"
    assert raised["context"]["amount"] == 12600.0
    assert raised["context"]["unit_id"] == str(UNIT)


async def test_under_the_threshold_no_request(client_as, admin, control):
    await admin.patch(f"{BASE}/settings", json={"expense_approval_threshold": "10000"})
    small = await record(admin, amount="500", tax_amount="0")
    assert small["approval_status"] == "approved"
    assert control.raised == []


async def test_control_down_saves_nothing(client_as, admin, control):
    await admin.patch(f"{BASE}/settings", json={"expense_approval_threshold": "10000"})
    control.down = True
    body = {"category_id": await category_id(admin), "description": "Hotel", "expense_date": "2026-10-10", "amount": "20000"}
    res = await admin.post(f"{BASE}/expenses", json=body)
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "APPROVALS_UNAVAILABLE"
    control.down = False
    assert (await admin.get(f"{BASE}/expenses")).json()["data"] == []


async def test_the_unit_head_approves_with_read_access_only(client_as, admin, control):
    expense = await _waiting(client_as, admin)
    control.approvers.add(UNIT_HEAD)
    head = client_as(permissions.EXPENSE_READ, user_id=UNIT_HEAD)
    res = await head.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert res.status_code == 200, res.text
    assert (res.json()["approval_status"], res.json()["decided_by"]) == ("approved", str(UNIT_HEAD))


async def test_someone_who_is_not_the_approver_is_refused(client_as, admin, control):
    expense = await _waiting(client_as, admin)
    reader = client_as(permissions.EXPENSE_READ, user_id=uuid.uuid4())
    res = await reader.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"


async def test_two_steps_keep_it_waiting(client_as, admin, control):
    expense = await _waiting(client_as, admin, amount="50000")
    control.steps_left = 1
    approver = client_as(permissions.EXPENSE_APPROVE, user_id=APPROVER_ID)
    first = await approver.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert first.json()["approval_status"] == "pending_approval"
    second = client_as(permissions.EXPENSE_APPROVE, user_id=uuid.uuid4())
    done = await second.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert done.json()["approval_status"] == "approved"


async def test_changing_the_amount_raises_a_new_request_and_withdraws_the_old(client_as, admin, control):
    expense = await _waiting(client_as, admin)
    first_request = expense["approval_request_id"]
    admin = client_as(*permissions.ALL)
    changed = await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"amount": "15000"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["approval_status"] == "pending_approval"
    assert changed.json()["approval_request_id"] != first_request
    assert control.withdrawn == [uuid.UUID(first_request)]
    assert control.raised[-1]["subject_version"] == "2"


async def test_deleting_a_waiting_expense_withdraws_its_request(client_as, admin, control):
    expense = await _waiting(client_as, admin)
    admin = client_as(*permissions.ALL)
    assert (await admin.delete(f"{BASE}/expenses/{expense['id']}")).status_code == 204
    assert control.withdrawn == [uuid.UUID(expense["approval_request_id"])]


async def test_a_superuser_may_approve_their_own(client_as, admin, control):
    """A1: the Finance superuser exception stays."""
    expense = await _waiting(client_as, admin)
    me = client_as(user_id=TEST_USER_ID, is_superuser=True)
    res = await me.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert res.status_code == 200, res.text
    assert res.json()["approval_status"] == "approved"


async def test_an_expense_from_before_control_gets_its_request_on_first_decision(client_as, admin, control, db_session):
    expense = await _waiting(client_as, admin)
    row = await db_session.get(Expense, uuid.UUID(expense["id"]))
    row.approval_request_id = None
    await db_session.commit()
    approver = client_as(permissions.EXPENSE_APPROVE, user_id=APPROVER_ID)
    res = await approver.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert res.status_code == 200, res.text
    assert res.json()["approval_status"] == "approved"
    assert len(control.raised) == 2


# ── the notices ─────────────────────────────────────────────────────────────────

@pytest.fixture
def notices(monkeypatch):
    from services.notification_client import notification_client

    sent: list[dict] = []
    monkeypatch.setattr(notification_client, "notify", lambda organization_id, recipient_ids, **kw: sent.append({"recipient_ids": list(recipient_ids), **kw}))
    return sent


async def test_the_person_who_recorded_it_hears_the_outcome_and_approvers_are_left_to_control(client_as, admin, control, notices):
    expense = await _waiting(client_as, admin)
    assert notices == []  # control's approval.waiting tells the approver; finance sends no "expense submitted"
    control.approvers.add(UNIT_HEAD)
    head = client_as(permissions.EXPENSE_READ, user_id=UNIT_HEAD)
    res = await head.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert res.status_code == 200, res.text
    [note] = notices
    assert note["event_type"] == "finance.expense.approved.v1" and note["recipient_ids"] == []
    assert note["roles"] == {"requester": [uuid.UUID(expense["created_by"])]} and note["skip_user_id"] == UNIT_HEAD
    assert note["data"]["amount"].endswith("INR") and note["data"]["link"] == f"/finance/expenses/{expense['id']}"


async def test_a_rejection_carries_the_reason_and_a_second_step_tells_nobody(client_as, admin, control, notices):
    expense = await _waiting(client_as, admin, amount="50000")
    control.steps_left = 1
    first = client_as(permissions.EXPENSE_APPROVE, user_id=APPROVER_ID)
    await first.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert notices == []
    control.steps_left = 0
    second = client_as(permissions.EXPENSE_APPROVE, user_id=uuid.uuid4())
    await second.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "reject", "comment": "No receipt"})
    [note] = notices
    assert note["event_type"] == "finance.expense.rejected.v1" and note["data"]["reason"] == "No receipt"
