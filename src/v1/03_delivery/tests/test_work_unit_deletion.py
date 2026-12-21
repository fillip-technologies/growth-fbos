"""Tests for DEL-3: client-admin project (work_unit) deletion and impact preview."""

from datetime import date, datetime, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.board import Board, BoardColumn, BoardModule, BoardModuleTask
from models.control_register import ChangeRequest, Closure, Issue, Risk
from models.delivery import Deliverable, Milestone, Phase, WorkDependency, WorkPackage
from models.financial import CostEntry, WorkBudget
from models.qa import QaDefect, QaReleaseSignoff, QaTestCase, QaTestRun, QaTestRunResult
from models.software_dev import DevRelease, DevRequirement, DevSprint
from models.support import SupportTicket, SupportTicketComment
from models.task import Task
from models.task_assignment import Handover
from models.task_template import RecurringTaskRule, TaskTemplate, TaskType
from models.work_unit import WorkUnit, WorkUnitMember, WorkUnitPeriod, WorkUnitService
from models.work_unit_tracking import Baseline, ProgressSnapshot, StatusHistory
from models.work_unit_template import WorkUnitType
from models.workflow_definition import WorkflowDefinition, WorkflowVersion
from models.workflow_instance import StageRun, WorkflowInstance
from models.workflow_stage import Stage
import permissions
from schemas.deletion import ImpactRow
from main import app
from services.audit_client import audit_client
from services.subject_cleanup_client import SubjectCleanupClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_permissions import client_as  # noqa: F811 — pytest fixture

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1"


async def _seed_project_graph(
    db_session: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID
) -> dict[str, uuid.UUID]:
    unit_type = WorkUnitType(
        organization_id=org_id,
        code=f"proj-{uuid.uuid4().hex[:8]}",
        name="Project",
        category="project",
        requires_client=False,
    )
    task_type = TaskType(
        organization_id=org_id,
        code=f"type-{uuid.uuid4().hex[:8]}",
        name="Task",
        category="general",
        requires_review=True,
    )
    db_session.add_all([unit_type, task_type])
    await db_session.flush()

    tpl = TaskTemplate(
        organization_id=org_id,
        task_type_id=task_type.id,
        code=f"tpl-{uuid.uuid4().hex[:6]}",
        title_template="Monthly check",
    )
    db_session.add(tpl)
    await db_session.flush()

    root = WorkUnit(
        organization_id=org_id,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Acme Website",
        work_unit_type_id=unit_type.id,
        status="active",
        version=1,
    )
    unrelated_project = WorkUnit(
        organization_id=org_id,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Other Project",
        work_unit_type_id=unit_type.id,
        status="active",
        version=1,
    )
    db_session.add_all([root, unrelated_project])
    await db_session.flush()

    sub = WorkUnit(
        organization_id=org_id,
        parent_work_unit_id=root.id,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Acme Design Stream",
        work_unit_type_id=unit_type.id,
        status="active",
        version=1,
    )
    db_session.add(sub)
    await db_session.flush()

    phase = Phase(work_unit_id=root.id, seq=1, name="Build")
    db_session.add(phase)
    await db_session.flush()
    milestone = Milestone(work_unit_id=root.id, phase_id=phase.id, code="M1", name="Launch", seq=1)
    package = WorkPackage(work_unit_id=root.id, phase_id=phase.id, name="Frontend")
    db_session.add_all([milestone, package])
    await db_session.flush()
    deliverable = Deliverable(milestone_id=milestone.id, name="Site Live")
    db_session.add(deliverable)
    db_session.add(
        WorkDependency(
            organization_id=org_id,
            predecessor_type="phase",
            predecessor_id=phase.id,
            successor_type="milestone",
            successor_id=milestone.id,
        )
    )

    board = Board(organization_id=org_id, work_unit_id=root.id, name="Main Board")
    db_session.add(board)
    await db_session.flush()
    col = BoardColumn(board_id=board.id, seq=1, name="Doing")
    db_session.add(col)
    await db_session.flush()
    module = BoardModule(
        organization_id=org_id, board_id=board.id, column_id=col.id, rank="a", title="Auth"
    )
    db_session.add(module)
    await db_session.flush()

    root_task = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Root project task",
        task_type_id=task_type.id,
        work_unit_id=root.id,
        milestone_id=milestone.id,
        board_column_id=col.id,
        status="in_progress",
        version=1,
    )
    sub_task = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Sub-project task",
        task_type_id=task_type.id,
        work_unit_id=sub.id,
        status="open",
        version=1,
    )
    db_session.add_all([root_task, sub_task])
    await db_session.flush()
    sub_task_child = Task(
        organization_id=org_id,
        parent_task_id=sub_task.id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Nested sub-task",
        task_type_id=task_type.id,
        status="open",
        version=1,
    )
    review_task = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Review: Sub-project task",
        task_type_id=task_type.id,
        subject_type="delivery.task",
        subject_id=sub_task.id,
        link_key=f"delivery.task.review:{sub_task.id}:1",
        status="assigned",
        version=1,
    )
    db_session.add_all([sub_task_child, review_task])
    await db_session.flush()
    db_session.add(BoardModuleTask(task_id=root_task.id, module_id=module.id))

    db_session.add_all([
        WorkUnitMember(
            work_unit_id=root.id, user_id=TEST_USER_ID, member_role="manager", valid_from=date.today()
        ),
        WorkUnitService(work_unit_id=root.id, offering_id=uuid.uuid4()),
        WorkUnitPeriod(
            organization_id=org_id,
            work_unit_id=root.id,
            month=date(2026, 12, 1),
            starts_on=date(2026, 12, 1),
            ends_on=date(2026, 12, 31),
        ),
        WorkBudget(work_unit_id=root.id, planned_amount=1000),
        CostEntry(
            work_unit_id=root.id,
            category="labor",
            amount=100,
            occurred_on=date.today(),
            source_type="manual",
        ),
        Risk(work_unit_id=root.id, title="Scope creep", probability=2, impact=3, score=6),
        Issue(work_unit_id=root.id, title="DNS delay", severity="medium"),
        ChangeRequest(work_unit_id=root.id, cr_no="CR-1", title="Extra page"),
        Closure(work_unit_id=root.id, summary="Done"),
        Baseline(work_unit_id=root.id, baseline_no=1, snapshot={}),
        ProgressSnapshot(work_unit_id=root.id, as_of=date.today()),
        StatusHistory(work_unit_id=root.id, from_status="draft", to_status="active"),
        RecurringTaskRule(
            organization_id=org_id,
            template_id=tpl.id,
            subject_type="work.work_unit",
            subject_id=root.id,
            next_run_at=datetime.now(timezone.utc),
        ),
    ])

    sprint = DevSprint(
        organization_id=org_id,
        work_unit_id=root.id,
        name="Sprint 1",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 14),
    )
    db_session.add(sprint)
    await db_session.flush()
    req = DevRequirement(
        organization_id=org_id,
        work_unit_id=root.id,
        sprint_id=sprint.id,
        req_key=f"REQ-{uuid.uuid4().hex[:6]}",
        title="Auth flow",
    )
    rel = DevRelease(
        organization_id=org_id,
        work_unit_id=root.id,
        sprint_id=sprint.id,
        version_tag="v1.0.0",
    )
    db_session.add_all([req, rel])
    await db_session.flush()
    case = QaTestCase(
        organization_id=org_id,
        work_unit_id=root.id,
        requirement_id=req.id,
        case_key=f"TC-{uuid.uuid4().hex[:6]}",
        title="Login works",
    )
    run = QaTestRun(
        organization_id=org_id,
        work_unit_id=root.id,
        release_id=rel.id,
        run_no=f"TR-{uuid.uuid4().hex[:6]}",
        name="Smoke",
    )
    db_session.add_all([case, run])
    await db_session.flush()
    db_session.add_all([
        QaTestRunResult(test_run_id=run.id, test_case_id=case.id, outcome="passed"),
        QaReleaseSignoff(organization_id=org_id, release_id=rel.id, decision="approved", signed_off_by=TEST_USER_ID),
        QaDefect(
            organization_id=org_id,
            work_unit_id=root.id,
            test_run_id=run.id,
            test_case_id=case.id,
            release_id=rel.id,
            defect_key=f"BUG-{uuid.uuid4().hex[:6]}",
            title="Typo",
        ),
    ])

    ticket = SupportTicket(
        organization_id=org_id,
        ticket_no=f"TKT-{uuid.uuid4().hex[:6]}",
        subject="Help",
        work_unit_id=root.id,
        sla_response_due_at=datetime.now(timezone.utc),
        sla_resolution_due_at=datetime.now(timezone.utc),
    )
    db_session.add(ticket)
    await db_session.flush()
    db_session.add(SupportTicketComment(ticket_id=ticket.id, body="Looking into it"))

    handover = Handover(
        organization_id=org_id,
        subject_type="work.work_unit",
        subject_id=root.id,
        from_unit_id=uuid.uuid4(),
        to_unit_id=uuid.uuid4(),
        requested_by=TEST_USER_ID,
        reason="Delivery",
    )
    db_session.add(handover)

    defn = WorkflowDefinition(
        organization_id=org_id, code=f"wf-{uuid.uuid4().hex[:6]}", name="WF", subject_type="work.work_unit"
    )
    db_session.add(defn)
    await db_session.flush()
    ver = WorkflowVersion(definition_id=defn.id, version_no=1, status="published")
    db_session.add(ver)
    await db_session.flush()
    stage = Stage(version_id=ver.id, code="s1", name="Start", seq=1, stage_type="start")
    db_session.add(stage)
    await db_session.flush()
    inst = WorkflowInstance(
        version_id=ver.id,
        organization_id=org_id,
        subject_type="delivery.project",
        subject_id=root.id,
        status="running",
    )
    db_session.add(inst)
    await db_session.flush()
    db_session.add(StageRun(instance_id=inst.id, stage_id=stage.id, status="active"))
    await db_session.commit()

    return {
        "root": root.id,
        "sub": sub.id,
        "unrelated": unrelated_project.id,
        "root_task": root_task.id,
        "sub_task": sub_task.id,
        "sub_task_child": sub_task_child.id,
        "review_task": review_task.id,
        "milestone": milestone.id,
        "board": board.id,
        "ticket": ticket.id,
        "release": rel.id,
        "workflow_instance": inst.id,
        "handover": handover.id,
    }


async def test_project_deletion_impact_and_delete_cascades_everything(
    async_client, db_session, fake_subject_cleanup, monkeypatch
):
    ids = await _seed_project_graph(db_session)
    fake_subject_cleanup.add_impact(
        "finance",
        "work_unit",
        ids["root"],
        unlinks=[ImpactRow(kind="expenses", label="Expenses", count=2)],
    )
    fake_subject_cleanup.add_impact(
        "documents",
        "work_unit",
        ids["root"],
        deletes=[ImpactRow(kind="file_links", label="File links", count=3)],
    )

    impact_res = await async_client.get(f"{BASE}/work-units/{ids['root']}/deletion-impact")
    assert impact_res.status_code == 200, impact_res.text
    body = impact_res.json()
    assert body["subject_type"] == "work_unit"
    assert body["name"] == "Acme Website"
    assert body["can_delete"] is True
    deletes_by_kind = {r["kind"]: r["count"] for r in body["deletes"]}
    assert deletes_by_kind["sub_projects"] == 1
    assert deletes_by_kind["tasks"] == 4
    assert deletes_by_kind["milestones"] == 1
    assert deletes_by_kind["boards"] == 1
    assert deletes_by_kind["members"] == 1
    assert deletes_by_kind["qa_items"] == 3
    assert deletes_by_kind["dev_items"] == 3
    assert deletes_by_kind["support_tickets"] == 1
    assert deletes_by_kind["file_links"] == 3
    assert body["unlinks"] == [{"kind": "expenses", "label": "Expenses", "count": 2}]

    recorded_audit: list[dict] = []
    monkeypatch.setattr(audit_client, "record", lambda org_id, **kw: recorded_audit.append({"org_id": org_id, **kw}))

    del_res = await async_client.delete(f"{BASE}/work-units/{ids['root']}")
    assert del_res.status_code == 204, del_res.text

    # Projects, sub-projects, and all their tasks (including sub-tasks & review tasks) are gone.
    for wuid in (ids["root"], ids["sub"]):
        assert (await db_session.get(WorkUnit, wuid)) is None
    assert (await db_session.get(WorkUnit, ids["unrelated"])) is not None

    for tid in (ids["root_task"], ids["sub_task"], ids["sub_task_child"], ids["review_task"]):
        assert (await db_session.get(Task, tid)) is None

    # Milestones, boards, members, QA/Dev/Support, workflow instances, handovers are gone.
    assert (await db_session.get(Milestone, ids["milestone"])) is None
    assert (await db_session.get(Board, ids["board"])) is None
    assert (await db_session.get(SupportTicket, ids["ticket"])) is None
    assert (await db_session.get(DevRelease, ids["release"])) is None
    assert (await db_session.get(WorkflowInstance, ids["workflow_instance"])) is None
    assert (await db_session.get(Handover, ids["handover"])) is None
    assert (
        await db_session.execute(select(WorkUnitMember).where(WorkUnitMember.work_unit_id == ids["root"]))
    ).scalars().all() == []

    # Peer cleanups called for both work units and all tasks.
    cleaned_wus = {sid for _, stype, sid, _ in fake_subject_cleanup.delete_calls if stype == "work_unit"}
    cleaned_tasks = {sid for _, stype, sid, _ in fake_subject_cleanup.delete_calls if stype == "task"}
    assert cleaned_wus == {ids["root"], ids["sub"]}
    assert cleaned_tasks == {ids["root_task"], ids["sub_task"], ids["sub_task_child"], ids["review_task"]}

    assert len(recorded_audit) == 1
    assert recorded_audit[0]["event_type"] == "work_unit.deleted"
    assert recorded_audit[0]["subject_label"] == "Acme Website"

    # Second delete answers 404.
    assert (await async_client.delete(f"{BASE}/work-units/{ids['root']}")).status_code == 404


async def test_project_with_invoices_is_blocked_409(async_client, db_session, fake_subject_cleanup):
    ids = await _seed_project_graph(db_session)
    fake_subject_cleanup.add_impact(
        "finance",
        "work_unit",
        ids["root"],
        unlinks=[ImpactRow(kind="invoices", label="Invoices", count=2)],
    )

    impact = await async_client.get(f"{BASE}/work-units/{ids['root']}/deletion-impact")
    assert impact.status_code == 200
    body = impact.json()
    assert body["can_delete"] is False
    assert body["blockers"] == [
        {
            "code": "HAS_INVOICES",
            "message": "This project has 2 invoices. Invoices are kept for tax records.",
            "count": 2,
        }
    ]
    assert body["unlinks"] == []

    del_res = await async_client.delete(f"{BASE}/work-units/{ids['root']}")
    assert del_res.status_code == 409
    assert del_res.json()["detail"]["code"] == "DELETE_BLOCKED"
    assert del_res.json()["detail"]["meta"]["blockers"][0]["code"] == "HAS_INVOICES"
    # Nothing deleted and no peer DELETE calls sent.
    assert (await db_session.get(WorkUnit, ids["root"])) is not None
    assert fake_subject_cleanup.delete_calls == []


async def test_project_delete_fails_closed_when_money_or_cleanup_unavailable(
    async_client, db_session, fake_subject_cleanup
):
    ids = await _seed_project_graph(db_session)
    fake_subject_cleanup.unavailable_services.add("finance")

    res = await async_client.delete(f"{BASE}/work-units/{ids['root']}")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELETE_INCOMPLETE"
    assert (await db_session.get(WorkUnit, ids["root"])) is not None

    fake_subject_cleanup.unavailable_services.clear()
    fake_subject_cleanup.fail_on_delete = True
    res2 = await async_client.delete(f"{BASE}/work-units/{ids['root']}")
    assert res2.status_code == 503
    assert res2.json()["detail"]["code"] == "DELETE_INCOMPLETE"
    assert (await db_session.get(WorkUnit, ids["root"])) is not None


async def test_project_delete_other_org_404_and_non_admin_403(
    async_client, db_session
):
    other_ids = await _seed_project_graph(db_session, org_id=uuid.uuid4())
    assert (await async_client.get(f"{BASE}/work-units/{other_ids['root']}/deletion-impact")).status_code == 404
    assert (await async_client.delete(f"{BASE}/work-units/{other_ids['root']}")).status_code == 404
    assert (await db_session.get(WorkUnit, other_ids["root"])) is not None


async def test_project_delete_non_admin_403(client_as, db_session):  # noqa: F811
    own_ids = await _seed_project_graph(db_session, org_id=TEST_ORG_ID)
    all_perms = [v for k, v in vars(permissions).items() if k.isupper() and isinstance(v, str)]
    non_admin = client_as(uuid.uuid4(), *all_perms)

    assert (await non_admin.get(f"{BASE}/work-units/{own_ids['root']}/deletion-impact")).status_code == 403
    del_res = await non_admin.delete(f"{BASE}/work-units/{own_ids['root']}")
    assert del_res.status_code == 403
    assert del_res.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"
    assert (await db_session.get(WorkUnit, own_ids["root"])) is not None


async def test_project_delete_fails_closed_when_money_is_not_configured(async_client, db_session):
    """Without Money (which keeps invoices) nobody can say the project has no invoices, so nothing is deleted."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204 if request.method == "DELETE" else 200, json={"deletes": [], "unlinks": []})

    ids = await _seed_project_graph(db_session)
    app.state.subject_cleanup_client = SubjectCleanupClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        {"control": "http://control/api/control/v1", "finance": ""},
        "token",
    )

    res = await async_client.delete(f"{BASE}/work-units/{ids['root']}")

    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELETE_INCOMPLETE"
    assert (await db_session.get(WorkUnit, ids["root"])) is not None
