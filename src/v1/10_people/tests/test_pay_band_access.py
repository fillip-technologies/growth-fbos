"""Pay bands are salary ranges: only people who see pay or make offers may read them (gap plan F1)."""

import uuid

import pytest

import permissions
from dependencies import get_actor
from main import app
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID


def _act_with(*codes):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee", name="Someone", permissions=frozenset(codes)
    )


async def _profile_with_band(client):
    band = await client.post(
        "/v1/pay-bands",
        json={"grade_code": "G4", "minimum_annual": 600000, "midpoint_annual": 800000, "maximum_annual": 1000000},
    )
    assert band.status_code == 201, band.text
    profile = await client.post(
        "/v1/job-profiles",
        json={"job_code": "ENG-2", "title": "Engineer II", "job_family": "Engineering", "job_level": "L2", "pay_band_id": band.json()["id"]},
    )
    assert profile.status_code == 201, profile.text
    return band.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [(permissions.EMPLOYEE_READ,), (permissions.RECRUITMENT_READ,)])
async def test_members_cannot_list_pay_bands(async_client, codes):
    await _profile_with_band(async_client)
    _act_with(*codes)
    res = await async_client.get("/v1/pay-bands")
    assert res.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [(permissions.COMPENSATION_READ,), (permissions.RECRUITMENT_MANAGE,)])
async def test_pay_and_offer_makers_list_pay_bands(async_client, codes):
    await _profile_with_band(async_client)
    _act_with(*codes)
    res = await async_client.get("/v1/pay-bands")
    assert res.status_code == 200, res.text
    assert [b["grade_code"] for b in res.json()] == ["G4"]


@pytest.mark.asyncio
async def test_job_profiles_hide_band_amounts_from_members(async_client):
    band_id = await _profile_with_band(async_client)
    _act_with(permissions.EMPLOYEE_READ)
    res = await async_client.get("/v1/job-profiles")
    assert res.status_code == 200, res.text
    band = res.json()[0]["pay_band"]
    assert band["id"] == band_id and band["grade_code"] == "G4"
    assert band["minimum_annual"] is None and band["midpoint_annual"] is None and band["maximum_annual"] is None


@pytest.mark.asyncio
async def test_job_profiles_show_band_amounts_to_pay_readers(async_client):
    await _profile_with_band(async_client)
    _act_with(permissions.EMPLOYEE_READ, permissions.COMPENSATION_READ)
    res = await async_client.get("/v1/job-profiles")
    band = res.json()[0]["pay_band"]
    assert float(band["minimum_annual"]) == 600000 and float(band["maximum_annual"]) == 1000000


@pytest.mark.asyncio
async def test_job_profile_without_band(async_client):
    res = await async_client.post(
        "/v1/job-profiles", json={"job_code": "OPS-1", "title": "Ops", "job_family": "Ops", "job_level": "L1"}
    )
    assert res.status_code == 201, res.text
    assert res.json()["pay_band"] is None
    _act_with(permissions.EMPLOYEE_READ)
    assert (await async_client.get("/v1/job-profiles")).json()[0]["pay_band"] is None
