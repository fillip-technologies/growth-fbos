import dataclasses
import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.fernet import Fernet
from fastapi import Header
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from config import settings
from database.base import Base
from database.session import get_db
from dependencies import get_actor, get_control_client, get_identity_client
from main import app
import models  # noqa: F401 — registers every ORM class on Base.metadata
from exceptions import AuthServiceUnavailableError
from services.identity_client import (
    ALL_PEOPLE_PERMISSIONS,
    Actor,
    AdoptedRoles,
    EmploymentOutcome,
    EmploymentState,
    IdentityEmployee,
    IdentityEmployeePage,
    RoleOption,
    UnitHead,
)

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
APPROVER_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-0000000a9910")
AS_APPROVER = {"X-Test-User-Id": str(APPROVER_USER_ID)}


class FakeIdentity:
    """Stands in for identity: `heads` maps a unit id to the user who heads it."""

    def __init__(self) -> None:
        self.heads: dict[uuid.UUID, uuid.UUID] = {}
        self.declarations: list[tuple[uuid.UUID, dict]] = []  # (user id, what People declared), in order
        self.down = False  # Identity cannot be reached
        self.problems: list[str] = []  # what Identity says it could not apply
        self.states: dict[uuid.UUID, EmploymentState] = {}  # what Identity holds, for the drift check
        self.employees: dict[uuid.UUID, IdentityEmployee] = {}  # active employee users, by user id (roles included)
        self.employee_calls = 0  # how often People asked for employees
        self.roles = [  # the organization's roles; "admin" is one People may not grant
            RoleOption("engineer_access", "Engineer Access", True), RoleOption("trainer_access", "Trainer Access", True),
            RoleOption("badge_access", "Badge Access", True), RoleOption("sales_manager", "Sales Manager", True),
            RoleOption("admin", "Admin", False),
        ]
        self.beyond: set[str] = set()  # roles the requester could not grant themselves
        self.adoptions: list[tuple[uuid.UUID, list[str], str]] = []  # (user id, role codes, post ref)
        self.held_by_hand: dict[uuid.UUID, list[tuple[str, Optional[uuid.UUID]]]] = {}  # user id -> (role code, scope unit)
        # Linking a record to a login asks Identity whether the user is an active employee. Most tests link
        # made-up ids; a test that checks the refusal turns this off.
        self.any_login_is_an_employee = True
        self.timezones: dict[uuid.UUID, str] = {}  # organization id -> IANA zone; none known: the default

    async def list_employees(self, organization_id, *, search=None, user_ids=None, limit=50, offset=0):
        self.employee_calls += 1
        if self.down:
            raise AuthServiceUnavailableError()
        rows = [e for uid, e in self.employees.items() if not user_ids or uid in user_ids]
        return IdentityEmployeePage(data=rows[offset : offset + limit], has_more=len(rows) > offset + limit)

    async def is_active_employee(self, organization_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        return self.any_login_is_an_employee or user_id in self.employees

    async def declare_employment(self, organization_id: uuid.UUID, user_id: uuid.UUID, declaration: dict) -> EmploymentOutcome:
        if self.down:
            raise AuthServiceUnavailableError()
        self.declarations.append((user_id, declaration))
        return EmploymentOutcome(
            status="deactivated" if declaration.get("deactivate") else "active", fields=[], roles_added=[], roles_removed=[],
            deactivated=bool(declaration.get("deactivate")), problems=list(self.problems),
        )

    async def employment_states(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> list[EmploymentState]:
        if self.down:
            raise AuthServiceUnavailableError()
        return [self.states[u] for u in user_ids if u in self.states]

    async def list_roles(self, organization_id: uuid.UUID) -> list[RoleOption]:
        if self.down:
            raise AuthServiceUnavailableError()
        return self.roles

    async def adopt_roles(self, organization_id, user_id, role_codes, source_ref) -> AdoptedRoles:
        self.adoptions.append((user_id, role_codes, source_ref))
        held = [(code, scope) for code, scope in self.held_by_hand.get(user_id, []) if code.lower() in {c.lower() for c in role_codes}]
        found = {code.lower() for code, _ in held}
        # Adopted roles are People's now, so Identity no longer lists them among the roles held by hand.
        self.held_by_hand[user_id] = [h for h in self.held_by_hand.get(user_id, []) if h not in held]
        if user_id in self.employees:
            employee = self.employees[user_id]
            self.employees[user_id] = dataclasses.replace(employee, roles=tuple(r for r in employee.roles if r.code.lower() not in found))
        return AdoptedRoles(adopted=held, missing=[c for c in role_codes if c.lower() not in found])

    async def roles_beyond_requester(self, organization_id, requester_user_id, role_codes, scope_unit_id) -> list[str]:
        return [code for code in role_codes if code in self.beyond]

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[UnitHead]:
        return [UnitHead(unit_id=unit_id, name="Unit", head_user_id=self.heads.get(unit_id))]

    async def organization_timezones(self) -> dict[uuid.UUID, str]:
        return dict(self.timezones)


@pytest.fixture
def identity() -> FakeIdentity:
    return FakeIdentity()


class FakeControl:
    """
    Stands in for control's approvals (C4.3). A raised request is open; a decision finishes it unless
    `steps_left` says more approvers come first. Who may decide mirrors control's last resort: the
    holders of people.leave.approve (or a superuser), plus anyone named in `approvers`; nobody in the
    request's no-approve list. `down` makes control unreachable.
    """

    def __init__(self) -> None:
        self.raised: list[dict] = []
        self.decisions: list[dict] = []
        self.requests: dict[uuid.UUID, dict] = {}
        self.approvers: set[uuid.UUID] = set()
        self.steps_left = 0
        self.down = False

    async def raise_request(self, actor, *, subject_type, subject_id, subject_version, request_type, title, context):
        from exceptions import ApprovalsUnavailableError
        from services.control_client import ApprovalState

        if self.down:
            raise ApprovalsUnavailableError()
        request_id = uuid.uuid4()
        raised = {"id": request_id, "requester": actor.user_id, "subject_type": subject_type, "subject_id": subject_id,
                  "subject_version": subject_version, "request_type": request_type, "title": title, "context": context}
        self.raised.append(raised)
        self.requests[request_id] = raised
        return ApprovalState(id=request_id, status="in_progress")

    async def decide(self, actor, request_id, *, decision, subject_version, comment=None):
        from exceptions import ApprovalsUnavailableError, PeopleServiceError
        from services.control_client import ApprovalState, DecisionOutcome

        if self.down:
            raise ApprovalsUnavailableError()
        request = self.requests.get(request_id)
        if request is None:
            raise PeopleServiceError(404, "NOT_FOUND", "Approval request not found")
        if str(actor.user_id) in request["context"].get("no_approve_user_ids", []):
            raise PeopleServiceError(403, "SELF_APPROVAL_NOT_ALLOWED", "Someone else must decide this.")
        allowed = actor.is_superuser or actor.user_id in self.approvers or any(
            code in actor.permissions for code in ("people.leave.approve", "finance.expense.approve")
        )
        if not allowed:
            raise PeopleServiceError(403, "NOT_ALLOWED_TO_DECIDE", "You are not an approver of this request.")
        self.decisions.append({"request_id": request_id, "actor": actor.user_id, "decision": decision, "comment": comment})
        if decision == "approve" and self.steps_left > 0:
            self.steps_left -= 1
            return DecisionOutcome(ApprovalState(request_id, "in_progress"), step_completed=True, request_completed=False)
        status = {"approve": "approved", "reject": "rejected", "request_revision": "revision_required"}[decision]
        return DecisionOutcome(ApprovalState(request_id, status), step_completed=True, request_completed=True)


@pytest.fixture
def control() -> FakeControl:
    return FakeControl()


@pytest.fixture(autouse=True)
def fresh_time_zones():
    from services.local_time import clear_cache

    clear_cache()
    yield
    clear_cache()


@pytest.fixture(autouse=True)
def field_encryption_key(monkeypatch):
    monkeypatch.setattr(settings, "field_encryption_key", Fernet.generate_key().decode())


@pytest_asyncio.fixture(scope="function")
async def test_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture(scope="function")
async def async_client(
    db_session: AsyncSession, identity: FakeIdentity, control: FakeControl
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override_get_db():
        yield db_session

    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
        x_test_user_id: Optional[uuid.UUID] = Header(None, alias="X-Test-User-Id"),
    ) -> Actor:
        # X-Test-User-Id: act as a second person (an approver who is not the one who submitted).
        return Actor(
            user_id=x_test_user_id or TEST_USER_ID,
            organization_id=x_organization_id or TEST_ORG_ID,
            user_type="client_admin",
            name="Test Admin",
            is_superuser=True,
            permissions=ALL_PEOPLE_PERMISSIONS,
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_identity_client] = lambda: identity
    app.dependency_overrides[get_control_client] = lambda: control

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    app.dependency_overrides.clear()
