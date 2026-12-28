"""The company run: windows, filters, dedupe across sources, run size, the call limit, claiming, and the routes."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import settings
from database.base import Base
from models.prospect import Prospect, ProspectCreditUse, ProspectRun, ProspectSourceSetting
from services import prospect_credits as credits
from services import prospect_runs
from services.company_sources import (
    OLDEST_FIRST,
    UNORDERED,
    CompanyConnectors,
    SourceAuthError,
    SourceRateLimited,
    SourceUnavailable,
)
from services.prospect_runs import RunAlreadyRunning, RunLost, claim_run, execute_run, run_source_country
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.prospect_helpers import BASE, OTHER_ORG, prospecting_on  # noqa: F401  (fixture)
from tests.prospect_helpers import set_limit
from tests.prospect_run_helpers import FakeConnector, factory, rec, serving, wired  # noqa: F401  (fixtures)


async def _call_limit(factory, limit, org_id=TEST_ORG_ID):
    async with factory() as session:
        await set_limit(session, "opencorporates", limit, org_id)

pytestmark = pytest.mark.asyncio

TODAY = date(2026, 12, 23)


async def _setting(factory, source="opencorporates", **values) -> None:
    async with factory() as session:
        session.add(ProspectSourceSetting(
            organization_id=TEST_ORG_ID, source=source, enabled=values.pop("enabled", True),
            countries=values.pop("countries", ["GB"]), regions=values.pop("regions", []),
            industry_keywords=values.pop("industry_keywords", []), industry_codes=values.pop("industry_codes", []),
            tlds=[], max_new_per_run=values.pop("max_new_per_run", 200), **values,
        ))
        await session.commit()


async def _runs(factory) -> list[ProspectRun]:
    async with factory() as session:
        return list((await session.execute(select(ProspectRun).order_by(ProspectRun.started_at, ProspectRun.sequence))).scalars())


async def _prospects(factory) -> list[Prospect]:
    async with factory() as session:
        return list((await session.execute(select(Prospect).order_by(Prospect.registry_number))).scalars())


async def _run(factory, connector, *, country="GB", today=TODAY, source="opencorporates"):
    connectors = CompanyConnectors({source: connector})
    await run_source_country(factory, serving(connectors), TEST_ORG_ID, source, country, today=today)


# ---------------------------------------------------------------- what becomes a prospect


async def test_a_run_makes_company_prospects_with_their_registry_facts(factory):
    connector = FakeConnector([[rec("111", date(2026, 12, 20), name="Acme Traders Ltd", city="Leeds", region="Yorkshire", address="1 High St", postal_code="LS1", industry="Software", company_type="ltd")]])
    await _run(factory, connector)

    [prospect] = await _prospects(factory)
    assert (prospect.kind, prospect.source, prospect.source_ref, prospect.status, prospect.country) == ("company", "opencorporates", "gb/111", "new", "GB")
    assert (prospect.company_name, prospect.name_key, prospect.registry_number, prospect.jurisdiction) == ("Acme Traders Ltd", "acme traders", "111", "gb")
    assert (prospect.city, prospect.region, prospect.industry, str(prospect.incorporated_on)) == ("Leeds", "Yorkshire", "Software", "2026-12-20")
    [run] = await _runs(factory)
    assert (run.status, run.found, run.created, run.already_known, run.filtered_out, run.calls_used) == ("done", 1, 1, 0, 0, 1)
    assert (run.window_from, run.window_to, run.running_flag, run.reason) == (TODAY - timedelta(days=7), TODAY, None, None)
    assert run.finished_at is not None


async def test_dissolved_undated_and_future_companies_are_filtered_out(factory):
    connector = FakeConnector([[
        rec("1", date(2026, 12, 20)), rec("2", date(2026, 12, 20), dissolved=True), rec("3", None),
        rec("4", date(2026, 12, 25)), rec("5", date(2026, 12, 23)),
    ]], unfiltered=True)
    await _run(factory, connector)

    assert [p.registry_number for p in await _prospects(factory)] == ["1", "5"]
    [run] = await _runs(factory)
    assert (run.found, run.created, run.filtered_out) == (2, 2, 3)


async def test_regions_and_industry_words_keep_only_matching_companies(factory):
    await _setting(factory, regions=["leeds"], industry_keywords=["software", "digital"])
    connector = FakeConnector([[
        rec("1", date(2026, 12, 20), name="Leeds Software Ltd", city="Leeds"),
        rec("2", date(2026, 12, 20), name="Plumbing Ltd", city="Leeds"),
        rec("3", date(2026, 12, 20), name="Digital Works", city="Bristol"),
        rec("4", date(2026, 12, 20), name="Acme", industry="Digital marketing", address="5 Road, LEEDS"),
    ]])
    await _run(factory, connector)

    assert [p.registry_number for p in await _prospects(factory)] == ["1", "4"]
    [run] = await _runs(factory)
    assert (run.created, run.filtered_out) == (2, 2)


async def test_the_same_company_from_two_sources_is_one_prospect_and_a_known_one_is_not_made_again(factory):
    await _run(factory, FakeConnector([[rec("00000006", date(2026, 12, 20), name="Same Co Ltd")]]))
    # Companies House sends the same registry number: another source_ref, the same company.
    other = FakeConnector([[rec("00000006", date(2026, 12, 20), name="SAME CO LIMITED", source="companies_house"), rec("00000007", date(2026, 12, 20), source="companies_house")]], source="companies_house", order=UNORDERED, counts_calls=False)
    await _run(factory, other, source="companies_house", today=TODAY)

    prospects = await _prospects(factory)
    assert [(p.registry_number, p.source) for p in prospects] == [("00000006", "opencorporates"), ("00000007", "companies_house")]
    runs = [r for r in await _runs(factory) if r.source == "companies_house"]
    assert (runs[0].found, runs[0].created, runs[0].already_known) == (2, 1, 1)

    # The same source again the next day: everything is already known.
    await _run(factory, FakeConnector([[rec("00000006", date(2026, 12, 20))]]), today=TODAY + timedelta(days=1))
    last = (await _runs(factory))[-1]
    assert (last.found, last.created, last.already_known) == (1, 0, 1)
    assert len(await _prospects(factory)) == 2


async def test_us_registry_numbers_are_only_the_same_inside_one_state(factory):
    connector = FakeConnector([[rec("555", date(2026, 12, 20), country="US", jurisdiction="us_co"), rec("555", date(2026, 12, 20), country="US", jurisdiction="us_ny")]])
    await _run(factory, connector, country="US")
    assert [(p.jurisdiction, p.registry_number) for p in await _prospects(factory)] == [("us_co", "555"), ("us_ny", "555")]


async def test_the_database_refuses_the_same_registry_company_twice(factory):
    """The dedupe is also a unique key, so two processes finding the same company at once make one prospect."""
    async with factory() as session:
        session.add(Prospect(organization_id=TEST_ORG_ID, kind="company", source="opencorporates", source_ref="gb/9", registry_number="9", jurisdiction="gb", country="GB", name_key="", status="new", version=1))
        await session.commit()
    async with factory() as session:
        session.add(Prospect(organization_id=TEST_ORG_ID, kind="company", source="companies_house", source_ref="9", registry_number="9", jurisdiction="gb", country="GB", name_key="", status="new", version=1))
        with pytest.raises(Exception) as raised:
            await session.commit()
        assert "UNIQUE" in str(raised.value).upper()


async def test_a_company_made_by_another_process_while_the_page_was_read_counts_as_known(factory, monkeypatch):
    connector = FakeConnector([[rec("1", date(2026, 12, 20)), rec("2", date(2026, 12, 20))]])
    real = prospect_runs._known_keys

    async def known_before_the_other_process_saved_it(*args):
        result = await real(*args)
        async with factory() as other:
            other.add(Prospect(organization_id=TEST_ORG_ID, kind="company", source="companies_house", source_ref="2", registry_number="2", jurisdiction="gb", country="GB", name_key="", status="new", version=1))
            await other.commit()
        return result

    monkeypatch.setattr(prospect_runs, "_known_keys", known_before_the_other_process_saved_it)
    await _run(factory, connector)
    [run] = await _runs(factory)
    assert (run.found, run.created, run.already_known) == (2, 1, 1)


# ---------------------------------------------------------------- the window, run size and what is left


async def test_a_later_run_starts_a_few_days_before_the_last_one_ended(factory):
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]))
    await _run(factory, FakeConnector([[]]), today=TODAY + timedelta(days=2))
    first, second = await _runs(factory)
    assert (second.window_from, second.window_to) == (TODAY - timedelta(days=settings.prospect_run_overlap_days), TODAY + timedelta(days=2))


async def test_a_run_that_stops_at_its_size_leaves_the_rest_for_the_next_one_so_nothing_is_skipped(factory):
    await _setting(factory, max_new_per_run=3)
    records = [rec(str(n), date(2026, 12, 22) - timedelta(days=n // 2)) for n in range(8)]  # newest first, two a day
    pages = [records[:4], records[4:]]

    first_connector = FakeConnector(pages)
    await _run(factory, first_connector)
    [first] = await _runs(factory)
    assert (first.status, first.reason, first.created) == ("done", "cap_reached", 3)
    assert first.resume_from == TODAY - timedelta(days=7) and first.resume_to == records[2].incorporated_on

    seen = {p.registry_number for p in await _prospects(factory)}
    day = 0
    while len(seen) < 8 and day < 5:
        day += 1
        await _run(factory, FakeConnector(pages), today=TODAY + timedelta(days=day))
        seen = {p.registry_number for p in await _prospects(factory)}
    assert seen == {str(n) for n in range(8)}
    runs = await _runs(factory)
    assert runs[1].window_from == first.resume_from and runs[1].window_to == first.resume_to  # continued, not restarted
    assert all(r.status == "done" for r in runs)


async def test_an_oldest_first_registry_resumes_after_the_newest_date_it_reached(factory):
    await _setting(factory, source="colorado", countries=["US"], max_new_per_run=2)
    records = [rec(str(n), date(2026, 12, 16) + timedelta(days=n), country="US", jurisdiction="us_co", source="colorado") for n in range(5)]
    connector = FakeConnector([records], source="colorado", order=OLDEST_FIRST, counts_calls=False)
    await _run(factory, connector, country="US", source="colorado")
    [run] = await _runs(factory)
    assert (run.reason, run.created) == ("cap_reached", 2)
    assert (run.resume_from, run.resume_to) == (records[1].incorporated_on, TODAY)


async def test_a_registry_without_an_order_is_read_a_day_at_a_time_and_resumes_at_the_day(factory):
    await _setting(factory, source="companies_house", max_new_per_run=1)
    connector = FakeConnector([[rec("1", date(2026, 12, 18), source="companies_house")]], source="companies_house", order=UNORDERED, counts_calls=False)
    await _run(factory, connector, source="companies_house")
    [run] = await _runs(factory)
    days = [(q.date_from, q.date_to) for q, _ in connector.calls]
    assert days[0] == (TODAY - timedelta(days=7), TODAY - timedelta(days=7)) and all(a == b for a, b in days)
    assert (run.reason, run.created) == ("cap_reached", 1)


async def test_the_page_limit_of_a_registry_is_a_stop_that_continues(factory):
    connector = FakeConnector([[rec("1", date(2026, 12, 20)), rec("2", date(2026, 12, 19))]], truncated_last=True)
    await _run(factory, connector)
    [run] = await _runs(factory)
    assert (run.status, run.reason, run.resume_to) == ("done", "page_limit", date(2026, 12, 19))


# ---------------------------------------------------------------- the call limit


async def test_calls_are_counted_before_they_are_made_and_the_run_stops_cleanly_at_the_limit(factory, monkeypatch):
    await _call_limit(factory, 2)
    pages = [[rec(str(n), date(2026, 12, 22) - timedelta(days=n))] for n in range(5)]
    connector = FakeConnector(pages)
    await _run(factory, connector)

    [run] = await _runs(factory)
    assert (run.status, run.reason, run.calls_used, run.created) == ("done", "call_limit", 2, 2)
    assert len(connector.calls) == 2
    async with factory() as session:
        uses = list((await session.execute(select(ProspectCreditUse))).scalars())
    assert [(u.provider, u.kind, u.status, u.spent) for u in uses] == [("opencorporates", "call", "settled", 1)] * 2
    assert run.resume_to == date(2026, 12, 21) and run.resume_from == TODAY - timedelta(days=7)


async def test_a_run_that_cannot_make_a_single_call_is_skipped_and_the_next_one_starts_over(factory, monkeypatch):
    monkeypatch.setattr(settings, "opencorporates_daily_call_limit", 0)
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]))
    [run] = await _runs(factory)
    assert (run.status, run.reason, run.calls_used) == ("skipped", "call_limit", 0)
    monkeypatch.setattr(settings, "opencorporates_daily_call_limit", 200)
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]), today=TODAY + timedelta(days=1))
    assert (await _runs(factory))[-1].window_from == TODAY + timedelta(days=1) - timedelta(days=7)  # nothing was covered before


async def test_the_daily_limit_counts_only_today(factory, monkeypatch):
    monkeypatch.setattr(settings, "opencorporates_daily_call_limit", 1)
    async with factory() as session:
        yesterday = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1, hours=1)
        session.add(ProspectCreditUse(organization_id=TEST_ORG_ID, provider="opencorporates", month=credits.current_month(), kind="call", reserved=1, spent=1, actor_user_id=credits.SYSTEM_USER_ID, status="settled", created_at=yesterday))
        await session.commit()
    connector = FakeConnector([[rec("1", date(2026, 12, 20))]])
    await _run(factory, connector)
    assert (await _runs(factory))[0].calls_used == 1 and len(connector.calls) == 1


async def test_parallel_calls_never_pass_the_limit(tmp_path, monkeypatch):
    """Eight workers each want a call, the limit is three: exactly three are counted."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'limit.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def one() -> bool:
        async with factory() as session:
            try:
                await credits.reserve_call(session, TEST_ORG_ID, "opencorporates", monthly_limit=3, daily_limit=100)
                return True
            except credits.CallLimitReached:
                return False

    results = await asyncio.gather(*(one() for _ in range(8)))
    async with factory() as session:
        held = (await session.execute(select(func.sum(ProspectCreditUse.reserved)))).scalar_one()
    await engine.dispose()
    assert sum(results) == 3 and held == 3


async def test_the_apollo_credit_numbers_do_not_change_because_calls_are_counted(factory):
    async with factory() as session:
        await credits.reserve_call(session, TEST_ORG_ID, "opencorporates", monthly_limit=10, daily_limit=10)
    async with factory() as session:
        assert await credits.month_totals(session, TEST_ORG_ID, credits.current_month()) == (0, 0)


# ---------------------------------------------------------------- failures


@pytest.mark.parametrize("error, reason", [(SourceAuthError(), "auth_failed"), (SourceRateLimited(5), "rate_limited"), (SourceUnavailable(True), "unavailable")])
async def test_a_failing_registry_fails_the_run_with_its_reason_and_keeps_the_progress_of_earlier_pages(factory, error, reason):
    connector = FakeConnector([[rec("1", date(2026, 12, 20))], [rec("2", date(2026, 12, 19))]], fail_on={2: error})
    await _run(factory, connector)
    [run] = await _runs(factory)
    assert (run.status, run.reason, run.created, run.calls_used, run.running_flag) == ("failed", reason, 1, 2, None)
    assert run.resume_from is None  # a failed run covers nothing: the next one asks for the same window again
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]), today=TODAY + timedelta(days=1))
    assert (await _runs(factory))[-1].window_from == TODAY + timedelta(days=1) - timedelta(days=7)


async def test_a_call_that_never_left_is_given_back(factory):
    connector = FakeConnector([[]], fail_on={1: SourceUnavailable(False)})
    await _run(factory, connector)
    async with factory() as session:
        uses = list((await session.execute(select(ProspectCreditUse))).scalars())
    assert [u.status for u in uses] == ["released"]
    assert (await _runs(factory))[0].calls_used == 0


# ---------------------------------------------------------------- skipping and the loop


async def test_a_blocked_country_and_a_missing_key_are_skipped_with_the_reason_recorded(factory):
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]), country="DE")
    await _run(factory, FakeConnector([[]], configured=False), country="GB")
    de, gb = await _runs(factory)
    assert (de.country, de.status, de.reason) == ("DE", "skipped", "country_blocked")
    assert (gb.country, gb.status, gb.reason) == ("GB", "skipped", "not_configured")
    assert await _prospects(factory) == []


async def test_adding_a_key_the_same_day_after_a_skip_runs_once_and_only_once(factory):
    no_key = FakeConnector([[]], configured=False)
    await _run(factory, no_key, country="GB", today=TODAY)
    [skipped] = await _runs(factory)
    assert (skipped.status, skipped.reason, skipped.sequence, skipped.trigger) == ("skipped", "not_configured", 0, "schedule")

    # Still no key: stays skipped as the single row of the day.
    await _run(factory, no_key, country="GB", today=TODAY)
    [still] = await _runs(factory)
    assert (still.id, still.status, still.reason) == (skipped.id, "skipped", "not_configured")

    # Key added the same day: turns the skipped row into the running/done run once.
    good = FakeConnector([[rec("42", date(2026, 12, 20))]])
    await _run(factory, good, country="GB", today=TODAY)
    await _run(factory, good, country="GB", today=TODAY)
    [ran] = await _runs(factory)
    assert (ran.id, ran.status, ran.reason, ran.created, ran.running_flag, ran.calls_used) == (skipped.id, "done", None, 1, None, 1)
    assert ran.finished_at is not None and len(good.calls) == 1
    assert [p.registry_number for p in await _prospects(factory)] == ["42"]


async def test_skip_reason_updates_on_the_same_row_and_runs_once_the_country_is_unblocked(factory):
    from models.prospect import ProspectCountryRule

    await claim_run(factory, TEST_ORG_ID, "opencorporates", "DE", today=TODAY, skip_reason="not_configured")
    await claim_run(factory, TEST_ORG_ID, "opencorporates", "DE", today=TODAY, skip_reason="country_blocked")
    [row] = await _runs(factory)
    assert (row.status, row.reason) == ("skipped", "country_blocked")

    async with factory() as session:
        session.add(ProspectCountryRule(organization_id=TEST_ORG_ID, country="DE", rule="call_only", reviewed_by=TEST_USER_ID))
        await session.commit()
    good = FakeConnector([[rec("7", date(2026, 12, 20), country="DE", jurisdiction="de")]])
    await _run(factory, good, country="DE", today=TODAY)
    await _run(factory, good, country="DE", today=TODAY)
    [ran] = await _runs(factory)
    assert (ran.id, ran.status, ran.reason, ran.created) == (row.id, "done", None, 1)


async def test_two_claims_restarting_a_skipped_row_at_once_give_one_run(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    fact = async_sessionmaker(engine, expire_on_commit=False)
    await claim_run(fact, TEST_ORG_ID, "opencorporates", "GB", today=TODAY, skip_reason="not_configured")

    claims = await asyncio.gather(*(claim_run(fact, TEST_ORG_ID, "opencorporates", "GB", today=TODAY) for _ in range(5)))
    async with fact() as session:
        rows = list((await session.execute(select(ProspectRun))).scalars())
    await engine.dispose()
    assert sum(claim is not None for claim in claims) == 1
    assert len(rows) == 1 and (rows[0].status, rows[0].running_flag, rows[0].reason) == ("running", 1, None)


async def test_a_manual_run_the_same_day_is_unaffected_by_a_skipped_row_restarting(factory):
    await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY, skip_reason="not_configured")
    manual = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY, manual_by=TEST_USER_ID)
    assert manual is not None

    # While the manual run is running, the scheduled run cannot restart (running_flag is held).
    assert await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY) is None
    first, second = await _runs(factory)
    assert (first.sequence, first.status, first.reason) == (0, "skipped", "not_configured")
    assert (second.sequence, second.trigger, second.status, second.running_flag) == (1, "manual", "running", 1)

    # Once the manual run finishes, restarting the scheduled row leaves the manual row untouched.
    await execute_run(factory, manual, FakeConnector([[rec("1", date(2026, 12, 20))]]), TODAY)
    restarted = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    assert restarted is not None and restarted.id == first.id
    by_seq = {r.sequence: r for r in await _runs(factory)}
    assert (by_seq[0].id, by_seq[0].status, by_seq[0].running_flag) == (first.id, "running", 1)
    assert (by_seq[1].trigger, by_seq[1].status, by_seq[1].created, by_seq[1].running_flag) == ("manual", "done", 1, None)


@pytest.mark.parametrize("country, configured, expected_reason", [
    ("GB", False, "not_configured"),
    ("DE", True, "country_blocked"),
])
async def test_a_taken_over_run_whose_key_is_gone_or_country_blocked_fails_without_calling_provider(factory, country, configured, expected_reason):
    claimed = await claim_run(factory, TEST_ORG_ID, "opencorporates", country, today=TODAY)
    assert claimed is not None
    async with factory() as session:
        await session.execute(
            update(ProspectRun)
            .where(ProspectRun.id == claimed.id)
            .values(heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=settings.prospect_run_stale_minutes + 1), created=2)
        )
        await session.commit()

    connector = FakeConnector([[rec("9", date(2026, 12, 20))]], configured=configured)
    result = await run_source_country(factory, serving(CompanyConnectors({"opencorporates": connector})), TEST_ORG_ID, "opencorporates", country, today=TODAY)
    assert result is None and connector.calls == []
    [run] = await _runs(factory)
    assert (run.id, run.status, run.reason, run.running_flag, run.created, run.takeovers) == (claimed.id, "failed", expected_reason, None, 2, 1)
    assert run.finished_at is not None


async def test_the_loop_runs_each_enabled_source_and_country_once_a_day_and_one_failure_stops_no_other(factory, monkeypatch):
    monkeypatch.setattr(prospect_runs, "india_today", lambda: TODAY)
    await _setting(factory, countries=["GB", "IN"])
    await _setting(factory, source="colorado", countries=["US"])
    await _setting(factory, source="companies_house", enabled=False, countries=["GB"])
    failing = FakeConnector([[]], fail_on={1: SourceAuthError(), 2: SourceAuthError()})
    working = FakeConnector([[rec("9", date(2026, 12, 20), country="US", jurisdiction="us_co", source="colorado")]], source="colorado", order=OLDEST_FIRST, counts_calls=False)
    connectors = CompanyConnectors({"opencorporates": failing, "colorado": working, "companies_house": FakeConnector([[]])})

    assert await prospect_runs.run_due_sources(factory, serving(connectors), TEST_ORG_ID) == 3
    assert await prospect_runs.run_due_sources(factory, serving(connectors), TEST_ORG_ID) == 0  # the day's runs exist

    runs = await _runs(factory)
    assert sorted((r.source, r.country, r.status) for r in runs) == [
        ("colorado", "US", "done"), ("opencorporates", "GB", "failed"), ("opencorporates", "IN", "failed"),
    ]
    assert [p.registry_number for p in await _prospects(factory)] == ["9"]


# ---------------------------------------------------------------- claiming


async def test_a_run_is_claimed_once_a_day_and_only_one_runs_at_a_time(factory):
    first = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    again = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    other_country = await claim_run(factory, TEST_ORG_ID, "opencorporates", "IN", today=TODAY)
    tomorrow_while_running = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY + timedelta(days=1))
    assert first is not None and other_country is not None
    assert again is None and tomorrow_while_running is None
    with pytest.raises(RunAlreadyRunning):
        await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY, manual_by=TEST_USER_ID)


async def test_two_processes_claiming_at_once_get_one_run(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'claim.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    claims = await asyncio.gather(*(claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY) for _ in range(5)))
    async with factory() as session:
        rows = (await session.execute(select(func.count()).select_from(ProspectRun))).scalar_one()
    await engine.dispose()
    assert sum(claim is not None for claim in claims) == 1 and rows == 1


async def test_a_person_can_run_again_after_the_scheduled_run_finished(factory):
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]))
    claimed = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY, manual_by=TEST_USER_ID)
    assert claimed is not None
    first, second = await _runs(factory)
    assert (second.sequence, second.trigger, second.started_by, second.status) == (1, "manual", TEST_USER_ID, "running")
    assert second.window_from == TODAY - timedelta(days=settings.prospect_run_overlap_days)


async def test_a_run_left_running_by_a_dead_process_is_taken_over_and_the_old_one_can_no_longer_write(factory, monkeypatch):
    claimed = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    assert await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY + timedelta(days=1)) is None  # alive: not taken
    async with factory() as session:
        await session.execute(update(ProspectRun).values(heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=settings.prospect_run_stale_minutes + 1)))
        await session.commit()

    taken = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY + timedelta(days=1))

    assert taken is not None and taken.id == claimed.id and taken.takeovers == 1
    assert (taken.window_from, taken.window_to) == (claimed.window_from, claimed.window_to)  # the same run, not a new one
    state = prospect_runs.RunState(found=5, created=5, already_known=0, filtered_out=0, calls_used=1)
    with pytest.raises(RunLost):
        async with factory() as session:
            await prospect_runs._save_progress(session, claimed, state)  # the dead process wakes up
    async with factory() as session:
        await prospect_runs._save_progress(session, taken, state)
        await session.commit()
    assert (await _runs(factory))[0].created == 5 and len(await _runs(factory)) == 1


async def test_a_taken_over_run_that_the_old_process_finishes_first_is_not_finished_twice(factory):
    claimed = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    async with factory() as session:
        await session.execute(update(ProspectRun).values(heartbeat_at=datetime(2020, 1, 1)))
        await session.commit()
    await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    connector = FakeConnector([[rec("1", date(2026, 12, 20))]])
    await execute_run(factory, claimed, connector, TODAY)  # the old process finishes its page: its writes are refused
    [run] = await _runs(factory)
    assert (run.status, run.created, run.reason) == ("running", 0, "taken_over")
    # (its page and counters are one transaction: on MariaDB the refused progress rolls the page back too)


# ---------------------------------------------------------------- the routes

MANAGER = {"revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.manage"}


async def test_sources_start_all_off_and_a_manager_saves_one(async_client, wired):
    wired.by_source["opencorporates"] = FakeConnector([[]])
    res = await async_client.get(f"{BASE}/prospects/sources")
    assert res.status_code == 200
    body = {item["source"]: item for item in res.json()}
    assert list(body) == ["opencorporates", "companies_house", "colorado", "domain_feed", "apollo"]
    assert all(item["enabled"] is False and item["countries"] == [] and item["max_new_per_run"] == 200 for item in body.values())
    assert (body["opencorporates"]["configured"], body["companies_house"]["configured"], body["domain_feed"]["configured"]) == (True, False, True)

    put = await async_client.put(f"{BASE}/prospects/sources/opencorporates", json={
        "enabled": True, "countries": ["gb", "IN", "gb"], "regions": [" Leeds ", "leeds"], "industry_keywords": ["software"],
        "industry_codes": [], "tlds": [], "max_new_per_run": 50, "monthly_cost": "225.00", "cost_currency": "gbp",
    })
    assert put.status_code == 200, put.text
    saved = put.json()
    assert (saved["enabled"], saved["countries"], saved["regions"], saved["max_new_per_run"]) == (True, ["GB", "IN"], ["Leeds"], 50)
    assert (saved["monthly_cost"], saved["cost_currency"]) == (225.0, "GBP")
    again = await async_client.put(f"{BASE}/prospects/sources/opencorporates", json={"enabled": False, "monthly_cost": None, "cost_currency": None})
    assert again.json()["enabled"] is False and again.json()["monthly_cost"] is None and again.json()["countries"] == []


async def test_a_cost_needs_its_currency_apollo_has_no_daily_run_and_a_bad_ending_is_refused(async_client, wired):
    assert (await async_client.put(f"{BASE}/prospects/sources/colorado", json={"monthly_cost": "10"})).status_code == 422
    assert (await async_client.put(f"{BASE}/prospects/sources/apollo", json={"enabled": True})).status_code == 422
    assert (await async_client.put(f"{BASE}/prospects/sources/apollo", json={"monthly_cost": "100", "cost_currency": "USD"})).status_code == 200
    assert (await async_client.put(f"{BASE}/prospects/sources/domain_feed", json={"tlds": ["co.in", ".IN", "bad tld"]})).status_code == 422
    ok = await async_client.put(f"{BASE}/prospects/sources/domain_feed", json={"enabled": True, "tlds": ["co.in", ".IN"]})
    assert ok.json()["tlds"] == ["co.in", "in"]
    assert (await async_client.put(f"{BASE}/prospects/sources/unknown", json={})).status_code == 422


async def test_sources_and_runs_need_their_permissions(async_client, wired):
    from tests.test_lead_ownership import VIK, act_as

    act_as(VIK, frozenset({"revenue.prospect.read"}))
    assert (await async_client.get(f"{BASE}/prospects/sources")).status_code == 200
    assert (await async_client.get(f"{BASE}/prospects/runs")).status_code == 200
    assert (await async_client.get(f"{BASE}/prospects/results")).status_code == 200
    assert (await async_client.put(f"{BASE}/prospects/sources/colorado", json={})).status_code == 403
    assert (await async_client.post(f"{BASE}/prospects/runs", json={"source": "colorado", "country": "US"})).status_code == 403
    act_as(VIK, frozenset())
    assert (await async_client.get(f"{BASE}/prospects/runs")).status_code == 403


async def test_starting_a_run_answers_202_with_the_run_and_the_run_finishes_in_the_background(async_client, wired, factory):
    wired.by_source["colorado"] = FakeConnector(
        [[rec("77", prospect_runs.india_today() - timedelta(days=1), country="US", jurisdiction="us_co", source="colorado")]],
        source="colorado", order=OLDEST_FIRST, counts_calls=False,
    )
    res = await async_client.post(f"{BASE}/prospects/runs", json={"source": "colorado", "country": "us"})

    assert res.status_code == 202, res.text
    body = res.json()
    assert (body["source"], body["country"], body["trigger"], body["sequence"], body["status"]) == ("colorado", "US", "manual", 1, "running")
    assert body["started_by"] == str(TEST_USER_ID)
    listed = (await async_client.get(f"{BASE}/prospects/runs")).json()
    assert listed["page"]["total"] == 1
    [run] = listed["data"]
    assert (run["id"], run["status"], run["created"], run["calls_used"]) == (body["id"], "done", 1, 1)
    assert [p.registry_number for p in await _prospects(factory)] == ["77"]


async def test_a_second_start_while_one_runs_is_409_and_an_unconfigured_or_blocked_one_is_refused(async_client, wired, factory):
    wired.by_source["colorado"] = FakeConnector([[]], source="colorado", order=OLDEST_FIRST, counts_calls=False)
    wired.by_source["companies_house"] = FakeConnector([[]], source="companies_house", configured=False)
    await claim_run(factory, TEST_ORG_ID, "colorado", "US", today=prospect_runs.india_today())  # a run in progress

    running = await async_client.post(f"{BASE}/prospects/runs", json={"source": "colorado", "country": "US"})
    assert (running.status_code, running.json()["detail"]["code"]) == (409, "RUN_ALREADY_RUNNING")
    nokey = await async_client.post(f"{BASE}/prospects/runs", json={"source": "companies_house", "country": "GB"})
    assert (nokey.status_code, nokey.json()["detail"]["code"]) == (409, "SOURCE_NOT_CONFIGURED")
    wired.by_source["opencorporates"] = FakeConnector([[]])
    blocked = await async_client.post(f"{BASE}/prospects/runs", json={"source": "opencorporates", "country": "DE"})
    assert (blocked.status_code, blocked.json()["detail"]["code"]) == (409, "COUNTRY_BLOCKED")
    assert (await async_client.post(f"{BASE}/prospects/runs", json={"source": "apollo", "country": "US"})).status_code == 422
    assert (await async_client.post(f"{BASE}/prospects/runs", json={"source": "colorado", "country": "USA"})).status_code == 422


async def test_runs_are_listed_by_numbered_pages_with_filters(async_client, wired, factory):
    for n in range(3):
        await claim_run(factory, TEST_ORG_ID, "opencorporates", ["GB", "IN", "US"][n], today=TODAY, skip_reason="country_blocked" if n else None)
    first = (await async_client.get(f"{BASE}/prospects/runs?limit=2&page=1")).json()
    second = (await async_client.get(f"{BASE}/prospects/runs?limit=2&page=2")).json()
    assert (first["page"]["total"], len(first["data"]), first["page"]["has_more"], len(second["data"])) == (3, 2, True, 1)
    skipped = (await async_client.get(f"{BASE}/prospects/runs?status=skipped&country=in")).json()
    assert [r["country"] for r in skipped["data"]] == ["IN"] and skipped["data"][0]["reason"] == "country_blocked"
    assert (await async_client.get(f"{BASE}/prospects/runs?status=nonsense")).status_code == 422


# ---------------------------------------------------------------- a run that cannot get stuck, and loops that cannot die


async def test_a_stop_after_pages_where_nothing_matched_still_moves_the_resume_point(factory, monkeypatch):
    """With a narrow region filter no record passes; a call limit then must not leave the whole window to read again."""
    await _setting(factory, regions=["nowhere"])
    await _call_limit(factory, 2)
    pages = [[rec(f"{p}-{n}", TODAY - timedelta(days=1 + p), city="Leeds") for n in range(2)] for p in range(4)]  # newest first
    await _run(factory, FakeConnector(pages))
    [run] = await _runs(factory)
    assert (run.reason, run.created, run.filtered_out) == ("call_limit", 0, 4)
    assert run.resume_from == TODAY - timedelta(days=7) and run.resume_to == TODAY - timedelta(days=2)  # past pages 0 and 1

    # the next day continues from there: the same two calls are not paid for again
    connector = FakeConnector(pages)
    await _call_limit(factory, 500)
    await _run(factory, connector, today=TODAY + timedelta(days=1))
    assert connector.calls[0][0].date_to == TODAY - timedelta(days=2)


async def test_a_record_filtered_out_does_not_move_the_point_past_the_record_where_the_size_cap_stopped(factory):
    await _setting(factory, max_new_per_run=1, regions=["leeds"])
    records = [rec("1", date(2026, 12, 22), city="Leeds"), rec("2", date(2026, 12, 21), city="Bath"), rec("3", date(2026, 12, 20), city="Leeds")]
    await _run(factory, FakeConnector([records]))
    [run] = await _runs(factory)
    assert (run.reason, run.created) == ("cap_reached", 1)
    assert run.resume_to == date(2026, 12, 21)  # record 3 was not reached, so it is not left behind


class Exploding(FakeConnector):
    async def fetch_page(self, query, cursor):
        raise KeyError("an answer nobody planned for")


async def test_an_unexpected_error_fails_the_run_with_reason_error_and_leaves_none_running(factory):
    await _run(factory, Exploding([[]]))
    [run] = await _runs(factory)
    assert (run.status, run.reason, run.running_flag) == ("failed", "error", None)
    await _run(factory, FakeConnector([[rec("1", date(2026, 12, 20))]]), today=TODAY + timedelta(days=1))
    assert (await _runs(factory))[-1].status == "done"  # nothing is stuck


async def test_losing_the_run_while_finishing_is_handled(factory, monkeypatch):
    async def lost(*args, **kwargs):
        raise RunLost()

    monkeypatch.setattr(prospect_runs, "_finish", lost)
    claimed = await claim_run(factory, TEST_ORG_ID, "opencorporates", "GB", today=TODAY)
    await execute_run(factory, claimed, FakeConnector([[]]), TODAY)  # must not raise


async def test_one_source_failing_in_an_unexpected_way_does_not_stop_the_others(factory):
    await _setting(factory)
    await _setting(factory, source="colorado", countries=["US"])
    connectors = CompanyConnectors({
        "opencorporates": Exploding([[]]),
        "colorado": FakeConnector([[rec("9", date(2026, 12, 20), country="US", jurisdiction="us_co", source="colorado")]], source="colorado", order=OLDEST_FIRST, counts_calls=False),
    })
    await prospect_runs.run_due_sources(factory, serving(connectors), TEST_ORG_ID)
    assert sorted((r.source, r.status) for r in await _runs(factory)) == [("colorado", "done"), ("opencorporates", "failed")]


async def test_the_loop_survives_a_pass_that_raises_anything_and_goes_on(factory):
    passes = []

    async def after():
        passes.append(1)
        if len(passes) == 1:
            raise ValueError("odd")

    task = asyncio.create_task(prospect_runs.run_loop(factory, serving(CompanyConnectors()), 0, after_pass=after))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if len(passes) >= 3:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(passes) >= 3


# ---------------------------------------------------------------- a registry covers its own country only


async def test_companies_house_and_colorado_refuse_another_country(async_client, wired):
    for source, wrong in (("companies_house", "US"), ("colorado", "GB")):
        res = await async_client.put(f"{BASE}/prospects/sources/{source}", json={"enabled": True, "countries": [wrong]})
        assert (res.status_code, res.json()["detail"]["code"]) == (422, "INVALID_FILTER"), res.text
    assert (await async_client.put(f"{BASE}/prospects/sources/companies_house", json={"enabled": True, "countries": ["gb"]})).status_code == 200
    wired.by_source["colorado"] = FakeConnector([[]], source="colorado", order=OLDEST_FIRST, counts_calls=False)
    res = await async_client.post(f"{BASE}/prospects/runs", json={"source": "colorado", "country": "GB"})
    assert (res.status_code, res.json()["detail"]["code"]) == (422, "INVALID_FILTER")
    assert await _runs_count(async_client) == 0


async def _runs_count(client) -> int:
    return (await client.get(f"{BASE}/prospects/runs")).json()["page"]["total"]


async def test_a_scheduled_run_for_a_country_the_registry_does_not_cover_is_skipped_not_done(factory):
    await _run(factory, FakeConnector([[]], source="colorado", order=OLDEST_FIRST, counts_calls=False), country="GB", source="colorado")
    [run] = await _runs(factory)
    assert (run.status, run.reason) == ("skipped", "country_not_supported")


# ---------------------------------------------------------------- what the server really runs by itself, and the people of a company


async def test_runs_automatically_is_true_only_where_the_server_really_runs_the_source(async_client, wired, monkeypatch):
    wired.by_source["opencorporates"] = FakeConnector([[]])

    async def flags() -> dict:
        return {item["source"]: item["runs_automatically"] for item in (await async_client.get(f"{BASE}/prospects/sources")).json()}

    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 0)
    monkeypatch.setattr(settings, "prospect_domain_poll_seconds", 600)
    assert set((await flags()).values()) == {False}  # the schedule is off: nothing runs, whatever is "enabled"

    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 3600)
    monkeypatch.setattr(settings, "prospect_domain_poll_seconds", 0)
    assert await flags() == {"opencorporates": True, "companies_house": True, "colorado": True, "domain_feed": False, "apollo": False}

    monkeypatch.setattr(settings, "prospect_domain_poll_seconds", 600)
    assert (await flags())["domain_feed"] is True
    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 0)
    assert (await flags())["domain_feed"] is False  # polling alone does no website checks


async def test_put_answers_with_configured_and_runs_automatically_as_get_does(async_client, wired, monkeypatch):
    wired.by_source["opencorporates"] = FakeConnector([[]])
    wired.by_source["colorado"] = FakeConnector([[]], source="colorado", configured=False)
    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 3600)
    got = {i["source"]: i for i in (await async_client.get(f"{BASE}/prospects/sources")).json()}
    for source, body in (("opencorporates", {"enabled": True, "countries": ["GB"]}), ("colorado", {}), ("domain_feed", {"tlds": ["in"]}), ("apollo", {})):
        put = (await async_client.put(f"{BASE}/prospects/sources/{source}", json=body)).json()
        assert (put["configured"], put["runs_automatically"]) == (got[source]["configured"], got[source]["runs_automatically"]), source
    assert (put["configured"], put["runs_automatically"]) == (False, False)  # this company saved no Apollo key
    assert got["colorado"]["configured"] is False and got["opencorporates"]["configured"] is True


async def test_prospects_can_be_listed_by_the_company_they_were_saved_from(async_client, db_session):
    from tests.prospect_helpers import make_prospect

    parent = await make_prospect(db_session, kind="company", source="opencorporates", contact_name=None)
    other = await make_prospect(db_session, kind="company", source="opencorporates", contact_name=None, company_name="Other")
    pid, oid = parent.id, other.id
    await make_prospect(db_session, parent_prospect_id=pid)
    await make_prospect(db_session, parent_prospect_id=pid)
    await make_prospect(db_session, parent_prospect_id=oid)
    foreign = await make_prospect(db_session, org_id=OTHER_ORG, parent_prospect_id=pid)
    res = await async_client.get(f"{BASE}/prospects", params={"parent_prospect_id": str(pid)})
    assert res.status_code == 200 and res.json()["page"]["total"] == 2
    assert {p["parent_prospect_id"] for p in res.json()["data"]} == {str(pid)}  # never the other organization's
    assert (await async_client.get(f"{BASE}/prospects", params={"parent_prospect_id": "nope"})).status_code == 422
