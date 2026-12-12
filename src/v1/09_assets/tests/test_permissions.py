"""Every Assets route is guarded by a permission (or internal token), and vault routes enforce their codes."""

from typing import AsyncGenerator, Callable
import uuid

from fastapi.routing import APIRoute, iter_route_contexts
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import get_db
from dependencies import get_actor
from main import app
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/assets/v1"
OPEN_PATHS = {"/health"}

ClientAs = Callable[..., httpx.AsyncClient]


@pytest_asyncio.fixture
async def client_as(db_session: AsyncSession) -> AsyncGenerator[ClientAs, None]:
    """`client_as(*permission_codes)`: requests run as an employee holding only those codes."""
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def as_user(*permission_codes: str, user_id: uuid.UUID = TEST_USER_ID) -> httpx.AsyncClient:
        acting["actor"] = Actor(
            user_id=user_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Someone",
            is_superuser=False,
            permissions=frozenset(permission_codes),
        )
        return client

    yield as_user
    await client.aclose()
    app.dependency_overrides.clear()


def _api_routes() -> list:
    return [c for c in iter_route_contexts(app.routes) if isinstance(c.original_route, APIRoute)]


async def test_routes_are_found():
    assert len(_api_routes()) >= 40


async def test_every_route_is_guarded_unless_meant_to_be_open():
    def guarded(route) -> bool:
        names = [getattr(dep.dependency, "__name__", "") for dep in route.original_route.dependencies]
        return any(name.startswith("require_") or name == "verify_internal_caller" for name in names)

    unguarded = sorted(
        f"{sorted(route.methods)} {route.path}"
        for route in _api_routes()
        if route.path not in OPEN_PATHS and not guarded(route)
    )
    assert unguarded == []


@pytest.mark.parametrize(
    ("method", "path", "required_permission"),
    [
        ("get", "/vault/secrets", permissions.VAULT_READ),
        ("post", "/vault/secrets", permissions.VAULT_WRITE),
        ("get", f"/vault/secrets/{uuid.uuid4()}", permissions.VAULT_READ),
        ("patch", f"/vault/secrets/{uuid.uuid4()}", permissions.VAULT_WRITE),
        ("delete", f"/vault/secrets/{uuid.uuid4()}", permissions.VAULT_WRITE),
        ("post", f"/vault/secrets/{uuid.uuid4()}/reveals", permissions.VAULT_READ),
        ("get", f"/vault/secrets/{uuid.uuid4()}/versions", permissions.VAULT_READ),
        ("get", f"/vault/secrets/{uuid.uuid4()}/grants", permissions.VAULT_READ),
        ("post", f"/vault/secrets/{uuid.uuid4()}/grants", permissions.VAULT_READ),
        ("delete", f"/vault/secrets/{uuid.uuid4()}/grants/{uuid.uuid4()}", permissions.VAULT_READ),
        ("get", f"/vault/secrets/{uuid.uuid4()}/access-events", permissions.VAULT_READ),
    ],
)
async def test_vault_missing_permission_is_refused(client_as, method, path, required_permission):
    client = client_as()
    res = await client.request(
        method.upper(),
        f"{BASE}{path}",
        json={} if method in ("post", "patch") else None,
    )
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
    assert required_permission in res.json()["detail"]["message"]
