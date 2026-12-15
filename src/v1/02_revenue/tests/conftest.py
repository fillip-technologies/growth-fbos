import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi import Header

from database.session import get_db_session
from dependencies import get_actor, get_control_client, get_delivery_client, get_documents_client, get_identity_client
from exceptions import DeleteIncompleteError
from finance.tax.registrations import gstin_check_character
from main import app
from models import Base
from models.tax_registration import OrgTaxRegistration
from schemas.deletion import ImpactRow, InternalSubjectImpact
from services.delivery_client import CallTasks, Completion, TaskRef
from services.documents_client import SubjectRef
from services.identity_client import Actor, Person
from services.subject_cleanup_client import CleanupImpact

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
APPROVER_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-0000000a9900")
AS_APPROVER = {"X-Test-User-Id": str(APPROVER_USER_ID)}


def valid_gstin(state_code: str, pan: str = "AABCF9876L") -> str:
    """A GSTIN with a correct check character, for a state."""
    first_fourteen = f"{state_code}{pan}1Z"
    return first_fourteen + gstin_check_character(first_fourteen)


# The test organization is registered for GST in Karnataka (state code 29).
TEST_SUPPLIER_GSTIN = valid_gstin("29")


class FakeDocuments:
    """Stands in for the documents service: holds documents tests put there."""

    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}
        self.copied: list[tuple[SubjectRef, SubjectRef, Optional[str]]] = []
        self.excluded: list[list[uuid.UUID]] = []

    def add_linked(self, subject_type: str, subject_id: str) -> str:
        document_id = str(uuid.uuid4())
        self.documents[document_id] = {
            "id": document_id,
            "links": [{"subject": {"type": subject_type, "id": subject_id}, "link_role": "signed_copy"}],
        }
        return document_id

    async def copy_links(
        self, authorization, organization_id, source, target, target_label=None, exclude_document_ids=(),
    ) -> int:
        self.copied.append((source, target, target_label))
        self.excluded.append(list(exclude_document_ids))
        copied = 0
        for doc in self.documents.values():
            links = doc["links"]
            if uuid.UUID(doc["id"]) in set(exclude_document_ids):
                continue
            if any(link["subject"] == source.as_json() for link in links) and not any(
                link["subject"] == target.as_json() for link in links
            ):
                links.append({"subject": target.as_json()})
                copied += 1
        return copied

    async def find_document(self, authorization, organization_id, document_id):
        return self.documents.get(str(document_id))

    # Files revenue generates (proposal and quotation PDFs): kept with their bytes per version.
    async def store_file(
        self, authorization, organization_id, subject, file_name, content, title,
        mime_type="application/pdf", category_code="quotation", document_id=None, change_note=None,
    ) -> dict:
        doc = self.documents.get(str(document_id)) if document_id else None
        if doc is None:
            doc = {"id": str(uuid.uuid4()), "title": title, "links": [{"subject": subject.as_json()}], "versions": {}}
            self.documents[doc["id"]] = doc
        version_no = len(doc["versions"]) + 1
        doc["versions"][version_no] = content
        doc["current_version"] = {
            "version_no": version_no, "file_name": file_name, "mime_type": mime_type, "size_bytes": len(content),
        }
        return doc

    async def list_for_subject(self, authorization, organization_id, subject) -> list[dict]:
        return [
            doc for doc in self.documents.values()
            if doc.get("current_version") and any(link["subject"] == subject.as_json() for link in doc["links"])
        ]

    async def download(self, authorization, organization_id, document_id, version_no, timeout) -> bytes:
        return self.documents[str(document_id)]["versions"][version_no]


@pytest.fixture
def fake_documents() -> FakeDocuments:
    return FakeDocuments()


class FakeDelivery:
    """
    Stands in for delivery's /internal/tasks: records what it was asked and answers with a
    task (done when finished), plus the follow-up when one was asked for. `refusal` makes it
    raise that error instead, as delivery refusing (or being down) would.
    """

    def __init__(self) -> None:
        self.recorded: list[dict] = []
        self.completed: list[dict] = []
        self.refusal: Optional[Exception] = None
        # contract id -> the projects made from it (ad spend billed on the contract, B4)
        self.contract_projects: dict[uuid.UUID, list[uuid.UUID]] = {}

    async def contract_project_ids(self, organization_id, contract_id) -> list[uuid.UUID]:
        if self.refusal is not None:
            raise self.refusal
        return list(self.contract_projects.get(uuid.UUID(str(contract_id)), []))

    def _answer(self, title: str, completion: Optional[Completion], task_id: Optional[uuid.UUID] = None) -> CallTasks:
        if self.refusal is not None:
            raise self.refusal
        task = TaskRef(id=task_id or uuid.uuid4(), code="TSK-1", title=title, status="done" if completion else "assigned")
        follow_up = None
        if completion and completion.follow_up_at:
            follow_up = TaskRef(id=uuid.uuid4(), code="TSK-2", title=completion.follow_up_title or "Follow up", status="assigned")
        return CallTasks(task=task, follow_up_task=follow_up)

    async def record_task(self, authorization, organization_id, subject, title, completion=None, due_at=None, task_type_code="call"):
        self.recorded.append({"subject": subject, "title": title, "completion": completion, "due_at": due_at, "task_type_code": task_type_code})
        return self._answer(title, completion)

    async def complete_task(self, authorization, organization_id, task_id, subject, completion):
        self.completed.append({"task_id": task_id, "subject": subject, "completion": completion})
        return self._answer("Planned call", completion, task_id)

    async def end_contract_work(self, organization_id, contract_id, end_date) -> None:
        """A retainer ended (B7): recorded; `refusal` makes it fail as Delivery being down would."""
        if self.refusal is not None:
            raise self.refusal
        if not hasattr(self, "work_ends"):
            self.work_ends = []
        self.work_ends.append({"contract_id": contract_id, "end_date": end_date})

    async def sync_subject_recurring_rules(
        self,
        organization_id,
        *,
        subject_type,
        subject_id,
        target_status,
        actor_user_id=None,
        owner_user_id=None,
        owning_unit_id=None,
        items=None,
        starts_at=None,
        ends_at=None,
    ) -> list[str]:
        if not hasattr(self, "recurring_syncs"):
            self.recurring_syncs = []
        self.recurring_syncs.append(
            {
                "organization_id": organization_id,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "target_status": target_status,
                "items": list(items or []),
            }
        )
        if target_status == "ended":
            return []
        return [
            str(uuid.uuid5(uuid.NAMESPACE_OID, f"{subject_id}:{item['code']}"))
            for item in (items or [])
        ]


@pytest.fixture
def fake_delivery() -> FakeDelivery:
    return FakeDelivery()


class FakeIdentity:
    """
    Stands in for identity's people lookup: who may take leads. By default anyone asked about
    may; a test that needs a refusal names the only people who may (`allowed`).
    """

    def __init__(self) -> None:
        self.allowed: Optional[dict[uuid.UUID, str]] = None
        self.asked: list[tuple[str, Optional[uuid.UUID]]] = []
        # Who the lead import finds by email (lower-cased email → person); nobody unless a test names them.
        self.people_with_email: dict[str, Person] = {}
        self.emails_asked: list[list[str]] = []

    async def people_by_email(self, organization_id, emails, permission=None) -> dict[str, Person]:
        self.emails_asked.append(list(emails))
        return {email: person for email, person in self.people_with_email.items() if email in {e.lower() for e in emails}}

    async def people(self, organization_id, permission, user_id=None) -> list[Person]:
        self.asked.append((permission, user_id))
        if self.allowed is None:
            return [Person(id=user_id, name="Someone")] if user_id else [Person(id=TEST_USER_ID, name="Test Admin")]
        return [Person(id=pid, name=name) for pid, name in self.allowed.items() if user_id in (None, pid)]


@pytest.fixture
def fake_identity() -> FakeIdentity:
    return FakeIdentity()


class FakeControl:
    """
    Stands in for control's approvals (C4.4). Every raised request is open; a decision finishes it
    unless `steps_left` says more approvers come first. A test sets `refuse` to have control answer
    with an error (e.g. NOT_ALLOWED_TO_DECIDE), or `down` to have it unreachable.
    """

    def __init__(self) -> None:
        self.raised: list[dict] = []
        self.decisions: list[dict] = []
        self.known: set[uuid.UUID] = set()
        self.steps_left = 0
        self.refuse: Optional[Exception] = None
        self.down = False

    async def raise_request(self, actor, *, subject_type, subject_id, subject_version, request_type, title, context):
        from exceptions import ApprovalsUnavailableError
        from services.control_client import ApprovalState

        if self.down:
            raise ApprovalsUnavailableError()
        request_id = uuid.uuid4()
        self.known.add(request_id)
        self.raised.append({
            "id": request_id, "requester": actor.user_id, "subject_type": subject_type,
            "subject_id": subject_id, "subject_version": subject_version,
            "request_type": request_type, "title": title, "context": context,
        })
        return ApprovalState(id=request_id, status="in_progress")

    async def decide(self, actor, request_id, *, decision, subject_version, comment=None):
        from exceptions import ApprovalsUnavailableError, RevenueServiceError
        from services.control_client import ApprovalState, DecisionOutcome

        if self.down:
            raise ApprovalsUnavailableError()
        if request_id not in self.known:
            raise RevenueServiceError(404, "NOT_FOUND", "Approval request not found")
        if self.refuse is not None:
            raise self.refuse
        self.decisions.append({"request_id": request_id, "actor": actor.user_id, "decision": decision,
                               "subject_version": subject_version, "comment": comment})
        if decision == "approve" and self.steps_left > 0:
            self.steps_left -= 1
            return DecisionOutcome(ApprovalState(request_id, "in_progress"), step_completed=True, request_completed=False)
        status = {"approve": "approved", "reject": "rejected", "request_revision": "revision_required"}[decision]
        return DecisionOutcome(ApprovalState(request_id, status), step_completed=True, request_completed=True)


@pytest.fixture
def fake_control() -> FakeControl:
    return FakeControl()


class FakeSubjectCleanupClient:
    """Stands in for SubjectCleanupClient in revenue tests: records calls and can simulate failures."""

    def __init__(self) -> None:
        self.impact_calls: list[tuple[uuid.UUID, str, uuid.UUID, Optional[tuple[str, ...]]]] = []
        self.delete_calls: list[tuple[uuid.UUID, str, uuid.UUID, Optional[tuple[str, ...]]]] = []
        self.impacts: dict[tuple[str, str, uuid.UUID], InternalSubjectImpact] = {}
        self.unavailable_services: set[str] = set()
        self.fail_on_delete: bool = False
        self.fail_on_delete_services: set[str] = set()

    def add_impact(
        self,
        service: str,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        deletes: Optional[list[ImpactRow]] = None,
        unlinks: Optional[list[ImpactRow]] = None,
    ) -> None:
        self.impacts[(service, subject_type, subject_id)] = InternalSubjectImpact(
            deletes=deletes or [],
            unlinks=unlinks or [],
        )

    async def get_impact(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[list[str]] = None,
    ) -> CleanupImpact:
        return await self.get_impacts_for_subjects(
            organization_id, [(subject_type, subject_id)], services=services
        )

    async def get_impacts_for_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: list[tuple[str, uuid.UUID]],
        *,
        services: Optional[list[str]] = None,
    ) -> CleanupImpact:
        scope = tuple(services) if services is not None else None
        deletes_map: dict[tuple[str, str], int] = {}
        unlinks_map: dict[tuple[str, str], int] = {}
        by_service: dict[str, InternalSubjectImpact] = {}
        unavailable: list[str] = []

        target_services = list(services) if services is not None else [
            "control", "documents", "communication", "management", "assets", "delivery"
        ]
        for stype, sid in subjects:
            self.impact_calls.append((organization_id, stype, sid, scope))
            for svc in target_services:
                if svc in self.unavailable_services:
                    if svc not in unavailable:
                        unavailable.append(svc)
                    continue
                item = self.impacts.get((svc, stype, sid))
                if item is None:
                    continue
                svc_entry = by_service.setdefault(svc, InternalSubjectImpact())
                for row in item.deletes:
                    if row.count > 0:
                        key = (row.kind, row.label)
                        deletes_map[key] = deletes_map.get(key, 0) + row.count
                        svc_entry.deletes.append(row)
                for row in item.unlinks:
                    if row.count > 0:
                        key = (row.kind, row.label)
                        unlinks_map[key] = unlinks_map.get(key, 0) + row.count
                        svc_entry.unlinks.append(row)

        return CleanupImpact(
            deletes=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in deletes_map.items()],
            unlinks=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in unlinks_map.items()],
            by_service=by_service,
            unavailable_services=unavailable,
        )

    async def delete_subject(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[list[str]] = None,
    ) -> None:
        await self.delete_subjects(organization_id, [(subject_type, subject_id)], services=services)

    async def delete_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: list[tuple[str, uuid.UUID]],
        *,
        services: Optional[list[str]] = None,
    ) -> None:
        scope = tuple(services) if services is not None else None
        for stype, sid in subjects:
            self.delete_calls.append((organization_id, stype, sid, scope))
        if self.fail_on_delete:
            raise DeleteIncompleteError()
        if services is not None and any(svc in self.fail_on_delete_services for svc in services):
            raise DeleteIncompleteError()
        if services is None and self.fail_on_delete_services:
            raise DeleteIncompleteError()


@pytest.fixture(autouse=True)
def fake_subject_cleanup() -> Iterator[FakeSubjectCleanupClient]:
    client = FakeSubjectCleanupClient()
    app.state.subject_cleanup_client = client
    yield client
    del app.state.subject_cleanup_client


@pytest_asyncio.fixture(scope="function")
async def test_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(
        test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with session_factory() as session:
        session.add(OrgTaxRegistration(
            organization_id=TEST_ORG_ID, regime_code="IN-GST", registration_no=TEST_SUPPLIER_GSTIN,
            legal_name="Fillip Test Pvt Ltd", jurisdiction_code="29", is_default=True,
        ))
        await session.commit()
        yield session


@pytest_asyncio.fixture(scope="function")
async def async_client(
    db_session: AsyncSession, fake_documents: FakeDocuments, fake_identity: FakeIdentity, fake_delivery: FakeDelivery,
    fake_control: FakeControl,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override_get_db():
        yield db_session

    # Stands in for identity: a client admin who may act in any organization of the
    # client, chosen with X-Organization-Id. tests/test_auth.py covers the real lookup.
    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
        x_test_user_id: Optional[uuid.UUID] = Header(None, alias="X-Test-User-Id"),
    ) -> Actor:
        # X-Test-User-Id: act as a second person (e.g. an approver who is not the submitter).
        return Actor(
            user_id=x_test_user_id or TEST_USER_ID,
            organization_id=x_organization_id or TEST_ORG_ID,
            user_type="client_admin",
            name="Test Admin",
            is_superuser=True,
        )

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_documents_client] = lambda: fake_documents
    app.dependency_overrides[get_identity_client] = lambda: fake_identity
    app.dependency_overrides[get_delivery_client] = lambda: fake_delivery
    app.dependency_overrides[get_control_client] = lambda: fake_control

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test"},
    ) as client:
        yield client

    app.dependency_overrides.clear()
