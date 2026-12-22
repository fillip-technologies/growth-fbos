"""Thin async client for the Razorpay REST API."""

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class RazorpayTestOutcome:
    ok: bool
    status: str  # "ok" | "failed"
    message: str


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
