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
from dependencies import get_actor, get_control_client, get_identity_client, get_management_client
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
    IdentityOrgUnit,
    ProvisionedUser,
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
        self.units_by_code: dict[str, IdentityOrgUnit] = {}
        self.units: dict[uuid.UUID, IdentityOrgUnit] = {}
        self.taken_emails: set[str] = set()
        self.provisioned_users: list[dict] = []
        self.provision_limit: Optional[int] = None  # logins Identity will still make (the user quota)
        self.calendars: dict[uuid.UUID, dict] = {}

    async def work_calendars(self, organization_id: uuid.UUID) -> dict:
        if self.down:
            raise AuthServiceUnavailableError()
        return self.calendars.get(organization_id, {})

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

    def add_unit(
        self,
        code: str,
        name: str,
        status: str = "active",
        unit_id: Optional[uuid.UUID] = None,
        parent_id: Optional[uuid.UUID] = None,
    ) -> uuid.UUID:
        uid = unit_id or uuid.uuid4()
        parent_path = self.units[parent_id].path if parent_id and parent_id in self.units else "/"
        path = f"{parent_path}{uid}/"
        unit = IdentityOrgUnit(id=uid, code=code, name=name, status=status, path=path)
        self.units_by_code[code.lower()] = unit
        self.units[uid] = unit
        return unit.id

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, IdentityOrgUnit]:
        if self.down:
            return {}
        return {uid: self.units[uid] for uid in unit_ids if uid in self.units}

    async def org_units_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, IdentityOrgUnit]:
        if self.down:
            raise AuthServiceUnavailableError()
        wanted = {c.strip().lower() for c in codes}
        return {k: v for k, v in self.units_by_code.items() if k in wanted}

    def _unused_login(self, organization_id: Optional[uuid.UUID], email: str) -> Optional[dict]:
        """A login provisioned for this organization that nothing has used yet (as Identity reports it)."""
        return next(
            (
                u for u in self.provisioned_users
                if u["organization_id"] == organization_id and u["email"] == email and not u["used"]
            ),
            None,
        )

    async def emails_taken(self, emails: list[str], organization_id: Optional[uuid.UUID] = None) -> set[str]:
        if self.down:
            raise AuthServiceUnavailableError()
        wanted = {e.strip().lower() for e in emails}
        existing = {e.email.lower() for e in self.employees.values()} | {e.lower() for e in self.taken_emails}
        return {e for e in wanted & existing if self._unused_login(organization_id, e) is None}

    async def provision_user_without_invite(
        self,
        organization_id: uuid.UUID,
        *,
        name: str,
        email: str,
        phone: Optional[str] = None,
        employee_code: Optional[str] = None,
        home_unit_id: Optional[uuid.UUID] = None,
        manager_user_id: Optional[uuid.UUID] = None,
    ) -> ProvisionedUser:
        if self.down:
            raise AuthServiceUnavailableError()
        if self.provision_limit is not None and len(self.provisioned_users) >= self.provision_limit:
            from exceptions import PeopleServiceError

            raise PeopleServiceError(409, "USER_QUOTA_EXCEEDED", "The organization has no logins left")
        low = email.strip().lower()
        unused = self._unused_login(organization_id, low)
        if unused is not None:
            return ProvisionedUser(user_id=unused["user_id"], email=low, status="invited")
        if low in {e.email.lower() for e in self.employees.values()} | {e.lower() for e in self.taken_emails}:
            from exceptions import PeopleServiceError

            raise PeopleServiceError(409, "EMAIL_ALREADY_EXISTS", "A user with this email already exists")
        self.taken_emails.add(low)
        uid = uuid.uuid4()
        self.provisioned_users.append(
            {
                "user_id": uid,
                "organization_id": organization_id,
                "name": name,
                "email": low,
                "phone": phone,
                "employee_code": employee_code,
                "home_unit_id": home_unit_id,
                "manager_user_id": manager_user_id,
                "invited": False,
                "used": False,
            }
        )
        return ProvisionedUser(user_id=uid, email=low, status="invited")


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
        self.escalations: list[uuid.UUID] = []
        self.delegations: dict[uuid.UUID, object] = {}  # id -> services.control_client.Delegation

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
        if request_type == "role_change":
            raised["steps"] = self._role_change_steps(context)
            raised["active"], raised["approved_by"] = 0, set()
        return ApprovalState(id=request_id, status="in_progress")

    # --- Role changes: control's default policy (an open Approval step, then each named slot) ---------

    @staticmethod
    def _role_change_steps(context) -> list[dict]:
        from services.role_change_approvals import ALL_SLOT_KEYS

        barred = set(context.get("no_approve_user_ids", []))
        steps = [{"named": set(), "pool": True}]
        for key in ALL_SLOT_KEYS:
            named = context.get(key) or []
            if named:  # control skips a slot People left empty
                allowed = {uuid.UUID(u) for u in named if u not in barred}
                steps.append({"named": allowed, "pool": not allowed})
        return steps

    def _stands_in_for(self, step, user_id):
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        return next(
            (d.from_user_id for d in self.delegations.values()
             if d.to_user_id == user_id and d.from_user_id in step["named"] and d.valid_from <= now < d.valid_to
             and (not d.request_types or "role_change" in d.request_types)),
            None,
        )

    def _decide_role_change(self, request, actor, decision):
        from exceptions import PeopleServiceError
        from services.control_client import ApprovalState, DecisionOutcome

        if request.get("status") in ("approved", "rejected"):
            raise PeopleServiceError(409, "INVALID_STATE_TRANSITION", "The request is finished")
        if actor.user_id in request["approved_by"]:
            raise PeopleServiceError(403, "NOT_ALLOWED_TO_DECIDE", "You approved an earlier step.")
        step = request["steps"][request["active"]]
        acted_for = None
        if actor.user_id not in step["named"]:
            acted_for = self._stands_in_for(step, actor.user_id)
            in_pool = step["pool"] and "people.role_change.approve" in actor.permissions
            if acted_for is None and not in_pool:
                raise PeopleServiceError(403, "NOT_AN_APPROVER", "You are not an approver of this step.")
        if decision == "reject":
            request["status"] = "rejected"
            return DecisionOutcome(ApprovalState(request["id"], "rejected"), True, True, acted_for)
        request["approved_by"].add(actor.user_id)
        request["active"] += 1
        if request["active"] < len(request["steps"]):
            return DecisionOutcome(ApprovalState(request["id"], "in_progress"), True, False, acted_for)
        request["status"] = "approved"
        return DecisionOutcome(ApprovalState(request["id"], "approved"), True, True, acted_for)

    async def withdraw(self, organization_id, request_id, reason):
        from exceptions import ApprovalsUnavailableError
        from services.control_client import ApprovalState

        if self.down:
            raise ApprovalsUnavailableError()
        request = self.requests[request_id]
        request["status"] = request.get("status") or "cancelled"
        return ApprovalState(request_id, request["status"])

    async def escalate(self, organization_id, request_id):
        from exceptions import ApprovalsUnavailableError
        from services.control_client import ApprovalState

        if self.down:
            raise ApprovalsUnavailableError()
        request = self.requests[request_id]
        if request.get("status") is None:
            request["steps"][request["active"]]["pool"] = True
        self.escalations.append(request_id)
        return ApprovalState(request_id, request.get("status") or "in_progress")

    async def list_delegations(self, organization_id, from_user_id, request_type=None):
        rows = [d for d in self.delegations.values() if d.from_user_id == from_user_id]
        return sorted(rows, key=lambda d: d.valid_from, reverse=True)

    async def create_delegation(self, organization_id, from_user_id, *, to_user_id, request_types, valid_from, valid_to, reason):
        from exceptions import ApprovalsUnavailableError, PeopleServiceError
        from services.control_client import Delegation

        if self.down:
            raise ApprovalsUnavailableError()
        if any(d.from_user_id == from_user_id and d.valid_from < valid_to and d.valid_to > valid_from for d in self.delegations.values()):
            raise PeopleServiceError(409, "DELEGATION_OVERLAP", "Two delegations for the same user overlap in time.")
        delegation = Delegation(uuid.uuid4(), from_user_id, to_user_id, list(request_types), valid_from, valid_to, reason)
        self.delegations[delegation.id] = delegation
        return delegation

    async def end_delegation(self, organization_id, from_user_id, delegation_id):
        from exceptions import PeopleServiceError

        delegation = self.delegations.get(delegation_id)
        if delegation is None or delegation.from_user_id != from_user_id:
            raise PeopleServiceError(404, "NOT_FOUND", "Delegation not found")
        del self.delegations[delegation_id]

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
        if request["request_type"] == "role_change":
            outcome = self._decide_role_change(request, actor, decision)
            self.decisions.append({"request_id": request_id, "actor": actor.user_id, "decision": decision, "comment": comment})
            return outcome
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


class FakeManagement:
    """Stands in for Management's person KPI targets (AP2) and skills catalog. `down` makes it unable to answer."""

    def __init__(self) -> None:
        self.targets: list = []  # services.management_client.PersonTarget
        self.skills: set[str] = set()
        self.down = False
        self.calls: list[tuple] = []

    async def person_targets(self, organization_id, date_from, date_to):
        self.calls.append((organization_id, date_from, date_to))
        if self.down:
            return None
        by_person: dict = {}
        for target in self.targets:
            by_person.setdefault(target.user_id, []).append(target)
        return by_person

    async def skill_codes(self, organization_id):
        from exceptions import ManagementUnavailableError

        if self.down:
            raise ManagementUnavailableError()
        return set(self.skills)


@pytest.fixture
def management() -> FakeManagement:
    return FakeManagement()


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
    db_session: AsyncSession, identity: FakeIdentity, control: FakeControl, management: FakeManagement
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
    app.dependency_overrides[get_management_client] = lambda: management

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    app.dependency_overrides.clear()
