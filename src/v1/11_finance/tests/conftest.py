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
        allowed = (
            actor.is_superuser
            or actor.user_id in self.approvers
            or "finance.expense.approve" in actor.permissions
            or "finance.bill.approve" in actor.permissions
        )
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


# --------------------------------------------------------------------------- billing (Money plan phase 2)

def valid_gstin(state_code: str, pan: str = "AABCF9876L") -> str:
    """A GSTIN with a correct check character, for a state."""
    from finance.tax.registrations import gstin_check_character

    first_fourteen = f"{state_code}{pan}1Z"
    return first_fourteen + gstin_check_character(first_fourteen)


# The test organization is registered for GST in Karnataka (state code 29).
TEST_SUPPLIER_GSTIN = valid_gstin("29")
ADDRESS = {
    "line1": "MG Road", "city": "Bengaluru", "state": "Karnataka", "state_code": "29",
    "postal_code": "560001", "country": "IN",
}


class FakeCrm:
    """
    Stands in for the CRM (services/revenue_client.RevenueClient): the customers, contracts and
    offerings billing reads from it. `down` makes it unreachable.
    """

    def __init__(self) -> None:
        self.customers: dict[uuid.UUID, dict] = {}
        self.contracts: dict[uuid.UUID, dict] = {}
        self.offering_rows: dict[uuid.UUID, dict] = {}
        self.letterhead: dict | None = None
        # Customer id (str) -> the CRM's email contacts, primary first (Money plan 7.7).
        self.contact_rows: dict[str, list[dict]] = {}
        self.down = False

    def _check(self) -> None:
        from exceptions import CrmUnavailableError

        if self.down:
            raise CrmUnavailableError()

    def add_customer(
        self, name: str = "Acme", *, org_id: uuid.UUID = TEST_ORG_ID, address: dict | None = ADDRESS, **fields
    ) -> str:
        import json

        customer_id = uuid.uuid4()
        self.customers[customer_id] = {
            "organization_id": str(org_id), "id": str(customer_id), "code": f"CL-{len(self.customers) + 1:04d}",
            "name": name, "legal_name": f"{name} Pvt Ltd", "client_type": "company", "country": "IN",
            "state_code": (address or {}).get("state_code"), "status": "active",
            "owner_user_id": str(TEST_USER_ID), "billing_address": json.dumps(address) if address else None, "version": 1, **fields,
        }
        return str(customer_id)

    def add_contract(self, customer_id: str, *, org_id: uuid.UUID = TEST_ORG_ID, has_schedule: bool = False, **fields) -> str:
        contract_id = uuid.uuid4()
        self.contracts[contract_id] = {
            "organization_id": org_id, "client_id": uuid.UUID(customer_id), "has_schedule": has_schedule,
            "customer_po_number": None, "customer_po_date": None, **fields,
        }
        return str(contract_id)

    def add_offering(self, *, org_id: uuid.UUID = TEST_ORG_ID, tax_category_code=None, gst_code=None, sac_code=None) -> str:
        offering_id = uuid.uuid4()
        self.offering_rows[offering_id] = {
            "organization_id": org_id, "tax_category_code": tax_category_code, "gst_code": gst_code, "sac_code": sac_code,
        }
        return str(offering_id)

    async def customer(self, organization_id, client_id):
        self._check()
        body = self.customers.get(client_id)
        return dict(body) if body and body["organization_id"] == str(organization_id) else None

    async def contract(self, organization_id, contract_id):
        from services.revenue_client import ContractFacts

        self._check()
        row = self.contracts.get(contract_id)
        if row is None or row["organization_id"] != organization_id:
            return None
        return ContractFacts(
            id=contract_id, client_id=row["client_id"], customer_po_number=row["customer_po_number"],
            customer_po_date=row["customer_po_date"], has_schedule=row["has_schedule"],
        )

    async def offerings(self, organization_id, ids):
        from services.revenue_client import OfferingFacts

        self._check()
        return {
            item: OfferingFacts(id=item, tax_category_code=row["tax_category_code"], gst_code=row["gst_code"], sac_code=row["sac_code"])
            for item in ids
            if (row := self.offering_rows.get(item)) is not None and row["organization_id"] == organization_id
        }

    async def contracts_matching(self, organization_id, term):
        return []

    async def letterhead_images(self, organization_id):
        return self.letterhead

    async def contacts(self, organization_id, client_id):
        if self.down:
            return None
        body = self.customers.get(client_id)
        if body is None or body["organization_id"] != str(organization_id):
            return []
        return list(self.contact_rows.get(str(client_id), []))


@pytest.fixture
def crm():
    from services import revenue_client

    fake = FakeCrm()
    revenue_client.start(fake)  # type: ignore[arg-type]
    yield fake
    revenue_client.stop()


@pytest_asyncio.fixture(scope="function")
async def async_client(db_session: AsyncSession, control: FakeControl, crm: FakeCrm) -> AsyncGenerator[httpx.AsyncClient, None]:
    """A superuser of the test organization (or of the one named by X-Organization-Id), registered for GST."""
    from typing import Optional

    from fastapi import Header

    from models.tax_registration import OrgTaxRegistration

    db_session.add(OrgTaxRegistration(
        organization_id=TEST_ORG_ID, regime_code="IN-GST", registration_no=TEST_SUPPLIER_GSTIN,
        legal_name="Fillip Test Pvt Ltd", jurisdiction_code="29", is_default=True,
    ))
    await db_session.commit()

    async def override_get_db():
        yield db_session

    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
        x_test_user_id: Optional[uuid.UUID] = Header(None, alias="X-Test-User-Id"),
    ) -> Actor:
        return Actor(
            user_id=x_test_user_id or TEST_USER_ID, organization_id=x_organization_id or TEST_ORG_ID,
            user_type="client_admin", name="Test Admin", permissions=frozenset(), is_superuser=True,
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_control_client] = lambda: control
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"Authorization": "Bearer test"},
    ) as client:
        yield client
    app.dependency_overrides.clear()


class FakeDelivery:
    """Stands in for Delivery's internal project lookups (services/delivery_client.DeliveryClient). `down` makes it unreachable."""

    def __init__(self) -> None:
        from services.delivery_client import ProjectRef

        self._ref = ProjectRef
        self.projects: dict[uuid.UUID, object] = {}
        self.down = False
        self.calls = 0
        self.project_imports: dict[uuid.UUID, "FakeProjectImport"] = {}

    def add_project_import(self, status: str = "checking", organization_id=None) -> "FakeProjectImport":
        fake = FakeProjectImport(status=status, organization_id=organization_id or TEST_ORG_ID)
        self.project_imports[fake.id] = fake
        return fake

    async def project_import(self, organization_id, import_id, codes):
        """Answers like Delivery's /internal/project-imports/{id}/resolve (see 03_delivery tests for the shape)."""
        from exceptions import ProjectImportNotFoundError
        from services.delivery_client import ProjectImportAnswer

        self._check()
        fake = self.project_imports.get(import_id)
        if fake is None or fake.organization_id != organization_id:
            raise ProjectImportNotFoundError()
        from services.delivery_client import ProjectCodeAnswer

        answers = {
            c.strip().lower(): fake.codes.get(c.strip().lower()) or ProjectCodeAnswer(code=c.strip(), status="unknown")
            for c in codes
            if c.strip()
        }
        return ProjectImportAnswer(import_id=import_id, import_status=fake.status, codes=answers)

    def add_project(self, customer, name: str = "Website", code: str | None = None):
        ref = self._ref(
            id=uuid.uuid4(), name=name, client_id=uuid.UUID(str(customer)) if customer else None,
            code=code or f"PRJ-{len(self.projects) + 1}",
        )
        self.projects[ref.id] = ref
        return ref

    def _check(self) -> None:
        from exceptions import DeliveryUnavailableError

        self.calls += 1
        if self.down:
            raise DeliveryUnavailableError()

    async def project_refs(self, organization_id, ids):
        self._check()
        return {i: self.projects[i] for i in ids if i in self.projects}

    async def projects_by_code(self, organization_id, codes):
        self._check()
        wanted = {c.strip().lower() for c in codes}
        return {p.code.lower(): p for p in self.projects.values() if p.code and p.code.lower() in wanted}

    async def work_unit_names(self, organization_id, ids):
        return {i: self.projects[i].name for i in ids if i in self.projects}


class FakeProjectImport:
    """One projects import (Delivery) as the payment and cost imports see it."""

    def __init__(self, status: str, organization_id) -> None:
        self.id = uuid.uuid4()
        self.status = status
        self.organization_id = organization_id
        self.codes: dict[str, object] = {}

    def _put(self, code: str, **fields):
        from services.delivery_client import ProjectCodeAnswer

        self.codes[code.strip().lower()] = ProjectCodeAnswer(code=code, **fields)

    def will_add(self, code: str, row_no: int, customer=None, pending_customer=False, name: str = "New project"):
        self._put(code, status="will_be_added", row_no=row_no, project_name=name, client_id=customer, customer_pending=pending_customer)

    def exists(self, project, row_no: int):
        self._put(project.code, status="exists", row_no=row_no, project_id=project.id, project_code=project.code,
                  project_name=project.name, client_id=project.client_id)

    def errors(self, code: str, row_no: int):
        self._put(code, status="has_errors", row_no=row_no, message=f"Row {row_no} of the projects has errors.")

    def forget(self, code: str):
        self.codes.pop(code.strip().lower(), None)


@pytest.fixture
def delivery(async_client) -> FakeDelivery:
    from dependencies import get_delivery_client

    fake = FakeDelivery()
    app.dependency_overrides[get_delivery_client] = lambda: fake
    return fake
