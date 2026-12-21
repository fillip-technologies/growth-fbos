"""Client services: price and margin, what a provider adds up to, and renewal reminders."""

from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy import update

from models.client_service import ClientServiceRecord
from services import service_renewal_reminders as reminders
from tests.test_client_services import BASE, _create_client

pytestmark = pytest.mark.asyncio


def _inr(amount: float) -> dict:
    return {"amount": amount, "currency": "INR"}


from tests.conftest import TEST_ORG_ID


async def _provider(async_client: httpx.AsyncClient, name: str = "Hostinger") -> str:
    res = await async_client.post(
        f"{BASE}/internal/service-providers",
        json={
            "id": str(uuid.uuid4()),
            "organization_id": str(TEST_ORG_ID),
            "name": f"{name} {uuid.uuid4().hex[:6]}",
            "version": 1,
        },
    )
    assert res.status_code == 200, res.json()
    return res.json()["id"]


async def _service(async_client: httpx.AsyncClient, client_id: str, provider_id: str, **body) -> httpx.Response:
    return await async_client.post(
        f"{BASE}/clients/{client_id}/services", json={"provider_id": provider_id, "name": "acme.com", **body}
    )


async def test_price_and_margin(async_client):
    client_id, provider_id = await _create_client(async_client), await _provider(async_client)
    res = await _service(async_client, client_id, provider_id, cost=_inr(800), price=_inr(1200), billing_cycle="yearly")
    assert res.status_code == 201, res.json()
    body = res.json()
    assert (float(body["price"]["amount"]), float(body["margin"]["amount"])) == (1200.0, 400.0)

    res = await async_client.patch(
        f"{BASE}/client-services/{body['id']}", json={"price": None}, headers={"If-Match": f'"{body["version"]}"'}
    )
    assert res.status_code == 200, res.json()
    assert (res.json()["price"], res.json()["margin"]) == (None, None)
    assert float(res.json()["cost"]["amount"]) == 800.0


async def test_cost_and_price_share_a_currency(async_client):
    client_id, provider_id = await _create_client(async_client), await _provider(async_client)
    res = await _service(async_client, client_id, provider_id, cost=_inr(800), price={"amount": 20, "currency": "USD"})
    assert res.status_code == 422

    created = (await _service(async_client, client_id, provider_id, cost=_inr(800))).json()
    res = await async_client.patch(
        f"{BASE}/client-services/{created['id']}",
        json={"price": {"amount": 20, "currency": "USD"}},
        headers={"If-Match": f'"{created["version"]}"'},
    )
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "CURRENCY_MISMATCH"


async def test_provider_usage_adds_up_active_services_per_year(async_client):
    provider_id = await _provider(async_client)
    first, second = await _create_client(async_client, "Acme"), await _create_client(async_client, "Globex")
    await _service(async_client, first, provider_id, cost=_inr(100), price=_inr(150), billing_cycle="monthly")
    await _service(async_client, first, provider_id, name="Backup", cost=_inr(1000), billing_cycle="yearly")
    await _service(async_client, second, provider_id, cost=_inr(5000), billing_cycle="one_time")
    await _service(async_client, second, provider_id, name="Old", cost=_inr(999), billing_cycle="yearly", status="cancelled")

    usage = (await async_client.get(f"{BASE}/service-providers/{provider_id}")).json()["usage"]
    assert (usage["active_services"], usage["clients"]) == (3, 2)
    assert [(float(m["amount"]), m["currency"]) for m in usage["yearly_cost"]] == [(2200.0, "INR")]
    assert [float(m["amount"]) for m in usage["yearly_price"]] == [1800.0]

    listed = (await async_client.get(f"{BASE}/service-providers", params={"limit": 100})).json()["data"]
    assert next(p for p in listed if p["id"] == provider_id)["usage"] == usage


async def test_a_provider_without_services_shows_empty_usage(async_client):
    provider_id = await _provider(async_client)
    usage = (await async_client.get(f"{BASE}/service-providers/{provider_id}")).json()["usage"]
    assert usage == {"active_services": 0, "clients": 0, "yearly_cost": [], "yearly_price": []}


class _Notes:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def notify(self, actor, recipient_ids, **kwargs) -> None:
        self.sent.append({"recipients": list(recipient_ids), "actor": actor, **kwargs})


async def test_each_renewal_is_reminded_once(async_client, db_session):
    client_id, provider_id = await _create_client(async_client), await _provider(async_client)
    today = date.today()
    soon = (await _service(async_client, client_id, provider_id, renewal_date=(today + timedelta(days=5)).isoformat())).json()
    await _service(async_client, client_id, provider_id, name="Later", renewal_date=(today + timedelta(days=90)).isoformat())
    await _service(
        async_client, client_id, provider_id, name="Gone", status="cancelled", renewal_date=(today + timedelta(days=3)).isoformat()
    )

    claimed = await reminders.claim_due_renewals(db_session, 30, today)
    await db_session.commit()
    assert [due.service_id for due in claimed] == [uuid.UUID(soon["id"])]

    notes = _Notes()
    reminders.tell_owner(notes, claimed[0], today)
    note = notes.sent[0]
    assert note["event_type"] == reminders.EVENT_TYPE
    assert note["urgency"] == "high"
    assert note["title"] == "acme.com for Acme Traders renews in 5 days"
    assert note["action_url"] == f"/customers/{client_id}"
    assert note["recipients"] == [claimed[0].owner_user_id] and note["actor"].user_id != claimed[0].owner_user_id

    assert await reminders.claim_due_renewals(db_session, 30, today) == []

    # A new renewal date is reminded again.
    await db_session.execute(
        update(ClientServiceRecord)
        .where(ClientServiceRecord.id == uuid.UUID(soon["id"]))
        .values(renewal_date=today + timedelta(days=20))
    )
    await db_session.commit()
    again = await reminders.claim_due_renewals(db_session, 30, today)
    assert [due.renewal_date for due in again] == [today + timedelta(days=20)]
