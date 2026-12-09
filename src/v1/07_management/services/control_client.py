"""
Approvals through the control service: every approval in management is one of control's
approval requests (its policies, steps, approvers and delegations). Management keeps only the
request id on the subject and reads the decision back.

Requests are raised through control's internal route (internal token) for the signed-in user, so
submitting a budget or target needs no control permission (gap plan E2); control picks the approvers
from the request's unit (E4) and makes the organization's default policy on first use (E5). They are
decided on control's own decision route (no screen here), and read back with the user's own
`Authorization`, so reading one needs `control.approval.read`. Control's rejections (a duplicate
open request) are relayed as they are.
"""

from dataclasses import dataclass
from typing import Any, Optional
import uuid

import httpx

from exceptions import UpstreamServiceUnavailableError
from services.identity_client import Actor, relayed_error

REQUESTS_PATH = "/api/control/v1/approvals/requests"
INTERNAL_REQUESTS_PATH = "/api/control/v1/internal/approvals/requests"

# Control's request statuses, and what they mean for the subject here.
OPEN_STATUSES = frozenset({"pending", "in_progress"})


@dataclass(frozen=True)
class ApprovalState:
    id: uuid.UUID
    status: str  # pending | in_progress | approved | rejected | revision_required | cancelled | expired


class ControlClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    @staticmethod
    def _headers(actor: Actor) -> dict[str, str]:
        headers = {"X-Organization-Id": str(actor.organization_id)}
        if actor.authorization:
            headers["Authorization"] = actor.authorization
        return headers

    async def raise_request(
        self,
        actor: Actor,
        *,
        subject_type: str,
        subject_id: uuid.UUID,
        subject_version: str,
        request_type: str,
        title: str,
        context: dict[str, Any],
    ) -> ApprovalState:
        payload = {
            "organization_id": str(actor.organization_id),
            "requester_user_id": str(actor.user_id),
            "decided_in": "control",
            "subject": {"type": subject_type, "id": str(subject_id)},
            "subject_version": subject_version,
            "request_type": request_type,
            "title": title,
            # Whoever submits it never approves it.
            "context": {**context, "no_approve_user_ids": [str(actor.user_id)]},
        }
        headers = {"Idempotency-Key": f"{subject_type}:{subject_id}:{subject_version}"}
        if self._internal_token:
            headers["X-FBOS-Internal-Token"] = self._internal_token
        body = await self._call("POST", INTERNAL_REQUESTS_PATH, headers=headers, json=payload)
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def request_state(self, actor: Actor, request_id: uuid.UUID) -> Optional[ApprovalState]:
        """The request's current status; None when control won't show it to this caller or can't be reached."""
        try:
            response = await self._http.get(f"{REQUESTS_PATH}/{request_id}", headers=self._headers(actor))
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None
        body = response.json()
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def _call(self, method: str, path: str, *, headers: dict[str, str], json: Optional[dict] = None) -> Any:
        try:
            response = await self._http.request(method, path, headers=headers, json=json)
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("control") from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("control")
        return response.json()
