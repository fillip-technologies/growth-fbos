"""Tests for AMC settings (A1): seeding defaults once, replacing lists, validation, isolation, permissions."""

import uuid

import httpx
import pytest
from sqlalchemy import func, select

from database.session import get_db_session
from dependencies import get_actor
from main import app
import permissions
from models.amc import AmcSettingsItem
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

BASE = "/api/revenue/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


@pytest.mark.asyncio
async def test_first_read_seeds_defaults_once(async_client, db_session):
    res = await async_client.get(f"{BASE}/amc-settings")
    assert res.status_code == 200, res.text
    body = res.json()
    assert [i["key"] for i in body["coverage_types"]] == ["comprehensive", "labour_only", "software_support"]
    assert [i["key"] for i in body["entitlement_kinds"]] == [
        "preventive_visit",
        "breakdown_call",
        "remote_support_hour",
        "parts_cover",
        "health_report",
    ]
    assert body["entitlement_kinds"][0]["unit"] == "visit"
    assert body["entitlement_kinds"][0]["counted_by"] == "visits"
    assert body["entitlement_kinds"][1]["counted_by"] == "tickets"
    assert [i["key"] for i in body["exclusions"]] == [
        "consumables",
        "physical_damage",
        "misuse",
        "upgrades",
        "relocation",
        "power_issues",
    ]

    first_count = (
        await db_session.execute(
            select(func.count()).select_from(AmcSettingsItem).where(AmcSettingsItem.organization_id == TEST_ORG_ID)
        )
    ).scalar_one()
    assert first_count == 14

    second = await async_client.get(f"{BASE}/amc-settings")
    assert second.status_code == 200
    assert second.json() == body
    second_count = (
        await db_session.execute(
            select(func.count()).select_from(AmcSettingsItem).where(AmcSettingsItem.organization_id == TEST_ORG_ID)
        )
    ).scalar_one()
    assert second_count == 14


@pytest.mark.asyncio
async def test_replace_list_and_validation(async_client):
    res = await async_client.put(
        f"{BASE}/amc-settings/coverage-types",
        json={
            "items": [
                {"key": "gold_cover", "label": "Gold cover", "active": True, "sort": 2},
                {"key": "comprehensive", "label": "Full cover", "active": False, "sort": 1},
            ]
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    # Sorted by sort asc, and the other two lists were still seeded.
    assert [(i["key"], i["label"], i["active"]) for i in body["coverage_types"]] == [
        ("comprehensive", "Full cover", False),
        ("gold_cover", "Gold cover", True),
    ]
    assert len(body["entitlement_kinds"]) == 5
    assert len(body["exclusions"]) == 6

    # Duplicate keys refused -> 422 AMC_SETTINGS_INVALID.
    dup = await async_client.put(
        f"{BASE}/amc-settings/exclusions",
        json={
            "items": [
                {"key": "consumables", "label": "Consumables", "sort": 0},
                {"key": "consumables", "label": "Again", "sort": 1},
            ]
        },
    )
    assert dup.status_code == 422
    assert dup.json()["detail"]["code"] == "AMC_SETTINGS_INVALID"

    # Bad key pattern / empty items / missing unit on entitlement kind -> 422 AMC_SETTINGS_INVALID.
    bad_key = await async_client.put(
        f"{BASE}/amc-settings/exclusions",
        json={"items": [{"key": "Bad Key", "label": "Bad"}]},
    )
    assert bad_key.status_code == 422
    assert bad_key.json()["detail"]["code"] == "AMC_SETTINGS_INVALID"

    empty = await async_client.put(f"{BASE}/amc-settings/exclusions", json={"items": []})
    assert empty.status_code == 422
    assert empty.json()["detail"]["code"] == "AMC_SETTINGS_INVALID"

    bad_ent = await async_client.put(
        f"{BASE}/amc-settings/entitlement-kinds",
        json={"items": [{"key": "visits", "label": "Visits", "unit": "visit"}]},
    )
    assert bad_ent.status_code == 422
    assert bad_ent.json()["detail"]["code"] == "AMC_SETTINGS_INVALID"

    extra_unit = await async_client.put(
        f"{BASE}/amc-settings/coverage-types",
        json={"items": [{"key": "comp", "label": "Comp", "unit": "visit"}]},
    )
    assert extra_unit.status_code == 422
    assert extra_unit.json()["detail"]["code"] == "AMC_SETTINGS_INVALID"


@pytest.mark.asyncio
async def test_second_organization_sees_only_its_own_settings(async_client):
    await async_client.put(
        f"{BASE}/amc-settings/exclusions",
        json={"items": [{"key": "custom_excl", "label": "Custom exclusion", "sort": 0}]},
    )

    other = await async_client.get(
        f"{BASE}/amc-settings",
        headers={"X-Organization-Id": str(OTHER_ORG_ID)},
    )
    assert other.status_code == 200
    assert [i["key"] for i in other.json()["exclusions"]] == [
        "consumables",
        "physical_damage",
        "misuse",
        "upgrades",
        "relocation",
        "power_issues",
    ]


@pytest.mark.asyncio
async def test_amc_settings_permissions(db_session):
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            def as_user(*codes: str) -> httpx.AsyncClient:
                acting["actor"] = Actor(
                    user_id=TEST_USER_ID,
                    organization_id=TEST_ORG_ID,
                    user_type="employee",
                    name="Someone",
                    permissions=frozenset(codes),
                )
                return client

            unrelated = as_user(permissions.CLIENT_READ)
            assert (await unrelated.get(f"{BASE}/amc-settings")).status_code == 403

            reader = as_user(permissions.AMC_READ)
            assert (await reader.get(f"{BASE}/amc-settings")).status_code == 200
            denied = await reader.put(
                f"{BASE}/amc-settings/exclusions",
                json={"items": [{"key": "x", "label": "X"}]},
            )
            assert denied.status_code == 403
            assert denied.json()["detail"]["meta"]["required_permission"] == permissions.AMC_PLAN_MANAGE

            manager = as_user(permissions.AMC_PLAN_MANAGE)
            allowed = await manager.put(
                f"{BASE}/amc-settings/exclusions",
                json={"items": [{"key": "x", "label": "X"}]},
            )
            assert allowed.status_code == 200
    finally:
        app.dependency_overrides.clear()
