"""Project team cost (data import plan, C1): the employee lookup and the cost from salary records."""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from config import settings
from models import Worker
from models.payroll import SalaryStructure
from schemas.progression import CompensationRevisionCreate
from services import progression_service, team_cost
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

COSTS = "/api/people/v1/internal/team-costs"
BY_CODE = "/api/people/v1/internal/workers/by-code"
OTHER_ORG = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bb0")


async def worker(db, code="EMP-1", *, org=TEST_ORG_ID, login=False, status="active", name=("Asha", "Rao")) -> Worker:
    w = Worker(
        organization_id=org, worker_code=code, first_name=name[0], last_name=name[1], work_email=f"{uuid.uuid4().hex[:8]}@x.in",
        designation="Engineer", date_of_joining=date(2020, 1, 1), status=status, user_id=uuid.uuid4() if login else None,
    )
    db.add(w)
    await db.flush()
    return w


async def salary(db, w: Worker, ctc: str, since: str, currency="INR", current=True, org=TEST_ORG_ID) -> SalaryStructure:
    s = SalaryStructure(
        organization_id=org, worker_id=w.id, currency=currency, basic_salary=Decimal("1"), gross_monthly=Decimal("1"),
        annual_ctc=Decimal(ctc), effective_from=date.fromisoformat(since), is_current=current,
    )
    db.add(s)
    await db.flush()
    return s


def item(w, start, end, share="100", key="a", currency="INR") -> dict:
    return {"key": key, "worker_id": str(w.id), "from": start, "to": end, "share_pct": share, "currency": currency}


async def ask(client, *items, org=TEST_ORG_ID) -> dict:
    res = await client.post(COSTS, json={"organization_id": str(org), "items": list(items)})
    assert res.status_code == 200, res.text
    return {row["key"]: row for row in res.json()["data"]}


async def test_a_whole_month_is_a_twelfth_of_the_year_times_the_share(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01")
    out = await ask(async_client, item(w, "2024-03-01", "2024-03-31", "50"))
    assert out["a"]["total"] == "50000.00" and out["a"]["complete"] is True and out["a"]["no_salary"] == []


async def test_a_part_month_counts_days_over_the_days_in_that_month(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01")
    # 10 of 31 days in March
    out = await ask(async_client, item(w, "2024-03-22", "2024-03-31"))
    assert out["a"]["total"] == str((Decimal(100000) * 10 / 31).quantize(Decimal("0.01")))


async def test_a_leap_february_has_29_days(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01")
    leap = await ask(async_client, item(w, "2024-02-01", "2024-02-14", key="leap"), item(w, "2023-02-01", "2023-02-14", key="plain"))
    assert leap["leap"]["total"] == str((Decimal(100000) * 14 / 29).quantize(Decimal("0.01")))
    assert leap["plain"]["total"] == str((Decimal(100000) * 14 / 28).quantize(Decimal("0.01")))
    whole = await ask(async_client, item(w, "2024-02-01", "2024-02-29"))
    assert whole["a"]["total"] == "100000.00"


async def test_a_raise_in_the_middle_of_the_project_is_used_from_its_day(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01", current=False)
    await salary(db_session, w, "2400000", "2024-03-16", current=True)
    out = await ask(async_client, item(w, "2024-03-01", "2024-03-31"))
    expected = Decimal(100000) * 15 / 31 + Decimal(200000) * 16 / 31
    assert out["a"]["total"] == str(expected.quantize(Decimal("0.01")))


async def test_a_raise_made_through_a_revision_is_not_missed_even_when_back_dated(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01")
    await progression_service.record_compensation_revision(
        db_session, TEST_ORG_ID, w.id, TEST_USER_ID,
        CompensationRevisionCreate(revision_type="annual_hike", previous_annual_ctc=Decimal("1200000"),
                                   new_annual_ctc=Decimal("1800000"), effective_date=date(2024, 3, 16)),
    )
    # a later revision dated earlier than the first: the flag moves, the days must not
    await progression_service.record_compensation_revision(
        db_session, TEST_ORG_ID, w.id, TEST_USER_ID,
        CompensationRevisionCreate(revision_type="market_correction", previous_annual_ctc=Decimal("1800000"),
                                   new_annual_ctc=Decimal("2400000"), effective_date=date(2024, 1, 1)),
    )
    out = await ask(async_client, item(w, "2024-03-01", "2024-03-31", key="m"), item(w, "2024-01-01", "2024-01-31", key="j"))
    # 1 Jan: the correction (2.4m) is in force; from 16 Mar the hike (1.8m x 2 ratio) is the newest start
    assert out["j"]["total"] == "200000.00"
    assert out["m"]["complete"] is True


async def test_a_period_starting_before_the_first_salary_reports_the_days_without_one(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2024-02-01")
    out = (await ask(async_client, item(w, "2024-01-01", "2024-03-31")))["a"]
    assert out["complete"] is False
    assert out["no_salary"] == [{"from": "2024-01-01", "to": "2024-01-31"}]
    # nothing at all
    other = await worker(db_session, "EMP-2")
    out = (await ask(async_client, item(other, "2024-01-01", "2024-03-31")))["a"]
    assert out["no_salary"] == [{"from": "2024-01-01", "to": "2024-03-31"}] and out["total"] == "0.00"


async def test_no_end_date_runs_to_today_in_india(db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01")
    answers = await team_cost.costs(
        db_session, TEST_ORG_ID, [team_cost.Item("a", w.id, date(2024, 3, 1), None, Decimal(100), "INR")], today=date(2024, 3, 10)
    )
    assert answers[0].total == (Decimal(100000) * 10 / 31).quantize(Decimal("0.01"))


async def test_a_salary_in_another_currency_is_reported_never_added(async_client, db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2020-01-01", currency="INR")
    await salary(db_session, w, "99999999", "2024-03-16", currency="USD")
    out = (await ask(async_client, item(w, "2024-03-01", "2024-03-31")))["a"]
    assert out["complete"] is False and out["other_currency"] == [{"from": "2024-03-16", "to": "2024-03-31"}]
    assert out["total"] == str((Decimal(100000) * 15 / 31).quantize(Decimal("0.01")))


async def test_another_organizations_salary_is_never_used(async_client, db_session):
    w = await worker(db_session, "EMP-1", org=OTHER_ORG)
    await salary(db_session, w, "1200000", "2020-01-01", org=OTHER_ORG)
    out = (await ask(async_client, item(w, "2024-03-01", "2024-03-31")))["a"]
    assert out["total"] == "0.00" and out["no_salary"]
    # and the lookup by code does not cross either
    res = await async_client.post(BY_CODE, json={"organization_id": str(TEST_ORG_ID), "codes": ["EMP-1"]})
    assert res.json()["data"] == []


async def test_the_lookup_finds_people_without_a_login_and_people_who_left_ignoring_capitals(async_client, db_session):
    a = await worker(db_session, "EMP-1")
    b = await worker(db_session, "EMP-2", login=True, status="exited", name=("Ben", "Left"))
    res = await async_client.post(BY_CODE, json={"organization_id": str(TEST_ORG_ID), "codes": [" emp-1 ", "EMP-2", "nope"]})
    assert res.status_code == 200
    got = {r["code"]: r for r in res.json()["data"]}
    assert set(got) == {"EMP-1", "EMP-2"}
    assert got["EMP-1"]["worker_id"] == str(a.id) and got["EMP-1"]["has_login"] is False and got["EMP-1"]["left"] is False
    assert got["EMP-2"]["worker_id"] == str(b.id) and got["EMP-2"]["has_login"] is True and got["EMP-2"]["left"] is True
    assert got["EMP-2"]["name"] == "Ben Left"


async def test_a_person_without_a_login_and_one_who_left_both_cost_from_their_salary(async_client, db_session):
    a = await worker(db_session, "EMP-1")
    b = await worker(db_session, "EMP-2", login=True, status="exited")
    await salary(db_session, a, "1200000", "2020-01-01")
    await salary(db_session, b, "600000", "2020-01-01")
    out = await ask(async_client, item(a, "2024-03-01", "2024-03-31", key="a"), item(b, "2024-03-01", "2024-03-31", key="b"))
    assert (out["a"]["total"], out["b"]["total"]) == ("100000.00", "50000.00")


async def test_rounding_happens_once_per_item(db_session):
    w = await worker(db_session)
    await salary(db_session, w, "100000", "2020-01-01")
    # three part-month pieces: rounding each would drift from rounding the sum
    answers = await team_cost.costs(
        db_session, TEST_ORG_ID, [team_cost.Item("a", w.id, date(2024, 1, 3), date(2024, 3, 7), Decimal("33.33"), "INR")],
        today=date(2024, 12, 1),
    )
    exact = Decimal(100000) / 12 * Decimal("0.3333") * (Decimal(29) / 31 + 1 + Decimal(7) / 31)
    assert answers[0].total == exact.quantize(Decimal("0.01"))


async def test_the_routes_need_the_internal_token_and_check_their_input(async_client, db_session, monkeypatch):
    w = await worker(db_session)
    body = {"organization_id": str(TEST_ORG_ID), "items": [item(w, "2024-03-01", "2024-03-31")]}
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    assert (await async_client.post(COSTS, json=body)).status_code == 403
    assert (await async_client.post(BY_CODE, json={"organization_id": str(TEST_ORG_ID), "codes": ["x"]})).status_code == 403
    ok = await async_client.post(COSTS, json=body, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert ok.status_code == 200
    headers = {"X-FBOS-Internal-Token": "s3cret"}
    backwards = {"organization_id": str(TEST_ORG_ID), "items": [item(w, "2024-03-31", "2024-03-01")]}
    assert (await async_client.post(COSTS, json=backwards, headers=headers)).status_code == 422
    twice = {"organization_id": str(TEST_ORG_ID), "items": [item(w, "2024-03-01", "2024-03-31"), item(w, "2024-04-01", None)]}
    assert (await async_client.post(COSTS, json=twice, headers=headers)).status_code == 422
    too_many = {"organization_id": str(TEST_ORG_ID), "items": [item(w, "2024-03-01", "2024-03-31", key=str(i)) for i in range(501)]}
    assert (await async_client.post(COSTS, json=too_many, headers=headers)).status_code == 422
    zero = {"organization_id": str(TEST_ORG_ID), "items": [item(w, "2024-03-01", "2024-03-31", share="0")]}
    assert (await async_client.post(COSTS, json=zero, headers=headers)).status_code == 422


# --- Review 3 -----------------------------------------------------------------------------------


async def test_days_after_today_are_never_costed_nor_reported_without_a_salary(db_session):
    w = await worker(db_session)
    await salary(db_session, w, "1200000", "2024-03-01")
    answers = await team_cost.costs(
        db_session, TEST_ORG_ID, [team_cost.Item("a", w.id, date(2024, 3, 1), date(2030, 12, 31), Decimal(100), "INR")],
        today=date(2024, 3, 10),
    )
    assert answers[0].total == (Decimal(100000) * 10 / 31).quantize(Decimal("0.01"))
    assert answers[0].no_salary == [] and answers[0].complete is True
    # a period that starts after today costs nothing and is complete
    later = await team_cost.costs(
        db_session, TEST_ORG_ID, [team_cost.Item("b", w.id, date(2025, 1, 1), date(2025, 2, 1), Decimal(100), "INR")],
        today=date(2024, 3, 10),
    )
    assert later[0].total == Decimal("0.00") and later[0].complete is True and later[0].no_salary == []


async def test_someone_who_left_costs_nothing_after_the_last_working_day(db_session):
    w = await worker(db_session, status="exited")
    w.last_working_date = date(2024, 3, 10)
    await salary(db_session, w, "1200000", "2020-01-01")
    open_ended = team_cost.Item("a", w.id, date(2024, 3, 1), None, Decimal(100), "INR")
    past_exit = team_cost.Item("b", w.id, date(2024, 3, 1), date(2024, 4, 30), Decimal(100), "INR")
    after = team_cost.Item("c", w.id, date(2024, 5, 1), date(2024, 5, 31), Decimal(100), "INR")
    out = {a.key: a for a in await team_cost.costs(db_session, TEST_ORG_ID, [open_ended, past_exit, after], today=date(2024, 12, 9))}
    ten_days = (Decimal(100000) * 10 / 31).quantize(Decimal("0.01"))
    assert out["a"].total == ten_days and out["b"].total == ten_days
    assert out["c"].total == Decimal("0.00") and out["c"].complete is True


async def test_someone_who_left_without_a_last_working_date_is_not_capped(db_session):
    w = await worker(db_session, status="exited")
    await salary(db_session, w, "1200000", "2020-01-01")
    out = await team_cost.costs(
        db_session, TEST_ORG_ID, [team_cost.Item("a", w.id, date(2024, 3, 1), date(2024, 3, 31), Decimal(100), "INR")],
        today=date(2024, 12, 9),
    )
    assert out[0].total == Decimal("100000.00")


async def test_the_lookup_gives_the_last_working_day(async_client, db_session):
    w = await worker(db_session, "EMP-9", status="exited")
    w.last_working_date = date(2024, 3, 10)
    await db_session.flush()
    res = await async_client.post(BY_CODE, json={"organization_id": str(TEST_ORG_ID), "codes": ["EMP-9"]})
    assert res.json()["data"][0]["last_working_date"] == "2024-03-10"
