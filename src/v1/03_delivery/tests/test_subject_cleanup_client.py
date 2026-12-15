"""The real cleanup client: a service asked for by name but not configured counts as unavailable."""

import uuid

import httpx
import pytest

from services.subject_cleanup_client import SubjectCleanupClient

pytestmark = pytest.mark.asyncio

ORG = uuid.uuid4()


def _client(service_urls: dict[str, str], handler) -> SubjectCleanupClient:
    return SubjectCleanupClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_urls, "token")


async def test_unconfigured_named_service_is_reported_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no service is configured, so nothing may be called")

    cleanup = _client({"revenue": ""}, handler)

    impact = await cleanup.get_impacts_for_subjects(ORG, [("work_unit", uuid.uuid4())], services=["revenue"])

    assert impact.unavailable_services == ["revenue"]


async def test_unconfigured_named_service_is_unavailable_next_to_a_configured_one():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"deletes": [{"kind": "files", "label": "Files", "count": 2}], "unlinks": []})

    cleanup = _client({"documents": "http://documents/api/documents/v1", "revenue": ""}, handler)

    impact = await cleanup.get_impacts_for_subjects(
        ORG, [("work_unit", uuid.uuid4())], services=["documents", "revenue"]
    )

    assert impact.unavailable_services == ["revenue"]
    assert [(r.kind, r.count) for r in impact.deletes] == [("files", 2)]


async def test_all_configured_services_when_none_named_skips_unconfigured_ones():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"deletes": [], "unlinks": []})

    cleanup = _client({"documents": "http://documents/api/documents/v1", "communication": ""}, handler)

    impact = await cleanup.get_impacts_for_subjects(ORG, [("task", uuid.uuid4())])

    assert impact.unavailable_services == []
