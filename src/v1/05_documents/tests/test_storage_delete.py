"""Deleting one stored file from ImageKit never touches the other files in its folder."""

import importlib

import httpx
import pytest

from config import settings

storage_module = importlib.import_module("services.storage_service")
storage_service = storage_module.storage_service

pytestmark = pytest.mark.asyncio

KEY = "org/ab12cd34/aaaa-1111"


def _client_factory(handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    return factory


async def test_deletes_only_the_file_at_the_exact_path(monkeypatch):
    monkeypatch.setattr(settings, "imagekit_private_key", "private_test")
    seen_params: list[httpx.QueryParams] = []
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            seen_params.append(request.url.params)
            # The whole org folder comes back, as if the name filter were ignored.
            return httpx.Response(
                200,
                json=[
                    {"fileId": "target", "filePath": "/org/ab12cd34/aaaa-1111", "name": "aaaa-1111"},
                    {"fileId": "other", "filePath": "/org/ab12cd34/bbbb-2222", "name": "bbbb-2222"},
                    {"fileId": "nested", "filePath": "/org/ab12cd34/x/aaaa-1111", "name": "aaaa-1111"},
                ],
            )
        deleted.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(204)

    monkeypatch.setattr(storage_module.httpx, "AsyncClient", _client_factory(handler))

    await storage_service.delete_object(KEY)

    assert deleted == ["target"]
    assert seen_params[0]["path"] == "/org/ab12cd34"
    assert seen_params[0]["searchQuery"] == 'name = "aaaa-1111"'


async def test_nothing_is_deleted_when_no_listed_file_matches(monkeypatch):
    monkeypatch.setattr(settings, "imagekit_private_key", "private_test")
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[{"fileId": "other", "filePath": "/org/ab12cd34/bbbb-2222"}])
        deleted.append(request.url.path)
        return httpx.Response(204)

    monkeypatch.setattr(storage_module.httpx, "AsyncClient", _client_factory(handler))

    await storage_service.delete_object(KEY)

    assert deleted == []
