"""
Tests for S6-1 (`tasks.scope_path` populated everywhere a task's team is set/changed,
`scripts/backfill_task_scope_path.py` dry-run vs `--apply`, and `scripts/w_task_unit_counts.sql`).
"""
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlparse
import uuid

import pytest
from sqlalchemy import create_engine, select

from database.base import Base
from models.task import Task
from models.task_template import RecurringTaskRule, TaskTemplate, TaskType
from models.workflow_definition import WorkflowDefinition, WorkflowVersion
from models.workflow_stage import Stage, StageTaskTemplate, Transition
from models.workflow_instance import WorkflowInstance
from schemas.tasks import TaskSubmit
from schemas.workflows import WorkflowInstanceStart
from services import recurring, tasks as task_service, template_installs, workflow_instances
from services.builtins import BUILTIN_TASK_TYPE_IDS, BUILTIN_WORK_UNIT_TYPE_IDS
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import ONE_MILESTONE, BASE, create_project, create_task, if_match, ok

pytestmark = pytest.mark.asyncio


def _make_hierarchy(people):
    branch = people.add_unit("HQ", code="HQ")
    dept = people.add_unit("Delivery", code="DEL", parent_id=branch)
    team_a = people.add_unit("Design", code="DES", parent_id=dept)
    team_b = people.add_unit("Engineering", code="ENG", parent_id=dept)
    return branch, dept, team_a, team_b


async def test_scope_path_populated_on_create_personal_handover_and_request(async_client, db_session, people):
    branch, dept, team_a, team_b = _make_hierarchy(people)
    path_a = f"/{branch}/{dept}/{team_a}/"
    path_b = f"/{branch}/{dept}/{team_b}/"
    people.add("Worker A", team_a, person_id=TEST_USER_ID)
    people.add("Worker B", team_b)

    # 1. Create with owning_unit_id -> sets scope_path
    t = await create_task(async_client, title="Scoped task", owning_unit_id=str(team_a))
    t_row = await db_session.scalar(select(Task).where(Task.id == uuid.UUID(t["id"])))
    assert t_row.scope_path == path_a

    # 2. Personal task (no owning_unit_id) -> takes the maker's home team and its scope_path
    personal = await create_task(async_client, title="Personal task", owning_unit_id=None, assignee_user_id=None)
    p_row = await db_session.scalar(select(Task).where(Task.id == uuid.UUID(personal["id"])))
    assert p_row.personal is True
    assert p_row.owning_unit_id == team_a
    assert p_row.scope_path == path_a

    # 3. Handover move updates scope_path to receiving unit
    move_req = await ok(
        await async_client.post(
            f"{BASE}/handovers",
            json={
                "subject": {"type": "task.task", "id": t["id"]},
                "mode": "move",
                "from_unit_id": str(team_a),
                "to_unit_id": str(team_b),
                "reason": "Reassigned to Engineering",
            },
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/handovers/{move_req['id']}/accept",
            json={},
            headers={"If-Match": '"1"'},
        )
    )
    await db_session.refresh(t_row)
    assert t_row.owning_unit_id == team_b
    assert t_row.scope_path == path_b

    # 4. Linked handover child task gets receiving unit's scope_path
    link_req = await ok(
        await async_client.post(
            f"{BASE}/handovers",
            json={
                "subject": {"type": "task.task", "id": t["id"]},
                "mode": "link",
                "from_unit_id": str(team_b),
                "to_unit_id": str(team_a),
                "reason": "Design review needed",
            },
        ),
        201,
    )
    accepted_link = await ok(
        await async_client.post(
            f"{BASE}/handovers/{link_req['id']}/accept",
            json={},
            headers={"If-Match": '"1"'},
        )
    )
    child_row = await db_session.scalar(
        select(Task).where(Task.id == uuid.UUID(accepted_link["child_task_id"]))
    )
    assert child_row.owning_unit_id == team_a
    assert child_row.scope_path == path_a

    # 5. Request routed to a team via routing rule sets scope_path
    await ok(
        await async_client.post(
            f"{BASE}/routing-rules",
            json={"task_type_code": "task", "unit_id": str(team_b), "accepts_requests": True},
        ),
        201,
    )
    routed = await ok(
        await async_client.post(
            f"{BASE}/requests",
            json={"title": "Routed request", "task_type_code": "task"},
        ),
        201,
    )
    r_row = await db_session.scalar(select(Task).where(Task.id == uuid.UUID(routed["id"])))
    assert r_row.owning_unit_id == team_b
    assert r_row.scope_path == path_b


async def test_scope_path_populated_on_template_install_recurring_followup_and_workflow(
    async_client, db_session, people
):
    branch, dept, team_a, team_b = _make_hierarchy(people)
    path_a = f"/{branch}/{dept}/{team_a}/"
    path_b = f"/{branch}/{dept}/{team_b}/"
    people.add("Lead A", team_a, person_id=TEST_USER_ID)
    people.heads[team_a] = [TEST_USER_ID]

    # 1. Project template install fills scope_path on installed tasks
    await ok(
        await async_client.post(
            f"{BASE}/templates",
            json={"code": "SCP-T", "name": "Scoped Proj", "work_unit_type_code": "internal", "owning_unit_id": str(team_a)},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/templates/SCP-T/versions",
            json={"structure": ONE_MILESTONE},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/templates/SCP-T/versions/1/publish",
            headers={"If-Match": '"1"'},
        )
    )
    proj = await create_project(async_client, name="Scoped Project", owning_unit_id=str(team_a))
    await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj['id']}/template-installs",
            json={"template_code": "SCP-T"},
        ),
        201,
    )
    installed_tasks = (
        await db_session.scalars(select(Task).where(Task.work_unit_id == uuid.UUID(proj["id"])))
    ).all()
    assert len(installed_tasks) == 1
    assert installed_tasks[0].scope_path == path_a

    # 2. Recurring rule fills scope_path on generated tasks
    tt_id = BUILTIN_TASK_TYPE_IDS["task"]
    task_tmpl = TaskTemplate(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="REC-SCP",
        task_type_id=tt_id,
        title_template="Weekly {date}",
        default_priority="p3",
    )
    db_session.add(task_tmpl)
    await db_session.flush()

    now = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
    rule = RecurringTaskRule(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        template_id=task_tmpl.id,
        owning_unit_id=team_b,
        subject_type="task.standalone",
        subject_id=uuid.uuid4(),
        rrule="FREQ=WEEKLY;BYDAY=MO",
        timezone="UTC",
        series_start=now,
        next_run_at=now,
        status="active",
        version=1,
    )
    db_session.add(rule)
    await db_session.commit()

    rec_task = await task_service.create_recurring_task(
        db_session, people, rule, occurrence=now, local_day=date(2026, 5, 4), now=now
    )
    assert rec_task is not None
    assert rec_task.scope_path == path_b

    # 3. Follow-up task inherits parent task's scope_path
    profile = await task_service.load_profile(db_session, tt_id)
    tt_obj = await db_session.get(TaskType, tt_id)
    follow_up = await task_service._schedule_follow_up(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        rec_task,
        tt_obj,
        profile,
        due_at=now + timedelta(days=2),
        assignee_user_id=None,
        people=people,
    )
    assert follow_up.owning_unit_id == team_b
    assert follow_up.scope_path == path_b

    # 4. Workflow stage task creation + workflow team transition both keep scope_path updated
    wf_def = WorkflowDefinition(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="WF-SCP",
        name="Scoped WF",
        subject_type="task.task",
        status="published",
    )
    db_session.add(wf_def)
    await db_session.flush()
    wf_ver = WorkflowVersion(id=uuid.uuid4(), definition_id=wf_def.id, version_no=1, status="published")
    db_session.add(wf_ver)
    await db_session.flush()
    wf_def.current_version_id = wf_ver.id

    stage1 = Stage(
        id=uuid.uuid4(),
        version_id=wf_ver.id,
        seq=1,
        code="start",
        name="Start",
        stage_type="start",
        status_category="open",
        owner_unit_selector={"unit_id": str(team_a)},
    )
    stage2 = Stage(
        id=uuid.uuid4(),
        version_id=wf_ver.id,
        seq=2,
        code="handoff",
        name="Eng Stage",
        stage_type="work",
        status_category="in_progress",
        owner_unit_selector={"unit_id": str(team_b)},
    )
    db_session.add_all([stage1, stage2])
    await db_session.flush()
    db_session.add(
        StageTaskTemplate(
            id=uuid.uuid4(),
            stage_id=stage1.id,
            task_template_code="REC-SCP",
            title="Stage 1 checklist",
            required=False,
        )
    )
    await db_session.commit()

    # Standalone task starts at team_a, workflow governs it and transitions it to stage2 (team_b)
    governed = await create_task(async_client, title="Workflow governed", owning_unit_id=str(team_a))
    g_row = await db_session.scalar(select(Task).where(Task.id == uuid.UUID(governed["id"])))
    assert g_row.scope_path == path_a

    await workflow_instances.start_governing_workflow(db_session, people, g_row, wf_def, TEST_USER_ID)
    stage_tasks = (
        await db_session.scalars(
            select(Task).where(Task.source == "workflow", Task.subject_id == g_row.id)
        )
    ).all()
    assert len(stage_tasks) == 1
    assert stage_tasks[0].owning_unit_id == team_a
    assert stage_tasks[0].scope_path == path_a

    await task_service.enter_task_stage(db_session, people, g_row, stage2, TEST_USER_ID)
    assert g_row.owning_unit_id == team_b
    assert g_row.scope_path == path_b


async def test_backfill_task_scope_path_script_and_w_s3_sql(tmp_path: Path):
    org_id = str(uuid.uuid4())
    org_b = str(uuid.uuid4())
    unit_a, unit_b, missing_unit = (str(uuid.uuid4()) for _ in range(3))
    path_a = f"/root/{unit_a}/"
    path_b = f"/root/{unit_b}/"

    db_file = tmp_path / "delivery_backfill.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url)
    Base.metadata.create_all(
        engine,
        tables=[TaskType.__table__, Task.__table__],
    )
    engine.dispose()

    tt_id = str(uuid.uuid4())
    t1, t2, t3, t4, t5, t_other_org = (str(uuid.uuid4()) for _ in range(6))
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO task_types (id, organization_id, code, name, category, requires_review) "
        "VALUES (?, ?, 'task', 'Task', 'general', 0)",
        (tt_id, org_id),
    )
    rows = [
        (t1, org_id, "TSK-1", unit_a, None),            # missing -> backfill
        (t2, org_id, "TSK-2", unit_b, ""),              # blank -> backfill
        (t3, org_id, "TSK-3", unit_a, path_a),          # already set -> skipped
        (t4, org_id, "TSK-4", None, None),              # personal -> skipped
        (t5, org_id, "TSK-5", missing_unit, None),      # unknown unit -> reported unresolved
        (t_other_org, org_b, "TSK-6", unit_a, None),    # other org -> untouched when scoped
    ]
    for tid, oid, code, uid, sp in rows:
        conn.execute(
            """INSERT INTO tasks (
                id, organization_id, code, source, title, owning_unit_id, scope_path,
                task_type_id, priority, status, review_round, logged_minutes, progress_pct,
                attributes, version, created_at, updated_at
            ) VALUES (?, ?, ?, 'manual', 'Title', ?, ?, ?, 'p3', 'open', 0, 0, 0, '{}', 1, '2026-01-01', '2026-01-01')""",
            (tid, oid, code, uid, sp, tt_id),
        )
    conn.commit()
    conn.close()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path != "/api/identity/v1/internal/org-units":
                self.send_response(404)
                self.end_headers()
                return
            requested = qs.get("unit_id", [])
            data = []
            if unit_a in requested:
                data.append({"id": unit_a, "code": "UA", "name": "Unit A", "status": "active", "path": path_a})
            if unit_b in requested:
                data.append({"id": unit_b, "code": "UB", "name": "Unit B", "status": "active", "path": path_b})
            raw = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    scripts_dir = Path(__file__).resolve().parents[4] / "scripts"
    script = scripts_dir / "backfill_task_scope_path.py"
    identity_url = f"http://127.0.0.1:{server.server_port}"

    try:
        # 1. Dry-run by default: reports 2 updates & 1 unresolved, writes nothing.
        dry_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--delivery-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--internal-token",
                "tok",
                "--organization-id",
                org_id,
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        dry = json.loads(dry_proc.stdout)
        assert dry["apply"] is False
        assert dry["totals"] == {"tasks_scanned": 3, "updates": 2, "unresolved": 1}
        conn = sqlite3.connect(db_file)
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t1,)).fetchone()[0] is None
        conn.close()

        # 2. --apply fills t1 & t2, leaves t5 untouched & unresolved.
        apply_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--delivery-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--internal-token",
                "tok",
                "--organization-id",
                org_id,
                "--apply",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        applied = json.loads(apply_proc.stdout)
        assert applied["apply"] is True
        assert applied["totals"]["updates"] == 2

        conn = sqlite3.connect(db_file)
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t1,)).fetchone()[0] == path_a
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t2,)).fetchone()[0] == path_b
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t4,)).fetchone()[0] is None
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t5,)).fetchone()[0] is None
        assert conn.execute("SELECT scope_path FROM tasks WHERE id = ?", (t_other_org,)).fetchone()[0] is None
        conn.close()

        # 3. Re-running dry-run for org_id finds 0 pending fillable updates.
        rerun_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--delivery-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--organization-id",
                org_id,
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        rerun = json.loads(rerun_proc.stdout)
        assert rerun["totals"]["updates"] == 0
    finally:
        server.shutdown()
        server.server_close()

    # Verify W-S3 read-only SQL file exists and contains only read-only SELECT statements.
    sql_text = (scripts_dir / "w_task_unit_counts.sql").read_text()
    assert "FROM fbos_delivery.tasks" in sql_text
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE)\b", sql_text, re.IGNORECASE)
