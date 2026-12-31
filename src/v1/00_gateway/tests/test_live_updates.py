"""Live updates: who may connect, which tabs hear about a change, and what they are told."""
import asyncio
import base64
import json
import time
import uuid

from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from config import settings
from main import app
from routes.live import origin_allowed
from services.live_updates import Connection, LiveHub, changed_resources, written_organization

ORG_A, ORG_B = uuid.uuid4(), uuid.uuid4()
URL = "/api/live/v1/ws"
ORIGIN = {"origin": "http://testserver"}


def token(name: str, organization_id: uuid.UUID) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"org_id": str(organization_id), "name": name}).encode()).decode()
    return f"head.{claims.rstrip('=')}.sign"


ANA = token("ana", ORG_A)
BEN = token("ben", ORG_B)
CHIEF = token("chief", ORG_A)  # a client admin of both companies
USERS = {
    ANA: (uuid.uuid4(), ORG_A, "employee"),
    BEN: (uuid.uuid4(), ORG_B, "employee"),
    CHIEF: (uuid.uuid4(), ORG_A, "client_admin"),
}


class Backend:
    """Identity and every other service, behind the gateway's HTTP client."""

    def __init__(self) -> None:
        self.signed_out: set[str] = set()
        self.identity_down = False
        self.write_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        caller = request.headers.get("authorization", "").removeprefix("Bearer ")
        if request.url.path.endswith("/internal/authz/actor"):
            if self.identity_down:
                return httpx.Response(503)
            if caller not in USERS or caller in self.signed_out:
                return httpx.Response(401, json={"detail": {"code": "TOKEN_REVOKED", "message": "Signed out"}})
            user_id, organization_id, user_type = USERS[caller]
            return httpx.Response(200, json={
                "user_id": str(user_id), "organization_id": str(organization_id), "user_type": user_type,
                "name": "x", "is_superuser": False, "permissions": [],
            })
        if request.url.path.endswith("/identity/v1/organizations"):
            return httpx.Response(200, json={
                "data": [{"id": str(o), "name": "c", "status": "active"} for o in (ORG_A, ORG_B)],
                "page": {"has_more": False},
            })
        return httpx.Response(self.write_status, json={})


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "secret")
    monkeypatch.setattr(settings, "live_updates_enabled", True)
    monkeypatch.setattr(settings, "live_sign_in_seconds", 0.3)
    return Backend()


@pytest.fixture
def client(backend, monkeypatch):
    with TestClient(app) as test_client:
        real, app.state.http_client = app.state.http_client, httpx.AsyncClient(transport=httpx.MockTransport(backend))
        real_hub, app.state.live_hub = app.state.live_hub, LiveHub(0.05)
        yield test_client
        app.state.http_client, app.state.live_hub = real, real_hub


def signed_in(socket, who: str) -> None:
    socket.send_json({"type": "auth", "token": who})
    assert socket.receive_json() == {"type": "ready"}


def write(client: TestClient, who: str, path: str, method: str = "POST", **headers: str) -> None:
    client.request(method, path, json={}, headers={"Authorization": f"Bearer {who}", **headers})


def report(client: TestClient, room: uuid.UUID, *resources: str, to: str = "organization_id", key: str = "secret"):
    body = {"service": "finance", "changes": [{to: str(room), "resources": list(resources)}]}
    return client.post("/internal/live/changes", json=body, headers={"X-FBOS-Internal-Token": key})


def heard(socket) -> list[str]:
    message = socket.receive_json()
    assert message["type"] == "changed"
    return [f"{change['service']}/{change['resource']}" for change in message["changes"]]


def closed_with(socket) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        socket.receive_json()
    return closed.value.code


# --- What a write changed ---------------------------------------------------------------------

@pytest.mark.parametrize("service, path, expected", [
    ("delivery", "v1/tasks", ["tasks"]),
    ("delivery", f"v1/tasks/{uuid.uuid4()}/transitions", ["tasks", "transitions"]),
    ("people", f"v1/leaves/requests/{uuid.uuid4()}/approve", ["leaves", "requests", "approve"]),
    ("delivery", "v1/templates/seo-basic/versions", ["templates"]),  # a record's code never goes out
    ("delivery", "v1/recurring-task-rules/preview", []),
    ("identity", "v1/auth/token/refresh", []),
    ("communication", f"v1/inbox/{uuid.uuid4()}/read", []),
    ("delivery", "", []),
])
def test_changed_resources(service, path, expected):
    assert changed_resources(service, path) == expected


def test_the_company_of_a_write_is_the_header_or_the_tokens_own():
    assert written_organization(f"Bearer {ANA}", None) == ORG_A
    assert written_organization(f"Bearer {ANA}", str(ORG_B)) == ORG_B
    assert written_organization(f"Bearer {ANA}", "not-an-id") is None
    for broken in (None, "Basic x", "Bearer x", "Bearer a.%%%.c", "Bearer a.W10.c"):
        assert written_organization(broken, None) is None
    assert written_organization(None, str(ORG_A)) is None


# --- Connecting -------------------------------------------------------------------------------

def test_origin(monkeypatch):
    assert origin_allowed("https://a.test", "a.test")
    assert not origin_allowed("https://evil.test", "a.test")
    assert not origin_allowed(None, "a.test")
    monkeypatch.setattr(settings, "live_allowed_origins", "https://b.test/, https://c.test")
    assert origin_allowed("https://b.test", "gateway:8000")


def test_another_sites_page_is_refused(client):
    with client.websocket_connect(URL, headers={"origin": "https://evil.test"}) as socket:
        assert closed_with(socket) == 4403


def test_switched_off(client, monkeypatch):
    monkeypatch.setattr(settings, "live_updates_enabled", False)
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        assert closed_with(socket) == 4404


@pytest.mark.parametrize("first", ['{"type":"auth","token":"unknown"}', '{"type":"hello"}', "not json", "[]"])
def test_no_valid_sign_in_is_refused(client, first):
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        socket.send_text(first)
        assert closed_with(socket) == 4401
    assert app.state.live_hub.connection_count == 0


def test_silence_is_refused(client):
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        assert closed_with(socket) == 4401


def test_identity_down_asks_the_tab_to_try_later(client, backend):
    backend.identity_down = True
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        socket.send_json({"type": "auth", "token": ANA})
        assert closed_with(socket) == 1013


def test_too_many_connections(client, monkeypatch):
    monkeypatch.setattr(settings, "live_max_connections", 1)
    with client.websocket_connect(URL, headers=ORIGIN) as first:
        signed_in(first, ANA)
        with client.websocket_connect(URL, headers=ORIGIN) as second:
            assert closed_with(second) == 1013


def test_signing_out_closes_the_socket(client, backend, monkeypatch):
    monkeypatch.setattr(settings, "live_check_seconds", 0.05)
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        backend.signed_out.add(ANA)
        assert closed_with(socket) == 4401
    assert app.state.live_hub.connection_count == 0


def test_a_short_identity_outage_keeps_the_socket(client, backend, monkeypatch):
    monkeypatch.setattr(settings, "live_check_seconds", 0.1)
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        backend.identity_down = True
        time.sleep(0.25)
        backend.identity_down = False
        write(client, ANA, "/api/delivery/v1/tasks")
        assert heard(socket) == ["delivery/tasks"]


def test_a_token_of_another_user_closes_the_socket(client, monkeypatch):
    monkeypatch.setattr(settings, "live_check_seconds", 0.05)
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        socket.send_json({"type": "auth", "token": BEN})
        assert socket.receive_json() == {"type": "ready"}  # a renewed token is answered at once, checked next
        assert closed_with(socket) == 4401


# --- Who hears what ---------------------------------------------------------------------------

def test_a_write_reaches_its_company_only(client):
    with client.websocket_connect(URL, headers=ORIGIN) as ana, client.websocket_connect(URL, headers=ORIGIN) as ben:
        signed_in(ana, ANA)
        signed_in(ben, BEN)
        write(client, ANA, "/api/delivery/v1/tasks")
        write(client, BEN, "/api/revenue/v1/leads", method="PATCH")
        assert heard(ana) == ["delivery/tasks"]
        assert heard(ben) == ["revenue/leads"]


def test_a_client_admin_hears_every_company_they_may_act_in(client):
    with client.websocket_connect(URL, headers=ORIGIN) as chief:
        signed_in(chief, CHIEF)
        write(client, BEN, "/api/revenue/v1/leads")
        message = chief.receive_json()
        assert message["organization_id"] == str(ORG_B)


def test_the_message_holds_names_only(client):
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        write(client, ANA, f"/api/delivery/v1/tasks/{uuid.uuid4()}")
        message = socket.receive_json()
    assert message.pop("age_ms") >= 0
    assert message == {
        "type": "changed", "organization_id": str(ORG_A), "changes": [{"service": "delivery", "resource": "tasks"}],
    }


def test_reads_failed_writes_and_sign_ins_say_nothing(client, backend):
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        write(client, ANA, "/api/delivery/v1/tasks", method="GET")
        write(client, ANA, "/api/identity/v1/auth/logout")
        backend.write_status = 422
        write(client, ANA, "/api/revenue/v1/leads")
        backend.write_status = 200
        write(client, ANA, "/api/people/v1/workers")
        assert heard(socket) == ["people/workers"]


def test_a_burst_is_one_message(client):
    with client.websocket_connect(URL, headers=ORIGIN) as socket:
        signed_in(socket, ANA)
        assert report(client, ORG_A, "invoices").status_code == 204
        assert report(client, ORG_A, "invoices", "payments").status_code == 204
        assert heard(socket) == ["finance/invoices", "finance/payments"]


def test_a_personal_change_reaches_that_user_only(client):
    with client.websocket_connect(URL, headers=ORIGIN) as ana, client.websocket_connect(URL, headers=ORIGIN) as chief:
        signed_in(ana, ANA)
        signed_in(chief, CHIEF)
        report(client, USERS[ANA][0], "inbox-items", to="user_id")
        message = ana.receive_json()
        assert message["organization_id"] is None
        assert message["changes"] == [{"service": "finance", "resource": "inbox-items"}]
        report(client, ORG_A, "invoices")
        assert heard(chief) == ["finance/invoices"]


def test_reporting_needs_the_internal_token(client, monkeypatch):
    assert report(client, ORG_A, "invoices", key="wrong").status_code == 403
    monkeypatch.setattr(settings, "internal_service_token", "")
    monkeypatch.setattr(settings, "app_env", "production")
    assert report(client, ORG_A, "invoices").status_code == 403


def test_a_report_names_a_company_or_a_user(client):
    for audience in ({}, {"organization_id": str(ORG_A), "user_id": str(ORG_A)}):
        body = {"service": "finance", "changes": [{**audience, "resources": ["invoices"]}]}
        response = client.post("/internal/live/changes", json=body, headers={"X-FBOS-Internal-Token": "secret"})
        assert response.status_code == 422


def test_one_stuck_tab_does_not_stop_the_others():
    class Socket:
        def __init__(self, broken: bool) -> None:
            self.broken, self.sent = broken, []

        async def send_json(self, data) -> None:
            if self.broken:
                raise RuntimeError("gone")
            self.sent.append(data)

        async def close(self, code=1000, reason=None) -> None:
            raise RuntimeError("gone")

    async def scenario() -> None:
        hub = LiveHub(0)
        good, bad = Socket(False), Socket(True)
        for socket in (bad, good):
            hub.join(Connection(socket, uuid.uuid4(), frozenset({ORG_A})))
        hub.publish(ORG_A, "delivery", ["tasks"])
        await asyncio.sleep(0.05)
        assert len(good.sent) == 1
        assert hub.connection_count == 1

    asyncio.run(scenario())
