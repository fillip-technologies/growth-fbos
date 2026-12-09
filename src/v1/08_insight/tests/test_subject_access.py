"""Subject-access checks (`GET /internal/subject-access/insight.report_run/{id}`) for RB-2."""
import uuid

import httpx
import pytest
import pytest_asyncio

from config import settings
from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.analytics import ReportDefinition, ReportRun
import permissions
from services.identity_client import Actor
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

OTHER_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f99")


def access_url(subject_type: str, subject_id: uuid.UUID | str, action: str = "read") -> str:
    return f"{BASE}/internal/subject-access/{subject_type}/{subject_id}?action={action}"


async def _seed_run(db_session, *, org_id: uuid.UUID = TEST_ORG_ID, requested_by: uuid.UUID | None = TEST_USER_ID) -> ReportRun:
    report = ReportDefinition(
        organization_id=org_id,
        code=f"sales-{uuid.uuid4().hex[:8]}",
        name="Monthly Sales",
        dataset="sales",
    )
    db_session.add(report)
    await db_session.flush()
    run = ReportRun(
        report_id=report.id,
        requested_by=requested_by,
        parameters={},
        status="done",
    )
    db_session.add(run)
    await db_session.commit()
    return run


@pytest_asyncio.fixture(scope="function")
async def actor_client(db_session):
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def set_actor(
        *,
        user_id: uuid.UUID = TEST_USER_ID,
        org_id: uuid.UUID = TEST_ORG_ID,
        codes: tuple[str, ...] = (),
        is_superuser: bool = False,
    ) -> httpx.AsyncClient:
        acting["actor"] = Actor(
            user_id=user_id,
            organization_id=org_id,
            user_type="employee",
            name="Test User",
            is_superuser=is_superuser,
            permissions=frozenset(codes),
        )
        return client

    yield set_actor
    await client.aclose()
    app.dependency_overrides.clear()


async def test_runner_and_report_manager_can_read_report_run(actor_client, db_session):
    run = await _seed_run(db_session, org_id=TEST_ORG_ID, requested_by=TEST_USER_ID)

    # Person who ran the report can read even without insight.report.read
    runner = actor_client(user_id=TEST_USER_ID, codes=())
    res = await runner.get(access_url("insight.report_run", run.id))
    assert res.status_code == 200, res.text
    assert res.json() == {
        "type": "insight.report_run",
        "id": str(run.id),
        "organization_id": str(TEST_ORG_ID),
        "label": "Monthly Sales",
    }

    # A report manager (admin) in the same org can read anyone's run
    manager = actor_client(user_id=OTHER_USER_ID, codes=(permissions.REPORT_MANAGE,))
    res2 = await manager.get(access_url("insight.report_run", run.id))
    assert res2.status_code == 200, res2.text
    assert res2.json()["label"] == "Monthly Sales"


async def test_report_reader_cannot_read_someone_elses_run(actor_client, db_session):
    # The rows follow the runner's visibility: another reader could see more than their own screens show.
    run = await _seed_run(db_session, org_id=TEST_ORG_ID, requested_by=TEST_USER_ID)
    reader = actor_client(user_id=OTHER_USER_ID, codes=(permissions.REPORT_READ,))
    res = await reader.get(access_url("insight.report_run", run.id))
    assert res.status_code == 403


async def test_other_user_without_report_read_is_refused(actor_client, db_session):
    run = await _seed_run(db_session, org_id=TEST_ORG_ID, requested_by=TEST_USER_ID)
    other = actor_client(user_id=OTHER_USER_ID, codes=(permissions.ANALYTICS_READ, permissions.REPORT_RUN))

    res = await other.get(access_url("insight.report_run", run.id))
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
    assert res.json()["detail"]["meta"]["required_permission"] == permissions.REPORT_MANAGE


async def test_cross_org_unknown_type_and_missing_id_return_404(actor_client, db_session):
    other_org_run = await _seed_run(db_session, org_id=OTHER_ORG_ID, requested_by=TEST_USER_ID)
    # Even the runner OR a report.read holder in TEST_ORG_ID cannot see a run belonging to OTHER_ORG_ID
    client = actor_client(user_id=TEST_USER_ID, org_id=TEST_ORG_ID, codes=(permissions.REPORT_READ,))
    assert (await client.get(access_url("insight.report_run", other_org_run.id))).status_code == 404
    assert (await client.get(access_url("insight.report_run", uuid.uuid4()))).status_code == 404
    assert (await client.get(access_url("insight.unknown", other_org_run.id))).status_code == 404


async def test_manual_attach_to_report_run_is_locked_or_denied(actor_client, db_session):
    run = await _seed_run(db_session, org_id=TEST_ORG_ID, requested_by=TEST_USER_ID)

    outsider = actor_client(user_id=OTHER_USER_ID, codes=())
    denied = await outsider.get(access_url("insight.report_run", run.id, "attach"))
    assert denied.status_code == 403

    runner = actor_client(user_id=TEST_USER_ID, codes=())
    locked = await runner.get(access_url("insight.report_run", run.id, "attach"))
    assert locked.status_code == 409
    assert locked.json()["detail"]["code"] == "SUBJECT_LOCKED"


async def test_requires_internal_service_token_when_configured(actor_client, db_session, monkeypatch):
    run = await _seed_run(db_session, org_id=TEST_ORG_ID, requested_by=TEST_USER_ID)
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    client = actor_client(user_id=TEST_USER_ID, codes=(permissions.REPORT_READ,))

    assert (await client.get(access_url("insight.report_run", run.id))).status_code == 403
    assert (
        await client.get(
            access_url("insight.report_run", run.id),
            headers={"X-FBOS-Internal-Token": "wrong"},
        )
    ).status_code == 403
    ok = await client.get(
        access_url("insight.report_run", run.id),
        headers={"X-FBOS-Internal-Token": "s3cret"},
    )
    assert ok.status_code == 200
