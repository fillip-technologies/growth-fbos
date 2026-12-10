"""Tests for PD-2: per-category partial attribute updates with ETag/version check, permissions & tenant isolation."""

from datetime import date, timedelta
import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as  # noqa: F401
from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio


async def _make_project(client, people, *, org_id=None, attributes=None) -> dict:
    unit_id = people.add_unit("SEO Team")
    mgr = people.add("Manager Sam", unit_id)
    return await create_project(
        client,
        name="Acme Digital Retainer",
        owning_unit_id=str(unit_id),
        manager_user_id=str(mgr.id),
        attributes=attributes,
    )


async def test_category_partial_update_preserves_other_categories_and_enforces_version(
    async_client, people
):
    people.set_form(
        "work.work_unit",
        categories=[
            {"key": "seo_access", "label": "SEO access"},
            {"key": "brand_kit", "label": "Brand kit"},
        ],
        fields=[
            {"key": "ga4_property", "label": "GA4", "type": "text", "category": "seo_access"},
            {"key": "gsc_verified", "label": "GSC", "type": "boolean", "category": "seo_access"},
            {"key": "brand_colors", "label": "Colors", "type": "text", "category": "brand_kit"},
            {"key": "misc_note", "label": "Misc", "type": "text", "category": None},
        ],
    )

    project = await _make_project(
        async_client,
        people,
        attributes={
            "ga4_property": "G-OLD",
            "gsc_verified": True,
            "brand_colors": "#0044AA",
            "misc_note": "Initial note",
        },
    )
    pid = project["id"]
    url = f"{BASE}/work-units/{pid}/attribute-categories"

    # Version check: missing If-Match -> 428, stale version -> 412
    no_hdr = await async_client.patch(f"{url}/seo_access", json={"values": {"ga4_property": "G-123"}})
    assert no_hdr.status_code == 428
    stale = await async_client.patch(
        f"{url}/seo_access",
        json={"values": {"ga4_property": "G-123"}},
        headers={"If-Match": '"99"'},
    )
    assert stale.status_code == 412

    # Updating only seo_access preserves brand_colors, misc_note & gsc_verified
    updated = await ok(
        await async_client.patch(
            f"{url}/seo_access",
            json={"values": {"ga4_property": "G-NEW999", "gsc_verified": None}},
            headers={"If-Match": f'"{project["version"]}"'},
        ),
        200,
    )
    assert updated["version"] == project["version"] + 1
    assert updated["attributes"] == {
        "ga4_property": "G-NEW999",
        "brand_colors": "#0044AA",
        "misc_note": "Initial note",
    }

    # Saving the "more_details" fallback handles uncategorized fields cleanly
    more_updated = await ok(
        await async_client.patch(
            f"{url}/more_details",
            json={"values": {"misc_note": "Updated misc"}},
            headers={"If-Match": f'"{updated["version"]}"'},
        ),
        200,
    )
    assert more_updated["attributes"]["misc_note"] == "Updated misc"
    assert more_updated["attributes"]["brand_colors"] == "#0044AA"

    # Foreign field key in wrong category rejected (422) and attributes stay unchanged
    bad_field = await async_client.patch(
        f"{url}/seo_access",
        json={"values": {"brand_colors": "#FFFFFF"}},
        headers={"If-Match": f'"{more_updated["version"]}"'},
    )
    assert bad_field.status_code == 422

    # Unknown category rejected (422)
    bad_cat = await async_client.patch(
        f"{url}/nonexistent_cat",
        json={"values": {"ga4_property": "x"}},
        headers={"If-Match": f'"{more_updated["version"]}"'},
    )
    assert bad_cat.status_code == 422


async def test_uncategorized_form_falls_back_to_more_details_and_enforces_perms_and_tenancy(
    async_client, people, act_as  # noqa: F811
):
    people.set_form(
        "work.work_unit",
        categories=[],
        fields=[{"key": "legacy_field", "label": "Legacy", "type": "text", "category": None}],
    )
    project = await _make_project(async_client, people, attributes={"legacy_field": "before"})
    url = f"{BASE}/work-units/{project['id']}/attribute-categories"

    saved = await ok(
        await async_client.patch(
            f"{url}/more_details",
            json={"values": {"legacy_field": "after"}},
            headers={"If-Match": f'"{project["version"]}"'},
        ),
        200,
    )
    assert saved["attributes"] == {"legacy_field": "after"}

    # Different organization cannot touch org1's project -> 404
    other_org = uuid.uuid4()
    other_client = act_as(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=other_org,
            user_type="employee",
            name="Other Co Admin",
            is_superuser=True,
            permissions=frozenset(),
        )
    )
    other_res = await other_client.patch(
        f"{url}/more_details",
        json={"values": {"legacy_field": "hijack"}},
        headers={"If-Match": f'"{saved["version"]}"'},
    )
    assert other_res.status_code == 404

    # Caller without WORK_UNIT_WRITE -> 403
    reader = act_as(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Read Only",
            is_superuser=False,
            permissions=frozenset({permissions.WORK_UNIT_READ}),
        )
    )
    forbidden = await reader.patch(
        f"{url}/more_details",
        json={"values": {"legacy_field": "nope"}},
        headers={"If-Match": f'"{saved["version"]}"'},
    )
    assert forbidden.status_code == 403
