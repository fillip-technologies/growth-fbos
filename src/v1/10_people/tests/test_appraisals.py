"""Appraisals: cycles, opening them (lines and who rates), who sees what, the steps, the score and calibration."""
import uuid

import pytest

from dependencies import get_actor
from main import app
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_job_descriptions import link, make_profile, published_jd, switch_on

pytestmark = pytest.mark.asyncio

HR_USER = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")  # the conftest's superuser
EMPLOYEE = uuid.UUID("0191f3a2-00a1-70a1-80a1-0000000000a1")
MANAGER = uuid.UUID("0191f3a2-00a2-70a2-80a2-0000000000a2")
HEAD = uuid.UUID("0191f3a2-00a3-70a3-80a3-0000000000a3")
STRANGER = uuid.UUID("0191f3a2-00a4-70a4-80a4-0000000000a4")
UNIT = uuid.UUID("0191f3a2-00b1-70b1-80b1-0000000000b1")

SALES = {"area": "Sales", "text": "Win new customers", "frequency": "monthly", "weight_pct": 75, "measure": "Deals won", "target": "4 a month"}
REPORTS = {"area": "Reporting", "text": "Send the weekly report", "frequency": "weekly", "weight_pct": 25}


def act_as(user_id: uuid.UUID, *codes: str, own: tuple[str, ...] = ()) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Someone",
        permissions=frozenset(codes), own_records_only=frozenset(own),
    )


def as_member(user_id: uuid.UUID) -> None:
    """What everyone holds without a grant: appraisal read, own records only."""
    act_as(user_id, "people.appraisal.read", own=("people.appraisal.read",))


def as_hr(user_id: uuid.UUID = HR_USER) -> None:
    act_as(user_id, "people.appraisal.read", "people.appraisal.manage")


async def worker(client, email, user_id=None, manager_id=None, unit_id=UNIT) -> str:
    res = await client.post("/v1/workers", json={
        "first_name": email.split("@")[0].title(), "last_name": "Person", "work_email": email, "designation": "Sales Executive",
        "date_of_joining": "2024-01-01", "user_id": str(user_id) if user_id else None,
        "manager_id": manager_id, "unit_id": str(unit_id) if unit_id else None,
    })
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def setup_team(client, identity) -> dict:
    """A manager with a login, an employee under them with a job description, and the unit's head."""
    identity.heads[UNIT] = HEAD
    manager_id = await worker(client, "manager@company.com", user_id=MANAGER)
    employee_id = await worker(client, "employee@company.com", user_id=EMPLOYEE, manager_id=manager_id)
    await switch_on(client)
    profile = await make_profile(client)
    await published_jd(client, profile, duties=(SALES, REPORTS))
    await link(client, employee_id, profile)
    return {"manager": manager_id, "employee": employee_id}


async def make_cycle(client, **body) -> dict:
    res = await client.post("/v1/appraisal-cycles", json={
        "name": "FY26 annual", "period_start": "2026-04-01", "period_end": "2027-03-31", **body,
    })
    assert res.status_code == 201, res.text
    return res.json()


async def opened(client, cycle_id) -> dict:
    res = await client.post(f"/v1/appraisal-cycles/{cycle_id}/open")
    assert res.status_code == 200, res.text
    return res.json()


async def appraisal_of(client, worker_id) -> dict:
    rows = (await client.get("/v1/appraisals", params={"worker_id": worker_id})).json()["data"]
    assert len(rows) == 1, rows
    return (await client.get(f"/v1/appraisals/{rows[0]['id']}")).json()


async def rate(client, appraisal, ratings, comment=None) -> dict:
    lines = [{"id": line["id"], "rating": r} for line, r in zip(appraisal["lines"], ratings)]
    body = {"lines": lines, **({"comment": comment} if comment else {})}
    res = await client.patch(f"/v1/appraisals/{appraisal['id']}", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def submit(client, appraisal_id, **body):
    return await client.post(f"/v1/appraisals/{appraisal_id}/submit", json=body)


# --- Cycles ---------------------------------------------------------------------


async def test_a_cycle_checks_its_dates_and_an_open_one_keeps_its_scope(async_client, identity):
    bad = await async_client.post("/v1/appraisal-cycles", json={"name": "X", "period_start": "2026-04-01", "period_end": "2026-03-01"})
    assert bad.status_code == 422
    order = await async_client.post("/v1/appraisal-cycles", json={
        "name": "X", "period_start": "2026-04-01", "period_end": "2027-03-31", "self_due": "2027-04-20", "manager_due": "2027-04-10",
    })
    assert order.status_code == 422

    await setup_team(async_client, identity)
    cycle = await make_cycle(async_client, unit_ids=[str(UNIT)])
    assert cycle["status"] == "draft" and cycle["duties_weight_pct"] == 60
    await opened(async_client, cycle["id"])
    renamed = await async_client.patch(f"/v1/appraisal-cycles/{cycle['id']}", json={"name": "FY26 review", "manager_due": "2027-04-30"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "FY26 review"
    rescoped = await async_client.patch(f"/v1/appraisal-cycles/{cycle['id']}", json={"unit_ids": []})
    assert rescoped.status_code == 409
    again = await async_client.post(f"/v1/appraisal-cycles/{cycle['id']}/open")
    assert again.status_code == 409


async def test_opening_makes_one_appraisal_each_with_their_duties_manager_and_reviewer(async_client, identity):
    team = await setup_team(async_client, identity)
    no_login = await worker(async_client, "field@company.com", manager_id=team["manager"])
    await worker(async_client, "elsewhere@company.com", user_id=STRANGER, unit_id=uuid.uuid4())
    cycle = await make_cycle(async_client, unit_ids=[str(UNIT)])

    result = await opened(async_client, cycle["id"])
    assert result["created"] == 3  # the manager, the employee and the one without a login; not the other unit
    assert result["without_manager"] == [team["manager"]]
    assert set(result["without_lines"]) == {team["manager"], no_login}
    assert result["cycle"]["status"] == "open" and result["cycle"]["counts"]["self"] == 2

    mine = await appraisal_of(async_client, team["employee"])
    assert mine["stage"] == "self" and mine["manager_user_id"] == str(MANAGER) and mine["reviewer_user_id"] == str(HEAD)
    assert [(line["kind"], line["title"], line["weight"]) for line in mine["lines"]] == [
        ("duty", "Win new customers", 75.0), ("duty", "Send the weekly report", 25.0),
    ]
    assert mine["lines"][0]["measure"] == "Deals won" and mine["lines"][0]["target"] == "4 a month"
    field = await appraisal_of(async_client, no_login)
    assert field["stage"] == "manager"  # nobody to sign in and rate themselves


def kpi_target(user_id, code, period, start, value, stretch=None, name="Deals won", direction="higher_is_better"):
    from datetime import date

    from services.management_client import PersonTarget

    return PersonTarget(
        id=uuid.uuid4(), user_id=user_id, kpi_code=code, kpi_name=name, kpi_unit="count", direction=direction,
        period_name=period, period_start=date.fromisoformat(start), target_value=value, stretch_value=stretch,
    )


async def test_opening_adds_a_line_per_kpi_the_person_has_approved_targets_for(async_client, identity, management):
    team = await setup_team(async_client, identity)
    q2 = kpi_target(EMPLOYEE, "DEALS", "Q2", "2026-07-01", 12)
    management.targets = [
        q2,
        kpi_target(EMPLOYEE, "DEALS", "Q1", "2026-04-01", 10, stretch=12.5),
        kpi_target(EMPLOYEE, "TAT", "FY26", "2026-04-01", 48, name="Turnaround hours", direction="lower_is_better"),
        kpi_target(STRANGER, "DEALS", "Q1", "2026-04-01", 99),
    ]
    cycle = await make_cycle(async_client, unit_ids=[str(UNIT)])

    result = await opened(async_client, cycle["id"])
    assert result["kpis_available"] is True
    assert [str(day) for day in management.calls[0][1:]] == ["2026-04-01", "2027-03-31"]
    assert team["manager"] in result["without_lines"]  # no job description and no targets of their own

    mine = await appraisal_of(async_client, team["employee"])
    kpis = [line for line in mine["lines"] if line["kind"] == "kpi"]
    assert [(line["source_ref"], line["title"], line["weight"]) for line in kpis] == [
        ("DEALS", "Deals won", 1.0), ("TAT", "Turnaround hours", 1.0),
    ]
    # Several periods of one KPI make one line, so it weighs no more than a KPI set once.
    assert kpis[0]["target"] == "Q1: 10 (stretch 12.5); Q2: 12" and kpis[0]["kpi_target_id"] == str(q2.id)
    assert kpis[1]["target"] == "48 in FY26" and kpis[1]["measure"] == "count, lower is better"
    assert [line["kind"] for line in mine["lines"]] == ["duty", "duty", "kpi", "kpi"]


async def test_a_cycle_opens_with_duties_only_when_kpi_targets_cannot_be_read(async_client, identity, management):
    team = await setup_team(async_client, identity)
    management.down = True
    cycle = await make_cycle(async_client, unit_ids=[str(UNIT)])

    result = await opened(async_client, cycle["id"])
    assert result["kpis_available"] is False
    mine = await appraisal_of(async_client, team["employee"])
    assert [line["kind"] for line in mine["lines"]] == ["duty", "duty"]


async def test_nobody_in_the_units_means_nothing_to_open(async_client):
    cycle = await make_cycle(async_client, unit_ids=[str(uuid.uuid4())])
    res = await async_client.post(f"/v1/appraisal-cycles/{cycle['id']}/open")
    assert res.status_code == 422 and res.json()["code"] == "APPRAISAL_CYCLE_EMPTY"


async def test_only_hr_sets_up_cycles(async_client):
    as_member(EMPLOYEE)
    res = await async_client.post("/v1/appraisal-cycles", json={"name": "X", "period_start": "2026-04-01", "period_end": "2027-03-31"})
    assert res.status_code == 403


# --- Who sees what --------------------------------------------------------------


async def test_people_see_only_the_appraisals_they_take_part_in(async_client, identity):
    team = await setup_team(async_client, identity)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    employee_appraisal = await appraisal_of(async_client, team["employee"])

    as_member(STRANGER)
    assert (await async_client.get("/v1/appraisals")).json()["data"] == []
    assert (await async_client.get(f"/v1/appraisals/{employee_appraisal['id']}")).status_code == 404
    assert (await async_client.get("/v1/appraisal-cycles")).json()["data"] == []

    as_member(MANAGER)
    managed = (await async_client.get("/v1/appraisals", params={"role": "manager"})).json()["data"]
    assert [row["employee"]["worker_id"] for row in managed] == [team["employee"]]
    assert len((await async_client.get("/v1/appraisal-cycles")).json()["data"]) == 1

    as_member(HEAD)
    reviewing = (await async_client.get("/v1/appraisals", params={"role": "reviewer"})).json()["data"]
    # The unit's head reviews both: the employee (above their manager) and the manager (who has none).
    assert {row["employee"]["worker_id"] for row in reviewing} == {team["employee"], team["manager"]}
    assert (await async_client.get("/v1/appraisals", params={"role": "to_act"})).json()["data"] == []


# --- The steps ------------------------------------------------------------------


async def test_the_steps_score_the_managers_ratings_and_hr_finishes(async_client, identity):
    team = await setup_team(async_client, identity)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    appraisal = await appraisal_of(async_client, team["employee"])

    # Not the employee's manager yet: it waits for the employee.
    as_member(MANAGER)
    early = await async_client.patch(f"/v1/appraisals/{appraisal['id']}", json={"lines": []})
    assert early.status_code == 403 and early.json()["code"] == "NOT_YOUR_APPRAISAL_STEP"

    as_member(EMPLOYEE)
    assert (await async_client.get("/v1/appraisals", params={"role": "to_act"})).json()["data"][0]["my_part"] == "self"
    half = await async_client.patch(f"/v1/appraisals/{appraisal['id']}", json={"lines": [{"id": appraisal["lines"][0]["id"], "rating": 5}]})
    assert half.status_code == 200
    unrated = await submit(async_client, appraisal["id"])
    assert unrated.status_code == 422 and unrated.json()["code"] == "APPRAISAL_LINES_UNRATED"
    await rate(async_client, appraisal, [5, 4], comment="A good year")
    handed_in = await submit(async_client, appraisal["id"])
    assert handed_in.status_code == 200 and handed_in.json()["stage"] == "manager"
    out_of_turn = await async_client.patch(f"/v1/appraisals/{appraisal['id']}", json={"comment": "changed my mind"})
    assert out_of_turn.status_code == 403

    as_member(MANAGER)
    await rate(async_client, appraisal, [4, 2])
    # The employee doesn't see the manager's ratings until they are handed in.
    as_member(EMPLOYEE)
    peek = (await async_client.get(f"/v1/appraisals/{appraisal['id']}")).json()
    assert [line["manager_rating"] for line in peek["lines"]] == [None, None] and peek["score"] is None

    as_member(MANAGER)
    managed = (await submit(async_client, appraisal["id"], comment="Strong on sales")).json()
    # Duties only (no KPI lines): (4 × 75 + 2 × 25) / 100 = 3.5, which rounds to 4.
    assert managed["stage"] == "review" and managed["score"] == 3.5 and managed["computed_rating"] == 4
    assert managed["rating_label"] == "Exceeds expectations"

    as_member(HEAD)
    reviewed = (await submit(async_client, appraisal["id"], comment="Agreed")).json()
    assert reviewed["stage"] == "hr"

    as_hr()
    no_reason = await submit(async_client, appraisal["id"], final_rating=3)
    assert no_reason.status_code == 422
    done = (await submit(async_client, appraisal["id"], final_rating=3, calibration_reason="In line with the department")).json()
    assert done["stage"] == "done" and done["final_rating"] == 3 and done["computed_rating"] == 4
    assert done["rating_label"] == "Meets expectations"

    as_member(EMPLOYEE)
    final = (await async_client.get(f"/v1/appraisals/{appraisal['id']}")).json()
    assert [line["manager_rating"] for line in final["lines"]] == [4, 2] and final["final_rating"] == 3


async def test_hr_never_finishes_their_own_appraisal(async_client, identity):
    identity.heads[UNIT] = HEAD
    manager_id = await worker(async_client, "boss@company.com", user_id=MANAGER)
    hr_worker = await worker(async_client, "hr@company.com", user_id=EMPLOYEE, manager_id=manager_id)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    appraisal = await appraisal_of(async_client, hr_worker)
    assert appraisal["lines"] == []

    as_hr(EMPLOYEE)  # the employee is in HR
    assert (await submit(async_client, appraisal["id"])).json()["stage"] == "manager"
    as_member(MANAGER)
    assert (await submit(async_client, appraisal["id"])).json()["stage"] == "review"
    as_member(HEAD)
    assert (await submit(async_client, appraisal["id"])).json()["stage"] == "hr"
    as_hr(EMPLOYEE)
    own = await submit(async_client, appraisal["id"])
    assert own.status_code == 403
    as_hr()
    assert (await submit(async_client, appraisal["id"])).json()["stage"] == "done"


async def test_a_step_goes_back_one_with_the_reason(async_client, identity):
    team = await setup_team(async_client, identity)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    appraisal = await appraisal_of(async_client, team["employee"])
    as_member(EMPLOYEE)
    nowhere = await async_client.post(f"/v1/appraisals/{appraisal['id']}/send-back", json={"reason": "x"})
    assert nowhere.status_code == 409
    await rate(async_client, appraisal, [3, 3])
    await submit(async_client, appraisal["id"])

    as_member(MANAGER)
    back = (await async_client.post(f"/v1/appraisals/{appraisal['id']}/send-back", json={"reason": "Add examples"})).json()
    assert back["stage"] == "self" and back["self_submitted_at"] is None and back["manager_comment"] == "Sent back: Add examples"


async def test_hr_names_a_missing_manager_and_cancels(async_client, identity):
    orphan = await worker(async_client, "orphan@company.com", user_id=EMPLOYEE)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    appraisal = await appraisal_of(async_client, orphan)
    self_rater = await async_client.patch(f"/v1/appraisals/{appraisal['id']}/people", json={"manager_user_id": str(EMPLOYEE)})
    assert self_rater.status_code == 422
    named = await async_client.patch(f"/v1/appraisals/{appraisal['id']}/people", json={"manager_user_id": str(MANAGER)})
    assert named.json()["manager_user_id"] == str(MANAGER)

    unfinished = await async_client.post(f"/v1/appraisal-cycles/{cycle['id']}/close")
    assert unfinished.status_code == 409 and unfinished.json()["code"] == "APPRAISALS_UNFINISHED"
    cancelled = await async_client.post(f"/v1/appraisals/{appraisal['id']}/cancel", json={"reason": "Left before the review"})
    assert cancelled.json()["stage"] == "cancelled"
    closed = await async_client.post(f"/v1/appraisal-cycles/{cycle['id']}/close")
    assert closed.status_code == 200 and closed.json()["status"] == "closed"


# --- The score ------------------------------------------------------------------


async def test_the_score_shares_duties_and_kpis_as_the_cycle_says():
    from decimal import Decimal

    from models.appraisal import AppraisalLine
    from services.appraisals import rating_of, score

    def line(kind, weight, rating):
        return AppraisalLine(kind=kind, weight=Decimal(weight), manager_rating=rating, title="x")

    duties = [line("duty", 75, 4), line("duty", 25, 2)]  # 3.5
    kpis = [line("kpi", 1, 5), line("kpi", 1, 3)]  # 4
    assert score(duties + kpis, Decimal(60)) == Decimal("3.70")
    assert score(duties, Decimal(60)) == Decimal("3.50")  # no KPI lines: duties take the whole score
    assert score(kpis, Decimal(100)) == Decimal("4.00")  # duties get it all, but there are none
    assert score([], Decimal(60)) is None
    assert rating_of(Decimal("3.50")) == 4 and rating_of(Decimal("3.49")) == 3


async def test_the_management_client_groups_targets_by_person_and_gives_none_when_it_cannot():
    from datetime import date

    import httpx

    from services.management_client import ManagementClient

    item = {
        "id": str(uuid.uuid4()), "user_id": str(EMPLOYEE),
        "kpi": {"code": "DEALS", "name": "Deals won", "unit": "count", "direction": "higher_is_better"},
        "period": {"id": str(uuid.uuid4()), "name": "Q1", "start_date": "2026-04-01", "end_date": "2026-06-30"},
        "target_value": 10, "stretch_value": None,
    }
    seen = {}

    def answer(request: httpx.Request) -> httpx.Response:
        seen["headers"], seen["params"] = request.headers, dict(request.url.params)
        return httpx.Response(200, json=[item])

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://management") as http:
        found = await ManagementClient(http, "secret").person_targets(TEST_ORG_ID, date(2026, 4, 1), date(2027, 3, 31))
    assert seen["headers"]["X-FBOS-Internal-Token"] == "secret"
    assert seen["params"] == {"organization_id": str(TEST_ORG_ID), "from": "2026-04-01", "to": "2027-03-31"}
    assert list(found) == [EMPLOYEE] and found[EMPLOYEE][0].kpi_code == "DEALS" and found[EMPLOYEE][0].stretch_value is None

    for broken in (lambda r: httpx.Response(503), lambda r: httpx.Response(200, json=[{"id": "x"}])):
        async with httpx.AsyncClient(transport=httpx.MockTransport(broken), base_url="http://management") as http:
            assert await ManagementClient(http).person_targets(TEST_ORG_ID, date(2026, 4, 1), date(2027, 3, 31)) is None

    def unreachable(request):
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable), base_url="http://management") as http:
        assert await ManagementClient(http).person_targets(TEST_ORG_ID, date(2026, 4, 1), date(2027, 3, 31)) is None


# --- Department summary and link to pay (AP4, AP5) ------------------------------

SALARY = {
    "currency": "INR", "basic_salary": 50000.0, "hra": 20000.0, "special_allowance": 10000.0,
    "pf_deduction": 1800.0, "pt_deduction": 200.0, "tds_tax": 5000.0, "gross_monthly": 80000.0,
    "annual_ctc": 960000.0, "effective_from": "2025-01-01", "is_current": True,
}


def as_admin() -> None:
    """Back to the conftest's client admin, who holds every People permission."""
    from tests.conftest import ALL_PEOPLE_PERMISSIONS

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=HR_USER, organization_id=TEST_ORG_ID, user_type="client_admin", name="Test Admin",
        is_superuser=True, permissions=ALL_PEOPLE_PERMISSIONS,
    )


def as_hr_with_pay(user_id: uuid.UUID = HR_USER) -> None:
    act_as(user_id, "people.appraisal.read", "people.appraisal.manage", "people.compensation.manage")


async def finished_appraisal(client, identity) -> tuple[dict, dict]:
    """The employee's appraisal taken through every step: self 5/4, manager 4/2 (score 3.5, rating 4), HR keeps 4."""
    team = await setup_team(client, identity)
    cycle = await make_cycle(client)
    await opened(client, cycle["id"])
    appraisal = await appraisal_of(client, team["employee"])
    as_member(EMPLOYEE)
    await rate(client, appraisal, [5, 4])
    assert (await submit(client, appraisal["id"])).status_code == 200
    as_member(MANAGER)
    await rate(client, appraisal, [4, 2])
    assert (await submit(client, appraisal["id"])).status_code == 200
    as_member(HEAD)
    assert (await submit(client, appraisal["id"])).status_code == 200
    as_hr()
    done = (await submit(client, appraisal["id"])).json()
    assert done["stage"] == "done" and done["final_rating"] == 4
    return team, done


async def test_the_summary_counts_stages_and_ratings_per_unit(async_client, identity):
    team, done = await finished_appraisal(async_client, identity)
    as_admin()
    other_unit = uuid.uuid4()
    await worker(async_client, "outside@company.com", user_id=STRANGER, manager_id=team["manager"], unit_id=other_unit)
    cycle = await make_cycle(async_client, name="Mid-year")
    await opened(async_client, cycle["id"])

    summary = (await async_client.get(f"/v1/appraisal-cycles/{done['cycle_id']}/summary")).json()
    assert summary["complete"] is True
    overall = summary["overall"]
    assert overall["total"] == 2 and overall["stages"]["done"] == 1 and overall["stages"]["self"] == 1  # the manager's own, not started
    assert overall["ratings"] == {"1": 0, "2": 0, "3": 0, "4": 1, "5": 0} and overall["rated"] == 1
    assert overall["average_score"] == 3.5 and overall["calibrated"] == 0
    assert [group["unit_id"] for group in summary["units"]] == [str(UNIT)]

    # The manager sees the people they rate in the mid-year cycle, in each person's unit, never their own.
    as_member(MANAGER)
    mine = (await async_client.get(f"/v1/appraisal-cycles/{cycle['id']}/summary")).json()
    assert mine["complete"] is False and mine["overall"]["total"] == 2
    assert {group["unit_id"] for group in mine["units"]} == {str(UNIT), str(other_unit)}
    as_member(STRANGER)
    assert (await async_client.get(f"/v1/appraisal-cycles/{cycle['id']}/summary")).status_code == 404


async def test_a_finished_appraisal_asks_for_a_raise_once(async_client, identity):
    team, done = await finished_appraisal(async_client, identity)
    as_hr_with_pay()
    assert (await async_client.post("/v1/salary-structures", json={"worker_id": team["employee"], **SALARY})).status_code == 201

    both = await async_client.post(f"/v1/appraisals/{done['id']}/salary-revision", json={
        "increment_pct": 10, "new_annual_ctc": 1000000, "effective_date": "2027-04-01",
    })
    assert both.status_code == 422
    res = await async_client.post(f"/v1/appraisals/{done['id']}/salary-revision", json={"increment_pct": 10, "effective_date": "2027-04-01"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["salary_change_id"] and body["salary_change_status"] == "pending"
    as_admin()
    changes = (await async_client.get(f"/v1/workers/{team['employee']}/role-changes")).json()["data"]
    change = next(row for row in changes if row["id"] == body["salary_change_id"])
    assert change["change_type"] == "salary_revision" and float(change["new_annual_ctc"]) == 1056000.0
    assert change["reason"] == "FY26 annual appraisal: Exceeds expectations"
    as_hr_with_pay()

    again = await async_client.post(f"/v1/appraisals/{done['id']}/salary-revision", json={"increment_pct": 12, "effective_date": "2027-04-01"})
    assert again.status_code == 409 and again.json()["code"] == "APPRAISAL_PAY_LINKED"

    # Withdrawn, it no longer stands, so the appraisal may ask again.
    as_admin()
    assert (await async_client.post(f"/v1/role-changes/{body['salary_change_id']}/cancel")).status_code == 200
    as_hr_with_pay()
    assert (await async_client.get(f"/v1/appraisals/{done['id']}")).json()["salary_change_status"] == "cancelled"
    replaced = await async_client.post(f"/v1/appraisals/{done['id']}/salary-revision", json={"increment_pct": 12, "effective_date": "2027-04-01"})
    assert replaced.status_code == 200 and replaced.json()["salary_change_id"] != body["salary_change_id"]


async def test_a_finished_appraisal_awards_a_performance_bonus(async_client, identity):
    team, done = await finished_appraisal(async_client, identity)
    as_hr()  # without the pay permission
    refused = await async_client.post(f"/v1/appraisals/{done['id']}/bonus", json={"amount": 50000, "payout_month": "2027-04"})
    assert refused.status_code == 403
    as_hr_with_pay()
    bad_month = await async_client.post(f"/v1/appraisals/{done['id']}/bonus", json={"amount": 50000, "payout_month": "2027-13"})
    assert bad_month.status_code == 422
    res = await async_client.post(f"/v1/appraisals/{done['id']}/bonus", json={"amount": 50000, "payout_month": "2027-04"})
    assert res.status_code == 200, res.text
    assert res.json()["bonus_id"] and res.json()["bonus_status"] == "pending"
    as_admin()
    bonuses = (await async_client.get(f"/v1/workers/{team['employee']}/bonuses")).json()
    assert [(b["bonus_type"], b["reason"]) for b in bonuses] == [("performance", "FY26 annual appraisal: Exceeds expectations")]
    as_hr_with_pay()
    twice = await async_client.post(f"/v1/appraisals/{done['id']}/bonus", json={"amount": 1, "payout_month": "2027-04"})
    assert twice.status_code == 409


async def test_only_a_finished_appraisal_leads_to_pay(async_client, identity):
    team = await setup_team(async_client, identity)
    cycle = await make_cycle(async_client)
    await opened(async_client, cycle["id"])
    open_one = await appraisal_of(async_client, team["employee"])
    as_hr_with_pay()
    early = await async_client.post(f"/v1/appraisals/{open_one['id']}/bonus", json={"amount": 100, "payout_month": "2027-04"})
    assert early.status_code == 409 and early.json()["code"] == "INVALID_STATE_TRANSITION"


async def test_nobody_pays_themselves_from_their_own_appraisal(async_client, identity):
    team, done = await finished_appraisal(async_client, identity)
    as_hr_with_pay(EMPLOYEE)  # HR, and the employee of this appraisal
    own = await async_client.post(f"/v1/appraisals/{done['id']}/bonus", json={"amount": 100, "payout_month": "2027-04"})
    assert own.status_code == 403, own.text
