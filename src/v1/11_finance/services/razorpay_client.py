"""Thin async client for the Razorpay REST API."""

from dataclasses import dataclass
from typing import Optional

import httpx

from exceptions import GatewayRequestError


@dataclass(frozen=True)
class RazorpayTestOutcome:
    ok: bool
    status: str  # "ok" | "failed"
    message: str


@dataclass(frozen=True)
class RazorpayPaymentLink:
    id: str
    short_url: str
    status: str


def _safe_error_message(response: httpx.Response, fallback: str) -> str:
    try:
        body = response.json()
    except ValueError:
        return fallback
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict) and err.get("description"):
        return str(err["description"])[:300]
    return fallback


class RazorpayClient:
    """Calls Razorpay with per-company credentials; never logs or returns secrets."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def test_connection(self, key_id: str, key_secret: str) -> RazorpayTestOutcome:
        """Check credentials by listing at most one order (GET /v1/orders?count=1)."""
        try:
            response = await self._http.get(
                "/v1/orders",
                params={"count": 1},
                auth=(key_id, key_secret),
            )
        except httpx.TimeoutException:
            return RazorpayTestOutcome(ok=False, status="failed", message="Razorpay did not respond in time.")
        except httpx.RequestError:
            return RazorpayTestOutcome(ok=False, status="failed", message="Could not reach Razorpay.")

        if response.status_code == 200:
            return RazorpayTestOutcome(ok=True, status="ok", message="Connected to Razorpay.")
        if response.status_code in (401, 403):
            return RazorpayTestOutcome(
                ok=False,
                status="failed",
                message="Razorpay rejected these credentials. Check the Key ID and Key Secret.",
            )
        return RazorpayTestOutcome(
            ok=False,
            status="failed",
            message=f"Razorpay returned HTTP {response.status_code}.",
        )

    async def create_payment_link(
        self,
        key_id: str,
        key_secret: str,
        *,
        amount_minor: int,
        currency: str,
        description: str,
        reference_id: str,
        customer_name: Optional[str] = None,
        notes: Optional[dict[str, str]] = None,
    ) -> RazorpayPaymentLink:
        """Create a standard Razorpay Payment Link (POST /v1/payment_links)."""
        payload: dict = {
            "amount": amount_minor,
            "currency": currency.upper(),
            "description": description[:200],
            "reference_id": reference_id[:40],
            "accept_partial": False,
            "notify": {"sms": False, "email": False},
            "reminder_enable": False,
        }
        if customer_name:
            payload["customer"] = {"name": customer_name[:100]}
        if notes:
            payload["notes"] = {str(k)[:50]: str(v)[:250] for k, v in list(notes.items())[:15]}

        try:
            response = await self._http.post("/v1/payment_links", json=payload, auth=(key_id, key_secret))
        except httpx.TimeoutException:
            raise GatewayRequestError("Razorpay did not respond in time while creating the payment link.") from None
        except httpx.RequestError:
            raise GatewayRequestError("Could not reach Razorpay while creating the payment link.") from None

        if response.status_code not in (200, 201):
            raise GatewayRequestError(
                _safe_error_message(response, f"Razorpay returned HTTP {response.status_code} while creating the payment link.")
            )
        body = response.json()
        link_id = body.get("id")
        short_url = body.get("short_url")
        if not link_id or not short_url:
            raise GatewayRequestError("Razorpay returned an incomplete payment link response.")
        return RazorpayPaymentLink(id=str(link_id), short_url=str(short_url), status=str(body.get("status") or "created"))

    async def cancel_payment_link(self, key_id: str, key_secret: str, provider_link_id: str) -> bool:
        """Cancel an issued Razorpay Payment Link (POST /v1/payment_links/{id}/cancel).
        Returns True when cancelled, False when Razorpay reports it is no longer cancellable (400)."""
        try:
            response = await self._http.post(
                f"/v1/payment_links/{provider_link_id}/cancel",
                auth=(key_id, key_secret),
            )
        except httpx.TimeoutException:
            raise GatewayRequestError("Razorpay did not respond in time while cancelling the payment link.") from None
        except httpx.RequestError:
            raise GatewayRequestError("Could not reach Razorpay while cancelling the payment link.") from None

        if response.status_code == 200:
            return True
        if response.status_code == 400:
            return False
        raise GatewayRequestError(
            _safe_error_message(response, f"Razorpay returned HTTP {response.status_code} while cancelling the payment link.")
        )
