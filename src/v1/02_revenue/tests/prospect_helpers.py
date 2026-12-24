"""Shared pieces of the prospecting tests: a fake Apollo (httpx.MockTransport), prospect rows, actors."""

from datetime import datetime, timezone
from typing import Callable, Optional, Union
import uuid

from cryptography.fernet import Fernet
import httpx
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from dependencies import get_apollo_client
from main import app
from models.prospect import Prospect, ProspectProviderKey
from services.apollo_client import ApolloClient
from services.client_matches import name_key
from services.provider_clients import ProviderHttp
from tests.conftest import TEST_ORG_ID

BASE = "/api/revenue/v1"
API_KEY = "test-apollo-secret-key"
OTHER_ORG = uuid.UUID("0191f3a2-0099-7099-8099-000000000099")

Scripted = Union[httpx.Response, Exception, Callable[[httpx.Request], httpx.Response]]


def person_hit(apollo_id: str, first: str = "Asha", last: str = "Ra***", org: str = "Acme Traders Pvt Ltd", **extra) -> dict:
    return {
        "id": apollo_id, "first_name": first, "last_name_obfuscated": last, "title": "Founder",
        "has_email": True, "has_direct_phone": "Yes", "organization": {"name": org}, **extra,
    }


def match_body(
    *, email: Optional[str] = "asha@acme.example", phone_status: Optional[str] = None, request_id: Optional[str] = None,
    confidence: str = "high", name: str = "Asha Rao", country: Optional[str] = None, city: str = "Pune",
    state: str = "Maharashtra", domain: str = "acme.example",
) -> dict:
    body: dict = {
        "person": {
            "id": "ap-1", "name": name, "title": "Founder", "email": email, "email_status": "verified",
            "match_confidence": confidence, "city": city, "state": state,
            "organization": {
                "name": "Acme Traders Pvt Ltd", "primary_domain": domain, "website_url": f"http://www.{domain}",
                "industry": "retail", "estimated_num_employees": 40,
            },
        }
    }
    if country:
        body["person"]["country"] = country
    if phone_status:
        body["phone_enrichment"] = {"status": phone_status}
    if request_id:
        body["request_id_str"] = request_id
    return body


def json_response(body: dict, status: int = 200, headers: Optional[dict] = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


class FakeApollo:
    """
    Stands in for api.apollo.io. Each path has a queue of scripted answers (a response, an exception to
    raise, or a function of the request); when empty the default for the path answers. `during` runs
    inside each call, to look at the database while Apollo is being asked.
    """

    PATHS = {
        "/api/v1/mixed_people/api_search": "search",
        "/api/v1/people/match": "match",
    }

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.queues: dict[str, list[Scripted]] = {}
        self.during: Optional[Callable[[httpx.Request], object]] = None

    def script(self, name: str, *answers: Scripted) -> None:
        self.queues.setdefault(name, []).extend(answers)

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if self._name(call.url.path) == name)

    @staticmethod
    def _name(path: str) -> str:
        if path.startswith("/api/v1/webhook_result/"):
            return "poll"
        return FakeApollo.PATHS.get(path, path)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.during is not None:
            result = self.during(request)
            if hasattr(result, "__await__"):
                await result
        name = self._name(request.url.path)
        queue = self.queues.get(name) or []
        answer = queue.pop(0) if queue else json_response({})
        if isinstance(answer, Exception):
            raise answer
        return answer(request) if callable(answer) else answer


@pytest_asyncio.fixture
async def apollo(async_client):
    """A fake Apollo behind a real ApolloClient, wired in for the test's requests."""
    fake = FakeApollo()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="https://api.apollo.io")
    client = ApolloClient(http, API_KEY)
    app.dependency_overrides[get_apollo_client] = lambda: client
    fake.client = client
    yield fake
    await http.aclose()


@pytest_asyncio.fixture(autouse=True)
async def prospecting_on(monkeypatch):
    """The server can encrypt companies' keys; every company starts with the default limit of 1000 credits."""
    monkeypatch.setattr(settings, "field_encryption_key", Fernet.generate_key().decode())
    # The shared provider clients (no key on them): any request that reaches the network is a test failure.
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider call: {request.url.host}")

    clients = [httpx.AsyncClient(transport=httpx.MockTransport(never)) for _ in range(5)]
    monkeypatch.setattr(app.state, "provider_http", ProviderHttp(*clients), raising=False)
    yield
    for client in clients:
        await client.aclose()


async def set_limit(db: AsyncSession, provider: str, limit: Optional[int], org_id: uuid.UUID = TEST_ORG_ID) -> None:
    """Sets a company's own monthly limit for a provider (its key, if any, is kept)."""
    row = (
        await db.execute(
            select(ProspectProviderKey).where(
                ProspectProviderKey.organization_id == org_id, ProspectProviderKey.provider == provider
            )
        )
    ).scalars().first()
    if row is None:
        row = ProspectProviderKey(organization_id=org_id, provider=provider)
        db.add(row)
    row.monthly_limit = limit
    await db.commit()
    db.expire_all()


async def make_prospect(db: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID, **fields) -> Prospect:
    ref = fields.pop("source_ref", f"ap-{uuid.uuid4().hex[:10]}")
    company = fields.pop("company_name", "Acme Traders Pvt Ltd")
    row = Prospect(
        organization_id=org_id, kind=fields.pop("kind", "person"), source=fields.pop("source", "apollo"), source_ref=ref,
        company_name=company, name_key=name_key(company or ""), country=fields.pop("country", "IN"),
        contact_name=fields.pop("contact_name", "Asha Ra***"), status=fields.pop("status", "new"), version=1,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None), **fields,
    )
    db.add(row)
    await db.commit()
    return row
