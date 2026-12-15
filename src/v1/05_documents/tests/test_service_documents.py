"""Service-only file storage via POST /internal/service-documents (RB-1)."""

import base64
import uuid

from config import Settings, settings
from database.session import get_db_session
from main import app
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

SERVICE_STORE = "/api/documents/v1/internal/service-documents"


def _payload(subject_id: uuid.UUID, content: bytes = b"col1,col2\n1,2\n", **overrides) -> dict:
    return {
        "organization_id": str(TEST_ORG_ID),
        "owner_user_id": str(TEST_USER_ID),
        "file_name": "sales-report.csv",
        "mime_type": "text/csv",
        "content_base64": base64.b64encode(content).decode(),
        "category_code": "report",
        "title": "Sales report run",
        "subject": {"type": "insight.report_run", "id": str(subject_id)},
    } | overrides


async def test_service_upload_works_without_authorization_header(db_session: AsyncSession, monkeypatch):
    async def override_get_db():
        yield db_session

    monkeypatch.setattr(settings, "internal_service_token", "svc-secret")
    app.dependency_overrides[get_db_session] = override_get_db
    try:
        run_id = uuid.uuid4()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon_client:
            # Missing token is refused with 403 even in development mode when token is configured.
            denied = await anon_client.post(SERVICE_STORE, json=_payload(run_id))
            assert denied.status_code == 403

            res = await anon_client.post(
                SERVICE_STORE,
                json=_payload(run_id),
                headers={"X-FBOS-Internal-Token": "svc-secret"},
            )
            assert res.status_code == 201, res.json()
            doc = res.json()
            assert doc["title"] == "Sales report run"
            assert doc["category"]["code"] == "report"
            assert doc["current_version"]["file_name"] == "sales-report.csv"
            assert doc["current_version"]["mime_type"] == "text/csv"
            assert doc["owner"]["id"] == str(TEST_USER_ID)
            assert [(l["subject"]["type"], l["subject"]["id"]) for l in doc["links"]] == [
                ("insight.report_run", str(run_id))
            ]
    finally:
        app.dependency_overrides.clear()


async def test_service_upload_enforces_20mb_default_size_cap_and_returns_413(db_session: AsyncSession, monkeypatch):
    async def override_get_db():
        yield db_session

    defaults = Settings(_env_file=None)
    assert defaults.max_service_upload_size_bytes == 20 * 1024 * 1024
    assert "insight" in defaults.subject_services

    monkeypatch.setattr(settings, "internal_service_token", "")
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "max_service_upload_size_bytes", 16)
    app.dependency_overrides[get_db_session] = override_get_db
    try:
        run_id = uuid.uuid4()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon_client:
            too_big = await anon_client.post(SERVICE_STORE, json=_payload(run_id, content=b"x" * 17))
            assert too_big.status_code == 413
            body = too_big.json()
            assert body["code"] == "FILE_TOO_LARGE"
            assert body["meta"]["max_bytes"] == 16

            bad_cat = await anon_client.post(SERVICE_STORE, json=_payload(run_id, category_code="nope"))
            assert bad_cat.status_code == 422
    finally:
        app.dependency_overrides.clear()


async def test_stored_report_file_readable_by_runner_and_report_reader_only(
    async_client: httpx.AsyncClient, caller_control, monkeypatch
):
    from exceptions import DocumentsServiceError

    monkeypatch.setattr(settings, "internal_service_token", "")
    monkeypatch.setattr(settings, "app_env", "development")

    run_id = uuid.uuid4()
    runner_id = TEST_USER_ID
    report_reader_id = uuid.uuid4()
    outsider_id = uuid.uuid4()

    created = await async_client.post(SERVICE_STORE, json=_payload(run_id, owner_user_id=str(runner_id)))
    assert created.status_code == 201, created.text
    doc_id = created.json()["id"]

    # Runner reads & downloads without needing subject-access grant (owner)
    caller_control.act_as(runner_id, permissions=("document.read",))
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}")).status_code == 200
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}/versions/1/download")).status_code == 200

    # Holder of insight.report.read gets 200 from subject-access -> can read & download
    caller_control.act_as(report_reader_id, permissions=("document.read",))
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}")).status_code == 200
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}/versions/1/download")).status_code == 200

    # Outsider without insight.report.read gets 403 from subject-access -> 404 DocumentNotFoundError
    caller_control.subjects.deny(
        "insight.report_run",
        run_id,
        "read",
        DocumentsServiceError(403, "PERMISSION_DENIED", "Forbidden"),
    )
    caller_control.act_as(outsider_id, permissions=("document.read",))
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}")).status_code == 404
    assert (await async_client.get(f"/api/documents/v1/documents/{doc_id}/versions/1/download")).status_code == 404


async def test_service_download_link_only_for_a_file_of_the_named_record(db_session: AsyncSession, monkeypatch):
    """GET /internal/service-documents/{id}/download: People hands an employee their own photo."""

    async def override_get_db():
        yield db_session

    monkeypatch.setattr(settings, "internal_service_token", "svc-secret")
    app.dependency_overrides[get_db_session] = override_get_db
    token = {"X-FBOS-Internal-Token": "svc-secret"}
    try:
        worker_id = uuid.uuid4()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            stored = await client.post(
                SERVICE_STORE,
                json=_payload(worker_id, file_name="photo.png", mime_type="image/png", title="Photograph",
                              subject={"type": "people.employee", "id": str(worker_id)}),
                headers=token,
            )
            assert stored.status_code == 201, stored.json()
            doc_id = stored.json()["id"]
            download = f"{SERVICE_STORE}/{doc_id}/download"
            params = {
                "organization_id": str(TEST_ORG_ID), "subject_type": "people.employee",
                "subject_id": str(worker_id), "user_id": str(TEST_USER_ID),
            }

            assert (await client.get(download, params=params)).status_code == 403  # no internal token

            ok = await client.get(download, params=params, headers=token)
            assert ok.status_code == 200, ok.json()
            assert ok.json()["url"] and ok.json()["file_name"] == "photo.png"

            # Another record, or another organization, never gets the file.
            other = params | {"subject_id": str(uuid.uuid4())}
            assert (await client.get(download, params=other, headers=token)).status_code == 404
            other_org = params | {"organization_id": str(uuid.uuid4())}
            assert (await client.get(download, params=other_org, headers=token)).status_code == 404
    finally:
        app.dependency_overrides.clear()
