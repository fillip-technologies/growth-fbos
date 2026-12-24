import ast
import base64
import json
import uuid
from pathlib import Path

import httpx
import pytest

from exceptions import CommunicationServiceError, DocumentsUnavailableError
from services.documents_client import ANNOUNCEMENT_SUBJECT, DocumentsClient, SERVICE_STORE_PATH

_DOCUMENTS_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2] / "05_documents" / "schemas" / "document.py"
)


def _service_stored_file_create_fields() -> set[str]:
    tree = ast.parse(_DOCUMENTS_SCHEMA_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ServiceStoredFileCreate":
            return {
                stmt.target.id
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
    raise AssertionError("ServiceStoredFileCreate not found in 05_documents/schemas/document.py")


@pytest.mark.asyncio
async def test_store_file_posts_valid_service_stored_file_payload():
    seen: dict = {}
    doc_id = uuid.uuid4()
    org_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    ann_id = uuid.uuid4()
    content = b"%PDF-1.4 hello"

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["token"] = request.headers.get("X-FBOS-Internal-Token")
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": str(doc_id)})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://documents"
    ) as http:
        client = DocumentsClient(http, internal_token="svc-tok")
        stored = await client.store_file(
            organization_id=org_id,
            owner_user_id=owner_id,
            announcement_id=ann_id,
            file_name="memo.pdf",
            mime_type="application/pdf",
            content=content,
        )

    assert seen["path"] == SERVICE_STORE_PATH
    assert seen["token"] == "svc-tok"
    body = seen["body"]
    allowed_keys = _service_stored_file_create_fields()
    assert set(body.keys()) <= allowed_keys
    assert body["category_code"] == "attachment"
    assert body["subject"] == {"type": ANNOUNCEMENT_SUBJECT, "id": str(ann_id)}
    assert body["organization_id"] == str(org_id)
    assert body["owner_user_id"] == str(owner_id)
    assert body["content_base64"] == base64.b64encode(content).decode("ascii")
    assert stored.document_id == doc_id
    assert stored.size_bytes == len(content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "code", "detail", "meta"),
    [
        (413, "FILE_TOO_LARGE", "Exceeds 10 MB or the category limit.", {"max_bytes": 10485760}),
        (
            415,
            "MIME_TYPE_NOT_ALLOWED",
            "The category doesn't accept this MIME type.",
            {"mime_type": "application/x-msdownload"},
        ),
    ],
)
async def test_store_file_relays_file_rejection_errors(status_code, code, detail, meta):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"code": code, "status": status_code, "detail": detail, "meta": meta},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://documents"
    ) as http:
        client = DocumentsClient(http, internal_token="svc-tok")
        with pytest.raises(CommunicationServiceError) as exc_info:
            await client.store_file(
                organization_id=uuid.uuid4(),
                owner_user_id=uuid.uuid4(),
                announcement_id=uuid.uuid4(),
                file_name="memo.pdf",
                mime_type="application/pdf",
                content=b"bytes",
            )

    err = exc_info.value
    assert err.status_code == status_code
    assert err.code == code
    assert err.message == detail
    assert err.meta == meta


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (422, {"code": "CATEGORY_UNKNOWN", "detail": "Unknown category."}),
        (401, {"code": "UNAUTHORIZED", "detail": "Invalid internal token."}),
        (500, {"code": "INTERNAL_ERROR", "detail": "Boom."}),
    ],
)
async def test_store_file_hides_non_file_errors_as_unavailable(status_code, payload):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://documents"
    ) as http:
        client = DocumentsClient(http, internal_token="svc-tok")
        with pytest.raises(DocumentsUnavailableError):
            await client.store_file(
                organization_id=uuid.uuid4(),
                owner_user_id=uuid.uuid4(),
                announcement_id=uuid.uuid4(),
                file_name="memo.pdf",
                mime_type="application/pdf",
                content=b"bytes",
            )
