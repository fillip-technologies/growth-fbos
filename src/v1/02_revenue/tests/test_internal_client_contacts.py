"""Revenue /internal/clients/{id}/contacts: who Money's invoice and statement emails go to (Money plan 7.7)."""

import uuid

import pytest

from config import settings
from models.client import Client, ClientContact
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

HEADERS = {"X-FBOS-Internal-Token": "s3cret"}


def _path(client_id) -> str:
    return f"/api/revenue/v1/internal/clients/{client_id}/contacts"


async def _client(db_session, org_id=TEST_ORG_ID) -> Client:
    client = Client(
        organization_id=org_id, code=f"CLI-{uuid.uuid4().hex[:6]}", name="Acme", client_type="company",
        status="active", owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()
    return client


async def test_contacts_need_the_internal_token(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    client = await _client(db_session)
    await db_session.commit()
    params = {"organization_id": str(TEST_ORG_ID)}
    assert (await async_client.get(_path(client.id), params=params)).status_code == 403
    wrong = await async_client.get(_path(client.id), params=params, headers={"X-FBOS-Internal-Token": "no"})
    assert wrong.status_code == 403


async def test_contacts_with_email_primary_first_and_only_in_the_organization(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    client = await _client(db_session)
    db_session.add_all([
        ClientContact(client_id=client.id, name="Bea", email="bea@acme.test", designation="Accounts"),
        ClientContact(client_id=client.id, name="Al", email=" al@acme.test ", is_primary=True),
        ClientContact(client_id=client.id, name="No Mail", email=None),
        ClientContact(client_id=client.id, name="Blank", email="  "),
    ])
    await db_session.commit()

    res = await async_client.get(_path(client.id), params={"organization_id": str(TEST_ORG_ID)}, headers=HEADERS)
    assert res.status_code == 200
    assert res.json() == {"data": [
        {"name": "Al", "email": "al@acme.test", "designation": None, "is_primary": True},
        {"name": "Bea", "email": "bea@acme.test", "designation": "Accounts", "is_primary": False},
    ]}

    other_org = await async_client.get(_path(client.id), params={"organization_id": str(uuid.uuid4())}, headers=HEADERS)
    assert other_org.status_code == 404
    unknown = await async_client.get(_path(uuid.uuid4()), params={"organization_id": str(TEST_ORG_ID)}, headers=HEADERS)
    assert unknown.status_code == 404
