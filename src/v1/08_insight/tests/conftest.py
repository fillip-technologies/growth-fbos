import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db_session
from dependencies import get_actor, get_identity_client
from exceptions import PeopleUnavailableError
from main import app
import models  # noqa: F401 — registers every ORM class on Base.metadata
from services.identity_client import Actor, Person

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bb0")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
BASE = "/api/insight/v1"

ClientAs = Callable[..., httpx.AsyncClient]


class FakePeopleDirectory:
    """In-memory stand-in for Identity's /internal/people and /internal/people/names."""

    def __init__(self) -> None:
        self.everyone: list[Person] = []
        self.members: dict[uuid.UUID, list[Person]] = {}
        self.unavailable = False
        self.has_more = False
        self.unavailable_on_unit: Optional[uuid.UUID] = None
        self.calls: list[tuple[Optional[uuid.UUID], Optional[uuid.UUID]]] = []

    def add(
        self,
        name: str,
        *unit_ids: uuid.UUID,
        person_id: Optional[uuid.UUID] = None,
        home_unit_id: Optional[uuid.UUID] = None,
    ) -> Person:
        person = Person(
            id=person_id or uuid.uuid4(),
            name=name,
            home_unit_id=home_unit_id or (unit_ids[0] if unit_ids else None),
        )
        self.everyone.append(person)
        for uid in unit_ids:
            self.members.setdefault(uid, []).append(person)
        return person

    async def people(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[Person]:
        self.calls.append((unit_id, user_id))
        if self.unavailable or (self.unavailable_on_unit is not None and unit_id == self.unavailable_on_unit):
            raise PeopleUnavailableError()
        found = self.members.get(unit_id, []) if unit_id is not None else self.everyone
        return [p for p in found if user_id is None or p.id == user_id]

    async def people_page(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[Person], bool]:
        return await self.people(organization_id, unit_id=unit_id, user_id=user_id), self.has_more

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        if self.unavailable:
            raise PeopleUnavailableError()
        wanted = set(user_ids)
        return {p.id: p.name for p in self.everyone if p.id in wanted}


@pytest.fixture
def fake_people() -> FakePeopleDirectory:
    return FakePeopleDirectory()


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


@pytest_asyncio.fixture(scope="function")
async def client_as(db_session: AsyncSession, fake_people: FakePeopleDirectory) -> AsyncGenerator[ClientAs, None]:
    """`client_as(*codes, org_id=..., user_id=...)`: requests run as a user with those permissions."""
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_identity_client] = lambda: fake_people
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def as_user(
        *codes: str,
        org_id: uuid.UUID = TEST_ORG_ID,
        user_id: uuid.UUID = TEST_USER_ID,
        name: str = "Someone",
    ) -> httpx.AsyncClient:
        acting["actor"] = Actor(
            user_id=user_id,
            organization_id=org_id,
            user_type="employee",
            name=name,
            permissions=frozenset(codes),
        )
        return client

    yield as_user
    await client.aclose()
    app.dependency_overrides.clear()
