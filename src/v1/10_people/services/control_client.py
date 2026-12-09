"""
Approvals through the control service (gap plan C4.3): a leave request is one of control's
approval requests. Control decides who may approve (the employee's manager, else the head of their
unit moving up, else the holders of people.leave.approve; delegations; nobody approving their own);
people keeps the request's status, balance and ledger, which change only when control says the
request is finished.

Requests are raised and decided on control's internal routes (internal token), as the signed-in
user, on people's own screens (`decided_in` "service"). Control's rejections are relayed as they
are; when control can't be reached the action fails with 503 and nothing changes.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
import uuid

import httpx

from exceptions import ApprovalsUnavailableError
from services.identity_client import Actor, _relayed_error as relayed_error

INTERNAL_REQUESTS_PATH = "/api/control/v1/internal/approvals/requests"
INTERNAL_DELEGATIONS_PATH = "/api/control/v1/internal/approvals/delegations"


@dataclass(frozen=True)
class ApprovalState:
    id: uuid.UUID
    status: str  # pending | in_progress | approved | rejected | revision_required | cancelled | expired


@dataclass(frozen=True)
class DecisionOutcome:
    request: ApprovalState
    step_completed: bool
    request_completed: bool
    # The named approver the decider stood in for, under a delegation (role changes, C4.5).
    acted_for: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class Delegation:
    """A user's approvals handed to someone else; `valid_to` is exclusive (control's end)."""

    id: uuid.UUID
    from_user_id: uuid.UUID
    to_user_id: uuid.UUID
    request_types: list[str]
    valid_from: datetime
    valid_to: datetime
    reason: Optional[str]

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> "Delegation":
        return cls(
            id=uuid.UUID(body["id"]),
            from_user_id=uuid.UUID(body["from_user"]["id"]),
            to_user_id=uuid.UUID(body["to_user"]["id"]),
            request_types=list(body.get("request_types") or []),
            valid_from=datetime.fromisoformat(body["valid_from"]),
            valid_to=datetime.fromisoformat(body["valid_to"]),
            reason=body.get("reason"),
        )


class ControlClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self, idempotency_key: Optional[str] = None) -> dict[str, str]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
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
    ) -> ApprovalState:
        payload = {
            "organization_id": str(actor.organization_id),
            "requester_user_id": str(actor.user_id),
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
        acted_for = body.get("acted_for")
        return DecisionOutcome(
            request=ApprovalState(id=uuid.UUID(request["id"]), status=request["status"]),
            step_completed=bool(body.get("step_completed")),
            request_completed=bool(body.get("request_completed")),
            acted_for=uuid.UUID(acted_for) if acted_for else None,
        )

    async def withdraw(self, organization_id: uuid.UUID, request_id: uuid.UUID, reason: str) -> ApprovalState:
        """Take the request back (the subject was cancelled); a request already closed is left as it is."""
        body = await self._call(
            f"{INTERNAL_REQUESTS_PATH}/{request_id}/cancel", None, {"organization_id": str(organization_id), "reason": reason}
        )
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def escalate(self, organization_id: uuid.UUID, request_id: uuid.UUID) -> ApprovalState:
        """Open the waiting step to its pool as well (a stalled role change); a retry changes nothing."""
        body = await self._call(
            f"{INTERNAL_REQUESTS_PATH}/{request_id}/escalations", None, {"organization_id": str(organization_id)}
        )
        return ApprovalState(id=uuid.UUID(body["id"]), status=body["status"])

    async def list_delegations(
        self, organization_id: uuid.UUID, from_user_id: uuid.UUID, request_type: Optional[str] = None
    ) -> list[Delegation]:
        params = {"organization_id": str(organization_id), "from_user_id": str(from_user_id)}
        if request_type:
            params["request_type"] = request_type
        body = await self._call(INTERNAL_DELEGATIONS_PATH, None, None, method="GET", params=params)
        return [Delegation.from_body(row) for row in body.get("data", [])]

    async def create_delegation(
        self,
        organization_id: uuid.UUID,
        from_user_id: uuid.UUID,
        *,
        to_user_id: uuid.UUID,
        request_types: list[str],
        valid_from: datetime,
        valid_to: datetime,
        reason: Optional[str],
    ) -> Delegation:
        payload = {
            "organization_id": str(organization_id),
            "from_user_id": str(from_user_id),
            "to_user_id": str(to_user_id),
            "request_types": request_types,
            "valid_from": valid_from.isoformat(),
            "valid_to": valid_to.isoformat(),
            "reason": reason,
        }
        return Delegation.from_body(await self._call(INTERNAL_DELEGATIONS_PATH, None, payload))

    async def end_delegation(self, organization_id: uuid.UUID, from_user_id: uuid.UUID, delegation_id: uuid.UUID) -> None:
        """404 (relayed) when the delegation isn't the user's."""
        params = {"organization_id": str(organization_id), "from_user_id": str(from_user_id)}
        await self._call(f"{INTERNAL_DELEGATIONS_PATH}/{delegation_id}", None, None, method="DELETE", params=params)

    async def _call(
        self,
        path: str,
        idempotency_key: Optional[str],
        payload: Optional[dict[str, Any]],
        *,
        method: str = "POST",
        params: Optional[dict[str, str]] = None,
    ) -> Any:
        try:
            response = await self._http.request(
                method, path, headers=self._headers(idempotency_key), json=payload, params=params
            )
        except httpx.HTTPError as exc:
            raise ApprovalsUnavailableError() from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or ApprovalsUnavailableError()
        if response.status_code == 204 or not response.content:
            return None
        return response.json()
