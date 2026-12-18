"""Key accounts, account plans/reviews, market segments, CSV segment import, and segment summary."""
from datetime import date, datetime, timedelta, timezone
import uuid

import pytest

from dependencies import get_actor
from main import app
from models.opportunity import Opportunity
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_permissions import BASE

pytestmark = pytest.mark.asyncio


def _set_actor(user_id: uuid.UUID, *codes: str, superuser: bool = False) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Actor",
        permissions=frozenset(codes),
        is_superuser=superuser,
    )


def _client_payload(owner_id: uuid.UUID, name: str = "Acme Corp", **extra) -> dict:
    return {
        "name": name,
        "legal_name": f"{name} Pvt Ltd",
        "client_type": "company",
        "billing_address": {
            "line1": "10 MG Road",
            "city": "Bengaluru",
            "state": "Karnataka",
            "state_code": "29",
            "postal_code": "560001",
            "country": "IN",
        },
        "owner_user_id": str(owner_id),
        **extra,
    }


async def test_key_account_patch_rule_filter_plans_reviews_and_deletion(async_client, db_session):
    owner = TEST_USER_ID
    acct_mgr = uuid.uuid4()
    other_sales = uuid.uuid4()

    # Create a customer as normal client.write user
    res = await async_client.post(f"{BASE}/clients", json=_client_payload(owner, "Key Co"))
    assert res.status_code == 201, res.text
    client = res.json()
    cid = client["id"]
    assert client["is_key_account"] is False

    # Normal client.write user cannot flip is_key_account or account_manager_user_id; other fields not applied
    _set_actor(owner, permissions.CLIENT_READ, permissions.CLIENT_WRITE)
    denied = await async_client.patch(
        f"{BASE}/clients/{cid}",
        json={"name": "Should Not Change", "is_key_account": True},
        headers={"If-Match": f'"{client["version"]}"'},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "KEY_ACCOUNT_MANAGE_REQUIRED"
    still = (await async_client.get(f"{BASE}/clients/{cid}")).json()
    assert still["name"] == "Key Co" and still["is_key_account"] is False

    # Cannot create an account plan before customer is marked key account
    not_key = await async_client.post(
        f"{BASE}/clients/{cid}/account-plans",
        json={"period_label": "FY 2026-27", "objectives": "Expand"},
    )
    assert not_key.status_code == 409
    assert not_key.json()["detail"]["code"] == "NOT_KEY_ACCOUNT"

    # Holder of revenue.key_account.manage marks key account and picks account manager
    _set_actor(owner, permissions.CLIENT_READ, permissions.CLIENT_WRITE, permissions.KEY_ACCOUNT_MANAGE)
    marked = await async_client.patch(
        f"{BASE}/clients/{cid}",
        json={"is_key_account": True, "account_manager_user_id": str(acct_mgr)},
        headers={"If-Match": f'"{still["version"]}"'},
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["is_key_account"] is True
    assert marked.json()["account_manager_user_id"] == str(acct_mgr)

    # Second non-key customer
    await async_client.post(f"{BASE}/clients", json=_client_payload(owner, "Regular Co"))
    key_only = (await async_client.get(f"{BASE}/clients", params={"key_account": "true"})).json()
    assert [c["name"] for c in key_only["data"]] == ["Key Co"]

    # Record rule on account plans: another salesperson (neither owner nor account_manager) is refused
    _set_actor(other_sales, permissions.CLIENT_READ, permissions.CLIENT_WRITE)
    denied_plan = await async_client.post(
        f"{BASE}/clients/{cid}/account-plans",
        json={"period_label": "FY 2026-27"},
    )
    assert denied_plan.status_code == 403

    # Account manager (with client.write only) CAN create/edit/review their own customer's plan
    _set_actor(acct_mgr, permissions.CLIENT_READ, permissions.CLIENT_WRITE)
    p1 = await async_client.post(
        f"{BASE}/clients/{cid}/account-plans",
        json={
            "period_label": "FY 2026-27",
            "objectives": "Grow ARR by 40%",
            "revenue_target": {"amount": 2500000, "currency": "INR"},
            "opportunities_to_grow": "Add AMC",
            "risks": "Budget freeze",
            "relationship_notes": "Quarterly QBR with CTO",
            "next_review_on": "2026-12-30",
            "status": "active",
        },
    )
    assert p1.status_code == 201, p1.text
    plan = p1.json()
    assert plan["revenue_target"] == {"amount": "2500000.00", "currency": "INR"}

    # Duplicate period_label on same customer -> 409
    dup_plan = await async_client.post(
        f"{BASE}/clients/{cid}/account-plans",
        json={"period_label": "FY 2026-27"},
    )
    assert dup_plan.status_code == 409

    # Create an older period plan and verify newest period first ordering
    await async_client.post(
        f"{BASE}/clients/{cid}/account-plans",
        json={"period_label": "FY 2025-26", "status": "closed"},
    )
    plans = (await async_client.get(f"{BASE}/clients/{cid}/account-plans")).json()
    assert [p["period_label"] for p in plans] == ["FY 2026-27", "FY 2025-26"]

    # PATCH with stale version -> 409
    stale = await async_client.patch(
        f"{BASE}/account-plans/{plan['id']}",
        json={"version": 99, "objectives": "Stale"},
    )
    assert stale.status_code == 409

    updated = await async_client.patch(
        f"{BASE}/account-plans/{plan['id']}",
        json={"version": plan["version"], "objectives": "Grow ARR by 50%"},
    )
    assert updated.status_code == 200 and updated.json()["version"] == 2

    # Add review and verify next_review_on updates on plan
    review = await async_client.post(
        f"{BASE}/account-plans/{plan['id']}/reviews",
        json={"notes": "Q3 QBR went well", "next_review_on": "2027-03-15"},
    )
    assert review.status_code == 201, review.text
    plans_after = (await async_client.get(f"{BASE}/clients/{cid}/account-plans")).json()
    assert plans_after[0]["next_review_on"] == "2027-03-15"
    assert len(plans_after[0]["reviews"]) == 1

    # Admin delete of customer reports and removes plans and reviews
    _set_actor(owner, permissions.CLIENT_READ, permissions.CLIENT_WRITE, superuser=True)
    impact = (await async_client.get(f"{BASE}/clients/{cid}/deletion-impact")).json()
    impact_kinds = {row["kind"]: row["count"] for row in impact["deletes"]}
    assert impact_kinds["account_plans"] == 2
    assert impact_kinds["account_reviews"] == 1
    assert (await async_client.delete(f"{BASE}/clients/{cid}")).status_code == 204


async def test_market_segment_code_is_assigned_when_left_out(async_client):
    # Someone already typed the code the series would hand out first: it is skipped.
    typed = await async_client.post(f"{BASE}/market-segments", json={"code": "SEG-0001", "name": "Typed"})
    assert typed.status_code == 201, typed.text

    codes = []
    for body in ({"name": "No code"}, {"code": "  ", "name": "Blank"}, {"code": None, "name": "Null"}):
        res = await async_client.post(f"{BASE}/market-segments", json=body)
        assert res.status_code == 201, res.text
        codes.append(res.json()["code"])
    assert codes == ["SEG-0002", "SEG-0003", "SEG-0004"]


async def test_market_segments_filtering_conversion_import_and_summary(async_client, db_session):
    # Create two segments and an archived one
    ent = (
        await async_client.post(
            f"{BASE}/market-segments",
            json={"code": "ENT", "name": "Enterprise", "description": "Large orgs"},
        )
    )
    assert ent.status_code == 201, ent.text
    ent_seg = ent.json()

    smb = (await async_client.post(f"{BASE}/market-segments", json={"code": "SMB", "name": "Small Business"})).json()
    arch = (await async_client.post(f"{BASE}/market-segments", json={"code": "OLD", "name": "Legacy"})).json()
    await async_client.patch(f"{BASE}/market-segments/{arch['id']}", json={"archived": True})

    # Duplicate code refused
    assert (await async_client.post(f"{BASE}/market-segments", json={"code": "ENT", "name": "Dup"})).status_code == 409

    # Segment in another organization
    other_seg = (
        await async_client.post(
            f"{BASE}/market-segments",
            json={"code": "OTHER", "name": "Other Org"},
            headers={"X-Organization-Id": str(uuid.uuid4())},
        )
    ).json()

    # Lead reader can list segments (sorted by name, archived hidden unless include_archived=true)
    prev_actor = app.dependency_overrides[get_actor]
    _set_actor(TEST_USER_ID, permissions.LEAD_READ)
    listed = (await async_client.get(f"{BASE}/market-segments")).json()
    assert [s["code"] for s in listed] == ["ENT", "SMB"]
    with_arch = (await async_client.get(f"{BASE}/market-segments", params={"include_archived": "true"})).json()
    assert [s["code"] for s in with_arch] == ["ENT", "OLD", "SMB"]
    app.dependency_overrides[get_actor] = prev_actor

    # Archived or other-org segment refused (422) on client & lead
    assert (
        await async_client.post(
            f"{BASE}/clients",
            json=_client_payload(TEST_USER_ID, "Bad Seg Co", market_segment_id=arch["id"]),
        )
    ).status_code == 422
    assert (
        await async_client.post(
            f"{BASE}/clients",
            json=_client_payload(TEST_USER_ID, "Cross Org Co", market_segment_id=other_seg["id"]),
        )
    ).status_code == 422

    # Lead with segment passes segment to new customer when qualified
    lead_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "contact_name": "Priya",
            "contact_email": "priya@ent.test",
            "company_name": "Ent Buyer",
            "market_segment_id": ent_seg["id"],
            "owner_user_id": str(TEST_USER_ID),
            "consent": {"given": True, "text": "yes", "channel": "web"},
        },
    )
    assert lead_res.status_code == 201, lead_res.text
    lead = lead_res.json()
    assert lead["market_segment_name"] == "Enterprise"

    # Lead without segment for filtering
    plain_lead = (
        await async_client.post(
            f"{BASE}/leads",
            json={
                "contact_name": "Bob",
                "contact_email": "bob@plain.test",
                "market_segment_id": None,
                "consent": {"given": True, "text": "yes", "channel": "web"},
            },
        )
    ).json()

    assert [x["id"] for x in (await async_client.get(f"{BASE}/leads", params={"market_segment_id": ent_seg["id"]})).json()["data"]] == [lead["id"]]
    assert [x["id"] for x in (await async_client.get(f"{BASE}/leads", params={"market_segment_id": "none"})).json()["data"]] == [plain_lead["id"]]

    # Log a call then qualify -> creates prospect client with lead's segment
    call_res = await async_client.post(
        f"{BASE}/leads/{lead['id']}/calls",
        json={"summary": "Discovery call"},
    )
    assert call_res.status_code == 201
    qual = await async_client.post(
        f"{BASE}/leads/{lead['id']}/qualify",
        json={
            "new_client": _client_payload(TEST_USER_ID, "Ent Buyer", billing_address=None),
            "opportunity": {
                "name": "Ent Rollout",
                "expected_value": {"amount": 50000, "currency": "INR"},
                "expected_close_date": "2030-06-30",
            },
        },
        headers={"If-Match": f'"{call_res.json()["lead"]["version"]}"'},
    )
    assert qual.status_code == 200, qual.text
    assert qual.json()["client"]["market_segment_id"] == ent_seg["id"]
    assert qual.json()["client"]["market_segment_name"] == "Enterprise"

    # Mark that client as key account + add won & lost opportunities for summary check
    ent_client_id = uuid.UUID(qual.json()["client"]["id"])
    await async_client.patch(
        f"{BASE}/clients/{ent_client_id}",
        json={"is_key_account": True},
        headers={"If-Match": f'"{qual.json()["client"]["version"]}"'},
    )

    smb_client = (
        await async_client.post(
            f"{BASE}/clients",
            json=_client_payload(TEST_USER_ID, "SMB Co", market_segment_id=smb["id"]),
        )
    ).json()
    none_client = (
        await async_client.post(
            f"{BASE}/clients",
            json=_client_payload(TEST_USER_ID, "No Seg Co"),
        )
    ).json()
    assert [c["name"] for c in (await async_client.get(f"{BASE}/clients", params={"market_segment_id": smb["id"]})).json()["data"]] == ["SMB Co"]
    assert [c["name"] for c in (await async_client.get(f"{BASE}/clients", params={"market_segment_id": "none"})).json()["data"]] == ["No Seg Co"]

    today = date.today()
    now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
    old_dt = now_dt - timedelta(days=60)
    db_session.add_all(
        [
            Opportunity(
                organization_id=TEST_ORG_ID,
                client_id=ent_client_id,
                name="Won In Range",
                status="won",
                expected_value=20000,
                owner_user_id=TEST_USER_ID,
                updated_at=now_dt,
            ),
            Opportunity(
                organization_id=TEST_ORG_ID,
                client_id=ent_client_id,
                name="Lost Out Of Range",
                status="lost",
                expected_value=10000,
                owner_user_id=TEST_USER_ID,
                updated_at=old_dt,
            ),
            Opportunity(
                organization_id=TEST_ORG_ID,
                client_id=uuid.UUID(none_client["id"]),
                name="Lost In Range",
                status="lost",
                expected_value=5000,
                owner_user_id=TEST_USER_ID,
                updated_at=now_dt,
            ),
        ]
    )
    await db_session.commit()

    summary = (
        await async_client.get(
            f"{BASE}/market-segments/summary",
            params={"from": (today - timedelta(days=7)).isoformat(), "to": today.isoformat()},
        )
    ).json()
    by_code = {r["code"]: r for r in summary["rows"]}
    assert by_code["ENT"]["customers"] == 1
    assert by_code["ENT"]["key_accounts"] == 1
    assert by_code["ENT"]["open_leads"] == 1  # qualified lead is still open
    assert by_code["ENT"]["open_pipeline"]["amount"] == "50000.00"
    assert by_code["ENT"]["opportunities_won"] == 1
    assert by_code["ENT"]["opportunities_lost"] == 0
    assert by_code["SMB"]["customers"] == 1
    assert by_code[None]["customers"] == 1
    assert by_code[None]["open_leads"] == 1
    assert by_code[None]["opportunities_lost"] == 1

    # Client CSV import with valid segment code & unknown segment error
    c_imp = (
        await async_client.post(f"{BASE}/client-imports", json={"file_name": "clients.csv", "total_rows": 2})
    ).json()
    c_check = (
        await async_client.post(
            f"{BASE}/client-imports/{c_imp['id']}/rows",
            json={
                "rows": [
                    {"row_no": 1, "values": {"name": "Imp Valid", "segment": "SMB"}},
                    {"row_no": 2, "values": {"name": "Imp Bad", "segment": "NOPE"}},
                ]
            },
        )
    ).json()
    assert c_check["rows"][0]["action"] == "create"
    assert c_check["rows"][1]["action"] == "error"
    assert c_check["rows"][1]["errors"][0]["column"] == "segment"
    c_run = await async_client.post(f"{BASE}/client-imports/{c_imp['id']}/run", json={"skip_errors": True})
    assert c_run.status_code == 200 and c_run.json()["created"] == 1

    # Lead CSV import with valid segment name & archived segment error
    l_imp = (
        await async_client.post(f"{BASE}/lead-imports", json={"file_name": "leads.csv", "total_rows": 2})
    ).json()
    l_check = (
        await async_client.post(
            f"{BASE}/lead-imports/{l_imp['id']}/rows",
            json={
                "rows": [
                    {"row_no": 2, "values": {"contact_name": "Imp Lead", "contact_email": "il@test.in", "segment": "Enterprise"}},
                    {"row_no": 3, "values": {"contact_name": "Bad Lead", "contact_email": "bl@test.in", "segment": "OLD"}},
                ]
            },
        )
    ).json()
    assert l_check["rows"][0]["action"] == "create"
    assert l_check["rows"][1]["action"] == "error"
    assert l_check["rows"][1]["errors"][0]["column"] == "segment"
    l_run = await async_client.post(f"{BASE}/lead-imports/{l_imp['id']}/run", json={"skip_errors": True})
    assert l_run.status_code == 200 and l_run.json()["created"] == 1
