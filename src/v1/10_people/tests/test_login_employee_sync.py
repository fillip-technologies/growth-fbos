"""
Tests for ES-1 / ES-3 login-employee sync behavior in 10_people:
- Auto-create worker records once from active employee logins (idempotent)
- Handle taken employee codes (create worker without code + completion note)
- Missing date_of_joining falls back to invitation_accepted_at or created_at in org timezone
  with joining_date_needs_check=True
- Missing role preset still creates worker with fallback designation + completion note
- Manager linking from manager_user_id (including same-batch creation)
- GET /workers?needs_completion=true filter + multi-tenant org isolation + clearing flags on PATCH
- Code conflict during Identity sync marks WorkerIdentitySync failed with explanatory error (no service names)
- scripts/sync_employee_codes.py dry-run vs --apply CLI execution
"""
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlparse
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from database.base import Base
from models.identity_sync import WorkerIdentitySync
from models.worker import Worker
from models.worker_post import WorkerPost
from services import identity_sync, role_change_worker, worker_service
from services.identity_client import EmployeeRole, EmploymentOutcome, IdentityEmployee, IdentityEmployeePage
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


class _AutoCreateIdentity:
    def __init__(self, orgs: list[tuple[uuid.UUID, str]], employees: list[IdentityEmployee]):
        self._orgs = orgs
        self._employees = employees
        self.outcomes: list[EmploymentOutcome] = []

    async def active_organizations(self) -> list[tuple[uuid.UUID, str]]:
        return list(self._orgs)

    async def list_employees(
        self,
        organization_id: uuid.UUID,
        *,
        search=None,
        user_ids=None,
        limit: int = 50,
        offset: int = 0,
    ) -> IdentityEmployeePage:
        items = self._employees[offset : offset + limit]
        has_more = (offset + limit) < len(self._employees)
        return IdentityEmployeePage(data=items, has_more=has_more)

    async def is_active_employee(self, organization_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        return any(e.id == user_id for e in self._employees)

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {}

    async def declare_employment(self, organization_id: uuid.UUID, user_id: uuid.UUID, declaration: dict):
        if self.outcomes:
            return self.outcomes.pop(0)
        return EmploymentOutcome(
            status="synced",
            fields=list(declaration.keys()),
            roles_added=[],
            roles_removed=[],
            deactivated=False,
            problems=[],
        )


async def test_auto_create_once_with_code_no_role_and_manager_linking(db_session, monkeypatch):
    boss_uid = uuid.uuid4()
    rep_uid = uuid.uuid4()
    unit_a = uuid.uuid4()

    boss_emp = IdentityEmployee(
        id=boss_uid,
        name="Asha Rao",
        email="asha.auto@co.com",
        phone="+91 98000 00001",
        employee_code="EMP-01",
        date_of_joining=date(2026, 2, 1),
        roles=(EmployeeRole(code="manager", name="Manager"),),
    )
    rep_emp = IdentityEmployee(
        id=rep_uid,
        name="Bala",
        email="bala.auto@co.com",
        employee_code="EMP-02",
        manager_user_id=boss_uid,
        home_unit_id=unit_a,
        date_of_joining=date(2026, 3, 1),
        roles=(),
    )

    fake_id = _AutoCreateIdentity([(TEST_ORG_ID, "Asia/Kolkata")], [rep_emp, boss_emp])
    session_factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(role_change_worker, "AsyncSessionLocal", session_factory)

    first_count = await role_change_worker.create_missing_employees(fake_id)
    assert first_count == 2

    # Second pass is idempotent: active logins with existing workers are skipped.
    second_count = await role_change_worker.create_missing_employees(fake_id)
    assert second_count == 0

    workers = (
        await db_session.scalars(select(Worker).where(Worker.organization_id == TEST_ORG_ID))
    ).all()
    by_uid = {w.user_id: w for w in workers}
    assert boss_uid in by_uid and rep_uid in by_uid

    asha = by_uid[boss_uid]
    assert asha.worker_code == "EMP-01"
    assert asha.first_name == "Asha"
    assert asha.last_name == "Rao"
    assert asha.date_of_joining == date(2026, 2, 1)
    assert asha.needs_completion is True
    assert asha.joining_date_needs_check is False

    bala = by_uid[rep_uid]
    assert bala.worker_code == "EMP-02"
    assert bala.designation == "Employee"
    assert bala.unit_id == unit_a
    assert bala.manager_id == asha.id
    assert bala.needs_completion is True
    assert bala.joining_date_needs_check is False
    assert bala.completion_note and "role" in bala.completion_note.lower()

    for w in (asha, bala):
        post = await db_session.scalar(
            select(WorkerPost).where(WorkerPost.worker_id == w.id, WorkerPost.post_type == "primary")
        )
        sync_row = await db_session.scalar(
            select(WorkerIdentitySync).where(WorkerIdentitySync.worker_id == w.id)
        )
        assert post is not None
        assert sync_row is not None


async def test_auto_create_code_collision_and_fallback_joining_date_timezone(db_session):
    existing = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="DUP-10",
        first_name="Existing",
        last_name="",
        work_email="existing.dup@co.com",
        designation="Engineer",
        date_of_joining=date(2025, 1, 1),
        status="active",
    )
    db_session.add(existing)
    await db_session.flush()

    dup_uid = uuid.uuid4()
    created_only_uid = uuid.uuid4()
    employees = [
        IdentityEmployee(
            id=dup_uid,
            name="Chitra Das",
            email="chitra.dup@co.com",
            employee_code="dup-10",
            date_of_joining=None,
            # 20:00 UTC on May 1 == 01:30 IST on May 2
            invitation_accepted_at=datetime(2026, 5, 1, 20, 0, tzinfo=timezone.utc),
            created_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc),
            roles=(EmployeeRole(code="staff", name="Staff"),),
        ),
        IdentityEmployee(
            id=created_only_uid,
            name="Deepak Kumar",
            email="deepak.cr@co.com",
            employee_code="NEW-11",
            date_of_joining=None,
            invitation_accepted_at=None,
            # 19:30 UTC on Apr 10 == 01:00 IST on Apr 11
            created_at=datetime(2026, 4, 10, 19, 30, tzinfo=timezone.utc),
            roles=(EmployeeRole(code="staff", name="Staff"),),
        ),
    ]
    fake_id = _AutoCreateIdentity([(TEST_ORG_ID, "Asia/Kolkata")], employees)

    created = await worker_service.auto_create_workers_for_org(
        db_session, fake_id, TEST_ORG_ID, tz_name="Asia/Kolkata"
    )
    await db_session.commit()
    assert len(created) == 2

    by_uid = {w.user_id: w for w in created}
    chitra = by_uid[dup_uid]
    assert chitra.worker_code is None
    assert chitra.date_of_joining == date(2026, 5, 2)
    assert chitra.joining_date_needs_check is True
    assert chitra.needs_completion is True
    assert chitra.completion_note and "dup-10" in chitra.completion_note.lower()

    deepak = by_uid[created_only_uid]
    assert deepak.worker_code == "NEW-11"
    assert deepak.date_of_joining == date(2026, 4, 11)
    assert deepak.joining_date_needs_check is True
    assert deepak.needs_completion is True


async def test_needs_completion_filter_clear_flags_and_second_org_isolation(
    async_client: AsyncClient, db_session, monkeypatch
):
    triggered: list[int] = []
    monkeypatch.setattr("routes.workers.trigger_identity_sync", lambda: triggered.append(1))

    incomplete_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    other_org_worker_id = uuid.uuid4()

    db_session.add_all(
        [
            Worker(
                id=incomplete_id,
                organization_id=TEST_ORG_ID,
                user_id=uuid.uuid4(),
                first_name="Meera",
                last_name="",
                work_email="meera.comp@co.com",
                designation="Employee",
                date_of_joining=date(2026, 4, 1),
                joining_date_needs_check=True,
                needs_completion=True,
                completion_note="Joining date defaulted from login activation date",
                status="active",
            ),
            Worker(
                id=uuid.uuid4(),
                organization_id=TEST_ORG_ID,
                first_name="Kiran",
                last_name="",
                work_email="kiran.done@co.com",
                designation="Engineer",
                date_of_joining=date(2025, 1, 1),
                joining_date_needs_check=False,
                needs_completion=False,
                status="active",
            ),
            Worker(
                id=other_org_worker_id,
                organization_id=other_org_id,
                first_name="OtherCo",
                last_name="",
                work_email="other@other.com",
                designation="Employee",
                date_of_joining=date(2026, 4, 1),
                needs_completion=True,
                status="active",
            ),
        ]
    )
    await db_session.commit()

    res = await async_client.get("/v1/workers", params={"needs_completion": "true"})
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert [r["id"] for r in rows] == [str(incomplete_id)]
    assert rows[0]["needs_completion"] is True
    assert rows[0]["joining_date_needs_check"] is True
    assert rows[0]["identity_sync_status"] is not None

    # Second-company isolation: cannot fetch worker belonging to another company
    foreign = await async_client.get(f"/v1/workers/{other_org_worker_id}")
    assert foreign.status_code == 404

    patched = await async_client.patch(
        f"/v1/workers/{incomplete_id}",
        json={"date_of_joining": "2026-04-05", "needs_completion": False, "worker_code": "M-100"},
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["date_of_joining"] == "2026-04-05"
    assert body["joining_date_needs_check"] is False
    assert body["needs_completion"] is False
    assert body["completion_note"] is None
    assert body["identity_sync_status"] in ("pending", "waiting")
    assert len(triggered) >= 1

    remaining = await async_client.get("/v1/workers", params={"needs_completion": "true"})
    assert remaining.status_code == 200
    assert remaining.json()["data"] == []


async def test_worker_code_conflict_during_identity_sync_marks_failed(
    async_client: AsyncClient, db_session, identity
):
    uid = uuid.uuid4()
    w = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_id=uid,
        worker_code="OK-1",
        first_name="Rohan",
        last_name="",
        work_email="rohan.conflict@co.com",
        designation="Engineer",
        date_of_joining=date(2025, 2, 1),
        status="active",
    )
    db_session.add(w)
    db_session.add(
        WorkerIdentitySync(
            worker_id=w.id,
            organization_id=TEST_ORG_ID,
            status="synced",
            last_synced_at=datetime.now(timezone.utc),
        )
    )
    await db_session.commit()

    # Edit worker_code to collide in Identity
    res = await async_client.patch(f"/v1/workers/{w.id}", json={"worker_code": "TAKEN-99"})
    assert res.status_code == 200, res.text

    await db_session.refresh(w)
    fake_id = _AutoCreateIdentity(
        [(TEST_ORG_ID, "UTC")],
        [],
    )
    fake_id.outcomes.append(
        EmploymentOutcome(
            status="active",
            fields=[],
            roles_added=[],
            roles_removed=[],
            deactivated=False,
            problems=["employee_code: Another user already has the code 'TAKEN-99'"],
        )
    )

    await identity_sync.deliver_worker(db_session, fake_id, w, datetime.now(timezone.utc))
    await db_session.commit()

    sync_row = await db_session.scalar(select(WorkerIdentitySync).where(WorkerIdentitySync.worker_id == w.id))
    assert sync_row.status == "failed"
    assert sync_row.last_error and "TAKEN-99" in sync_row.last_error
    detail = await async_client.get(f"/v1/workers/{w.id}")
    assert detail.status_code == 200
    assert detail.json()["identity_sync_status"] == "failed"

    sync_res = await async_client.get(f"/v1/workers/{w.id}/identity-sync")
    assert sync_res.status_code == 200, sync_res.text
    status_obj = sync_res.json()
    assert status_obj["status"] == "failed"
    assert "TAKEN-99" in (status_obj.get("last_error") or "")
    note = (status_obj.get("note") or "").lower()
    err = (status_obj.get("last_error") or "").lower()
    assert "people" not in note and "identity" not in note
    assert "people" not in err and "identity" not in err


async def test_sync_employee_codes_script_dry_run_and_apply_cli(tmp_path: Path):
    org_id = str(uuid.uuid4())
    u1, u2, u3, u4, u5, u_unlinked = (str(uuid.uuid4()) for _ in range(6))
    w1, w2, w3, w4, w5, w_taken = (str(uuid.uuid4()) for _ in range(6))

    db_file = tmp_path / "people_sync_cli.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url)
    Base.metadata.create_all(engine, tables=[Worker.__table__])
    engine.dispose()

    now_str = "2026-01-01 00:00:00"
    conn = sqlite3.connect(db_file)
    rows = [
        # w1: People has code, empty phone; Identity has empty code, filled phone -> bidirectional fill
        (w1, org_id, "P-001", u1, "Asha", "Rao", "asha@co.com", None),
        # w2: People has empty code, matching phone; Identity has I-002 -> Identity -> People fill
        (w2, org_id, None, u2, "Bala", "Nair", "bala@co.com", "+91 90000 22222"),
        # w3: People has empty code + empty phone; Identity tries P-001 (collision) + phone -> conflict code, fill phone
        (w3, org_id, None, u3, "Chitra", "Das", "chitra@co.com", None),
        # w4: Both sides filled differently on code AND phone -> 2 conflicts
        (w4, org_id, "P-004", u4, "Deepak", "Sen", "deepak@co.com", "+91 11111 11111"),
        # w5: empty code vs case-insensitive collision 'taken-x' held by unlinked w_taken
        (w5, org_id, None, u5, "Esha", "Roy", "esha@co.com", None),
        (w_taken, org_id, "TAKEN-X", None, "Holder", "One", "holder@co.com", None),
    ]
    for wid, oid, wcode, uid, first, last, email, phone in rows:
        conn.execute(
            """INSERT INTO workers (
                id, organization_id, worker_code, user_id, first_name, last_name,
                work_email, phone, designation, employment_type, status, date_of_joining,
                joining_date_needs_check, needs_completion, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Employee', 'full_time', 'active', '2026-01-01', 0, 0, ?, ?)""",
            (wid, oid, wcode, uid, first, last, email, phone, now_str, now_str),
        )
    conn.commit()
    conn.close()

    store = {
        u1: {"user_id": u1, "id": u1, "status": "active", "name": "Asha Rao", "email": "asha@co.com",
             "phone": "+91 90000 11111", "employee_code": None, "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
        u2: {"user_id": u2, "id": u2, "status": "active", "name": "Bala Nair", "email": "bala@co.com",
             "phone": "+91 90000 22222", "employee_code": "I-002", "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
        u3: {"user_id": u3, "id": u3, "status": "active", "name": "Chitra Das", "email": "chitra@co.com",
             "phone": "+91 90000 33333", "employee_code": "P-001", "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
        u4: {"user_id": u4, "id": u4, "status": "active", "name": "Deepak Sen", "email": "deepak@co.com",
             "phone": "+91 22222 22222", "employee_code": "I-004", "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
        u5: {"user_id": u5, "id": u5, "status": "active", "name": "Esha Roy", "email": "esha@co.com",
             "phone": None, "employee_code": "taken-x", "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
        u_unlinked: {"user_id": u_unlinked, "id": u_unlinked, "status": "active", "name": "Unlinked Emp",
                     "email": "unlinked@co.com", "phone": None, "employee_code": "UNL-1",
                     "home_unit_id": None, "manager_user_id": None, "managed_roles": []},
    }
    put_calls: list[tuple[str, dict]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/identity/v1/internal/organizations":
                self._send(200, {"data": [{"id": org_id, "timezone": "Asia/Kolkata"}]})
            elif parsed.path == "/api/identity/v1/internal/people/users/employment":
                uids = qs.get("user_id", [])
                self._send(200, {"data": [store[u] for u in uids if u in store]})
            elif parsed.path == "/api/identity/v1/internal/people/employees":
                self._send(200, {"data": list(store.values()), "has_more": False})
            else:
                self._send(404, {"detail": "not found"})

        def do_PUT(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/identity/v1/internal/people/users/") and parsed.path.endswith("/employment"):
                uid = parsed.path.split("/")[-2]
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode() or "{}")
                put_calls.append((uid, body))
                for k in ("employee_code", "phone"):
                    if k in body:
                        store[uid][k] = body[k]
                self._send(
                    200,
                    {
                        "status": "active",
                        "applied": {"fields": list(body.keys()), "roles_added": [], "roles_removed": [], "deactivated": False},
                        "problems": [],
                    },
                )
            else:
                self._send(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = Path(__file__).resolve().parents[4] / "scripts" / "sync_employee_codes.py"
    identity_url = f"http://127.0.0.1:{server.server_port}"

    try:
        # 1. Default dry-run reports updates, conflicts, and unlinked logins with ZERO writes.
        dry_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--people-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--internal-token",
                "tok",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        dry = json.loads(dry_proc.stdout)
        assert dry["apply"] is False
        assert dry["totals"]["people_updates"] == 3  # w1 phone, w2 code, w3 phone
        assert dry["totals"]["identity_updates"] == 1  # u1 employee_code
        assert dry["totals"]["conflicts"] == 4  # w3 code, w4 code + phone, w5 taken-x
        assert dry["totals"]["unlinked_logins"] == 1
        assert put_calls == []

        conn = sqlite3.connect(db_file)
        assert conn.execute("SELECT phone FROM workers WHERE id = ?", (w1,)).fetchone()[0] is None
        assert conn.execute("SELECT worker_code FROM workers WHERE id = ?", (w2,)).fetchone()[0] is None
        conn.close()

        # 2. --apply writes People fills & declares Identity updates; leaves conflicts untouched.
        apply_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--people-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--internal-token",
                "tok",
                "--apply",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        applied = json.loads(apply_proc.stdout)
        assert applied["apply"] is True
        assert applied["totals"]["identity_problems"] == 0
        assert put_calls == [(u1, {"employee_code": "P-001"})]
        assert store[u1]["employee_code"] == "P-001"
        assert store[u4]["employee_code"] == "I-004"

        conn = sqlite3.connect(db_file)
        assert conn.execute("SELECT phone FROM workers WHERE id = ?", (w1,)).fetchone()[0] == "+91 90000 11111"
        assert conn.execute("SELECT worker_code FROM workers WHERE id = ?", (w2,)).fetchone()[0] == "I-002"
        assert conn.execute("SELECT worker_code, phone FROM workers WHERE id = ?", (w3,)).fetchone() == (
            None,
            "+91 90000 33333",
        )
        assert conn.execute("SELECT worker_code, phone FROM workers WHERE id = ?", (w4,)).fetchone() == (
            "P-004",
            "+91 11111 11111",
        )
        conn.close()

        # 3. Re-running dry-run after --apply shows 0 remaining fillable updates.
        rerun_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--people-db-url",
                db_url,
                "--identity-url",
                identity_url,
                "--internal-token",
                "tok",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        rerun = json.loads(rerun_proc.stdout)
        assert rerun["totals"]["people_updates"] == 0
        assert rerun["totals"]["identity_updates"] == 0
    finally:
        server.shutdown()
        server.server_close()


def _load_sync_script():
    import importlib.util

    path = Path(__file__).resolve().parents[4] / "scripts" / "sync_employee_codes.py"
    spec = importlib.util.spec_from_file_location("sync_employee_codes_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sync_employee_codes_prefer_resolves_different_codes():
    script = _load_sync_script()
    org = str(uuid.uuid4())
    u_a, u_b = str(uuid.uuid4()), str(uuid.uuid4())
    w_a, w_b, w_holder = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    def worker(wid, uid, code):
        return {"id": wid, "user_id": uid, "worker_code": code, "phone": None, "_id_raw": wid, "_org_raw": org}

    workers = [worker(w_a, u_a, "E-01"), worker(w_b, u_b, "E-02"), worker(w_holder, None, "HELD")]
    states = {
        u_a: {"employee_code": "LOGIN-01", "phone": None},
        # The login's code belongs to another employee record, so it can never be copied over.
        u_b: {"employee_code": "held", "phone": None},
    }

    neither = script._plan_org_sync(org, workers, states, [])
    assert neither["people_updates"] == [] and neither["identity_updates"] == []
    assert len(neither["conflicts"]) == 2

    people_wins = script._plan_org_sync(org, workers, states, [], prefer="people")
    assert people_wins["people_updates"] == []
    assert [(u["user_id"], u["declaration"]) for u in people_wins["identity_updates"]] == [
        (u_a, {"employee_code": "E-01"}),
        (u_b, {"employee_code": "E-02"}),
    ]
    assert people_wins["conflicts"] == []

    login_wins = script._plan_org_sync(org, workers, states, [], prefer="identity")
    assert login_wins["identity_updates"] == []
    assert [(u["worker_id"], u["fields"]) for u in login_wins["people_updates"]] == [(w_a, {"worker_code": "LOGIN-01"})]
    assert [(c["worker_id"], c["identity_value"]) for c in login_wins["conflicts"]] == [(w_b, "held")]
