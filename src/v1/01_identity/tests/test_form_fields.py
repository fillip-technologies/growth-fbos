"""
A form's custom fields as one list: GET and PUT /field-definitions/forms/{object_type}.

The default `async_client` acts as TEST_USER, who holds the whole permission catalog.
"""
import logging
import uuid

import httpx
import pytest

from config import settings
from models.org_unit import OrgUnit
from models.organization import Organization
from models.vertical import FieldDefinition
from services.form_fields import effective_categories
from tests.conftest import TEST_ORG_ID
from tests.test_user_access import act_as, make_user
from tests.test_vertical_packs import make_published_pack, make_vertical, section

API = "/api/identity/v1"
LEAD_FORM = f"{API}/field-definitions/forms/revenue.lead"
PROJECT_FORM = f"{API}/field-definitions/forms/work.work_unit"

REFERRAL = {
    "key": "referral_name",
    "label": "Referral name",
    "show_when": {"input": "source", "values": ["referral", "partner"]},
}
TIER = {"key": "tier", "label": "Tier", "type": "choice", "options": ["Gold", "Silver"], "required": True}
VISIT_NOTES = {"key": "visit_notes", "label": "Visit notes", "type": "long_text", "help": "What happened on site"}


def as_answered(field: dict) -> dict:
    """A field as the API answers it: every attribute present."""
    return {
        "type": "text",
        "required": False,
        "options": [],
        "help": None,
        "category": None,
        "vertical_ids": [],
        "show_when": None,
        "fields": [],
        "allow_custom_fields": False,
        **field,
    }


async def save(client: httpx.AsyncClient, url: str, fields: list[dict], revision: int) -> httpx.Response:
    return await client.put(url, json={"fields": fields}, headers={"If-Match": f'"{revision}"'})


async def stored(client: httpx.AsyncClient, object_type: str, status: str = "published") -> list[dict]:
    res = await client.get(f"{API}/field-definitions", params={"object_type": object_type, "status": status})
    assert res.status_code == 200
    return res.json()["data"]


@pytest.mark.asyncio
async def test_a_form_starts_with_no_fields(async_client):
    res = await async_client.get(LEAD_FORM)
    assert res.status_code == 200
    assert res.json() == {"object_type": "revenue.lead", "revision": 0, "categories": [], "fields": [], "notes": []}
    assert res.headers["etag"] == '"0"'


@pytest.mark.asyncio
async def test_saving_makes_the_fields_live_at_once(async_client):
    res = await save(async_client, LEAD_FORM, [REFERRAL, TIER, VISIT_NOTES], 0)
    assert res.status_code == 200, res.text
    assert res.headers["etag"] == '"1"'
    assert res.json()["revision"] == 1
    assert res.json()["fields"] == [as_answered(REFERRAL), as_answered(TIER), as_answered(VISIT_NOTES)]

    # Stored as one published list for every vertical, which forms read as they do today.
    [definition] = await stored(async_client, "revenue.lead")
    assert definition["vertical_id"] is None
    assert definition["json_schema"] == {
        "type": "object",
        "properties": {
            "referral_name": {"title": "Referral name", "type": "string"},
            "tier": {"title": "Tier", "type": "string", "enum": ["Gold", "Silver"]},
            "visit_notes": {"title": "Visit notes", "type": "string", "description": "What happened on site"},
        },
        "required": ["tier"],
    }
    assert definition["ui_schema"] == {
        "ui:order": ["referral_name", "tier", "visit_notes"],
        "referral_name": {"ui:show_when": {"input": "source", "values": ["referral", "partner"]}},
        "visit_notes": {"ui:widget": "textarea"},
    }
    assert (await async_client.get(LEAD_FORM)).json()["fields"] == res.json()["fields"]


@pytest.mark.asyncio
async def test_every_field_type_is_stored_and_read_back(async_client):
    fields = [
        {"key": "t_text", "label": "Text"},
        {"key": "t_long_text", "label": "Long text", "type": "long_text"},
        {"key": "t_number", "label": "Number", "type": "number"},
        {"key": "t_integer", "label": "Whole number", "type": "integer"},
        {"key": "t_boolean", "label": "Yes or no", "type": "boolean"},
        {"key": "t_date", "label": "Date", "type": "date"},
        {"key": "t_datetime", "label": "Date and time", "type": "datetime"},
        {"key": "t_choice", "label": "Choice", "type": "choice", "options": ["A", "B"]},
        {"key": "t_multi_choice", "label": "Several choices", "type": "multi_choice", "options": ["A", "B", "C"]},
        {"key": "t_url", "label": "Web link", "type": "url"},
        {"key": "t_email", "label": "Email", "type": "email"},
        {"key": "t_phone", "label": "Phone", "type": "phone"},
    ]
    res = await save(async_client, PROJECT_FORM, fields, 0)
    assert res.status_code == 200, res.text
    assert res.json()["fields"] == [as_answered(f) for f in fields]

    [definition] = await stored(async_client, "work.work_unit")
    properties = definition["json_schema"]["properties"]
    assert properties["t_multi_choice"] == {
        "title": "Several choices", "type": "array", "items": {"type": "string", "enum": ["A", "B", "C"]},
        "uniqueItems": True,
    }
    assert properties["t_integer"] == {"title": "Whole number", "type": "integer"}
    assert properties["t_datetime"] == {"title": "Date and time", "type": "string", "format": "date-time"}
    assert properties["t_url"]["format"] == "uri"
    assert properties["t_phone"]["format"] == "phone"


@pytest.mark.asyncio
async def test_vertical_ids_ignored_and_form_keyed_by_object_type(async_client, db_session, caplog):
    construction = await make_vertical(async_client, "construction")
    interiors = await make_vertical(async_client, "interiors")
    # Pre-existing legacy vertical-scoped definition remains readable and merges on GET.
    db_session.add(
        FieldDefinition(
            organization_id=TEST_ORG_ID,
            vertical_id=uuid.UUID(interiors["id"]),
            object_type="work.work_unit",
            version_no=1,
            json_schema={"type": "object", "properties": {"legacy_note": {"title": "Legacy note", "type": "string"}}},
            ui_schema={"ui:order": ["legacy_note"]},
            status="published",
        )
    )
    await db_session.commit()
    merged = (await async_client.get(PROJECT_FORM)).json()
    assert [f["key"] for f in merged["fields"]] == ["legacy_note"]
    assert merged["fields"][0]["vertical_ids"] == []

    fields = [
        {"key": "site_code", "label": "Site code"},
        {"key": "permit_number", "label": "Permit number", "vertical_ids": [construction["id"]]},
        {
            "key": "finish", "label": "Finish", "type": "choice", "options": ["Matte", "Gloss"],
            "vertical_ids": [construction["id"], interiors["id"]],
        },
    ]
    with caplog.at_level(logging.WARNING):
        res = await save(async_client, PROJECT_FORM, fields, merged["revision"])
    assert res.status_code == 200, res.text
    assert [f["key"] for f in res.json()["fields"]] == ["site_code", "permit_number", "finish"]
    assert all(f["vertical_ids"] == [] for f in res.json()["fields"])
    assert any("Ignoring deprecated vertical_ids" in rec.message for rec in caplog.records)

    live = await stored(async_client, "work.work_unit")
    assert len(live) == 1
    assert live[0]["vertical_id"] is None
    assert set(live[0]["json_schema"]["properties"]) == {"site_code", "permit_number", "finish"}

    async def keys_shown(vertical_id: str | None = None) -> set[str]:
        params = {"object_type": "work.work_unit", "status": "published", "scoped": "true"}
        if vertical_id:
            params["vertical_id"] = vertical_id
        data = (await async_client.get(f"{API}/field-definitions", params=params)).json()["data"]
        return {key for d in data for key in d["json_schema"]["properties"]}

    assert await keys_shown(construction["id"]) == {"site_code", "permit_number", "finish"}
    assert await keys_shown(interiors["id"]) == {"site_code", "permit_number", "finish"}
    assert await keys_shown() == {"site_code", "permit_number", "finish"}


@pytest.mark.asyncio
async def test_saving_again_retires_the_old_lists_without_deleting_them(async_client):
    assert (await save(async_client, LEAD_FORM, [REFERRAL, TIER], 0)).status_code == 200
    res = await save(async_client, LEAD_FORM, [TIER], 1)
    assert res.status_code == 200, res.text
    assert res.json()["revision"] == 2
    assert [f["key"] for f in res.json()["fields"]] == ["tier"]

    retired = await stored(async_client, "revenue.lead", status="retired")
    assert [set(d["json_schema"]["properties"]) for d in retired] == [{"referral_name", "tier"}]
    assert len(await stored(async_client, "revenue.lead")) == 1

    # A save quoting an older revision is refused: someone else saved in between.
    stale = await save(async_client, LEAD_FORM, [REFERRAL], 1)
    assert stale.status_code == 412
    assert stale.json()["code"] == "PRECONDITION_FAILED"


@pytest.mark.asyncio
async def test_hand_made_and_pack_lists_merge_into_one_and_saving_replaces_them(async_client):
    # A hand-made list for every vertical, made and published the old way (it ends at version 2).
    res = await async_client.post(f"{API}/field-definitions", json={
        "object_type": "work.work_unit",
        "json_schema": {
            "type": "object",
            "properties": {"tier": {"title": "Tier", "type": "string", "enum": ["Free", "Pro"]}},
            "required": ["tier"],
        },
        "ui_schema": {"ui:order": ["tier"]},
    })
    assert res.status_code == 201, res.text
    hand_made = res.json()
    assert (await async_client.post(f"{API}/field-definitions/{hand_made['id']}/publish")).status_code == 200

    # A field set (pack) installs site_code, and a different field under the same key.
    site_code = {"key": "site_code", "label": "Site code", "type": "text"}
    other_tier = {"key": "tier", "label": "Tier", "type": "text"}
    pack = await make_published_pack(async_client, [section("work.work_unit", site_code, other_tier)])
    res = await async_client.put(f"{API}/vertical-packs/{pack['id']}/installation", json={"version_no": 1})
    assert res.status_code == 200, res.text
    assert pack["vertical"] is None

    form = (await async_client.get(PROJECT_FORM)).json()
    assert form["revision"] == 2
    assert [(f["key"], f["type"], f["vertical_ids"]) for f in form["fields"]] == [
        ("tier", "choice", []),
        ("site_code", "text", []),
    ]
    assert len(form["notes"]) == 1
    assert "(tier)" in form["notes"][0]

    # Saving what the editor shows makes it the form's one list; the old lists are retired.
    res = await save(async_client, PROJECT_FORM, form["fields"], form["revision"])
    assert res.status_code == 200, res.text
    assert res.json()["revision"] == 3
    assert res.json()["fields"] == form["fields"]
    assert res.json()["notes"] == []

    live = await stored(async_client, "work.work_unit")
    assert {d["vertical_id"] for d in live} == {None}
    assert all(d["source_pack_id"] is None for d in live)
    retired = await stored(async_client, "work.work_unit", status="retired")
    assert hand_made["id"] in {d["id"] for d in retired}
    assert any(d["source_pack_id"] == pack["id"] for d in retired)


@pytest.mark.asyncio
async def test_keys_the_system_uses_and_wrong_fields_are_refused(async_client):
    budget = await save(async_client, LEAD_FORM, [{"key": "budget", "label": "Budget"}], 0)
    assert budget.status_code == 422
    assert budget.json()["code"] == "FIELD_SCHEMA_INVALID"
    assert "budget" in budget.json()["detail"]

    task_form = f"{API}/field-definitions/forms/task.task"
    for reserved in ("outcome", "custom_fields", "custom_entries"):
        rejected = await save(async_client, task_form, [{"key": reserved, "label": reserved}], 0)
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "FIELD_SCHEMA_INVALID"

    wrong_lists = [
        [{"key": "tier", "label": "Tier", "type": "choice", "options": ["Only one"]}],
        [{"key": "note", "label": "Note", "options": ["A", "B"]}],
        [{"key": "tier", "label": "Tier"}, {"key": "tier", "label": "Again"}],
        [{"key": "Bad Key", "label": "Bad"}],
        [{"key": "note", "label": "   "}],
        [{"key": "note", "label": "Note", "show_when": {"input": "source", "values": []}}],
        [{"key": "note", "label": "Note", "show_when": {"input": "note", "values": ["x"]}}],
    ]
    for wrong in wrong_lists:
        res = await save(async_client, LEAD_FORM, wrong, 0)
        assert res.status_code == 422, wrong

    assert (await async_client.get(f"{API}/field-definitions/forms/nope.thing")).status_code == 404
    assert (await save(async_client, f"{API}/field-definitions/forms/nope.thing", [], 0)).status_code == 404
    assert await stored(async_client, "revenue.lead") == []

    # Unknown or deprecated vertical_ids are ignored even alongside show_when.
    res = await save(
        async_client,
        LEAD_FORM,
        [{"key": "note", "label": "Note", "vertical_ids": [str(uuid.uuid4())], "show_when": {"input": "source", "values": ["referral"]}}],
        0,
    )
    assert res.status_code == 200
    assert res.json()["fields"][0]["vertical_ids"] == []
    assert res.json()["fields"][0]["show_when"] == {"input": "source", "values": ["referral"]}


@pytest.mark.asyncio
async def test_entries_field_with_conditional_subfields_and_custom_fields(async_client):
    task_form = f"{API}/field-definitions/forms/task.task"
    audit_findings = {
        "key": "findings",
        "label": "SEO Findings",
        "type": "entries",
        "allow_custom_fields": True,
        "fields": [
            {
                "key": "problem_type",
                "label": "Problem type",
                "type": "choice",
                "required": True,
                "options": ["Technical", "On-page"],
            },
            {
                "key": "page_url",
                "label": "Affected URL",
                "type": "url",
                "show_when": {"input": "problem_type", "values": ["Technical"]},
            },
        ],
    }

    bad_entries = [
        [{"key": "findings", "label": "Findings", "type": "entries", "fields": []}],
        [{"key": "notes", "label": "Notes", "type": "text", "allow_custom_fields": True}],
        [
            audit_findings,
            {"key": "summary", "label": "Summary", "show_when": {"input": "findings", "values": ["Technical"]}},
        ],
    ]
    for bad in bad_entries:
        assert (await save(async_client, task_form, bad, 0)).status_code == 422

    res = await save(async_client, task_form, [audit_findings], 0)
    assert res.status_code == 200
    body = res.json()
    assert len(body["fields"]) == 1
    saved_field = body["fields"][0]
    assert saved_field["type"] == "entries"
    assert saved_field["allow_custom_fields"] is True
    assert [sf["key"] for sf in saved_field["fields"]] == ["problem_type", "page_url"]
    assert saved_field["fields"][1]["show_when"] == {"input": "problem_type", "values": ["Technical"]}

    scoped = await async_client.get(f"{API}/field-definitions", params={"object_type": "task.task", "scoped": True})
    assert scoped.status_code == 200
    items = scoped.json()["data"]
    assert len(items) == 1
    schema_prop = items[0]["json_schema"]["properties"]["findings"]
    assert schema_prop["type"] == "array"
    assert schema_prop["items"]["type"] == "object"
    assert schema_prop["items"]["required"] == ["problem_type"]
    ui = items[0]["ui_schema"]["findings"]
    assert ui["ui:allow_custom_fields"] is True
    assert ui["items"]["page_url"]["ui:show_when"] == {"input": "problem_type", "values": ["Technical"]}


@pytest.mark.asyncio
async def test_reading_needs_read_and_saving_needs_publish(async_client, db_session):
    reader = await make_user(db_session, "reader@example.com", grants=[("identity.field_definition.read", None, False)])
    act_as(reader.id)
    assert (await async_client.get(LEAD_FORM)).status_code == 200
    assert (await save(async_client, LEAD_FORM, [TIER], 0)).status_code == 403

    publisher = await make_user(
        db_session, "publisher@example.com", grants=[("identity.field_definition.publish", None, False)]
    )
    act_as(publisher.id)
    assert (await async_client.get(LEAD_FORM)).status_code == 403
    assert (await save(async_client, LEAD_FORM, [TIER], 0)).status_code == 200

    nobody = await make_user(db_session, "nobody@example.com")
    act_as(nobody.id)
    assert (await async_client.get(LEAD_FORM)).status_code == 403
    assert (await save(async_client, LEAD_FORM, [TIER], 1)).status_code == 403


@pytest.mark.asyncio
async def test_form_categories_round_trip_validation_and_more_details_fallback(async_client, db_session, monkeypatch):
    from tests.conftest import TEST_CLIENT_ID

    seo_unit = OrgUnit(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="SEO Team",
        code="SEO",
        unit_type="team",
        path="/seo",
    )
    other_org = Organization(
        id=uuid.uuid4(),
        client_id=TEST_CLIENT_ID,
        name="Other Co",
        code="OTHERPD1",
        email="other@example.com",
        base_currency="INR",
        fiscal_year_start="01-04",
        timezone="Asia/Kolkata",
        status="active",
    )
    other_unit = OrgUnit(
        id=uuid.uuid4(),
        organization_id=other_org.id,
        name="Other SEO Team",
        code="OSEO",
        unit_type="team",
        path="/oseo",
    )
    db_session.add_all([seo_unit, other_org, other_unit])
    await db_session.commit()

    # Forms without categories behave as one "More details" category.
    r_uncat = await save(async_client, PROJECT_FORM, [{"key": "notes_extra", "label": "Extra notes"}], 0)
    assert r_uncat.status_code == 200, r_uncat.text
    assert r_uncat.json()["categories"] == []
    fallback = effective_categories([], [])
    assert [(c.key, c.label) for c in fallback] == [("more_details", "More details")]

    categories = [
        {
            "key": "seo_access",
            "label": "SEO access & analytics",
            "description": "Search Console & Analytics credentials owner contact.",
            "show_for_kinds": ["seo_retainer", "full_service"],
            "team_unit_id": str(seo_unit.id),
        },
        {
            "key": "brand_kit",
            "label": "Brand & creative",
        },
    ]
    fields = [
        {"key": "ga4_property", "label": "GA4 Property ID", "category": "seo_access", "required": True},
        {"key": "brand_colors", "label": "Brand colors", "category": "brand_kit"},
        {"key": "kickoff_note", "label": "Kickoff note"},
    ]
    saved = await async_client.put(
        PROJECT_FORM,
        json={"categories": categories, "fields": fields},
        headers={"If-Match": '"1"'},
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert len(body["categories"]) == 2
    assert body["categories"][0]["team_unit_id"] == str(seo_unit.id)
    assert body["categories"][0]["show_for_kinds"] == ["seo_retainer", "full_service"]
    assert [f["category"] for f in body["fields"]] == ["seo_access", "brand_kit", None]

    [stored_def] = await stored(async_client, "work.work_unit")
    assert stored_def["ui_schema"]["ui:categories"][0]["key"] == "seo_access"
    assert stored_def["ui_schema"]["ui:categories"][0]["team_unit_id"] == str(seo_unit.id)
    assert stored_def["ui_schema"]["ga4_property"]["ui:category"] == "seo_access"

    # Uncategorized fields alongside configured categories append "More details".
    from schemas.vertical import FormCategory, FormField

    mixed_cats = effective_categories(
        [FormCategory(**c) for c in body["categories"]],
        [FormField(**f) for f in body["fields"]],
    )
    assert [c.key for c in mixed_cats] == ["seo_access", "brand_kit", "more_details"]

    # Internal endpoint used by Delivery
    monkeypatch.setattr(settings, "internal_service_token", "pd1-internal-tok")
    assert (
        await async_client.get(f"{API}/internal/forms/work.work_unit", params={"organization_id": str(TEST_ORG_ID)})
    ).status_code == 403
    internal_res = await async_client.get(
        f"{API}/internal/forms/work.work_unit",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "pd1-internal-tok"},
    )
    assert internal_res.status_code == 200
    assert [c["key"] for c in internal_res.json()["categories"]] == ["seo_access", "brand_kit"]

    other_internal = await async_client.get(
        f"{API}/internal/forms/work.work_unit",
        params={"organization_id": str(other_org.id)},
        headers={"X-FBOS-Internal-Token": "pd1-internal-tok"},
    )
    assert other_internal.status_code == 200
    assert other_internal.json()["categories"] == []
    assert other_internal.json()["fields"] == []

    # Invalid inputs refused: unknown category ref, duplicate keys, secret type, cross-org unit
    bad_payloads = [
        {
            "categories": [{"key": "a", "label": "A"}],
            "fields": [{"key": "f1", "label": "F1", "category": "missing"}],
        },
        {
            "categories": [{"key": "dup", "label": "A"}, {"key": "dup", "label": "B"}],
            "fields": [],
        },
        {
            "categories": [],
            "fields": [{"key": "api_secret", "label": "Secret", "type": "secret"}],
        },
        {
            "categories": [{"key": "bad_unit", "label": "Bad unit", "team_unit_id": str(other_unit.id)}],
            "fields": [],
        },
    ]
    for bad in bad_payloads:
        err = await async_client.put(PROJECT_FORM, json=bad, headers={"If-Match": '"2"'})
        assert err.status_code == 422, bad

    # Manual FieldDefinition POST also rejects secret/password types
    raw_secret = await async_client.post(
        f"{API}/field-definitions",
        json={
            "object_type": "work.work_unit",
            "json_schema": {"type": "object", "properties": {"pw": {"type": "string", "format": "password"}}},
        },
    )
    assert raw_secret.status_code == 422


@pytest.mark.asyncio
async def test_amc_forms_are_registered(async_client):
    for object_type in ("revenue.amc_plan", "revenue.amc"):
        url = f"{API}/field-definitions/forms/{object_type}"
        res = await async_client.get(url)
        assert res.status_code == 200, res.text
        assert res.json()["object_type"] == object_type
        saved = await save(async_client, url, [{"key": "site_code", "label": "Site code"}], 0)
        assert saved.status_code == 200, saved.text
        assert [f["key"] for f in saved.json()["fields"]] == ["site_code"]
