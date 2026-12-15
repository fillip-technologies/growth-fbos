"""Tests for DEL-2: client-admin task deletion and deletion-impact preview."""

from datetime import date, datetime, timezone
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.board import Board, BoardColumn, BoardModule, BoardModuleTask
from models.sla_alert import SlaAlert
from models.task import ChecklistItem, Task, TaskDependency, TaskWatcher
from models.task_assignment import Handover, TaskAssignment
from models.task_template import TaskType
from models.task_tracking import TaskComment, TaskReview, TaskStatusHistory, TimeEntry
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from models.workflow_definition import WorkflowDefinition, WorkflowVersion
from models.workflow_instance import PendingSignal, StageRun, WorkflowInstance
from models.workflow_stage import Stage
import permissions
from schemas.deletion import ImpactRow
from services.audit_client import audit_client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_permissions import client_as  # noqa: F401 — pytest fixture

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1"


async def _seed_task_graph(db_session: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID) -> dict[str, uuid.UUID]:
    task_type = TaskType(
        organization_id=org_id,
        code=f"type-{uuid.uuid4().hex[:8]}",
        name="Task",
        category="general",
        requires_review=True,
    )
    unit_type = WorkUnitType(
        organization_id=org_id,
        code=f"proj-{uuid.uuid4().hex[:8]}",
        name="Project",
        category="project",
        requires_client=False,
    )
    db_session.add_all([task_type, unit_type])
    await db_session.flush()

    project = WorkUnit(
        organization_id=org_id,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Test Project",
        work_unit_type_id=unit_type.id,
        status="active",
        version=1,
    )
    db_session.add(project)
    await db_session.flush()

    board = Board(organization_id=org_id, work_unit_id=project.id, name="Board")
    db_session.add(board)
    await db_session.flush()
    col = BoardColumn(board_id=board.id, seq=1, name="Todo")
    db_session.add(col)
    await db_session.flush()
    module = BoardModule(
        organization_id=org_id, board_id=board.id, column_id=col.id, rank="a", title="Module 1"
    )
    db_session.add(module)
    await db_session.flush()

    root = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Root task",
        task_type_id=task_type.id,
        work_unit_id=project.id,
        status="in_progress",
        priority="p2",
        created_by=TEST_USER_ID,
        version=1,
    )
    other = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Unrelated peer task",
        task_type_id=task_type.id,
        work_unit_id=project.id,
        status="open",
        priority="p3",
        created_by=TEST_USER_ID,
        version=1,
    )
    db_session.add_all([root, other])
    await db_session.flush()

    sub = Task(
        organization_id=org_id,
        parent_task_id=root.id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Child sub-task",
        task_type_id=task_type.id,
        work_unit_id=project.id,
        status="open",
        priority="p3",
        version=1,
    )
    review = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Review: Root task",
        task_type_id=task_type.id,
        subject_type="delivery.task",
        subject_id=root.id,
        link_key=f"delivery.task.review:{root.id}:1",
        status="assigned",
        priority="p2",
        attributes={"automatic_event": "delivery.task.review", "review_of": str(root.id)},
        version=1,
    )
    db_session.add_all([sub, review])
    await db_session.flush()

    sub_review = Task(
        organization_id=org_id,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Review: Child sub-task",
        task_type_id=task_type.id,
        subject_type="task.task",
        subject_id=sub.id,
        link_key=f"delivery.task.review:{sub.id}:1",
        status="assigned",
        priority="p3",
        version=1,
    )
    db_session.add(sub_review)
    await db_session.flush()

    # Dependencies on both sides with `other` (must be removed without touching `other`)
    db_session.add_all([
        TaskDependency(task_id=root.id, depends_on_task_id=other.id),
        TaskDependency(task_id=other.id, depends_on_task_id=sub.id),
        ChecklistItem(task_id=root.id, seq=1, text="Check A", mandatory=True),
        TaskWatcher(task_id=root.id, user_id=TEST_USER_ID),
        TaskAssignment(task_id=root.id, user_id=TEST_USER_ID, assignment_role="assignee"),
        TimeEntry(
            organization_id=org_id, task_id=root.id, user_id=TEST_USER_ID, work_date=date.today(), minutes=30
        ),
        TaskReview(task_id=root.id, round=1, reviewer_id=TEST_USER_ID, result="pass"),
        TaskComment(task_id=root.id, author_id=TEST_USER_ID, body="Hello"),
        TaskStatusHistory(task_id=root.id, from_status="open", to_status="in_progress", changed_by=TEST_USER_ID),
        SlaAlert(task_id=root.id, kind="resolution", level="at_risk", notified=True),
        BoardModuleTask(task_id=root.id, module_id=module.id, linked_by=TEST_USER_ID),
    ])

    handover = Handover(
        organization_id=org_id,
        subject_type="delivery.task",
        subject_id=root.id,
        from_unit_id=uuid.uuid4(),
        to_unit_id=uuid.uuid4(),
        requested_by=TEST_USER_ID,
        reason="Help",
        child_task_id=sub.id,
    )
    db_session.add(handover)

    defn = WorkflowDefinition(
        organization_id=org_id, code=f"wf-{uuid.uuid4().hex[:6]}", name="WF", subject_type="task.task"
    )
    db_session.add(defn)
    await db_session.flush()
    ver = WorkflowVersion(definition_id=defn.id, version_no=1, status="published")
    db_session.add(ver)
    await db_session.flush()
    stage = Stage(version_id=ver.id, code="s1", name="Stage 1", seq=1, stage_type="start")
    db_session.add(stage)
    await db_session.flush()
    inst = WorkflowInstance(
        version_id=ver.id,
        organization_id=org_id,
        subject_type="task.task",
        subject_id=root.id,
        status="running",
    )
    db_session.add(inst)
    await db_session.flush()
    db_session.add_all([
        StageRun(instance_id=inst.id, stage_id=stage.id, status="active"),
        PendingSignal(
            instance_id=inst.id, awaited_event_type="approval", correlation_key=str(uuid.uuid4()),
            expires_at=datetime.now(timezone.utc),
        ),
    ])
    await db_session.commit()
    return {
        "root": root.id,
        "sub": sub.id,
        "review": review.id,
        "sub_review": sub_review.id,
        "other": other.id,
        "project": project.id,
        "module": module.id,
        "handover": handover.id,
        "workflow_instance": inst.id,
    }


async def test_task_deletion_impact_and_delete_removes_full_tree_and_children(
    async_client, db_session, fake_subject_cleanup, monkeypatch
):
    ids = await _seed_task_graph(db_session)
    fake_subject_cleanup.add_impact(
        "control",
        "task",
        ids["root"],
        deletes=[ImpactRow(kind="approval_requests", label="Approval requests", count=2)],
    )
    fake_subject_cleanup.add_impact(
        "management",
        "task",
        ids["root"],
        unlinks=[ImpactRow(kind="meetings", label="Meetings", count=1)],
    )

    impact_res = await async_client.get(f"{BASE}/tasks/{ids['root']}/deletion-impact")
    assert impact_res.status_code == 200, impact_res.text
    body = impact_res.json()
    assert body["subject_type"] == "task"
    assert body["subject_id"] == str(ids["root"])
    assert body["name"] == "Root task"
    assert body["can_delete"] is True
    assert body["blockers"] == []
    deletes_by_kind = {row["kind"]: row["count"] for row in body["deletes"]}
    assert deletes_by_kind["sub_tasks"] == 1
    assert deletes_by_kind["review_tasks"] == 2
    assert deletes_by_kind["comments"] == 1
    assert deletes_by_kind["time_entries"] == 1
    assert deletes_by_kind["checklist_items"] == 1
    assert deletes_by_kind["dependencies"] == 2
    assert deletes_by_kind["board_links"] == 1
    assert deletes_by_kind["handovers"] == 1
    assert deletes_by_kind["workflow_instances"] == 1
    assert deletes_by_kind["approval_requests"] == 2
    assert body["unlinks"] == [{"kind": "meetings", "label": "Meetings", "count": 1}]

    recorded_audit: list[dict] = []
    monkeypatch.setattr(audit_client, "record", lambda org_id, **kw: recorded_audit.append({"org_id": org_id, **kw}))

    del_res = await async_client.delete(f"{BASE}/tasks/{ids['root']}")
    assert del_res.status_code == 204, del_res.text

    # All tasks in tree are gone; unrelated peer task, project, and board module remain.
    gone_ids = [ids["root"], ids["sub"], ids["review"], ids["sub_review"]]
    remaining_tasks = (await db_session.execute(select(Task.id).where(Task.id.in_(gone_ids)))).scalars().all()
    assert remaining_tasks == []
    assert (await db_session.get(Task, ids["other"])) is not None
    assert (await db_session.get(WorkUnit, ids["project"])) is not None
    assert (await db_session.get(BoardModule, ids["module"])) is not None

    # All child rows gone.
    for model, col in (
        (TaskComment, TaskComment.task_id),
        (TimeEntry, TimeEntry.task_id),
        (ChecklistItem, ChecklistItem.task_id),
        (TaskWatcher, TaskWatcher.task_id),
        (TaskAssignment, TaskAssignment.task_id),
        (TaskReview, TaskReview.task_id),
        (TaskStatusHistory, TaskStatusHistory.task_id),
        (SlaAlert, SlaAlert.task_id),
        (BoardModuleTask, BoardModuleTask.task_id),
    ):
        assert (await db_session.execute(select(model).where(col.in_(gone_ids)))).scalars().all() == []
    assert (
        await db_session.execute(
            select(TaskDependency).where(
                (TaskDependency.task_id.in_(gone_ids)) | (TaskDependency.depends_on_task_id.in_(gone_ids))
            )
        )
    ).scalars().all() == []
    assert (await db_session.get(Handover, ids["handover"])) is None
    assert (await db_session.get(WorkflowInstance, ids["workflow_instance"])) is None
    assert (
        await db_session.execute(select(StageRun).where(StageRun.instance_id == ids["workflow_instance"]))
    ).scalars().all() == []

    # Cleanup was called for every task in the set.
    called_ids = {sid for _, stype, sid, _ in fake_subject_cleanup.delete_calls if stype == "task"}
    assert called_ids == set(gone_ids)

    # Audit event recorded.
    assert len(recorded_audit) == 1
    assert recorded_audit[0]["event_type"] == "task.deleted"
    assert recorded_audit[0]["action"] == "delete"
    assert recorded_audit[0]["subject_id"] == ids["root"]
    assert recorded_audit[0]["subject_label"] == "Root task"

    # Second delete returns 404.
    second = await async_client.delete(f"{BASE}/tasks/{ids['root']}")
    assert second.status_code == 404
    assert second.json()["detail"]["code"] == "TASK_NOT_FOUND"


async def test_task_deletion_impact_marks_unavailable_service(async_client, db_session, fake_subject_cleanup):
    ids = await _seed_task_graph(db_session)
    fake_subject_cleanup.unavailable_services.add("documents")

    res = await async_client.get(f"{BASE}/tasks/{ids['root']}/deletion-impact")
    assert res.status_code == 200
    assert any(row["kind"] == "unknown" for row in res.json()["deletes"])


async def test_task_delete_rolls_back_nothing_when_cleanup_fails(
    async_client, db_session, fake_subject_cleanup
):
    ids = await _seed_task_graph(db_session)
    fake_subject_cleanup.fail_on_delete = True

    res = await async_client.delete(f"{BASE}/tasks/{ids['root']}")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELETE_INCOMPLETE"

    # Nothing in delivery was deleted.
    for tid in (ids["root"], ids["sub"], ids["review"], ids["sub_review"]):
        assert (await db_session.get(Task, tid)) is not None
    assert (await db_session.get(Handover, ids["handover"])) is not None
    assert (await db_session.get(WorkflowInstance, ids["workflow_instance"])) is not None


async def test_task_delete_other_org_is_404(async_client, db_session):
    other_org = uuid.uuid4()
    other_ids = await _seed_task_graph(db_session, org_id=other_org)

    # Admin in TEST_ORG_ID cannot touch another org's task.
    assert (await async_client.get(f"{BASE}/tasks/{other_ids['root']}/deletion-impact")).status_code == 404
    assert (await async_client.delete(f"{BASE}/tasks/{other_ids['root']}")).status_code == 404
    assert (await db_session.get(Task, other_ids["root"])) is not None


async def test_task_delete_non_admin_is_403(client_as, db_session):  # noqa: F811
    own_ids = await _seed_task_graph(db_session, org_id=TEST_ORG_ID)

    # Non-superuser holding every delivery permission is refused with 403 CLIENT_ADMIN_REQUIRED.
    all_perms = [v for k, v in vars(permissions).items() if k.isupper() and isinstance(v, str)]
    non_admin = client_as(uuid.uuid4(), *all_perms)
    impact_denied = await non_admin.get(f"{BASE}/tasks/{own_ids['root']}/deletion-impact")
    assert impact_denied.status_code == 403
    assert impact_denied.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"

    del_denied = await non_admin.delete(f"{BASE}/tasks/{own_ids['root']}")
    assert del_denied.status_code == 403
    assert del_denied.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"
    assert (await db_session.get(Task, own_ids["root"])) is not None
