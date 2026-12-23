"""Tests for Delivery internal lookups used by Assets secrets vault: /internal/work-units/refs and /internal/work-unit-memberships."""

from datetime import date, timedelta
import uuid

import pytest

from config import settings
from models.work_unit import WorkUnit, WorkUnitMember
from services.builtins import BUILTIN_WORK_UNIT_TYPE_IDS
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

REFS_PATH = "/api/delivery/v1/internal/work-units/refs"
MEMBERSHIPS_PATH = "/api/delivery/v1/internal/work-unit-memberships"


def _make_work_unit(
    org_id: uuid.UUID,
    code: str,
    name: str,
    *,
    client_id: uuid.UUID | None = None,
    manager_user_id: uuid.UUID | None = None,
) -> WorkUnit:
    return WorkUnit(
        id=uuid.uuid4(),
        organization_id=org_id,
        code=code,
        name=name,
        work_unit_type_id=BUILTIN_WORK_UNIT_TYPE_IDS["internal"],
        client_id=client_id,
        manager_user_id=manager_user_id,
    )


async def test_work_unit_refs_requires_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "id": [str(uuid.uuid4())]}
    assert (await async_client.get(REFS_PATH, params=params)).status_code == 403
    assert (
        await async_client.get(REFS_PATH, params=params, headers={"X-FBOS-Internal-Token": "wrong"})
    ).status_code == 403
    res = await async_client.get(REFS_PATH, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert res.status_code == 200
    assert res.json() == {"data": []}


async def test_work_unit_refs_returns_only_same_org_and_caps_at_200(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    client_id = uuid.uuid4()
    other_org = uuid.uuid4()

    wu_with_client = _make_work_unit(TEST_ORG_ID, "PRJ-1", "Alpha", client_id=client_id)
    wu_internal = _make_work_unit(TEST_ORG_ID, "PRJ-2", "Beta")
    wu_other_org = _make_work_unit(other_org, "PRJ-3", "Gamma", client_id=client_id)
    db_session.add_all([wu_with_client, wu_internal, wu_other_org])
    await db_session.commit()

    headers = {"X-FBOS-Internal-Token": "s3cret"}
    res = await async_client.get(
        REFS_PATH,
        params={
            "organization_id": str(TEST_ORG_ID),
            "id": [str(wu_with_client.id), str(wu_internal.id), str(wu_other_org.id), str(uuid.uuid4())],
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text
    rows = {row["id"]: row for row in res.json()["data"]}
    assert rows == {
        str(wu_with_client.id): {"id": str(wu_with_client.id), "name": "Alpha", "client_id": str(client_id)},
        str(wu_internal.id): {"id": str(wu_internal.id), "name": "Beta", "client_id": None},
    }

    # Max 200 unique ids enforced: put wu_with_client as item #201 after 200 random UUIDs.
    padding_ids = [str(uuid.uuid4()) for _ in range(200)]
    capped = await async_client.get(
        REFS_PATH,
        params={"organization_id": str(TEST_ORG_ID), "id": [*padding_ids, str(wu_with_client.id)]},
        headers=headers,
    )
    assert capped.status_code == 200
    assert capped.json() == {"data": []}


async def test_work_unit_memberships_requires_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "user_id": str(uuid.uuid4())}
    assert (await async_client.get(MEMBERSHIPS_PATH, params=params)).status_code == 403
    assert (
        await async_client.get(MEMBERSHIPS_PATH, params=params, headers={"X-FBOS-Internal-Token": "wrong"})
    ).status_code == 403
    res = await async_client.get(MEMBERSHIPS_PATH, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert res.status_code == 200
    assert res.json() == {"data": []}


async def test_work_unit_memberships_filters_org_expiry_and_includes_managers(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    user_id = uuid.uuid4()
    other_user = uuid.uuid4()
    other_org = uuid.uuid4()
    today = date.today()

    open_member_wu = _make_work_unit(TEST_ORG_ID, "WU-OPEN", "Open Member")
    today_member_wu = _make_work_unit(TEST_ORG_ID, "WU-TODAY", "Ends Today")
    expired_member_wu = _make_work_unit(TEST_ORG_ID, "WU-EXP", "Expired Member")
    managed_wu = _make_work_unit(TEST_ORG_ID, "WU-MGR", "Managed", manager_user_id=user_id)
    both_wu = _make_work_unit(TEST_ORG_ID, "WU-BOTH", "Managed and Member", manager_user_id=user_id)
    other_user_wu = _make_work_unit(TEST_ORG_ID, "WU-OTHER-U", "Other User", manager_user_id=other_user)
    other_org_wu = _make_work_unit(other_org, "WU-OTHER-ORG", "Other Org", manager_user_id=user_id)
    other_org_member_wu = _make_work_unit(other_org, "WU-OTHER-ORG-M", "Other Org Member")

    db_session.add_all([
        open_member_wu,
        today_member_wu,
        expired_member_wu,
        managed_wu,
        both_wu,
        other_user_wu,
        other_org_wu,
        other_org_member_wu,
    ])
    await db_session.flush()

    db_session.add_all([
        WorkUnitMember(
            work_unit_id=open_member_wu.id,
            user_id=user_id,
            member_role="developer",
            valid_from=today - timedelta(days=10),
            valid_to=None,
        ),
        WorkUnitMember(
            work_unit_id=today_member_wu.id,
            user_id=user_id,
            member_role="developer",
            valid_from=today - timedelta(days=10),
            valid_to=today,
        ),
        WorkUnitMember(
            work_unit_id=expired_member_wu.id,
            user_id=user_id,
            member_role="developer",
            valid_from=today - timedelta(days=10),
            valid_to=today - timedelta(days=1),
        ),
        WorkUnitMember(
            work_unit_id=both_wu.id,
            user_id=user_id,
            member_role="lead",
            valid_from=today - timedelta(days=5),
            valid_to=None,
        ),
        WorkUnitMember(
            work_unit_id=other_user_wu.id,
            user_id=other_user,
            member_role="developer",
            valid_from=today,
            valid_to=None,
        ),
        WorkUnitMember(
            work_unit_id=other_org_member_wu.id,
            user_id=user_id,
            member_role="developer",
            valid_from=today,
            valid_to=None,
        ),
    ])
    await db_session.commit()

    res = await async_client.get(
        MEMBERSHIPS_PATH,
        params={"organization_id": str(TEST_ORG_ID), "user_id": str(user_id)},
        headers={"X-FBOS-Internal-Token": "s3cret"},
    )
    assert res.status_code == 200, res.text
    ids = res.json()["data"]
    assert len(ids) == len(set(ids))
    assert set(ids) == {
        str(open_member_wu.id),
        str(today_member_wu.id),
        str(managed_wu.id),
        str(both_wu.id),
    }


async def test_work_unit_refs_for_a_contract(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    contract_id = uuid.uuid4()
    first = _make_work_unit(TEST_ORG_ID, "PRJ-C1", "Retainer")
    first.contract_id = contract_id
    second = _make_work_unit(TEST_ORG_ID, "PRJ-C2", "Retainer, phase 2")
    second.contract_id = contract_id
    unrelated = _make_work_unit(TEST_ORG_ID, "PRJ-C3", "Other")
    elsewhere = _make_work_unit(uuid.uuid4(), "PRJ-C4", "Other org")
    elsewhere.contract_id = contract_id
    db_session.add_all([first, second, unrelated, elsewhere])
    await db_session.commit()

    res = await async_client.get(
        REFS_PATH,
        params={"organization_id": str(TEST_ORG_ID), "contract_id": str(contract_id)},
        headers={"X-FBOS-Internal-Token": "s3cret"},
    )
    assert res.status_code == 200, res.text
    assert {row["id"] for row in res.json()["data"]} == {str(first.id), str(second.id)}


async def test_work_units_by_code_ignore_capitals_and_other_organizations(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    customer = uuid.uuid4()
    mine = _make_work_unit(TEST_ORG_ID, "PRJ-X1", "Website")
    mine.client_id = customer
    other = _make_work_unit(TEST_ORG_ID, "PRJ-X2", "App")
    elsewhere = _make_work_unit(uuid.uuid4(), "PRJ-X1", "Same code, other organization")
    db_session.add_all([mine, other, elsewhere])
    await db_session.commit()

    res = await async_client.get(
        "/api/delivery/v1/internal/work-units/by-code", params={"organization_id": str(TEST_ORG_ID), "code": ["prj-x1", "NOPE"]},
        headers={"X-FBOS-Internal-Token": "s3cret"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == [{"id": str(mine.id), "name": "Website", "client_id": str(customer), "code": "PRJ-X1"}]
