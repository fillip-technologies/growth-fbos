import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import Header
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db_session
from dependencies import get_actor
from main import app
import models  # noqa: F401 — registers every ORM class on Base.metadata
from exceptions import (
    DeleteIncompleteError,
    OrgUnitsUnavailableError,
    PeopleNamesUnavailableError,
    TeamMembersUnavailableError,
)
from schemas.deletion import ImpactRow, InternalSubjectImpact
from services.builtins import ensure_builtin_types
from services.identity_client import Actor, OrgUnit, Person
from services.names import name_cache
from services.revenue_client import (
    AMC_UNAVAILABLE,
    CONTRACT_UNAVAILABLE,
    AmcCoverageRef,
    AmcServiceLevelRef,
    ContractRef,
    CustomerCodeAnswer,
    CustomerImportAnswer,
    CustomerImportNotFoundError,
    CustomerRef,
    RevenueUnavailableError,
)
from services.subject_cleanup_client import CleanupImpact
from utils.timing import track_queries

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")


class FakePeopleDirectory:
    """
    Stands in for identity's /internal/people: `members[unit_id]` belong to that unit; and its
    /internal/unit-heads: `heads[unit_id]` head that unit and the ones above it, nearest first.
    """

    def __init__(self) -> None:
        self.everyone: list[Person] = []
        self.members: dict[uuid.UUID, list[Person]] = {}
        self.heads: dict[uuid.UUID, list[uuid.UUID]] = {}
        self.unavailable = False
        self.calls = 0
        # identity's /internal/people/names: everyone added here, plus people who have since left.
        self.former: list[Person] = []
        self.names_unavailable = False
        self.names_calls = 0
        # identity's /internal/org-units: the organization's units and their status.
        self.units: dict[uuid.UUID, OrgUnit] = {}
        self.units_unavailable = False
        self.people_with_email: dict[str, Person] = {}
        self.units_by_code: dict[str, OrgUnit] = {}
        self.forms: dict[tuple[uuid.UUID, str], dict] = {}
        self.default_forms: dict[str, dict] = {}

    def add(
        self,
        name: str,
        *unit_ids: uuid.UUID,
        person_id: Optional[uuid.UUID] = None,
        home_unit_id: Optional[uuid.UUID] = None,
        manager_user_id: Optional[uuid.UUID] = None,
    ) -> Person:
        resolved_home = home_unit_id or (unit_ids[0] if unit_ids else None)
        person = Person(
            id=person_id or uuid.uuid4(),
            name=name,
            home_unit_id=resolved_home,
            manager_user_id=manager_user_id,
        )
        self.everyone.append(person)
        for unit_id in unit_ids:
            self.members.setdefault(unit_id, []).append(person)
        return person

    def leave(self, person: Person, unit_id: uuid.UUID) -> None:
        self.members[unit_id] = [p for p in self.members.get(unit_id, []) if p.id != person.id]

    async def people(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[Person]:
        self.calls += 1
        if self.unavailable:
            raise TeamMembersUnavailableError()
        found = self.members.get(unit_id, []) if unit_id else self.everyone
        return [p for p in found if user_id is None or p.id == user_id]

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        self.names_calls += 1
        if self.names_unavailable:
            raise PeopleNamesUnavailableError()
        wanted = set(user_ids)
        return {p.id: p.name for p in [*self.everyone, *self.former] if p.id in wanted}

    def add_unit(
        self,
        name: str,
        status: str = "active",
        unit_id: Optional[uuid.UUID] = None,
        code: Optional[str] = None,
        parent_id: Optional[uuid.UUID] = None,
        path: Optional[str] = None,
        unit_type: str = "team",
    ) -> uuid.UUID:
        resolved_code = code or name.upper().replace(" ", "-")
        resolved_id = unit_id or uuid.uuid4()
        parent = self.units.get(parent_id) if parent_id else None
        resolved_path = path or (f"{parent.path}{resolved_id}/" if parent and parent.path else f"/{resolved_id}/")
        unit = OrgUnit(id=resolved_id, name=name, status=status, code=resolved_code, path=resolved_path, unit_type=unit_type)
        self.units[unit.id] = unit
        self.units_by_code[resolved_code.lower()] = unit
        return unit.id

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, OrgUnit]:
        if self.units_unavailable:
            raise OrgUnitsUnavailableError()
        return {unit_id: self.units[unit_id] for unit_id in unit_ids if unit_id in self.units}

    async def org_units_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, OrgUnit]:
        if self.units_unavailable:
            raise OrgUnitsUnavailableError()
        wanted = {c.strip().lower() for c in codes}
        return {k: v for k, v in self.units_by_code.items() if k in wanted}

    async def people_by_email(
        self, organization_id: uuid.UUID, emails: list[str], permission: Optional[str] = None
    ) -> dict[str, Person]:
        if self.unavailable:
            raise PeopleNamesUnavailableError()
        wanted = {e.strip().lower() for e in emails}
        return {e: p for e, p in self.people_with_email.items() if e.lower() in wanted}

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[uuid.UUID]:
        if self.unavailable:
            raise TeamMembersUnavailableError()
        return self.heads.get(unit_id, [])

    def set_form(
        self,
        object_type: str,
        categories: list[dict],
        fields: list[dict],
        *,
        organization_id: Optional[uuid.UUID] = None,
    ) -> None:
        payload = {
            "object_type": object_type,
            "revision": 1,
            "categories": categories,
            "fields": fields,
            "notes": [],
        }
        if organization_id is None:
            self.default_forms[object_type] = payload
        else:
            self.forms[(organization_id, object_type)] = payload

    async def form_fields(self, organization_id: uuid.UUID, object_type: str = "work.work_unit") -> dict:
        if (organization_id, object_type) in self.forms:
            return self.forms[(organization_id, object_type)]
        if object_type in self.default_forms:
            return self.default_forms[object_type]
        return {"object_type": object_type, "revision": 0, "categories": [], "fields": [], "notes": []}


@pytest.fixture(autouse=True)
def people() -> Iterator[FakePeopleDirectory]:
    """Who belongs to which team, for every test. The service's lifespan (and so the real
    identity client) doesn't run under the test client; tests/test_auth.py covers that client."""
    directory = FakePeopleDirectory()
    app.state.identity_client = directory
    name_cache.clear()  # names kept from another test would hide this one's directory
    yield directory
    del app.state.identity_client


class FakeCustomerImport:
    """A customer import of the same file as Revenue reports it: its state and, per code, what it makes of the code."""

    def __init__(self, import_id: uuid.UUID, organization_id: uuid.UUID, status: str, total_rows: int, checked_rows: int) -> None:
        self.id, self.organization_id, self.status = import_id, organization_id, status
        self.total_rows, self.checked_rows = total_rows, checked_rows
        self.codes: dict[str, CustomerCodeAnswer] = {}

    def will_add(self, code: str, row_no: int) -> None:
        self.codes[code.strip().lower()] = CustomerCodeAnswer(code=code, status="will_be_added", row_no=row_no)

    def exists(self, code: str, client_id: uuid.UUID, row_no: int, client_code: Optional[str] = None, message: Optional[str] = None) -> None:
        self.codes[code.strip().lower()] = CustomerCodeAnswer(
            code=code, status="exists", row_no=row_no, client_id=client_id, client_code=client_code or code, client_name="Acme", message=message,
        )

    def errors(self, code: str, row_no: int, message: str = "The GSTIN is not valid.") -> None:
        self.codes[code.strip().lower()] = CustomerCodeAnswer(
            code=code, status="has_errors", row_no=row_no, message=f"The customer on row {row_no} has an error: {message}",
        )

    def forget(self, code: str) -> None:
        self.codes.pop(code.strip().lower(), None)


class FakeRevenueDirectory:
    """Stands in for revenue's /internal/clients/by-code, /internal/contracts/by-number,
    /internal/record-owner and the contract read as the caller (/contracts/{id}) during delivery tests."""

    def __init__(self) -> None:
        self.customers: dict[str, CustomerRef] = {}
        self.owners: dict[tuple[str, uuid.UUID], uuid.UUID] = {}
        self.unavailable = False
        # Contracts the caller may read; the ones they may not are simply absent.
        self.contracts: dict[uuid.UUID, ContractRef] = {}
        self.contract_calls: list[tuple[str, uuid.UUID, uuid.UUID]] = []
        self.amcs: dict[uuid.UUID, AmcCoverageRef] = {}
        self.amc_service_levels: dict[tuple[uuid.UUID, str], AmcServiceLevelRef] = {}
        self.amc_usage_calls: list[dict] = []
        self.amc_usage_unavailable = False
        self.customer_imports: dict[uuid.UUID, FakeCustomerImport] = {}
        self.customer_import_asked: list[tuple[uuid.UUID, list[str]]] = []

    def add_amc(
        self,
        client_id: Optional[uuid.UUID] = None,
        *,
        amc_id: Optional[uuid.UUID] = None,
        amc_no: str = "AMC-2026-0001",
        kind: Optional[str] = "tickets",
        covered: bool = True,
        over_limit: bool = False,
        reason: Optional[str] = None,
        response_hours: Optional[int] = None,
        resolution_hours: Optional[int] = None,
        on_site: bool = False,
        service_levels: Optional[dict[str, tuple[int, int, bool]]] = None,
    ) -> AmcCoverageRef:
        aid = amc_id or uuid.uuid4()
        sl = (
            AmcServiceLevelRef(
                response_hours=response_hours,
                resolution_hours=resolution_hours,
                on_site=on_site,
            )
            if response_hours is not None and resolution_hours is not None
            else None
        )
        ref = AmcCoverageRef(
            amc_id=aid,
            amc_no=amc_no,
            client_id=client_id,
            kind=kind,
            covered=covered,
            over_limit=over_limit,
            reason=reason,
            service_level=sl,
        )
        self.amcs[aid] = ref
        if service_levels:
            for prio, (resp_h, res_h, site) in service_levels.items():
                self.amc_service_levels[(aid, prio)] = AmcServiceLevelRef(
                    response_hours=resp_h, resolution_hours=res_h, on_site=site
                )
        return ref

    async def amc_coverage(
        self,
        organization_id: uuid.UUID,
        amc_id: uuid.UUID,
        *,
        priority: Optional[str] = None,
        counted_by: str = "tickets",
    ) -> Optional[AmcCoverageRef]:
        if self.unavailable:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
        ref = self.amcs.get(amc_id)
        if ref is None:
            return None
        sl = self.amc_service_levels.get((amc_id, priority), ref.service_level) if priority else ref.service_level
        return AmcCoverageRef(
            amc_id=ref.amc_id,
            amc_no=ref.amc_no,
            client_id=ref.client_id,
            kind=ref.kind,
            covered=ref.covered,
            over_limit=ref.over_limit,
            reason=ref.reason,
            service_level=sl,
        )

    async def record_amc_usage(
        self,
        organization_id: uuid.UUID,
        amc_id: uuid.UUID,
        *,
        kind: str,
        source_id: uuid.UUID,
        used_on: str,
        quantity: float = 1.0,
        source: str = "ticket",
    ) -> None:
        if self.unavailable or self.amc_usage_unavailable:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
        self.amc_usage_calls.append(
            {
                "organization_id": organization_id,
                "amc_id": amc_id,
                "kind": kind,
                "source_id": source_id,
                "used_on": used_on,
                "quantity": quantity,
                "source": source,
            }
        )

    def add_contract(
        self,
        client_id: uuid.UUID,
        status: str = "active",
        contract_no: str = "CT-2026-0001",
        deal_id: Optional[uuid.UUID] = None,
        opportunity_id: Optional[uuid.UUID] = None,
    ) -> ContractRef:
        ref = ContractRef(
            id=uuid.uuid4(), contract_no=contract_no, status=status, client_id=client_id,
            deal_id=deal_id, opportunity_id=opportunity_id,
        )
        self.contracts[ref.id] = ref
        return ref

    async def contract(
        self, authorization: str, organization_id: uuid.UUID, contract_id: uuid.UUID
    ) -> Optional[ContractRef]:
        self.contract_calls.append((authorization, organization_id, contract_id))
        if self.unavailable:
            raise RevenueUnavailableError(CONTRACT_UNAVAILABLE)
        return self.contracts.get(contract_id)

    async def contracts_by_number(self, organization_id: uuid.UUID, numbers: list[str]) -> dict[str, ContractRef]:
        if self.unavailable:
            raise RevenueUnavailableError()
        wanted = {n.strip().lower() for n in numbers}
        return {c.contract_no.lower(): c for c in self.contracts.values() if c.contract_no.lower() in wanted}

    def add_customer(
        self, code: str, name: str = "Acme Ltd", status: str = "active", client_id: Optional[uuid.UUID] = None
    ) -> CustomerRef:
        ref = CustomerRef(id=client_id or uuid.uuid4(), code=code, name=name, status=status)
        self.customers[code.lower()] = ref
        return ref

    def add_customer_import(
        self, status: str = "checking", total_rows: int = 1, checked_rows: Optional[int] = None,
        import_id: Optional[uuid.UUID] = None, organization_id: uuid.UUID = None,
    ) -> FakeCustomerImport:
        job = FakeCustomerImport(
            import_id or uuid.uuid4(), organization_id or TEST_ORG_ID, status, total_rows,
            total_rows if checked_rows is None else checked_rows,
        )
        self.customer_imports[job.id] = job
        return job

    async def customer_import(self, organization_id: uuid.UUID, import_id: uuid.UUID, codes: list[str]) -> CustomerImportAnswer:
        if self.unavailable:
            raise RevenueUnavailableError()
        self.customer_import_asked.append((import_id, list(codes)))
        job = self.customer_imports.get(import_id)
        if job is None or job.organization_id != organization_id:
            raise CustomerImportNotFoundError(import_id)
        wanted = {c.strip().lower() for c in codes}
        return CustomerImportAnswer(
            import_id=job.id, import_status=job.status, total_rows=job.total_rows, checked_rows=job.checked_rows,
            codes={k: v for k, v in job.codes.items() if k in wanted},
        )

    async def clients_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, CustomerRef]:
        if self.unavailable:
            raise RevenueUnavailableError()
        wanted = {c.strip().lower() for c in codes}
        return {k: v for k, v in self.customers.items() if k in wanted}

    async def record_owner(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID
    ) -> Optional[uuid.UUID]:
        if self.unavailable:
            return None
        key = subject_type.strip().lower().removeprefix("revenue.")
        return self.owners.get((key, subject_id))


@pytest.fixture(autouse=True)
def fake_revenue() -> Iterator[FakeRevenueDirectory]:
    directory = FakeRevenueDirectory()
    app.state.revenue_client = directory
    yield directory
    del app.state.revenue_client


class FakePeopleHrDirectory:
    """Stands in for people's /internal/positions/{id}/holders during delivery tests."""

    def __init__(self) -> None:
        self.holders: dict[uuid.UUID, list[uuid.UUID]] = {}

    async def position_holders(self, organization_id: uuid.UUID, position_id: uuid.UUID) -> list[uuid.UUID]:
        return list(self.holders.get(position_id, []))


@pytest.fixture(autouse=True)
def fake_people_hr() -> Iterator[FakePeopleHrDirectory]:
    directory = FakePeopleHrDirectory()
    app.state.people_hr_client = directory
    yield directory
    del app.state.people_hr_client


class FakePeopleCost:
    """
    Stands in for people's /internal/workers/by-code and /internal/team-costs. `uncovered[worker_id]` lists the days
    with no salary; every answer's total is `total` (a recognisable figure, so a test can look for it in responses).
    """

    TOTAL = "777777.00"

    def __init__(self) -> None:
        from datetime import date as _date  # noqa: F401

        self.workers: dict[str, "WorkerRef"] = {}
        self.uncovered: dict[uuid.UUID, list[tuple]] = {}
        self.other_currency: dict[uuid.UUID, list[tuple]] = {}
        self.down = False
        self.lookup_calls = 0
        self.cost_calls = 0
        self.asked: list = []

    def add(
        self, code: str, name: str = "Asha Rao", *, has_login: bool = False, left: bool = False, last_working_date=None
    ) -> "WorkerRef":
        from services.people_cost_client import WorkerRef

        ref = WorkerRef(code=code, worker_id=uuid.uuid4(), name=name, has_login=has_login, left=left, last_working_date=last_working_date)
        self.workers[code.lower()] = ref
        return ref

    async def workers_by_code(self, organization_id, codes):
        from exceptions import PeopleCostUnavailableError

        self.lookup_calls += 1
        if self.down:
            raise PeopleCostUnavailableError()
        wanted = {c.strip().lower() for c in codes}
        return {k: v for k, v in self.workers.items() if k in wanted}

    @staticmethod
    def _within(ranges, start, end):
        from datetime import date as _date

        end = end or _date(2100, 1, 1)
        return [(max(a, start), min(b, end)) for a, b in ranges if a <= end and b >= start]

    async def team_costs(self, organization_id, queries):
        from decimal import Decimal
        from exceptions import PeopleCostUnavailableError
        from services.people_cost_client import CostAnswer

        self.cost_calls += 1
        if self.down:
            raise PeopleCostUnavailableError()
        self.asked.extend(queries)
        return {
            q.key: CostAnswer(
                key=q.key, total=Decimal(self.TOTAL), currency=q.currency,
                no_salary=self._within(self.uncovered.get(q.worker_id, []), q.start, q.end),
                other_currency=self._within(self.other_currency.get(q.worker_id, []), q.start, q.end),
            )
            for q in queries
        }


@pytest.fixture(autouse=True)
def fake_people_cost() -> Iterator[FakePeopleCost]:
    fake = FakePeopleCost()
    app.state.people_cost_client = fake
    yield fake
    del app.state.people_cost_client


class FakeSubjectCleanupClient:
    """Stands in for SubjectCleanupClient in delivery tests: records calls and can simulate failures."""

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
            "control", "documents", "communication", "management", "assets", "finance", "revenue"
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
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    # Count each request's queries in its Server-Timing header, as the service's own engine does.
    track_queries(engine.sync_engine)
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
        # What seed.py puts in place when the service starts.
        await ensure_builtin_types(session)
        await session.commit()
        yield session


@pytest_asyncio.fixture(scope="function")
async def async_client(db_session: AsyncSession) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override_get_db():
        yield db_session

    # Stands in for identity: a client admin who may act in any organization of the
    # client, chosen with X-Organization-Id. tests/test_auth.py covers the real lookup.
    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    ) -> Actor:
        return Actor(
            user_id=TEST_USER_ID,
            organization_id=x_organization_id or TEST_ORG_ID,
            user_type="client_admin",
            name="Test Admin",
            is_superuser=True,
        )

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client

    app.dependency_overrides.clear()
