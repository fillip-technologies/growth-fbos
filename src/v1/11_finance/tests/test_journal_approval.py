"""Manual journals that wait for approval (Money plan phase 8, step 8.2)."""
import uuid

import pytest

import permissions
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio

ENTRIES = f"{BASE}/journal-entries"
MAKER, APPROVER = uuid.uuid4(), uuid.uuid4()
MAKER_CODES = (permissions.LEDGER_READ, permissions.JOURNAL_WRITE)


def maker(client_as):
    return client_as(*MAKER_CODES, user_id=MAKER)


def approver(client_as):
    return client_as(*MAKER_CODES, permissions.JOURNAL_APPROVE, user_id=APPROVER)


async def require_approval(client_as):
    res = await client_as(*permissions.ALL).patch(f"{BASE}/settings", json={"journal_approval_required": True})
    assert res.status_code == 200 and res.json()["journal_approval_required"] is True, res.text


async def make(client, amount: str = "100.00", day: str = "2026-06-10"):
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    by_key = {a["system_key"]: a["id"] for a in accounts}
    return await client.post(ENTRIES, json={
        "entry_date": day, "memo": "Adjustment",
        "lines": [{"account_id": by_key["bank"], "debit": amount}, {"account_id": by_key["cash"], "credit": amount}],
    })


async def bank(client) -> dict:
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    return next(a for a in accounts if a["system_key"] == "bank")


async def test_without_the_setting_every_manual_entry_posts_at_once(client_as):
    res = await make(maker(client_as))
    assert res.status_code == 201, res.text
    assert res.json()["status"] == "posted" and res.json()["entry_no"]


async def test_a_waiting_entry_is_in_no_balance_until_another_person_approves(client_as):
    await require_approval(client_as)
    res = await make(maker(client_as))
    assert res.status_code == 201, res.text
    entry = res.json()
    assert entry["status"] == "pending" and entry["entry_no"] is None

    reader = maker(client_as)
    account = await bank(reader)
    assert account["balance"] == "0.00"
    assert (await reader.get(f"{BASE}/trial-balance?as_of=2026-12-31")).json()["data"] == []
    transactions = f"{BASE}/ledger-accounts/{account['id']}/transactions"
    assert (await reader.get(f"{transactions}?from=2026-06-11")).json()["opening_balance"] == "0.00"
    assert (await reader.get(transactions)).json()["data"] == []
    assert (await reader.get(ENTRIES)).json()["data"] == []
    waiting = (await reader.get(f"{ENTRIES}?status=pending&page=1")).json()
    assert [e["id"] for e in waiting["data"]] == [entry["id"]] and waiting["page"]["total"] == 1

    assert (await reader.post(f"{ENTRIES}/{entry['id']}/approve")).status_code == 403
    approved = await approver(client_as).post(f"{ENTRIES}/{entry['id']}/approve")
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "posted" and body["entry_no"] == "JV/2026-27/00001"
    assert body["approved_by"] == str(APPROVER)
    assert (await bank(maker(client_as)))["balance"] == "100.00"
    assert (await approver(client_as).post(f"{ENTRIES}/{entry['id']}/approve")).status_code == 409


async def test_nobody_approves_their_own_entry(client_as):
    await require_approval(client_as)
    entry = (await make(maker(client_as))).json()
    same_person = client_as(*MAKER_CODES, permissions.JOURNAL_APPROVE, user_id=MAKER)
    res = await same_person.post(f"{ENTRIES}/{entry['id']}/approve")
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["code"] == "SELF_APPROVAL_NOT_ALLOWED"


async def test_an_approver_posts_their_own_entries_directly(client_as):
    await require_approval(client_as)
    assert (await make(approver(client_as))).json()["status"] == "posted"


async def test_rejecting_needs_a_reason_and_the_entry_never_posts(client_as):
    await require_approval(client_as)
    entry = (await make(maker(client_as))).json()
    boss = approver(client_as)
    assert (await boss.post(f"{ENTRIES}/{entry['id']}/reject", json={})).status_code == 422
    res = await boss.post(f"{ENTRIES}/{entry['id']}/reject", json={"reason": "Wrong account"})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "rejected" and res.json()["reject_reason"] == "Wrong account"
    assert res.json()["entry_no"] is None
    assert (await boss.post(f"{ENTRIES}/{entry['id']}/approve")).status_code == 409
    assert (await boss.post(f"{ENTRIES}/{entry['id']}/reversals", json={})).status_code == 409
    assert (await bank(boss))["balance"] == "0.00"


async def test_approval_checks_the_lock_date_again(client_as):
    await require_approval(client_as)
    entry = (await make(maker(client_as))).json()
    await client_as(*permissions.ALL).put(f"{BASE}/books-lock", json={"locked_through": "2026-06-30"})
    res = await approver(client_as).post(f"{ENTRIES}/{entry['id']}/approve")
    assert res.status_code == 409 and res.json()["detail"]["code"] == "BOOKS_LOCKED", res.text


async def test_reversing_needs_an_approver_where_journals_need_approval(client_as):
    posted = (await make(maker(client_as))).json()
    await require_approval(client_as)
    refused = await maker(client_as).post(f"{ENTRIES}/{posted['id']}/reversals", json={})
    assert refused.status_code == 403, refused.text
    assert (await approver(client_as).post(f"{ENTRIES}/{posted['id']}/reversals", json={})).status_code == 201


async def test_only_an_approver_switches_approval_on_or_off(client_as):
    await require_approval(client_as)
    setup_only = client_as(permissions.SETUP_MANAGE)
    res = await setup_only.patch(f"{BASE}/settings", json={"journal_approval_required": False})
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
    # other settings, and the switch sent back unchanged, stay theirs to save
    res = await setup_only.patch(
        f"{BASE}/settings", json={"expense_approval_threshold": "5000", "journal_approval_required": True}
    )
    assert res.status_code == 200, res.text
    assert res.json()["journal_approval_required"] is True

    approver_too = client_as(permissions.SETUP_MANAGE, permissions.JOURNAL_APPROVE)
    res = await approver_too.patch(f"{BASE}/settings", json={"journal_approval_required": False})
    assert res.status_code == 200 and res.json()["journal_approval_required"] is False, res.text
