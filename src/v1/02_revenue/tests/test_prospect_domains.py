"""The domain feed: the name filter, the candidates, the daily cap, claiming, outcomes, the tally and the cleanup."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import settings
from database.base import Base
from models.prospect import (
    Prospect,
    ProspectCreditUse,
    ProspectCountryRule,
    ProspectDoNotContact,
    ProspectDomainCandidate,
    ProspectRun,
    ProspectSourceSetting,
)
from services import prospect_domains as domains
from services.company_sources import SourceBadResponse, SourceUnavailable
from services.prospect_runs import india_today
from services.website_reader import SiteReading
from tests.conftest import TEST_ORG_ID
import pytest_asyncio

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def factory(tmp_path):
    """A database file, so the checks that run several at a time get connections of their own."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'domains.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FakeReader:
    """Answers per domain from a script; anything else is an unreachable site."""

    def __init__(self, readings: dict[str, SiteReading]) -> None:
        self.readings, self.asked = readings, []

    async def read(self, site: str) -> SiteReading:
        self.asked.append(site)
        return self.readings.get(site, SiteReading(domain=site, failure="unreachable", transient=True))


def good(domain: str, **fields) -> SiteReading:
    return SiteReading(domain=domain, ok=True, pages_read=2, business_name=fields.pop("name", "Bright Dental Clinic"), emails=fields.pop("emails", [f"info@{domain}"]), phones=fields.pop("phones", []), country=fields.pop("country", "IN"), **fields)


async def enable(factory, tlds=("in",)) -> None:
    async with factory() as session:
        session.add(ProspectSourceSetting(organization_id=TEST_ORG_ID, source="domain_feed", enabled=True, countries=[], regions=[], industry_keywords=[], industry_codes=[], tlds=list(tlds), max_new_per_run=200))
        await session.commit()


async def candidate(factory, domain: str, *, due: bool = True, **fields) -> str:
    stamp = now()
    async with factory() as session:
        row = ProspectDomainCandidate(
            organization_id=TEST_ORG_ID, domain=domain, tld=domain.split(".", 1)[1], detected_at=stamp - timedelta(days=8),
            check_after=stamp - timedelta(hours=1) if due else stamp + timedelta(days=3), status=fields.pop("status", "waiting"),
            attempts=fields.pop("attempts", 0), **fields,
        )
        session.add(row)
        await session.commit()
        return row.id


async def candidates(factory) -> dict[str, ProspectDomainCandidate]:
    async with factory() as session:
        return {c.domain: c for c in (await session.execute(select(ProspectDomainCandidate))).scalars()}


# ---------------------------------------------------------------- the name filter


@pytest.mark.parametrize("domain, tld, reason", [
    ("*.acme.in", "in", "wildcard"), ("xn--bcher-kva.in", "in", "punycode"), ("acme.blogspot.com", "com", "free_hosting"),
    ("my.netlify.app", "app", "free_hosting"), ("blog.acme.in", "in", "subdomain"), ("acme.co.in", "in", "subdomain"), ("acme.com", "in", "other_tld"),
    ("xkqzvbnmtr.in", "in", "random_name"), ("a1b2c3d4e5f6.in", "in", "random_name"), ("bcdfghjklm.in", "in", "random_name"),
    ("aaaabbbb.in", "in", "random_name"), ("this-is-a-very-long-name-with-many-parts-x.in", "in", "random_name"),
    ("a-b-c-d-e.in", "in", "random_name"), ("1234567890.in", "in", "random_name"), ("acme.in", "co.in", "other_tld"),
    ("-acme.in", "in", "wildcard"), ("localhost", "in", "wildcard"),
])
async def test_names_that_are_not_worth_reading_are_dropped(domain, tld, reason):
    assert domains.name_rejection(domain, tld) == reason


@pytest.mark.parametrize("domain, tld", [
    ("acme.in", "in"), ("bright-dental.in", "in"), ("sharma-traders.co.in", "co.in"), ("pune-plumbers.co.uk", "co.uk"),
    ("sweetspot.in", "in"), ("krishna2026.in", "in"), ("rhythmstudio.in", "in"), ("strengths.in", "in"),
])
async def test_ordinary_business_names_pass(domain, tld):
    assert domains.name_rejection(domain, tld) is None


# ---------------------------------------------------------------- the newreg.in feed


def feed_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://newreg.test")


async def test_the_feed_is_asked_per_ending_and_maps_each_domain():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params) | {"path": request.url.path})
        return httpx.Response(200, json={"count": 3, "domains": [
            {"domain": "Acme.in", "base_name": "acme", "tld": "in", "detected_at": "2026-12-23T04:05:06Z"},
            {"domain": "late.in", "detected_at": "2026-12-23T05:00:00+05:30"}, {"domain": 5}, "junk", {"base_name": "x"},
        ]})

    found = await domains.NewregConnector(feed_client(handler)).recent("in")
    assert seen == [{"tld": "in", "limit": "100", "path": "/api/v1/recent"}]
    assert [(d.domain, d.tld, d.detected_at) for d in found] == [
        ("acme.in", "in", datetime(2026, 12, 23, 4, 5, 6)), ("late.in", "in", datetime(2026, 12, 22, 23, 30)),
    ]


async def test_a_feed_without_a_list_is_empty_and_a_failing_feed_is_a_source_error():
    assert await domains.NewregConnector(feed_client(lambda r: httpx.Response(200, json={"count": 0}))).recent("in") == []
    with pytest.raises(SourceBadResponse):
        await domains.NewregConnector(feed_client(lambda r: httpx.Response(200, text="<html>"))).recent("in")
    with pytest.raises(SourceUnavailable):
        await domains.NewregConnector(feed_client(lambda r: httpx.Response(503))).recent("in")


class ScriptedFeed:
    def __init__(self, answers) -> None:
        self.answers, self.asked = answers, []

    async def recent(self, tld: str):
        self.asked.append(tld)
        answer = self.answers[tld]
        if isinstance(answer, Exception):
            raise answer
        return answer


def new(domain: str, tld: str = "in", days_ago: float = 0.1) -> domains.NewDomain:
    return domains.NewDomain(domain=domain, tld=tld, detected_at=now() - timedelta(days=days_ago))


async def test_polling_keeps_worthwhile_names_as_candidates_due_a_week_later_and_skips_the_rest(factory):
    await enable(factory, ("in", "co.in"))
    feed = ScriptedFeed({"in": [new("bright-dental.in"), new("xkqzvbnmtr.in"), new("*.in"), new("acme.in")], "co.in": [new("sharma.co.in", "co.in")]})
    assert await domains.poll_feed(factory, TEST_ORG_ID, feed) == 3
    assert await domains.poll_feed(factory, TEST_ORG_ID, feed) == 0  # the same names again: nothing new
    found = await candidates(factory)
    assert sorted(found) == ["acme.in", "bright-dental.in", "sharma.co.in"]
    sample = found["acme.in"]
    assert (sample.status, sample.attempts, sample.tld) == ("waiting", 0, "in")
    assert sample.check_after == sample.detected_at + timedelta(days=settings.prospect_domain_check_delay_days)
    assert feed.asked == ["in", "co.in", "in", "co.in"]
    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 0  # candidates are not prospects


async def test_a_disabled_feed_is_not_polled_and_one_failing_ending_does_not_stop_the_others(factory):
    feed = ScriptedFeed({"in": [new("acme.in")]})
    assert await domains.poll_feed(factory, TEST_ORG_ID, feed) == 0 and feed.asked == []
    await enable(factory, ("co.uk", "in"))
    feed = ScriptedFeed({"co.uk": SourceUnavailable(True), "in": [new("acme.in")]})
    assert await domains.poll_feed(factory, TEST_ORG_ID, feed) == 1
    assert feed.asked == ["co.uk", "in"]


async def test_two_polls_at_once_add_each_domain_once(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'feed.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    pool = async_sessionmaker(engine, expire_on_commit=False)
    batch = [new(f"shop{n}x.in") for n in range(6)]
    added = await asyncio.gather(*(domains._add_candidates(pool, TEST_ORG_ID, batch) for _ in range(4)))
    async with pool() as session:
        total = (await session.execute(select(func.count()).select_from(ProspectDomainCandidate))).scalar_one()
    await engine.dispose()
    assert sum(added) == 6 and total == 6


# ---------------------------------------------------------------- checking sites


async def test_a_good_business_site_becomes_a_domain_prospect_with_its_facts(factory):
    await enable(factory)
    await candidate(factory, "bright-dental.in")
    reader = FakeReader({"bright-dental.in": good("bright-dental.in", emails=["info@bright-dental.in", "dr@bright-dental.in"], phones=["+919876543210"])})

    assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 1

    async with factory() as session:
        [prospect] = (await session.execute(select(Prospect))).scalars().all()
    assert (prospect.kind, prospect.source, prospect.source_ref, prospect.status, prospect.version) == ("domain", "domain_feed", "bright-dental.in", "new", 1)
    assert (prospect.company_name, prospect.name_key, prospect.country, prospect.domain, prospect.website) == ("Bright Dental Clinic", "bright dental clinic", "IN", "bright-dental.in", "https://bright-dental.in")
    assert (prospect.contact_email, prospect.contact_phone) == ("info@bright-dental.in", "+919876543210")
    assert prospect.details["other_emails"] == ["dr@bright-dental.in"]
    row = (await candidates(factory))["bright-dental.in"]
    assert (row.status, row.prospect_id, row.claimed_at) == ("checked", prospect.id, None)


async def test_a_site_nobody_can_reach_is_tried_on_later_days_twice_then_dropped(factory):
    await enable(factory)
    await candidate(factory, "ghost.in")
    reader = FakeReader({})
    for attempt in (1, 2):
        await domains.check_due_candidates(factory, TEST_ORG_ID, reader)
        row = (await candidates(factory))["ghost.in"]
        assert (row.status, row.attempts, row.reason) == ("waiting", attempt, "unreachable")
        assert row.check_after > now() + timedelta(hours=23)  # a later day, not straight away
        assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 0  # not due again today
        async with factory() as session:
            await session.execute(update(ProspectDomainCandidate).values(check_after=now() - timedelta(minutes=1)))
            await session.commit()
    await domains.check_due_candidates(factory, TEST_ORG_ID, reader)
    row = (await candidates(factory))["ghost.in"]
    assert (row.status, row.attempts, row.reason) == ("dropped", 3, "unreachable: unreachable")


@pytest.mark.parametrize("failure", ["parked", "for_sale", "coming_soon", "default_page", "robots_disallowed", "not_html", "blocked_address", "http_error", "too_little_content"])
async def test_a_site_that_is_not_a_business_or_cannot_be_used_is_dropped_at_once(factory, failure):
    await enable(factory)
    await candidate(factory, "acme.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"acme.in": SiteReading(domain="acme.in", failure=failure)}))
    row = (await candidates(factory))["acme.in"]
    assert (row.status, row.reason, row.attempts) == ("dropped", failure, 0)
    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 0


async def test_a_business_site_with_no_email_or_phone_is_dropped(factory):
    await enable(factory)
    await candidate(factory, "acme.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"acme.in": good("acme.in", emails=[])}))
    row = (await candidates(factory))["acme.in"]
    assert (row.status, row.reason) == ("dropped", "no_contact")


async def test_do_not_contact_domains_emails_and_phones_are_never_made_into_prospects(factory):
    await enable(factory)
    async with factory() as session:
        session.add_all([
            ProspectDoNotContact(organization_id=TEST_ORG_ID, kind="domain", value="blocked.in", created_by=TEST_ORG_ID),
            ProspectDoNotContact(organization_id=TEST_ORG_ID, kind="email", value="no@mixed.in", created_by=TEST_ORG_ID),
            ProspectDoNotContact(organization_id=TEST_ORG_ID, kind="phone", value="+919000000001", created_by=TEST_ORG_ID),
        ])
        await session.commit()
    for name in ("blocked.in", "mixed.in", "allbad.in"):
        await candidate(factory, name)
    reader = FakeReader({
        "blocked.in": good("blocked.in"),
        "mixed.in": good("mixed.in", emails=["no@mixed.in", "yes@mixed.in"], phones=["+919000000001"]),
        "allbad.in": good("allbad.in", emails=["no@mixed.in"], phones=["+919000000001"]),
    })
    await domains.check_due_candidates(factory, TEST_ORG_ID, reader)
    found = await candidates(factory)
    assert (found["blocked.in"].status, found["blocked.in"].reason) == ("dropped", "do_not_contact")
    assert (found["allbad.in"].status, found["allbad.in"].reason) == ("dropped", "do_not_contact")
    async with factory() as session:
        [prospect] = (await session.execute(select(Prospect))).scalars().all()
    assert (prospect.domain, prospect.contact_email, prospect.contact_phone) == ("mixed.in", "yes@mixed.in", None)


async def test_a_domain_already_a_prospect_is_matched_not_made_again(factory):
    await enable(factory)
    async with factory() as session:
        session.add(Prospect(organization_id=TEST_ORG_ID, kind="company", source="opencorporates", source_ref="gb/1", company_name="Acme Ltd", name_key="acme", domain="acme.in", country="GB", status="new", version=1))
        await session.commit()
        existing = (await session.execute(select(Prospect.id))).scalar_one()
    await candidate(factory, "acme.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"acme.in": good("acme.in")}))
    row = (await candidates(factory))["acme.in"]
    assert (row.status, row.reason, row.prospect_id) == ("checked", "already_known", existing)
    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 1


async def test_only_due_waiting_candidates_of_an_enabled_feed_are_read(factory):
    await candidate(factory, "off.in")
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({})) == 0  # not enabled
    await enable(factory)
    await candidate(factory, "later.in", due=False)
    await candidate(factory, "done.in", status="checked")
    await candidate(factory, "taken.in", claimed_at=now())
    reader = FakeReader({"off.in": good("off.in")})
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 1
    assert reader.asked == ["off.in"]


async def test_a_candidate_taken_by_a_dead_process_is_read_again_after_the_stale_time(factory):
    await enable(factory)
    await candidate(factory, "acme.in", claimed_at=now() - timedelta(minutes=settings.prospect_run_stale_minutes + 1))
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"acme.in": good("acme.in")})) == 1


async def test_the_daily_cap_counts_claims_and_limits_the_batch(factory, monkeypatch):
    await enable(factory)
    monkeypatch.setattr(settings, "prospect_domain_check_daily_cap", 3)
    for n in range(5):
        await candidate(factory, f"shop{n}.in")
    reader = FakeReader({f"shop{n}.in": good(f"shop{n}.in") for n in range(5)})
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 3
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 0  # the day is used up
    assert len(reader.asked) == 3
    found = await candidates(factory)
    assert sorted(c.status for c in found.values()) == ["checked", "checked", "checked", "waiting", "waiting"]


async def test_a_candidate_is_claimed_by_one_process_only(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'claim.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    pool = async_sessionmaker(engine, expire_on_commit=False)
    candidate_id = await candidate(pool, "acme.in")
    won = await asyncio.gather(*(domains.claim_candidate(pool, TEST_ORG_ID, candidate_id) for _ in range(6)))
    await engine.dispose()
    assert [w for w in won if w] == ["acme.in"]


async def test_the_checks_run_a_few_at_a_time(factory, monkeypatch):
    await enable(factory)
    monkeypatch.setattr(settings, "prospect_domain_check_concurrency", 2)
    for n in range(6):
        await candidate(factory, f"shop{n}.in")
    active = peak = 0

    class Slow:
        async def read(self, site: str) -> SiteReading:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return good(site)

    await domains.check_due_candidates(factory, TEST_ORG_ID, Slow())
    assert peak == 2


async def test_two_sites_with_the_same_domain_cannot_make_two_prospects(factory):
    """A prospect made a moment earlier for the same domain by another process is matched, not duplicated."""
    await enable(factory)
    cid = await candidate(factory, "acme.in")
    async with factory() as session:
        session.add(Prospect(organization_id=TEST_ORG_ID, kind="domain", source="domain_feed", source_ref="acme.in", company_name="A", name_key="a", domain="acme.in", status="new", version=1))
        await session.commit()
    await domains.record_reading(factory, TEST_ORG_ID, cid, good("acme.in"))
    row = (await candidates(factory))["acme.in"]
    assert row.status == "checked"
    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 1


# ---------------------------------------------------------------- the tally the results read


async def test_each_check_is_counted_in_a_domain_feed_row_per_country_and_day(factory):
    await enable(factory)
    for name in ("a-shop.in", "b-shop.in", "c-shop.in", "d-shop.in"):
        await candidate(factory, name)
    reader = FakeReader({
        "a-shop.in": good("a-shop.in"), "b-shop.in": good("b-shop.in", country="AE"),
        "c-shop.in": SiteReading(domain="c-shop.in", failure="parked"), "d-shop.in": good("d-shop.in", country=None),
    })
    await domains.check_due_candidates(factory, TEST_ORG_ID, reader)
    async with factory() as session:
        runs = {r.country: r for r in (await session.execute(select(ProspectRun).where(ProspectRun.source == "domain_feed"))).scalars()}
    assert set(runs) == {"IN", "AE", "ZZ"}
    assert (runs["IN"].created, runs["IN"].found, runs["IN"].calls_used) == (1, 1, 2)
    assert (runs["ZZ"].created, runs["ZZ"].filtered_out) == (1, 1)  # the parked site and the one without a country
    assert (runs["AE"].created, runs["AE"].filtered_out) == (0, 1)  # AE is blocked by default: dropped, but counted
    assert all(r.status == "done" and r.run_date == india_today() and r.sequence == 0 and r.running_flag is None for r in runs.values())


# ---------------------------------------------------------------- the cleanup


async def old_prospect(factory, ref: str, *, days: int = 200, **fields) -> Prospect:
    async with factory() as session:
        row = Prospect(
            organization_id=TEST_ORG_ID, kind=fields.pop("kind", "company"), source=fields.pop("source", "opencorporates"),
            source_ref=ref, company_name=ref, name_key=ref, status=fields.pop("status", "new"), version=fields.pop("version", 1),
            created_at=now() - timedelta(days=days), **fields,
        )
        session.add(row)
        await session.commit()
        return row


async def prospect_refs(factory) -> list[str]:
    async with factory() as session:
        return sorted((await session.execute(select(Prospect.source_ref))).scalars())


async def test_old_checked_and_dropped_candidates_are_deleted_and_waiting_ones_are_not(factory):
    for name, status, age in (("old-done.in", "checked", 61), ("old-drop.in", "dropped", 90), ("new-done.in", "checked", 10), ("old-wait.in", "waiting", 90)):
        await candidate(factory, name, status=status)
        async with factory() as session:
            await session.execute(update(ProspectDomainCandidate).where(ProspectDomainCandidate.domain == name).values(updated_at=now() - timedelta(days=age)))
            await session.commit()
    assert await domains.clean_up(factory, TEST_ORG_ID) == (2, 0)
    assert sorted(await candidates(factory)) == ["new-done.in", "old-wait.in"]


async def test_only_untouched_run_made_prospects_are_deleted_after_their_time(factory):
    await old_prospect(factory, "untouched")
    await old_prospect(factory, "recent", days=10)
    await old_prospect(factory, "shortlisted", status="shortlisted")
    await old_prospect(factory, "edited", version=2)
    await old_prospect(factory, "assigned", owner_user_id=TEST_ORG_ID)
    await old_prospect(factory, "revealed", email_revealed_at=now())
    await old_prospect(factory, "phone", phone_status="requested")
    await old_prospect(factory, "typed", source="manual")
    await old_prospect(factory, "apollo-one", source="apollo", kind="person")
    parent = await old_prospect(factory, "parent")
    await old_prospect(factory, "child", source="domain_feed", parent_prospect_id=parent.id)
    leaded = await old_prospect(factory, "leaded", lead_id=TEST_ORG_ID)
    paid = await old_prospect(factory, "paid")
    async with factory() as session:
        session.add(ProspectCreditUse(organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="company", reserved=1, spent=1, status="settled", prospect_id=paid.id, actor_user_id=TEST_ORG_ID))
        await session.commit()
    removed = await domains.clean_up(factory, TEST_ORG_ID)
    assert removed == (0, 1)  # only "untouched": a parent and its child keep each other
    assert await prospect_refs(factory) == sorted(["recent", "shortlisted", "edited", "assigned", "revealed", "phone", "typed", "apollo-one", "parent", "child", "leaded", "paid"])


async def test_cleanup_can_be_turned_off_and_works_in_batches(factory, monkeypatch):
    for n in range(7):
        await old_prospect(factory, f"p{n}")
    monkeypatch.setattr(domains, "BATCH", 3)
    monkeypatch.setattr(settings, "prospect_untouched_retention_days", 0)
    monkeypatch.setattr(settings, "prospect_candidate_retention_days", 0)
    assert await domains.clean_up(factory, TEST_ORG_ID) == (0, 0)
    monkeypatch.setattr(settings, "prospect_untouched_retention_days", 180)
    assert await domains.clean_up(factory, TEST_ORG_ID) == (0, 7)
    assert await prospect_refs(factory) == []


async def test_cleanup_does_not_touch_another_organization(factory):
    other = datetime(2026, 1, 1)
    async with factory() as session:
        session.add(Prospect(organization_id=TEST_ORG_ID.__class__(int=5), kind="company", source="opencorporates", source_ref="theirs", company_name="x", name_key="x", status="new", version=1, created_at=other))
        await session.commit()
    assert await domains.clean_up(factory, TEST_ORG_ID) == (0, 0)
    assert await prospect_refs(factory) == ["theirs"]


# ---------------------------------------------------------------- the loops cannot die, and a failing candidate is dropped in the end


class Exploding:
    async def read(self, site: str) -> SiteReading:
        raise ValueError("an answer nobody planned for")


async def test_an_unexpected_failure_counts_an_attempt_and_the_candidate_is_dropped_in_the_end(factory):
    await enable(factory)
    await candidate(factory, "bad.in")
    await candidate(factory, "good.in")
    reader = type("Mixed", (), {"read": lambda self, site: Exploding().read(site) if site == "bad.in" else _good(site)})()
    assert await domains.check_due_candidates(factory, TEST_ORG_ID, reader) == 1  # the other candidate was still read
    found = await candidates(factory)
    assert (found["good.in"].status, found["bad.in"].status, found["bad.in"].attempts, found["bad.in"].reason, found["bad.in"].claimed_at) == ("checked", "waiting", 1, "error", None)
    for _ in range(2):
        async with factory() as session:
            await session.execute(update(ProspectDomainCandidate).values(check_after=now() - timedelta(minutes=1), last_checked_at=now() - timedelta(days=2)))
            await session.commit()
        await domains.check_due_candidates(factory, TEST_ORG_ID, reader)
    assert (await candidates(factory))["bad.in"].status == "dropped"


async def _good(site):
    return good(site)


async def test_the_pass_and_the_feed_poll_survive_anything(factory):
    await enable(factory)
    await candidate(factory, "bad.in")
    await domains.checks_and_cleanup(factory, TEST_ORG_ID, Exploding())  # must not raise

    class Odd:
        async def recent(self, tld):
            raise KeyError("odd")

    assert await domains.poll_feed(factory, TEST_ORG_ID, Odd()) == 0


# ---------------------------------------------------------------- the backlog


async def test_waiting_candidates_detected_long_ago_are_deleted(factory, monkeypatch):
    for name, age in (("stale-wait.in", 31), ("fresh-wait.in", 5)):
        await candidate(factory, name)
        async with factory() as session:
            await session.execute(update(ProspectDomainCandidate).where(ProspectDomainCandidate.domain == name).values(detected_at=now() - timedelta(days=age)))
            await session.commit()
    assert await domains.clean_up(factory, TEST_ORG_ID) == (1, 0)
    assert sorted(await candidates(factory)) == ["fresh-wait.in"]
    monkeypatch.setattr(settings, "prospect_waiting_retention_days", 0)
    async with factory() as session:
        await session.execute(update(ProspectDomainCandidate).values(detected_at=now() - timedelta(days=400)))
        await session.commit()
    assert await domains.clean_up(factory, TEST_ORG_ID) == (0, 0)  # 0 turns it off


# ---------------------------------------------------------------- the country rule decides what is stored


async def _rule(factory, country, rule):
    async with factory() as session:
        session.add(ProspectCountryRule(organization_id=TEST_ORG_ID, country=country, rule=rule, reviewed_by=TEST_ORG_ID))
        await session.commit()


async def only_prospect(factory) -> Prospect:
    async with factory() as session:
        return (await session.execute(select(Prospect))).scalar_one()


async def test_a_site_in_a_blocked_country_is_dropped_without_a_prospect(factory):
    await enable(factory)
    await candidate(factory, "berlin-shop.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"berlin-shop.in": good("berlin-shop.in", country="DE", phones=["+4930123456"])}))
    row = (await candidates(factory))["berlin-shop.in"]
    assert (row.status, row.reason) == ("dropped", "country_blocked")
    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 0


async def test_a_site_with_an_unknown_country_is_kept_with_no_email_or_phone_at_all(factory):
    await enable(factory)
    await candidate(factory, "mystery-shop.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({"mystery-shop.in": good("mystery-shop.in", country=None, emails=["a@mystery-shop.in", "b@mystery-shop.in"], phones=["+911"])}))
    prospect = await only_prospect(factory)
    assert (prospect.country, prospect.contact_email, prospect.contact_phone) == (None, None, None)
    assert "other_emails" not in prospect.details and "other_phones" not in prospect.details
    assert (await candidates(factory))["mystery-shop.in"].status == "checked"


async def test_call_only_keeps_the_phone_and_drops_the_email_and_a_site_with_only_an_email_is_dropped(factory):
    await enable(factory)
    await _rule(factory, "AE", "call_only")
    await candidate(factory, "dubai-a.in")
    await candidate(factory, "dubai-b.in")
    await domains.check_due_candidates(factory, TEST_ORG_ID, FakeReader({
        "dubai-a.in": good("dubai-a.in", country="AE", emails=["info@dubai-a.in"], phones=["+97141234567"]),
        "dubai-b.in": good("dubai-b.in", country="AE", emails=["info@dubai-b.in"]),
    }))
    found = await candidates(factory)
    assert (found["dubai-b.in"].status, found["dubai-b.in"].reason) == ("dropped", "country_rule")
    prospect = await only_prospect(factory)
    assert (prospect.domain, prospect.contact_email, prospect.contact_phone) == ("dubai-a.in", None, "+97141234567")
    assert "other_emails" not in prospect.details or prospect.details["other_emails"] == []
