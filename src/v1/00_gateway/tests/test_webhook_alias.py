"""Temporary gateway alias for webhooks moved from Revenue to Finance (Money plan 2.9 / P2-e)."""
import httpx
from fastapi.testclient import TestClient

from config import settings
from main import app


def test_legacy_revenue_webhook_forwards_to_finance_preserving_body_and_signature():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        client = TestClient(app)
        raw_body = b'{"event":"payment.captured"}'
        res = client.post(
            "/api/revenue/v1/webhooks/razorpay?source=live",
            content=raw_body,
            headers={"X-Razorpay-Signature": "sig-123", "Content-Type": "application/json"},
        )
    finally:
        app.state.http_client = None

    assert res.status_code == 200
    assert len(seen) == 1
    req = seen[0]
    assert req.url.path == "/api/finance/v1/webhooks/razorpay"
    assert req.url.query == b"source=live"
    assert str(req.url).startswith(settings.finance_service_url.rstrip("/"))
    assert req.content == raw_body
    assert req.headers["x-razorpay-signature"] == "sig-123"


def test_regular_revenue_routes_still_go_to_revenue():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        client = TestClient(app)
        res = client.get("/api/revenue/v1/clients")
    finally:
        app.state.http_client = None

    assert res.status_code == 200
    assert len(seen) == 1
    assert seen[0].url.path == "/api/revenue/v1/clients"
    assert str(seen[0].url).startswith(settings.revenue_service_url.rstrip("/"))
