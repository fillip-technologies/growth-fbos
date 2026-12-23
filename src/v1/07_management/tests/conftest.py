import sys
import uuid
from decimal import Decimal
from pathlib import Path
from typing import AsyncGenerator, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import Header
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db
from dependencies import (
    get_absence_client,
    get_actor,
    get_communication_client,
    get_control_client,
    get_delivery_client,
    get_documents_client,
    get_effort_client,
    get_identity_client,
    get_ledger_actuals_client,
    get_revenue_activity_client,
)
from exceptions import AuthServiceUnavailableError
from main import app
import models  # noqa: F401 — registers every ORM class on Base.metadata
from services.control_client import ApprovalState
from services.identity_client import Actor, Employee
from services.source_clients import Absence, Effort, LedgerActual

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
CALENDAR_ID = uuid.UUID("0191f3a2-00ca-7000-8000-00000000ca1e")
BASE = "/api/management/v1"

NINE_TO_FIVE = [["09:00", "17:00"]]  # 480 working minutes


class FakeIdentity:
    """Stands in for identity's internal endpoints."""

    def __init__(self) -> None:
        self.names: dict[uuid.UUID, str] = {TEST_USER_ID: "Test Admin"}
        self.units: dict[uuid.UUID, str] = {}
        self.employees_by_id: dict[uuid.UUID, Employee] = {}
        self.holidays: list[dict] = []
        self.weekly_hours = {day: NINE_TO_FIVE for day in ("mon", "tue", "wed", "thu", "fri")}
        self.timezones: dict[uuid.UUID, str] = {TEST_ORG_ID: "Asia/Kolkata"}
        # Empty: fiscal years are not checked against the company's start unless a test sets one (DD-MM).
        self.fiscal_year_starts: dict[uuid.UUID, str] = {}
        self.has_calendar = True
        self.down = False
        self.people_down = False

    async def people_names(self, organization_id: uuid.UUID) -> dict[uuid.UUID, str]:
        if self.down or self.people_down:
            raise AuthServiceUnavailableError()
        return dict(self.names)

    async def organization_timezones(self) -> dict[uuid.UUID, str]:
        if self.down:
            raise AuthServiceUnavailableError()
        return dict(self.timezones)

    async def organization_fiscal_year_starts(self) -> dict[uuid.UUID, str]:
        if self.down:
            raise AuthServiceUnavailableError()
        return dict(self.fiscal_year_starts)

    async def unit_name(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> Optional[str]:
        return self.units.get(unit_id)

    async def employees(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID], *, limit: int = 100) -> list[Employee]:
        return [self.employees_by_id[u] for u in user_ids if u in self.employees_by_id]

    async def work_calendars(self, organization_id: uuid.UUID) -> dict:
        if self.down:
            raise AuthServiceUnavailableError()
        if not self.has_calendar:
            return {"company_calendar_id": None, "unit_calendars": {}, "calendars": []}
        return {
            "company_calendar_id": str(CALENDAR_ID),
            "unit_calendars": {},
            "calendars": [{
                "id": str(CALENDAR_ID), "timezone": "UTC", "weekly_hours": self.weekly_hours,
                "holidays": self.holidays, "working_days": [],
            }],
        }


class FakeControl:
    """Stands in for control's approval requests: `decide(id, status)` settles one."""

    def __init__(self) -> None:
        self.raised: list[dict] = []
        self.states: dict[uuid.UUID, str] = {}
        self.refuse_with: Optional[Exception] = None

    async def raise_request(self, actor: Actor, **request) -> ApprovalState:
        if self.refuse_with is not None:
            raise self.refuse_with
        request_id = uuid.uuid4()
        self.raised.append({"id": request_id, "actor": actor.user_id, **request})
        self.states[request_id] = "pending"
        return ApprovalState(id=request_id, status="pending")

    async def request_state(self, actor: Actor, request_id: uuid.UUID) -> Optional[ApprovalState]:
        status = self.states.get(request_id)
        return ApprovalState(id=request_id, status=status) if status else None

    def decide(self, request_id: uuid.UUID, status: str) -> None:
        self.states[request_id] = status


class FakeAbsences:
    def __init__(self) -> None:
        self.rows: Optional[list[Absence]] = None  # None: people doesn't serve absences yet

    async def absences(self, organization_id, from_date, to_date) -> Optional[list[Absence]]:
        return self.rows


class FakeEffort:
    def __init__(self) -> None:
        self.rows: Optional[list[Effort]] = None  # None: delivery doesn't serve effort yet

    async def effort(self, organization_id, from_date, to_date) -> Optional[list[Effort]]:
        return self.rows


class FakeDocuments:
    def __init__(self) -> None:
        self.stored: list[dict] = []
        self.fail_with: Optional[Exception] = None

    async def store_service_document(
        self,
        *,
        organization_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        file_name: str,
        content: bytes,
        title: str,
        subject_type: str,
        subject_id: uuid.UUID,
        category_code: str = "report",
        mime_type: str = "application/pdf",
        document_id: Optional[uuid.UUID] = None,
        change_note: Optional[str] = None,
    ) -> uuid.UUID:
        if self.fail_with is not None:
            raise self.fail_with
        doc_id = document_id or uuid.uuid4()
        self.stored.append(
            {
                "id": doc_id,
                "organization_id": organization_id,
                "owner_user_id": owner_user_id,
                "file_name": file_name,
                "content": content,
                "title": title,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "category_code": category_code,
                "mime_type": mime_type,
                "document_id": document_id,
                "change_note": change_note,
            }
        )
        return doc_id


class FakeCommunication:
    def __init__(self) -> None:
        self.notifications: list[dict] = []
        self.emails: list[dict] = []
        self.email_enabled: bool = True
        self.fail_notifications: Optional[Exception] = None
        self.fail_email: Optional[Exception] = None

    async def send_notification(
        self,
        *,
        organization_id: uuid.UUID,
        recipient_user_ids: list[uuid.UUID],
        event_type: str,
        title: str,
        body: Optional[str] = None,
        action_url: Optional[str] = None,
        subject_type: Optional[str] = None,
        subject_id: Optional[uuid.UUID] = None,
        source_event_id: Optional[uuid.UUID] = None,
        roles: Optional[dict[str, list[uuid.UUID]]] = None,
        data: Optional[dict] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> None:
        # Like the real client: nothing is sent when nobody is named, by id or by role.
        named = [*recipient_user_ids, *(u for users in (roles or {}).values() for u in users)]
        if not named:
            return
        if self.fail_notifications is not None:
            return
        self.notifications.append(
            {
                "organization_id": organization_id,
                # everyone named, as the default settings would reach them; `always` and `roles` show how
                "recipient_user_ids": list(dict.fromkeys(named)),
                "always": list(dict.fromkeys(recipient_user_ids)),
                "roles": {role: list(users) for role, users in (roles or {}).items()},
                "data": data or {},
                "actor_user_id": actor_user_id,
                "event_type": event_type,
                "title": title,
                "body": body,
                "action_url": action_url,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "source_event_id": source_event_id,
            }
        )

    async def email_sender(self, *, organization_id: uuid.UUID, user_id: uuid.UUID) -> dict:
        if self.fail_email is not None:
            raise self.fail_email
        return {
            "address": "meetings@acme.test" if self.email_enabled else None,
            "name": "Acme Meetings" if self.email_enabled else "",
            "enabled": self.email_enabled,
            "accounts": [],
            "default_account_id": None,
        }

    async def send_email(
        self,
        *,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        to: list[str],
        subject: str,
        text: str,
        attachments: list[dict[str, str]],
        source: str = "management.meeting_minutes",
    ) -> dict:
        if self.fail_email is not None:
            raise self.fail_email
        record = {
            "organization_id": organization_id,
            "user_id": user_id,
            "to": list(to),
            "subject": subject,
            "text": text,
            "attachments": list(attachments),
            "source": source,
        }
        self.emails.append(record)
        return {"message_id": "<mock@acme.test>", "recipients": len(to)}


class FakeDelivery:
    def __init__(self) -> None:
        self.upserts: list[dict] = []
        self.closed: list[dict] = []
        self.by_key: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
        self.fail_with: Optional[Exception] = None
        self.fail_keys: set[str] = set()

    async def upsert_linked_task(
        self,
        *,
        organization_id: uuid.UUID,
        link_key: str,
        title: str,
        subject_type: str,
        subject_id: uuid.UUID,
        assignee_user_id: Optional[uuid.UUID],
        due_at=None,
        description: Optional[str] = None,
        priority: str = "p3",
        created_by: Optional[uuid.UUID] = None,
        task_type_code: str = "task",
    ) -> Optional[uuid.UUID]:
        if self.fail_with is not None:
            raise self.fail_with
        if link_key in self.fail_keys:
            from exceptions import UpstreamServiceUnavailableError

            raise UpstreamServiceUnavailableError("delivery")
        key = (organization_id, link_key)
        task_id = self.by_key.get(key)
        if task_id is None:
            task_id = uuid.uuid4()
            self.by_key[key] = task_id
        self.upserts.append(
            {
                "task_id": task_id,
                "organization_id": organization_id,
                "link_key": link_key,
                "title": title,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "assignee_user_id": assignee_user_id,
                "due_at": due_at,
                "description": description,
                "priority": priority,
                "created_by": created_by,
                "task_type_code": task_type_code,
            }
        )
        return task_id

    async def close_linked_task(
        self,
        *,
        organization_id: uuid.UUID,
        link_key: str,
        outcome: str = "cancelled",
        actor_user_id: Optional[uuid.UUID] = None,
        note: Optional[str] = None,
    ) -> bool:
        if self.fail_with is not None:
            raise self.fail_with
        self.closed.append(
            {
                "organization_id": organization_id,
                "link_key": link_key,
                "outcome": outcome,
                "actor_user_id": actor_user_id,
                "note": note,
            }
        )
        return (organization_id, link_key) in self.by_key


class FakeBooks:
    """Stands in for Money's ledger actuals: rows added with `add`, read back for the asked scope and dates."""

    def __init__(self) -> None:
        self.rows: list[tuple[dict, LedgerActual]] = []
        self.down = False
        self.calls: list[dict] = []

    def add(self, account_id, month: str, amount, *, work_unit_id=None, org_unit_id=None, vertical_id=None,
            currency: str = "INR") -> None:
        scope = {"work_unit_id": work_unit_id, "org_unit_id": org_unit_id, "vertical_id": vertical_id}
        self.rows.append((scope, LedgerActual(str(account_id), month, Decimal(str(amount)), currency)))

    async def actuals(self, organization_id, from_date, to_date, *, work_unit_id=None, org_unit_id=None, vertical_id=None):
        asked = {"work_unit_id": work_unit_id, "org_unit_id": org_unit_id, "vertical_id": vertical_id}
        self.calls.append({"from": from_date, "to": to_date, **asked})
        if self.down:
            return None
        first, last = from_date.strftime("%Y-%m"), to_date.strftime("%Y-%m")
        return [
            row for scope, row in self.rows
            if first <= row.month <= last
            and all(value is None or scope[name] == value for name, value in asked.items())
        ]


class FakeRevenueActivities:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail_with: Optional[Exception] = None

    async def log_meeting_activity(
        self,
        *,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        meeting_id: uuid.UUID,
        occurred_at,
        summary: str,
        owner_user_id: uuid.UUID,
        outcome: Optional[str] = None,
    ) -> uuid.UUID:
        if self.fail_with is not None:
            raise self.fail_with
        activity_id = uuid.uuid4()
        self.calls.append(
            {
                "id": activity_id,
                "organization_id": organization_id,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "meeting_id": meeting_id,
                "occurred_at": occurred_at,
                "summary": summary,
                "owner_user_id": owner_user_id,
                "outcome": outcome,
            }
        )
        return activity_id


@pytest.fixture(autouse=True)
def _reset_timezone_cache():
    from services.local_time import clear_cache

    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def identity() -> FakeIdentity:
    return FakeIdentity()


@pytest.fixture
def control() -> FakeControl:
    return FakeControl()


@pytest.fixture
def absences() -> FakeAbsences:
    return FakeAbsences()


@pytest.fixture
def effort() -> FakeEffort:
    return FakeEffort()


@pytest.fixture
def documents() -> FakeDocuments:
    return FakeDocuments()


@pytest.fixture
def communication() -> FakeCommunication:
    return FakeCommunication()


@pytest.fixture
def delivery() -> FakeDelivery:
    return FakeDelivery()


@pytest.fixture
def revenue_activities() -> FakeRevenueActivities:
    return FakeRevenueActivities()


@pytest.fixture
def books() -> FakeBooks:
    return FakeBooks()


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


ADMIN = Actor(
    user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="client_admin", name="Test Admin", is_superuser=True
)
# Actors of the clients `client_as` hands out, by the X-Test-Actor header those clients send.
_ACTORS: dict[str, Actor] = {}


async def _override_get_actor(
    x_test_actor: Optional[str] = Header(None, alias="X-Test-Actor"),
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
) -> Actor:
    """Stands in for identity: a client admin (who may pick the organization), or the actor a test chose."""
    if x_test_actor is not None:
        return _ACTORS[x_test_actor]
    if x_organization_id is not None:
        return Actor(**{**ADMIN.__dict__, "organization_id": x_organization_id})
    return ADMIN


def _wire(
    db_session, identity, control, absences, effort, documents, communication, delivery, revenue_activities, books=None
) -> None:
    async def override_get_db():
        # As database.session.get_db does: a request that fails leaves nothing behind.
        try:
            yield db_session
        except Exception:
            await db_session.rollback()
            raise

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = _override_get_actor
    app.dependency_overrides[get_identity_client] = lambda: identity
    app.dependency_overrides[get_control_client] = lambda: control
    app.dependency_overrides[get_absence_client] = lambda: absences
    app.dependency_overrides[get_effort_client] = lambda: effort
    app.dependency_overrides[get_documents_client] = lambda: documents
    app.dependency_overrides[get_communication_client] = lambda: communication
    app.dependency_overrides[get_delivery_client] = lambda: delivery
    app.dependency_overrides[get_revenue_activity_client] = lambda: revenue_activities
    app.dependency_overrides[get_ledger_actuals_client] = lambda: books or FakeBooks()


@pytest_asyncio.fixture(scope="function")
async def async_client(
    db_session, identity, control, absences, effort, documents, communication, delivery, revenue_activities, books
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """A client admin (superuser) acting in TEST_ORG_ID, or the organization in X-Organization-Id."""
    _wire(db_session, identity, control, absences, effort, documents, communication, delivery, revenue_activities, books)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


ClientAs = Callable[..., httpx.AsyncClient]


@pytest_asyncio.fixture
async def client_as(
    db_session, identity, control, absences, effort, documents, communication, delivery, revenue_activities, books
) -> AsyncGenerator[ClientAs, None]:
    """`client_as(user_id, *codes, own_only=())`: a client whose requests run as that user, holding just those codes."""
    _wire(db_session, identity, control, absences, effort, documents, communication, delivery, revenue_activities, books)
    clients: list[httpx.AsyncClient] = []

    def as_user(user_id: uuid.UUID, *codes: str, own_only: tuple[str, ...] = ()) -> httpx.AsyncClient:
        key = uuid.uuid4().hex
        _ACTORS[key] = Actor(
            user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Someone",
            permissions=frozenset(codes), own_records_only=frozenset(own_only),
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-Test-Actor": key}
        )
        clients.append(client)
        return client

    yield as_user
    for client in clients:
        await client.aclose()
    _ACTORS.clear()
    app.dependency_overrides.clear()
