"""The results page: per source and country, what was found and what became of it."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import event

from models.lead import Lead, LeadEvent
from models.prospect import Prospect, ProspectCreditUse, ProspectRun, ProspectSourceSetting
from services.prospect_runs import india_today
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.prospect_helpers import BASE, OTHER_ORG, prospecting_on  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def lead(db, status: str = "new", *, events=(), country=None) -> uuid.UUID:
    row = Lead(organization_id=TEST_ORG_ID, name="L", status=status, attributes={"country": country} if country else None, version=1)
    db.add(row)
    await db.flush()
    for name in events:
        db.add(LeadEvent(organization_id=TEST_ORG_ID, lead_id=row.id, event=name, occurred_at=now()))
    await db.commit()
    return row.id


async def prospect(db, ref: str, *, source="opencorporates", country="GB", status="new", lead_id=None, created=None, org=TEST_ORG_ID) -> Prospect:
    row = Prospect(
        organization_id=org, kind="company", source=source, source_ref=ref, company_name=ref, name_key=ref, country=country,
        status=status, lead_id=lead_id, version=1, created_at=created or now(),
    )
    db.add(row)
    await db.commit()
    return row


async def results(client, **params) -> dict:
    res = await client.get(f"{BASE}/prospects/results", params=params)
    assert res.status_code == 200, res.text
    return res.json()


def by_key(body: dict) -> dict:
    return {(r["source"], r["country"]): r for r in body["rows"]}


async def test_what_became_of_the_prospects_is_counted_per_source_and_country(async_client, db_session):
    lead_new = await lead(db_session)
    lead_qualified = await lead(db_session, "qualified", events=["qualified"])
    lead_converted_after = await lead(db_session, "converted", events=["qualified", "converted"])
    lead_converted_direct = await lead(db_session, "converted")
    lead_lost_after = await lead(db_session, "disqualified", events=["qualified"])
    lead_lost = await lead(db_session, "disqualified")
    for ref, status, lead_id in (
        ("a", "new", None), ("b", "shortlisted", None), ("c", "rejected", None), ("d", "added_as_lead", lead_new),
        ("e", "added_as_lead", lead_qualified), ("f", "added_as_lead", lead_converted_after), ("g", "added_as_lead", lead_converted_direct),
        ("h", "added_as_lead", lead_lost_after), ("i", "added_as_lead", lead_lost),
    ):
        await prospect(db_session, ref, status=status, lead_id=lead_id)
    await prospect(db_session, "us1", source="manual", country="US", status="shortlisted")
    await prospect(db_session, "old", created=now() - timedelta(days=60))  # before the period
    await prospect(db_session, "other-org", org=OTHER_ORG)

    body = await results(async_client)
    rows = by_key(body)
    gb = rows[("opencorporates", "GB")]
    assert (gb["found"], gb["shortlisted"], gb["rejected"], gb["added_as_lead"]) == (9, 7, 1, 6)
    # qualified: now qualified, now converted (with or without a qualified event), or qualified once and lost since
    assert (gb["leads_qualified"], gb["leads_converted"]) == (4, 2)
    assert (rows[("manual", "US")]["found"], rows[("manual", "US")]["shortlisted"]) == (1, 1)
    assert [r["source"] for r in body["rows"]] == ["opencorporates", "manual"]
    assert (body["date_to"], body["date_from"]) == (india_today().isoformat(), (india_today() - timedelta(days=29)).isoformat())


async def test_the_dates_asked_for_are_india_days_and_both_ends_count(async_client, db_session):
    today = india_today()
    ist_midnight_utc = datetime.combine(today, datetime.min.time()) - timedelta(hours=5, minutes=30)
    await prospect(db_session, "just-in", created=ist_midnight_utc)
    await prospect(db_session, "just-before", created=ist_midnight_utc - timedelta(seconds=1))
    await prospect(db_session, "last-second", created=ist_midnight_utc + timedelta(hours=24) - timedelta(seconds=1))
    rows = by_key(await results(async_client, **{"from": today.isoformat(), "to": today.isoformat()}))
    assert rows[("opencorporates", "GB")]["found"] == 2


async def test_found_for_a_run_source_comes_from_the_runs_so_deleted_prospects_still_count(async_client, db_session):
    today = india_today()
    await prospect(db_session, "kept")
    db_session.add_all([
        ProspectRun(organization_id=TEST_ORG_ID, source="opencorporates", country="GB", run_date=today, sequence=0, status="done", trigger="schedule", window_from=today, window_to=today, chain_to=today, found=40, created=25, calls_used=3, started_at=now(), heartbeat_at=now()),
        ProspectRun(organization_id=TEST_ORG_ID, source="opencorporates", country="GB", run_date=today, sequence=1, status="done", trigger="manual", window_from=today, window_to=today, chain_to=today, found=10, created=5, calls_used=1, started_at=now(), heartbeat_at=now()),
        ProspectRun(organization_id=TEST_ORG_ID, source="opencorporates", country="IN", run_date=today, sequence=0, status="skipped", reason="country_blocked", trigger="schedule", window_from=today, window_to=today, chain_to=today, calls_used=0, started_at=now(), heartbeat_at=now()),
        ProspectRun(organization_id=TEST_ORG_ID, source="opencorporates", country="GB", run_date=today - timedelta(days=90), sequence=0, status="done", trigger="schedule", window_from=today, window_to=today, chain_to=today, created=99, calls_used=9, started_at=now(), heartbeat_at=now()),
        ProspectRun(organization_id=OTHER_ORG, source="opencorporates", country="GB", run_date=today, sequence=0, status="done", trigger="schedule", window_from=today, window_to=today, chain_to=today, created=77, calls_used=7, started_at=now(), heartbeat_at=now()),
    ])
    await db_session.commit()
    rows = by_key(await results(async_client))
    gb = rows[("opencorporates", "GB")]
    assert (gb["found"], gb["api_calls_used"]) == (30, 4)  # 25 + 5 made by the runs, though only one prospect is left
    assert ("opencorporates", "IN") not in rows  # a skipped run brought nothing


async def test_the_domain_feeds_unknown_country_rows_are_shown_without_a_country(async_client, db_session):
    today = india_today()
    db_session.add(ProspectRun(organization_id=TEST_ORG_ID, source="domain_feed", country="ZZ", run_date=today, sequence=0, status="done", trigger="schedule", window_from=today, window_to=today, chain_to=today, found=3, created=3, calls_used=6, started_at=now(), heartbeat_at=now()))
    await db_session.commit()
    row = by_key(await results(async_client))[("domain_feed", None)]
    assert (row["found"], row["api_calls_used"]) == (3, 6)


async def test_apollo_credits_are_counted_by_the_day_used_and_the_country_of_the_person(async_client, db_session):
    person = await prospect(db_session, "ap-1", source="apollo", country="IN")
    gb_person = await prospect(db_session, "ap-2", source="apollo", country="GB")
    lead_in = await lead(db_session, country="in")
    month = "2026-12"
    uses = [
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="email", reserved=1, spent=1, status="settled", prospect_id=person.id, actor_user_id=TEST_USER_ID),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="mobile", reserved=8, spent=8, status="settled", prospect_id=person.id, actor_user_id=TEST_USER_ID),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="email", reserved=1, spent=1, status="settled", prospect_id=gb_person.id, actor_user_id=TEST_USER_ID),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="email", reserved=1, spent=0, status="released", prospect_id=gb_person.id, actor_user_id=TEST_USER_ID),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="email", reserved=1, spent=1, status="settled", prospect_id=person.id, actor_user_id=TEST_USER_ID, created_at=now() - timedelta(days=45)),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month=month, kind="email", reserved=1, spent=1, status="settled", lead_id=lead_in, actor_user_id=TEST_USER_ID),
        ProspectCreditUse(organization_id=TEST_ORG_ID, provider="opencorporates", month=month, kind="call", reserved=1, spent=1, status="settled", actor_user_id=uuid.UUID(int=0)),
    ]
    db_session.add_all(uses)
    await db_session.commit()
    rows = by_key(await results(async_client))
    assert (rows[("apollo", "IN")]["apollo_credits_spent"], rows[("apollo", "IN")]["api_calls_used"]) == (10, 3)  # the lead's reveal joins its country
    assert (rows[("apollo", "GB")]["apollo_credits_spent"], rows[("apollo", "GB")]["api_calls_used"]) == (1, 1)
    assert not any(r["source"] == "opencorporates" for r in rows.values())  # registry calls are the runs' business


async def test_a_typed_monthly_cost_is_attached_and_a_source_with_one_is_listed_even_with_nothing(async_client, db_session):
    await prospect(db_session, "a")
    db_session.add_all([
        ProspectSourceSetting(organization_id=TEST_ORG_ID, source="opencorporates", enabled=False, countries=[], regions=[], industry_keywords=[], industry_codes=[], tlds=[], max_new_per_run=200, monthly_cost=225, cost_currency="GBP"),
        ProspectSourceSetting(organization_id=TEST_ORG_ID, source="apollo", enabled=False, countries=[], regions=[], industry_keywords=[], industry_codes=[], tlds=[], max_new_per_run=200, monthly_cost=100, cost_currency="USD"),
    ])
    await db_session.commit()
    body = await results(async_client)
    rows = by_key(body)
    assert (rows[("opencorporates", "GB")]["monthly_cost"], rows[("opencorporates", "GB")]["cost_currency"]) == (225.0, "GBP")
    assert (rows[("apollo", None)]["monthly_cost"], rows[("apollo", None)]["cost_currency"], rows[("apollo", None)]["found"]) == (100.0, "USD", 0)
    assert [r["source"] for r in body["rows"]] == ["opencorporates", "apollo"]  # in the order the sources are listed


async def test_bad_dates_are_refused(async_client):
    for params in ({"from": "2026-12-10", "to": "2026-12-01"}, {"from": "2024-01-01", "to": "2026-12-01"}):
        res = await async_client.get(f"{BASE}/prospects/results", params=params)
        assert res.status_code == 422, res.text
    assert (await async_client.get(f"{BASE}/prospects/results", params={"from": "nonsense"})).status_code == 422


async def test_the_page_asks_for_a_fixed_number_of_queries_however_many_prospects_there_are(async_client, db_session, test_engine):
    async def count_for(n: int) -> int:
        for k in range(n):
            lead_id = await lead(db_session, "qualified", events=["qualified"])
            await prospect(db_session, f"n{n}-{k}", source=("opencorporates", "manual", "apollo")[k % 3], country=("GB", "US", "IN")[k % 3], status="added_as_lead", lead_id=lead_id)
        seen = []

        def counter(conn, cursor, statement, *args):
            seen.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", counter)
        try:
            await results(async_client)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", counter)
        return len([s for s in seen if s.lstrip().upper().startswith("SELECT")])

    few = await count_for(3)
    many = await count_for(30)
    assert few == many and many <= 10
