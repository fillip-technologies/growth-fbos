"""Every public communication route is guarded unless explicitly personal/open, and mail routes enforce permissions."""

from pathlib import Path
import re
import uuid

from fastapi.routing import APIRoute, iter_route_contexts
import pytest

from main import app
import permissions

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
SOME_ID = uuid.uuid4()

# /health and personal inbox/preferences routes that operate solely on the signed-in caller's own items.
OPEN_PATHS = {
    "/health",
    *(
        f"{prefix}{path}"
        for prefix in ("/v1", "/api/communication/v1")
        for path in (
            "/inbox",
            "/inbox/unread-count",
            "/inbox/read-all",
            "/inbox/{item_id}/read",
            "/inbox/{item_id}/unread",
            "/inbox/{item_id}/archive",
            "/notification-catalog",
            "/notification-settings/mine",
            "/preferences",
            "/device-tokens",
            "/me/announcements",
            "/me/announcements/{announcement_id}",
            "/me/announcements/{announcement_id}/read",
            "/me/announcements/{announcement_id}/confirm",
            "/me/announcements/{announcement_id}/files/{file_id}",
        )
    ),
}


def _api_routes() -> list:
    return [c for c in iter_route_contexts(app.routes) if isinstance(c.original_route, APIRoute)]


def _dependency_names(route: APIRoute) -> list[str]:
    names, pending = [], list(route.dependant.dependencies)
    while pending:
        dep = pending.pop()
        names.append(getattr(dep.call, "__name__", ""))
        pending.extend(dep.dependencies)
    return names


async def test_routes_are_found():
    assert len(_api_routes()) >= 30


async def test_every_route_is_guarded_unless_meant_to_be_open():
    unguarded = []
    for route_ctx in _api_routes():
        path = route_ctx.path
        if path.startswith("/internal/") or path in OPEN_PATHS:
            continue
        names = _dependency_names(route_ctx.original_route)
        if not any(name.startswith("require_") for name in names):
            unguarded.append(f"{sorted(route_ctx.methods)} {path}")
    assert sorted(unguarded) == []


async def test_every_communication_code_is_in_identitys_catalog():
    catalog_path = Path(__file__).resolve().parents[2] / "01_identity" / "services" / "permission_catalog.py"
    source = catalog_path.read_text(encoding="utf-8")
    codes = {value for name, value in vars(permissions).items() if name.isupper() and isinstance(value, str)}
    listed = set(re.findall(r'"(communication\.[a-z_]+\.[a-z_]+)"', source))
    assert codes and codes <= listed


SETTINGS_ROUTES = [
    ("GET", "/notification-channels"),
    ("POST", "/notification-channels"),
    ("PATCH", f"/notification-channels/{SOME_ID}"),
    ("POST", f"/notification-channels/{SOME_ID}/test"),
    ("GET", "/notification-templates"),
    ("PUT", "/notification-templates/delivery.task.assigned.v1/email"),
    ("DELETE", "/notification-templates/delivery.task.assigned.v1/email"),
    ("GET", "/notification-deliveries"),
    ("GET", "/notification-settings"),
    ("PUT", "/notification-settings"),
    ("PUT", "/notification-settings/delivery.task.assigned.v1"),
]


@pytest.mark.parametrize(("method", "path"), SETTINGS_ROUTES, ids=[f"{m} {p}" for m, p in SETTINGS_ROUTES])
async def test_settings_routes_refuse_employee_without_permission(async_client, method: str, path: str):
    body = {} if method in ("PUT", "POST", "PATCH") else None
    res = await async_client.request(method, f"{BASE}{path}", json=body)
    assert res.status_code == 403, res.text


MAIL_ROUTES = [
    ("GET", "/mail-accounts/assignable-users"),
    ("GET", "/mail-accounts/mine"),
    ("GET", "/mail-accounts"),
    ("POST", "/mail-accounts"),
    ("GET", f"/mail-accounts/{SOME_ID}"),
    ("PATCH", f"/mail-accounts/{SOME_ID}"),
    ("DELETE", f"/mail-accounts/{SOME_ID}"),
    ("PUT", f"/mail-accounts/{SOME_ID}/users"),
    ("POST", f"/mail-accounts/{SOME_ID}/test"),
    ("POST", "/mails"),
    ("GET", "/mails"),
    ("GET", f"/mails/{SOME_ID}"),
]


@pytest.mark.parametrize(("method", "path"), MAIL_ROUTES, ids=[f"{m} {p}" for m, p in MAIL_ROUTES])
async def test_mail_routes_refuse_employee_without_permissions(async_client, method: str, path: str):
    body = {} if method in ("POST", "PATCH", "PUT") else None
    res = await async_client.request(method, f"{BASE}{path}", json=body)
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["code"] == "PERMISSION_DENIED"


ANNOUNCEMENT_ROUTES = [
    ("GET", "/announcements"),
    ("POST", "/announcements"),
    ("POST", "/announcements/audience-preview"),
    ("GET", f"/announcements/{SOME_ID}"),
    ("PATCH", f"/announcements/{SOME_ID}"),
    ("POST", f"/announcements/{SOME_ID}/publish"),
    ("POST", f"/announcements/{SOME_ID}/end"),
    ("POST", f"/announcements/{SOME_ID}/withdraw"),
    ("POST", f"/announcements/{SOME_ID}/remind"),
    ("GET", f"/announcements/{SOME_ID}/readers"),
    ("POST", f"/announcements/{SOME_ID}/files"),
    ("GET", f"/announcements/{SOME_ID}/files/{SOME_ID}"),
    ("DELETE", f"/announcements/{SOME_ID}/files/{SOME_ID}"),
]


@pytest.mark.parametrize(("method", "path"), ANNOUNCEMENT_ROUTES, ids=[f"{m} {p}" for m, p in ANNOUNCEMENT_ROUTES])
async def test_announcement_routes_refuse_employee_without_permissions(async_client, method: str, path: str):
    from dependencies import get_actor_with_units
    from services.identity_client import Actor
    from tests.conftest import TEST_ORG_ID, TEST_USER_ID

    app.dependency_overrides[get_actor_with_units] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee", name="Plain Employee"
    )
    body = {} if method in ("POST", "PATCH") else None
    res = await async_client.request(method, f"{BASE}{path}", json=body)
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
