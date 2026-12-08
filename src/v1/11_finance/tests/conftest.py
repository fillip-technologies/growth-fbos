import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db
from dependencies import get_actor, get_control_client
from main import app
import models  # noqa: F401 — registers every ORM class on Base.metadata
import permissions
from services.identity_client import Actor

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bb0")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
BASE = "/api/finance/v1"

ClientAs = Callable[..., httpx.AsyncClient]


@pytest_asyncio.fixture(scope="function")
async def test_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


class FakeControl:
    """
    Stands in for control's approvals (C4.2). A raised request is open; a decision finishes it unless
    `steps_left` says more approvers come first. Who may decide mirrors the expense policy's pool: the
    holders of finance.expense.approve, a superuser (even their own: A1) and anyone in `approvers`.
    `down` makes control unreachable.
    """

    def __init__(self) -> None:
        self.raised: list[dict] = []
        self.decisions: list[dict] = []
        self.withdrawn: list[uuid.UUID] = []
        self.requests: dict[uuid.UUID, dict] = {}
        self.approvers: set[uuid.UUID] = set()
        self.steps_left = 0
        self.down = False

    def _check(self) -> None:
        from exceptions import ApprovalsUnavailableError

        if self.down:
            raise ApprovalsUnavailableError()

    async def raise_request(self, actor, *, subject_type, subject_id, subject_version, request_type, title, context,
                            requester_user_id=None):
        from services.control_client import ApprovalState

        self._check()
        request_id = uuid.uuid4()
        raised = {"id": request_id, "requester": requester_user_id or actor.user_id, "subject_id": subject_id,
                  "subject_version": subject_version, "title": title, "context": context, "status": "in_progress"}
        self.raised.append(raised)
        self.requests[request_id] = raised
        return ApprovalState(id=request_id, status="in_progress")

    async def decide(self, actor, request_id, *, decision, subject_version, comment=None):
        from exceptions import FinanceServiceError
        from services.control_client import ApprovalState, DecisionOutcome

        self._check()
        request = self.requests.get(request_id)
        if request is None:
            raise FinanceServiceError(404, "NOT_FOUND", "Approval request not found")
        if request["status"] != "in_progress":
            raise FinanceServiceError(409, "INVALID_STATE_TRANSITION", "The request is closed")
        if request["subject_version"] != subject_version:
            raise FinanceServiceError(409, "SUBJECT_CHANGED", "The expense changed")
        allowed = actor.is_superuser or actor.user_id in self.approvers or "finance.expense.approve" in actor.permissions
        if not allowed:
            raise FinanceServiceError(403, "NOT_ALLOWED_TO_DECIDE", "You are not an approver of this request.")
        self.decisions.append({"request_id": request_id, "actor": actor.user_id, "decision": decision, "comment": comment})
        if decision == "approve" and self.steps_left > 0:
            self.steps_left -= 1
            return DecisionOutcome(ApprovalState(request_id, "in_progress"), step_completed=True, request_completed=False)
        request["status"] = {"approve": "approved", "reject": "rejected"}[decision]
        return DecisionOutcome(ApprovalState(request_id, request["status"]), step_completed=True, request_completed=True)

    async def withdraw(self, actor, request_id, reason):
        from exceptions import FinanceServiceError
        from services.control_client import ApprovalState

        self._check()
        request = self.requests.get(request_id)
        if request is None:
            raise FinanceServiceError(404, "NOT_FOUND", "Approval request not found")
        if request["status"] == "in_progress":
            request["status"] = "cancelled"
            self.withdrawn.append(request_id)
        return ApprovalState(id=request_id, status=request["status"])


@pytest.fixture
def control() -> FakeControl:
    return FakeControl()


@pytest_asyncio.fixture(scope="function")
async def client_as(db_session: AsyncSession, control: FakeControl) -> AsyncGenerator[ClientAs, None]:
    """`client_as(*codes, user_id=..., org_id=...)`: requests run as that user with those permissions.
    There is one client: each call switches who every following request runs as."""
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_control_client] = lambda: control
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def as_user(
        *codes: str, user_id: uuid.UUID = TEST_USER_ID, org_id: uuid.UUID = TEST_ORG_ID, is_superuser: bool = False
    ) -> httpx.AsyncClient:
        acting["actor"] = Actor(
            user_id=user_id, organization_id=org_id, user_type="employee", name="Someone", permissions=frozenset(codes),
            is_superuser=is_superuser,
        )
        return client

    yield as_user
    await client.aclose()
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def admin(client_as: ClientAs) -> httpx.AsyncClient:
    """Someone holding every finance permission (not a superuser, so the self-approval rule applies)."""
    return client_as(*permissions.ALL)
