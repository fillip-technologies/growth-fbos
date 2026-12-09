"""
Approvals through the control service (gap plan C4.2): an expense over the organization's approval
threshold is one of control's approval requests. Control decides who may approve (the head of the
expense's unit up to its limit, the finance pool above, delegations); finance keeps the expense's
status, which changes only when control says the request is finished.

Requests are raised, decided and withdrawn on control's internal routes (internal token), on
finance's own screens (`decided_in` "service"). Control's rejections are relayed as they are; when
control can't be reached the action fails with 503 and nothing changes.
"""

from dataclasses import dataclass
from typing import Any, Optional
import uuid

import httpx

from exceptions import ApprovalsUnavailableError
from services.identity_client import Actor, _relayed_error as relayed_error

INTERNAL_REQUESTS_PATH = "/api/control/v1/internal/approvals/requests"


@dataclass(frozen=True)
class ApprovalState:
    id: uuid.UUID
    status: str  # pending | in_progress | approved | rejected | revision_required | cancelled | expired


@dataclass(frozen=True)
class DecisionOutcome:
    request: ApprovalState
    step_completed: bool
    request_completed: bool


class ControlClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self, idempotency_key: str) -> dict[str, str]:
        headers = {"Idempotency-Key": idempotency_key}
        if self._internal_token:
            headers["X-FBOS-Internal-Token"] = self._internal_token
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
        requester_user_id: Optional[uuid.UUID] = None,
    ) -> ApprovalState:
        payload = {
            "organization_id": str(actor.organization_id),
            # Whoever recorded the subject (an edit raises it again for them, not for the editor).
            "requester_user_id": str(requester_user_id or actor.user_id),
            "decided_in": "service",
            "subject": {"type": subject_type, "id": str(subject_id)},
            "subject_version": subject_version,
            "request_type": request_type,
            "title": title,
            "context": context,
        }
        body = await self._call(INTERNAL_REQUESTS_PATH, f"{subject_type}:{subject_id}:{subject_version}", payload)
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def decide(
        self,
        actor: Actor,
        request_id: uuid.UUID,
        *,
        decision: str,
        subject_version: str,
        comment: Optional[str] = None,
    ) -> DecisionOutcome:
        payload = {
            "organization_id": str(actor.organization_id),
            "actor_user_id": str(actor.user_id),
            "actor_permissions": sorted(actor.permissions),
            "actor_is_superuser": actor.is_superuser,
            "decision": decision,
            "comment": comment,
            "subject_version": subject_version,
        }
        key = f"{request_id}:{actor.user_id}:{decision}:{subject_version}"
        body = await self._call(f"{INTERNAL_REQUESTS_PATH}/{request_id}/decisions", key, payload)
        request = body["request"]
        return DecisionOutcome(
            request=ApprovalState(id=uuid.UUID(request["id"]), status=request["status"]),
            step_completed=bool(body.get("step_completed")),
            request_completed=bool(body.get("request_completed")),
        )

    async def withdraw(self, actor: Actor, request_id: uuid.UUID, reason: str) -> ApprovalState:
        """Take our request back (the subject changed or was deleted); harmless when it is already closed."""
        body = await self._call(
            f"{INTERNAL_REQUESTS_PATH}/{request_id}/cancel", f"{request_id}:cancel",
            {"organization_id": str(actor.organization_id), "reason": reason},
        )
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def _call(self, path: str, idempotency_key: str, payload: dict[str, Any]) -> Any:
        try:
            response = await self._http.post(path, headers=self._headers(idempotency_key), json=payload)
        except httpx.HTTPError as exc:
            raise ApprovalsUnavailableError() from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or ApprovalsUnavailableError()
        return response.json()
