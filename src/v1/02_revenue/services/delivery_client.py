"""
Calls to the delivery service for the tasks behind logged calls, made as the signed-in user
(their `Authorization` is forwarded, so delivery applies its own rules: only their own tasks)
plus the internal token for its /internal/* endpoints.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional
import uuid

import httpx

from exceptions import DeliveryServiceUnavailableError
from services.documents_client import SubjectRef
from services.identity_client import relayed_error
from services.import_status import ImportFacts, facts_from

DELIVERY_API = "/api/delivery/v1"
WORK_UNIT_NAMES_PATH = f"{DELIVERY_API}/internal/work-units/names"
WORK_UNIT_REFS_PATH = f"{DELIVERY_API}/internal/work-units/refs"
RECURRING_SYNC_PATH = f"{DELIVERY_API}/internal/recurring-task-rules/sync"
CONTRACT_WORK_END_PATH = DELIVERY_API + "/internal/contracts/{contract_id}/work-end"
PROJECT_IMPORT_STATUS_PATH = f"{DELIVERY_API}/internal/project-imports/status"


@dataclass(frozen=True)
class TaskRef:
    id: uuid.UUID
    code: str
    title: str
    status: str


@dataclass(frozen=True)
class CallTasks:
    """The task a call finished or recorded, and the follow-up it scheduled."""

    task: TaskRef
    follow_up_task: Optional[TaskRef]


@dataclass(frozen=True)
class Completion:
    """What the call says about its task: the note, and the follow-up when one is wanted."""

    note: Optional[str]
    follow_up_at: Optional[datetime] = None
    follow_up_title: Optional[str] = None

    def as_json(self) -> dict[str, Any]:
        return {
            "note": self.note,
            "follow_up_at": self.follow_up_at.isoformat() if self.follow_up_at else None,
            "follow_up_title": self.follow_up_title,
        }


IMPORT_STATUS_UNAVAILABLE = "The projects of this file could not be checked just now. Try again in a moment."


class DeliveryClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def record_task(
        self,
        authorization: str,
        organization_id: uuid.UUID,
        subject: SubjectRef,
        title: str,
        completion: Optional[Completion] = None,
        due_at: Optional[datetime] = None,
        task_type_code: str = "call",
    ) -> CallTasks:
        """A personal task of the caller's about `subject`: done at once with `completion`, else open."""
        body = {
            "title": title,
            "task_type_code": task_type_code,
            "subject": subject.as_json(),
            "due_at": due_at.isoformat() if due_at else None,
            "completion": completion.as_json() if completion else None,
        }
        response = await self._send("POST", f"{DELIVERY_API}/internal/tasks", authorization, organization_id, json=body)
        return _call_tasks(response.json())

    async def complete_task(
        self, authorization: str, organization_id: uuid.UUID, task_id: uuid.UUID, subject: SubjectRef, completion: Completion
    ) -> CallTasks:
        """Finish one of the caller's own open tasks about `subject`."""
        body = {"subject": subject.as_json(), **completion.as_json()}
        response = await self._send(
            "POST", f"{DELIVERY_API}/internal/tasks/{task_id}/completion", authorization, organization_id, json=body
        )
        return _call_tasks(response.json())

    async def work_unit_names(self, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Best-effort lookup of project names from Delivery; returns empty map if unavailable."""
        unique_ids = list(dict.fromkeys(ids))
        if not unique_ids:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("id", str(item)) for item in unique_ids)
        try:
            response = await self._http.get(WORK_UNIT_NAMES_PATH, params=params, headers=headers)
        except httpx.HTTPError:
            return {}
        if response.status_code >= 400:
            return {}
        data = response.json().get("data", [])
        return {uuid.UUID(item["id"]): item["name"] for item in data if item.get("id") and item.get("name")}

    async def project_import_statuses(self, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, ImportFacts]:
        """State and counts of project and team imports; an id Delivery does not know (or of another company) is left out.
        Raises DeliveryServiceUnavailableError when Delivery can't answer: a part is never taken as missing then."""
        found: dict[uuid.UUID, ImportFacts] = {}
        unique = list(dict.fromkeys(ids))
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        for start in range(0, len(unique), 200):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(item)) for item in unique[start : start + 200])
            try:
                response = await self._http.get(PROJECT_IMPORT_STATUS_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise DeliveryServiceUnavailableError(IMPORT_STATUS_UNAVAILABLE) from exc
            if response.status_code >= 400:
                raise DeliveryServiceUnavailableError(IMPORT_STATUS_UNAVAILABLE)
            try:
                for item in response.json()["data"]:
                    facts = facts_from(item)
                    found[facts.id] = facts
            except (ValueError, KeyError, TypeError) as exc:
                raise DeliveryServiceUnavailableError(IMPORT_STATUS_UNAVAILABLE) from exc
        return found

    async def contract_project_ids(self, organization_id: uuid.UUID, contract_id: uuid.UUID) -> list[uuid.UUID]:
        """The projects made from a contract. Raises when Delivery can't answer: money is worked out
        from these, so "none" must never stand in for "unknown"."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = {"organization_id": str(organization_id), "contract_id": str(contract_id)}
        try:
            response = await self._http.get(WORK_UNIT_REFS_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise DeliveryServiceUnavailableError() from exc
        if response.status_code >= 400:
            raise DeliveryServiceUnavailableError()
        return [uuid.UUID(item["id"]) for item in response.json().get("data", []) if item.get("id")]

    async def sync_subject_recurring_rules(
        self,
        organization_id: uuid.UUID,
        *,
        subject_type: str,
        subject_id: uuid.UUID,
        target_status: str,
        actor_user_id: Optional[uuid.UUID] = None,
        owner_user_id: Optional[uuid.UUID] = None,
        owning_unit_id: Optional[uuid.UUID] = None,
        items: Optional[list[dict[str, Any]]] = None,
        starts_at: Optional[datetime] = None,
        ends_at: Optional[datetime] = None,
    ) -> list[str]:
        """Idempotently sync recurring task rules for a campaign or other domain record (AD-5)."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        payload: dict[str, Any] = {
            "organization_id": str(organization_id),
            "subject_type": subject_type,
            "subject_id": str(subject_id),
            "target_status": target_status,
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
            "owner_user_id": str(owner_user_id) if owner_user_id else None,
            "owning_unit_id": str(owning_unit_id) if owning_unit_id else None,
            "items": items or [],
            "starts_at": starts_at.isoformat() if starts_at else None,
            "ends_at": ends_at.isoformat() if ends_at else None,
        }
        try:
            response = await self._http.post(RECURRING_SYNC_PATH, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise DeliveryServiceUnavailableError() from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or DeliveryServiceUnavailableError()
        return [str(rid) for rid in response.json().get("rule_ids", [])]

    async def end_contract_work(self, organization_id: uuid.UUID, contract_id: uuid.UUID, end_date: date) -> None:
        """A retainer ends: Delivery stops its projects and their repeating work on that day (B7)."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        payload = {"organization_id": str(organization_id), "end_date": end_date.isoformat()}
        try:
            response = await self._http.put(
                CONTRACT_WORK_END_PATH.format(contract_id=contract_id), json=payload, headers=headers
            )
        except httpx.HTTPError as exc:
            raise DeliveryServiceUnavailableError() from exc
        if response.status_code >= 400:
            raise DeliveryServiceUnavailableError()

    async def _send(
        self, method: str, path: str, authorization: str, organization_id: uuid.UUID, **kwargs: Any
    ) -> httpx.Response:
        headers = {"Authorization": authorization, "X-Organization-Id": str(organization_id)}
        if self._internal_token:
            headers["X-FBOS-Internal-Token"] = self._internal_token
        try:
            response = await self._http.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise DeliveryServiceUnavailableError() from exc

        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or DeliveryServiceUnavailableError()
        return response


def _task_ref(data: Optional[dict[str, Any]]) -> Optional[TaskRef]:
    if not data:
        return None
    return TaskRef(id=uuid.UUID(data["id"]), code=data["code"], title=data["title"], status=data["status"])


def _call_tasks(data: dict[str, Any]) -> CallTasks:
    task = _task_ref(data.get("task"))
    if task is None:
        # Delivery always names the task it finished or made; anything else isn't its answer.
        raise DeliveryServiceUnavailableError()
    return CallTasks(task=task, follow_up_task=_task_ref(data.get("follow_up_task")))
