"""Tests for DEL-1: client-admin guard, deletion error shapes, and SubjectCleanupClient."""

import uuid

from fastapi import APIRouter, Depends
import httpx
import pytest

from dependencies import CLIENT_ADMIN, get_actor
from exceptions import DeleteBlockedError, DeleteIncompleteError
from main import app
import permissions
from schemas.deletion import Blocker, DeletionImpact, ImpactRow
from services.identity_client import Actor
from services.subject_cleanup_client import SubjectCleanupClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


def _all_delivery_permissions() -> frozenset[str]:
    return frozenset(
        value
        for name, value in vars(permissions).items()
        if name.isupper() and isinstance(value, str)
    )


async def test_client_admin_guard_allows_superuser_and_refuses_all_permissions_non_superuser():
    probe_router = APIRouter()

    @probe_router.get("/_test/client-admin-only", dependencies=[CLIENT_ADMIN])
    async def _probe() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(probe_router)
    acting: dict[str, Actor] = {}

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            acting["actor"] = Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="Full Perms User",
                is_superuser=False,
                permissions=_all_delivery_permissions(),
            )
            denied = await client.get("/_test/client-admin-only")
            assert denied.status_code == 403
            assert denied.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"

            acting["actor"] = Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="client_admin",
                name="Client Admin",
                is_superuser=True,
                permissions=frozenset(),
            )
            allowed = await client.get("/_test/client-admin-only")
            assert allowed.status_code == 200
            assert allowed.json() == {"ok": "yes"}
    finally:
        app.dependency_overrides.clear()
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != "/_test/client-admin-only"]


async def test_deletion_error_shapes_and_schemas():
    blocker = Blocker(code="HAS_INVOICES", message="This project has 2 invoices.", count=2)
    blocked = DeleteBlockedError([blocker])
    assert blocked.status_code == 409
    assert blocked.detail["code"] == "DELETE_BLOCKED"
    assert blocked.detail["meta"]["blockers"] == [
        {"code": "HAS_INVOICES", "message": "This project has 2 invoices.", "count": 2}
    ]

    incomplete = DeleteIncompleteError()
    assert incomplete.status_code == 503
    assert incomplete.detail["code"] == "DELETE_INCOMPLETE"

    impact = DeletionImpact(
        subject_type="task",
        subject_id=uuid.uuid4(),
        name="Write report",
        can_delete=True,
        deletes=[ImpactRow(kind="comments", label="Comments", count=3)],
    )
    assert impact.can_delete is True


async def test_subject_cleanup_client_aggregates_impact_and_flags_unavailable():
    task_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "control":
            assert request.headers["X-FBOS-Internal-Token"] == "secret"
            return httpx.Response(
                200,
                json={
                    "deletes": [{"kind": "approval_requests", "label": "Approval requests", "count": 2}],
                    "unlinks": [],
                },
            )
        if request.url.host == "management":
            return httpx.Response(
                200,
                json={
                    "deletes": [],
                    "unlinks": [{"kind": "meetings", "label": "Meetings", "count": 1}],
                },
            )
        return httpx.Response(500, json={"error": "down"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SubjectCleanupClient(
            http,
            {
                "control": "http://control/api/control/v1",
                "management": "http://management/api/management/v1",
                "documents": "http://documents/api/documents/v1",
            },
            internal_token="secret",
        )
        impact = await client.get_impact(TEST_ORG_ID, "task", task_id)
        assert impact.had_unavailable is True
        assert impact.unavailable_services == ["documents"]
        assert [(r.kind, r.count) for r in impact.deletes] == [("approval_requests", 2)]
        assert [(r.kind, r.count) for r in impact.unlinks] == [("meetings", 1)]


async def test_subject_cleanup_client_delete_raises_incomplete_on_failure():
    task_id = uuid.uuid4()

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "documents":
            return httpx.Response(503)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as http:
        client = SubjectCleanupClient(
            http,
            {
                "control": "http://control/api/control/v1",
                "documents": "http://documents/api/documents/v1",
            },
        )
        with pytest.raises(DeleteIncompleteError):
            await client.delete_subject(TEST_ORG_ID, "task", task_id)
