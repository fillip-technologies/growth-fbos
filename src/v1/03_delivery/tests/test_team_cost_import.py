"""Project team cost import (data import plan, C1): checked first, written together, never showing pay."""
from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import func, select

from models.project_import import ProjectImportRow
from models.team_cost import WorkUnitTeamCost
from models.work_unit import WorkUnit, WorkUnitMember
import permissions
from services.builtins import BUILTIN_WORK_UNIT_TYPE_IDS
from services.team_cost_import import TEAM_FORMAT, check_team_values
from tests.conftest import TEST_ORG_ID, TEST_USER_ID, FakePeopleCost
from tests.test_permissions import client_as  # noqa: F401
from tests.test_project_import import IMPORTS, check, start

pytestmark = pytest.mark.asyncio

TODAY = date(2026, 12, 9)
COSTS = "/api/delivery/v1/internal/work-units/team-costs"
PAY = FakePeopleCost.TOTAL


async def project(db, code="PRJ-1", name="Acme site", currency="INR", org=TEST_ORG_ID) -> WorkUnit:
    unit = WorkUnit(
        id=uuid.uuid4(), organization_id=org, code=code, name=name, work_unit_type_id=BUILTIN_WORK_UNIT_TYPE_IDS["internal"],
        currency=currency,
    )
    db.add(unit)
    await db.commit()
    return unit


def line(project_code="PRJ-1", employee="EMP-1", start="2024-04-01", end="2024-06-30", share="50", amount=None) -> dict:
    return {"project_code": project_code, "employee_code": employee, "from": start, "to": end, "share_pct": share, "amount": amount}


async def stored(db) -> list[WorkUnitTeamCost]:
    return list((await db.execute(select(WorkUnitTeamCost).order_by(WorkUnitTeamCost.valid_from))).scalars())


async def run(client, job_id, **body):
    return await client.post(f"{IMPORTS}/{job_id}/run", json=body)


async def test_the_format_template_passes_its_own_check():
    header, *rows = TEAM_FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) == {c.key for c in TEAM_FORMAT.columns}
    for text in rows:
        assert check_team_values(dict(zip(keys, text.split(","))), TODAY).errors == []


async def test_row_rules():
    def errs(**kw):
        return {e.column: e.message for e in check_team_values(line(**kw), TODAY).errors}

    assert errs() == {}
    assert "from" in errs(start="2026-12-10")  # future
    assert "to" in errs(start="2024-05-01", end="2024-04-01")
    assert "share_pct" in errs(share="0") and "share_pct" in errs(share="100.5") and "share_pct" in errs(share="")
    assert "amount" in errs(amount="0") and "amount" in errs(amount="x")
    assert errs(share="100", amount="1,20,000") == {}
    assert {"project_code", "employee_code", "from", "share_pct"} <= set(
        {e.column for e in check_team_values({}, TODAY).errors}
    )


async def test_a_file_is_checked_then_imported_without_showing_pay(async_client, db_session, fake_people_cost):
    unit = await project(db_session)
    a = fake_people_cost.add("EMP-1", "Asha Rao")
    b = fake_people_cost.add("EMP-2", "Ben Left", has_login=True, left=True)
    job = await start(async_client, 2, "team")
    checked = await check(async_client, job["id"], [line(), line(employee="emp-2", share="100", amount="1,20,000")])
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]
    first = checked["rows"][0]
    assert first["employee_name"] == "Asha Rao" and first["project_code"] == "PRJ-1" and first["share_pct"] == "50.00"
    assert first["work_unit_id"] == str(unit.id) and first["starts_on"] == "2024-04-01"
    # the row with an amount is not costed by People; the other is, once
    assert fake_people_cost.cost_calls == 1 and [q.worker_id for q in fake_people_cost.asked] == [a.worker_id]
    assert await stored(db_session) == []

    res = await run(async_client, job["id"])
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"]) == ("imported", 2)
    rows = await stored(db_session)
    assert [(r.worker_id, r.share_pct, r.amount, r.currency) for r in rows] == [
        (a.worker_id, Decimal("50.00"), None, "INR"), (b.worker_id, Decimal("100.00"), Decimal("120000.00"), "INR")]
    listed = await async_client.get(f"{IMPORTS}/{job['id']}/rows")
    everything = checked.__repr__() + res.text + listed.text + (await async_client.get(f"{IMPORTS}/{job['id']}")).text
    for secret in (PAY, "120000", "1,20,000", "1.2e"):
        assert secret not in everything
    assert all(r["outcome"] == "created" and r["work_unit_id"] == str(unit.id) for r in listed.json()["data"])
    # the amount is stored for the cost, but never in a response
    assert "amount" not in listed.json()["data"][0]


async def test_a_person_on_the_cost_list_is_not_on_the_project_team(async_client, db_session, fake_people_cost):
    unit = await project(db_session)
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 1, "team")
    await check(async_client, job["id"], [line()])
    assert (await run(async_client, job["id"])).status_code == 200
    assert (await async_client.get(f"/api/delivery/v1/work-units/{unit.id}/members")).json() == []
    assert (await db_session.scalar(select(func.count()).select_from(WorkUnitMember))) == 0
    # saving the team form later does not touch it
    await async_client.put(f"/api/delivery/v1/work-units/{unit.id}/members", json={"members": []}, headers={"If-Match": '"1"'})
    assert len(await stored(db_session)) == 1


async def test_running_the_file_again_skips_it_and_the_update_box_updates(async_client, db_session, fake_people_cost):
    await project(db_session)
    fake_people_cost.add("EMP-1")
    first = await start(async_client, 1, "team")
    await check(async_client, first["id"], [line()])
    await run(async_client, first["id"])

    again = await start(async_client, 1, "team")
    checked = await check(async_client, again["id"], [line(end="2024-09-30", share="25")])
    assert checked["rows"][0]["action"] == "skip" and "already recorded" in checked["rows"][0]["warnings"][0]["message"]
    done = (await run(async_client, again["id"])).json()
    assert (done["created"], done["skipped"]) == (0, 1)
    assert (await stored(db_session))[0].share_pct == Decimal("50.00")

    third = await start(async_client, 1, "team", update_existing=True)
    assert (await check(async_client, third["id"], [line(end="2024-09-30", share="25")]))["rows"][0]["action"] == "update"
    done = (await run(async_client, third["id"])).json()
    assert done["updated"] == 1
    row = (await stored(db_session))[0]
    await db_session.refresh(row)
    assert (row.valid_to, row.share_pct, row.version) == (date(2024, 9, 30), Decimal("25.00"), 2)


async def test_whole_file_checks_run_across_batches(async_client, db_session, fake_people_cost):
    await project(db_session)
    await project(db_session, "PRJ-2", "Other")
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 6, "team")
    await check(async_client, job["id"], [line()], first_row=2)  # row 2: Apr-Jun, 50%
    second = await check(async_client, job["id"], [
        line(),                                                    # row 3: same project, employee and from
        line(start="2024-06-01", end="2024-08-31"),                # row 4: overlaps row 2
        line(start="2024-07-01", end="2024-08-31"),                # row 5: fine
        line("PRJ-2", start="2024-05-01", end="2024-05-31", share="60"),  # row 6: 50 + 60 on the same days: warning
        line("PRJ-1", start="2024-09-01", end="2024-08-01"),       # row 7: to before from
    ], first_row=3)
    r = second["rows"]
    assert r[0]["action"] == "error" and "Row 2" in r[0]["errors"][0]["message"]
    assert r[1]["action"] == "error" and "overlaps" in r[1]["errors"][0]["message"]
    assert r[2]["action"] == "create" and r[2]["warnings"] == []
    assert r[3]["action"] == "create" and any("100%" in w["message"] for w in r[3]["warnings"])
    assert r[4]["action"] == "error"
    # a run with errors is refused; skipping them writes only the good rows
    assert (await run(async_client, job["id"])).status_code in (409,)


async def test_overlaps_and_shares_count_what_is_already_recorded(async_client, db_session, fake_people_cost):
    await project(db_session)
    await project(db_session, "PRJ-2", "Other")
    fake_people_cost.add("EMP-1")
    one = await start(async_client, 1, "team")
    await check(async_client, one["id"], [line(end=None)])  # open-ended from April 2024
    await run(async_client, one["id"])
    two = await start(async_client, 2, "team")
    rows = (await check(async_client, two["id"], [
        line(start="2025-01-01", end="2025-01-31"),
        line("PRJ-2", start="2025-01-01", end="2025-01-31", share="60"),
    ]))["rows"]
    assert rows[0]["action"] == "error" and "overlaps" in rows[0]["errors"][0]["message"]
    assert rows[1]["action"] == "create" and any("100%" in w["message"] for w in rows[1]["warnings"])


async def test_days_without_a_salary_are_an_error_that_names_days_not_pay(async_client, db_session, fake_people_cost):
    await project(db_session)
    who = fake_people_cost.add("EMP-1")
    fake_people_cost.uncovered[who.worker_id] = [(date(2024, 1, 1), date(2024, 3, 31))]
    other = fake_people_cost.add("EMP-2")
    fake_people_cost.other_currency[other.worker_id] = [(date(2024, 5, 1), date(2024, 5, 31))]
    job = await start(async_client, 4, "team")
    rows = (await check(async_client, job["id"], [
        line(start="2024-01-01", end="2024-06-30"),
        line(start="2024-07-01", end="2024-09-30", amount="50,000"),
        line(employee="EMP-2", start="2024-05-01", end="2024-06-30"),
        line(employee="NOPE"),
    ]))["rows"]
    assert rows[0]["action"] == "error"
    assert rows[0]["errors"][0]["message"].startswith("No salary is recorded for 1 Jan 2024 to 31 Mar 2024.")
    assert rows[1]["action"] == "create"  # an amount stands in for the salary
    assert rows[2]["action"] == "error" and "1 May 2024 to 31 May 2024" in rows[2]["errors"][0]["message"] and "INR" in rows[2]["errors"][0]["message"]
    assert rows[3]["action"] == "error" and "No employee has the code 'NOPE'" in rows[3]["errors"][0]["message"]
    assert PAY not in str(rows) and "50000" not in str(rows) and "50,000" not in str(rows)


async def test_a_project_that_does_not_exist_or_belongs_to_another_company_is_an_error(async_client, db_session, fake_people_cost):
    await project(db_session, "PRJ-X", org=uuid.uuid4())
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 2, "team")
    rows = (await check(async_client, job["id"], [line("PRJ-X"), line("PRJ-NONE")]))["rows"]
    assert [r["action"] for r in rows] == ["error", "error"]


async def test_when_people_cannot_be_reached_nothing_is_checked_or_saved(async_client, db_session, fake_people_cost):
    await project(db_session)
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 1, "team")
    fake_people_cost.down = True
    body = {"rows": [{"row_no": 2, "values": line()}]}
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json=body)
    assert res.status_code == 503 and res.json()["detail"]["code"] == "PEOPLE_COST_UNAVAILABLE"
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["checked_rows"] == 0

    fake_people_cost.down = False
    await check(async_client, job["id"], [line()])
    fake_people_cost.down = True
    res = await run(async_client, job["id"])
    assert res.status_code == 503
    assert await stored(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "checking"
    fake_people_cost.down = False
    assert (await run(async_client, job["id"])).status_code == 200


async def test_a_salary_removed_since_the_check_stops_the_run_with_nothing_written(async_client, db_session, fake_people_cost):
    await project(db_session)
    who = fake_people_cost.add("EMP-1")
    fake_people_cost.add("EMP-2")
    job = await start(async_client, 2, "team")
    await check(async_client, job["id"], [line(), line(employee="EMP-2")])
    fake_people_cost.uncovered[who.worker_id] = [(date(2024, 5, 1), date(2024, 5, 31))]
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and res.json()["detail"]["code"] == "PROJECT_IMPORT_FAILED"
    assert "No salary is recorded for 1 May 2024 to 31 May 2024" in res.json()["detail"]["message"]
    assert PAY not in res.text
    assert await stored(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "failed"


async def test_a_failure_while_writing_leaves_nothing(async_client, db_session, fake_people_cost, monkeypatch):
    from sqlalchemy.exc import OperationalError

    await project(db_session)
    fake_people_cost.add("EMP-1")
    fake_people_cost.add("EMP-2")
    job = await start(async_client, 2, "team")
    await check(async_client, job["id"], [line(), line(employee="EMP-2")])
    from sqlalchemy.ext.asyncio import AsyncSession

    real_add = AsyncSession.add
    seen = {"n": 0}

    def flaky(self, instance, *args, **kwargs):
        if isinstance(instance, WorkUnitTeamCost):
            seen["n"] += 1
            if seen["n"] == 2:
                raise OperationalError("INSERT", {}, Exception("boom"))
        return real_add(self, instance, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "add", flaky)
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and "nothing was imported" in res.json()["detail"]["message"].lower()
    monkeypatch.undo()
    assert await stored(db_session) == []


async def test_the_import_is_for_those_who_may_see_project_profit(client_as, db_session, fake_people_cost):  # noqa: F811
    holder = client_as(TEST_USER_ID, permissions.WORK_UNIT_IMPORT)
    assert (await holder.get(f"{IMPORTS}/format", params={"kind": "team"})).status_code == 200
    res = await holder.post(IMPORTS, json={"kind": "team", "file_name": "t.csv", "total_rows": 1})
    assert res.status_code == 403 and res.json()["detail"]["meta"]["required_permission"] == permissions.PROJECT_PROFIT_READ
    allowed = client_as(TEST_USER_ID, permissions.WORK_UNIT_IMPORT, permissions.PROJECT_PROFIT_READ)
    assert (await allowed.post(IMPORTS, json={"kind": "team", "file_name": "t.csv", "total_rows": 1})).status_code == 201
    nobody = client_as(TEST_USER_ID, permissions.WORK_UNIT_READ)
    assert (await nobody.get(f"{IMPORTS}/format", params={"kind": "team"})).status_code == 403


async def test_deleting_a_project_counts_and_removes_its_team_cost(async_client, db_session, fake_people_cost):
    unit = await project(db_session)
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 1, "team")
    await check(async_client, job["id"], [line()])
    await run(async_client, job["id"])
    impact = (await async_client.get(f"/api/delivery/v1/work-units/{unit.id}/deletion-impact")).json()
    assert {"kind": "team_costs", "label": "Team cost entries", "count": 1} in impact["deletes"]
    assert (await async_client.delete(f"/api/delivery/v1/work-units/{unit.id}")).status_code == 204
    assert await stored(db_session) == []


async def test_the_inputs_are_served_to_other_services_by_project_and_company(async_client, db_session, fake_people_cost):
    unit = await project(db_session)
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 1, "team")
    await check(async_client, job["id"], [line(end=None, amount="9,000")])
    await run(async_client, job["id"])
    res = await async_client.get(COSTS, params={"organization_id": str(TEST_ORG_ID), "work_unit_id": [str(unit.id), str(uuid.uuid4())]})
    assert res.status_code == 200
    (got,) = res.json()["data"]
    assert (got["work_unit_id"], got["valid_from"], got["valid_to"], got["share_pct"], got["amount"], got["currency"]) == (
        str(unit.id), "2024-04-01", None, "50.00", "9000.00", "INR")
    other = await async_client.get(COSTS, params={"organization_id": str(uuid.uuid4()), "work_unit_id": str(unit.id)})
    assert other.json() == {"data": []}


async def test_the_internal_route_needs_the_token(async_client, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "work_unit_id": str(uuid.uuid4())}
    assert (await async_client.get(COSTS, params=params)).status_code == 403
    assert (await async_client.get(COSTS, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


# --- Review 3 -----------------------------------------------------------------------------------


async def _open_ended_row(client, fake, db, update_existing=False):
    """EMP-1 on PRJ-1 from 2024-04-01 with no end, recorded by an earlier file."""
    await project(db)
    who = fake.add("EMP-1")
    first = await start(client, 1, "team")
    await check(client, first["id"], [line(end=None)])
    assert (await run(client, first["id"])).status_code == 200
    return who


CLOSE = dict(start="2024-04-01", end="2024-06-30")
NEXT = dict(start="2024-07-01", end="2024-12-31")


@pytest.mark.parametrize("closing_first", [True, False])
async def test_closing_an_open_period_and_starting_the_next_in_one_file_works_in_either_order(
    async_client, db_session, fake_people_cost, closing_first
):
    await _open_ended_row(async_client, fake_people_cost, db_session)
    job = await start(async_client, 2, "team", update_existing=True)
    rows = [line(**CLOSE), line(**NEXT)]
    checked = (await check(async_client, job["id"], rows if closing_first else rows[::-1]))["rows"]
    assert sorted(r["action"] for r in checked) == ["create", "update"], checked
    assert (await run(async_client, job["id"])).status_code == 200
    got = [(r.valid_from, r.valid_to) for r in await stored(db_session)]
    assert got == [(date(2024, 4, 1), date(2024, 6, 30)), (date(2024, 7, 1), date(2024, 12, 31))]


async def test_the_closing_row_in_a_later_batch_still_gives_the_right_result(async_client, db_session, fake_people_cost):
    await _open_ended_row(async_client, fake_people_cost, db_session)
    job = await start(async_client, 2, "team", update_existing=True)
    early = (await check(async_client, job["id"], [line(**NEXT)], first_row=2))["rows"][0]
    # not an error yet: a later row of the file may close the stored period. The check says so, and the run decides.
    assert early["action"] == "create" and any("later row" in w["message"] for w in early["warnings"])
    late = (await check(async_client, job["id"], [line(**CLOSE)], first_row=3))["rows"][0]
    assert late["action"] == "update" and late["errors"] == []
    assert (await run(async_client, job["id"])).status_code == 200
    assert [(r.valid_from, r.valid_to) for r in await stored(db_session)] == [
        (date(2024, 4, 1), date(2024, 6, 30)), (date(2024, 7, 1), date(2024, 12, 31))]


async def test_a_file_that_never_closes_the_stored_period_stops_the_run_with_nothing_written(
    async_client, db_session, fake_people_cost
):
    await _open_ended_row(async_client, fake_people_cost, db_session)
    job = await start(async_client, 1, "team", update_existing=True)
    row = (await check(async_client, job["id"], [line(**NEXT)]))["rows"][0]
    assert row["action"] == "create" and row["warnings"]
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and "overlaps" in res.text and "Row 2" in res.text
    assert len(await stored(db_session)) == 1


async def test_without_the_update_box_the_stored_period_is_not_replaced_so_the_new_row_is_an_error(
    async_client, db_session, fake_people_cost
):
    await _open_ended_row(async_client, fake_people_cost, db_session)
    job = await start(async_client, 2, "team")
    rows = (await check(async_client, job["id"], [line(**CLOSE), line(**NEXT)]))["rows"]
    assert [r["action"] for r in rows] == ["skip", "error"]
    assert "overlaps" in rows[1]["errors"][0]["message"]


async def test_a_closing_row_with_errors_does_not_replace_the_stored_period(async_client, db_session, fake_people_cost):
    who = await _open_ended_row(async_client, fake_people_cost, db_session)
    fake_people_cost.uncovered[who.worker_id] = [(date(2024, 4, 1), date(2024, 4, 30))]
    job = await start(async_client, 2, "team", update_existing=True)
    rows = (await check(async_client, job["id"], [line(**CLOSE), line(**NEXT)]))["rows"]
    assert rows[0]["action"] == "error"  # April has no salary
    # the second row now overlaps the still-open stored period: the run refuses rather than double-counting
    res = await run(async_client, job["id"], skip_errors=True)
    assert res.status_code == 409 and len(await stored(db_session)) == 1


async def test_a_period_counts_once_when_the_file_repeats_a_recorded_row(async_client, db_session, fake_people_cost):
    await project(db_session)
    await project(db_session, "PRJ-2", "Other")
    fake_people_cost.add("EMP-1")
    first = await start(async_client, 1, "team")
    await check(async_client, first["id"], [line()])
    await run(async_client, first["id"])
    job = await start(async_client, 3, "team")
    rows = (await check(async_client, job["id"], [
        line(),                                  # already recorded: skipped
        line("PRJ-2", share="50"),               # 50 + 50 = 100 on the same days: fine
        line("PRJ-2", start="2024-07-01", end="2024-07-31", share="100"),  # no clash
    ]))["rows"]
    assert [r["action"] for r in rows] == ["skip", "create", "create"]
    assert not any("100%" in w["message"] for r in rows for w in r["warnings"])
    again = await start(async_client, 2, "team")
    rows = (await check(async_client, again["id"], [line(), line("PRJ-2", share="60")]))["rows"]
    assert any("100%" in w["message"] for w in rows[1]["warnings"])  # 50 + 60 still warns


async def test_an_amount_that_is_not_an_amount_is_never_repeated_anywhere(async_client, db_session, fake_people_cost):
    await project(db_session)
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 3, "team")
    checked = await check(async_client, job["id"], [
        line(amount="Rs 987654"),
        line(start="2024-08-01", end="2024-08-31", amount="1234567890123456789"),
        {**line(start="2024-09-01", end="2024-09-30"), "salary": "654321", "Amount ": "987,654.123"},
    ])
    listed = await async_client.get(f"{IMPORTS}/{job['id']}/rows")
    stored_text = str((await db_session.execute(select(ProjectImportRow.errors, ProjectImportRow.warnings, ProjectImportRow.data))).all())
    for text in (str(checked), listed.text, stored_text):
        for secret in ("987654", "987,654", "1234567890123456789", "654321"):
            assert secret not in text, (secret, text[:300])
    assert checked["rows"][0]["action"] == "error" and checked["rows"][0]["errors"][0]["column"] == "amount"
    assert checked["rows"][2]["action"] == "error"


async def test_a_request_the_service_cannot_read_does_not_echo_the_values_back(async_client, db_session, fake_people_cost):
    await project(db_session)
    job = await start(async_client, 1, "team")
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": {"amount": 987654, "x": [1]}}]})
    assert res.status_code == 422
    assert "987654" not in res.text
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": {"amount": "987654"}, "salary": "987654"}]})
    assert res.status_code == 422 and "987654" not in res.text


async def test_a_planned_end_in_the_future_is_stored_but_is_not_a_missing_salary(async_client, db_session, fake_people_cost):
    await project(db_session)
    who = fake_people_cost.add("EMP-1")
    job = await start(async_client, 1, "team")
    row = (await check(async_client, job["id"], [line(start="2024-04-01", end="2030-12-31")]))["rows"][0]
    assert row["action"] == "create" and row["errors"] == [] and row["ends_on"] == "2030-12-31"
    await run(async_client, job["id"])
    assert (await stored(db_session))[0].valid_to == date(2030, 12, 31)
    # the planned end goes to People as it is; People counts only the days up to today
    assert fake_people_cost.asked[0].worker_id == who.worker_id and fake_people_cost.asked[0].end == date(2030, 12, 31)


async def test_dates_past_the_last_working_day_warn_with_the_day(async_client, db_session, fake_people_cost):
    await project(db_session)
    fake_people_cost.add("EMP-1", left=True, last_working_date=date(2024, 5, 31))
    job = await start(async_client, 3, "team")
    rows = (await check(async_client, job["id"], [
        line(start="2024-04-01", end="2024-05-31"),
        line(start="2024-06-01", end="2024-06-30"),
        line(start="2024-07-01", end=None),
    ]))["rows"]
    assert rows[0]["warnings"] == []
    for row in rows[1:]:
        assert row["action"] == "create"
        assert any("31 May 2024" in w["message"] and "last working day" in w["message"] for w in row["warnings"])


async def test_projects_are_found_by_their_reference_ignoring_capitals_and_spaces_and_a_code_wins(async_client, db_session, fake_people_cost):
    old = await project(db_session, "PRJ-1", "Old")
    old.external_ref = "Legacy-77"
    clash = await project(db_session, "LEGACY-77", "Has the code")
    other = await project(db_session, "PRJ-3", "Third")
    other.external_ref = "legacy-77"  # same text as a code; the code wins
    third = await project(db_session, "PRJ-9", "Ninth")
    third.external_ref = "Only-Ref"
    await db_session.commit()
    fake_people_cost.add("EMP-1")
    job = await start(async_client, 2, "team")
    rows = (await check(async_client, job["id"], [line("  LEGACY-77 "), line("  only-ref ", start="2024-08-01", end="2024-08-31")]))["rows"]
    assert rows[0]["work_unit_id"] == str(clash.id) and rows[1]["work_unit_id"] == str(third.id)
    assert rows[1]["action"] == "create" and old.code == "PRJ-1"


async def test_today_is_the_date_in_india_not_the_date_in_utc(async_client, db_session, fake_people_cost, monkeypatch):
    from datetime import datetime
    from services import project_import, team_cost_import

    await project(db_session)
    fake_people_cost.add("EMP-1")
    # 02:00 on 10 Dec in India is still 9 Dec in UTC
    monkeypatch.setattr(project_import, "_now", lambda: datetime(2026, 12, 9, 20, 30))
    monkeypatch.setattr(team_cost_import, "india_today", lambda: date(2026, 12, 10))
    job = await start(async_client, 1, "team")
    row = (await check(async_client, job["id"], [line(start="2026-12-10", end=None)]))["rows"][0]
    assert row["errors"] == [], row
    assert (await run(async_client, job["id"])).status_code == 200


async def test_asking_for_more_than_200_projects_is_refused_not_cut(async_client):
    params = {"organization_id": str(TEST_ORG_ID), "work_unit_id": [str(uuid.uuid4()) for _ in range(201)]}
    res = await async_client.get(COSTS, params=params)
    assert res.status_code == 422
    params["work_unit_id"] = params["work_unit_id"][:200]
    assert (await async_client.get(COSTS, params=params)).status_code == 200
