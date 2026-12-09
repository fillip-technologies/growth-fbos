"""
The one approvals inbox (gap plan C4.1, request R4): everything waiting for the caller's decision,
merged on the server from three reads made in parallel with the caller's own token, so each service
applies its own rules:

- control's GET /approvals/inbox: leave, expenses, quotation discounts, budgets, KPI targets;
- delivery's tasks waiting for the caller's check (reviewer = me, submitted or in review);
- people's role changes whose step waits on the caller (GET /role-changes?awaiting_me=true),
  until role changes move to control (C4.5).

Oldest first. A source that refuses (403) or can't be reached is left out and named in `sources`,
so the rest of the inbox still shows.
"""
import asyncio
from datetime import datetime, timezone
from typing import Any, Optional
import uuid

import httpx

from config import settings
from schemas.inbox import Inbox, InboxRow, InboxSources, PersonRef

CONTROL_INBOX = "/api/control/v1/approvals/inbox"
DELIVERY_TASKS = "/api/delivery/v1/tasks"
PEOPLE_ROLE_CHANGES = "/api/people/v1/role-changes"
PAGE = 100
MAX_ROWS = 500  # per source


class _Source:
    def __init__(self) -> None:
        self.status = "ok"
        self.rows: list[InboxRow] = []
        self.total = 0


def _headers(authorization: str, organization_id: Optional[str]) -> dict[str, str]:
    headers = {"Authorization": authorization}
    if organization_id:
        headers["X-Organization-Id"] = organization_id
    return headers


async def _get(http: httpx.AsyncClient, url: str, headers: dict[str, str], params: Any) -> tuple[str, Any]:
    try:
        response = await http.get(url, headers=headers, params=params, timeout=settings.inbox_timeout_seconds)
    except httpx.HTTPError:
        return "unavailable", None
    if response.status_code in (401, 403):
        return "no_access", None
    if response.status_code >= 400:
        return "unavailable", None
    try:
        return "ok", response.json()
    except ValueError:
        return "unavailable", None


def _utc(moment: datetime) -> datetime:
    """Services answer with and without a zone; a moment without one is UTC."""
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _person(value: Any) -> Optional[PersonRef]:
    if isinstance(value, dict) and value.get("id"):
        return PersonRef(id=value["id"], name=value.get("name"))
    if isinstance(value, str):
        return PersonRef(id=value)
    return None


async def _approvals(http: httpx.AsyncClient, headers: dict[str, str]) -> _Source:
    source = _Source()
    offset = 0
    while offset < MAX_ROWS:
        status, body = await _get(http, settings.control_service_url + CONTROL_INBOX, headers, {"limit": PAGE, "offset": offset})
        if status != "ok":
            source.status = status
            return source
        source.total = int(body.get("total", 0))
        for item in body.get("data", []):
            source.rows.append(InboxRow(
                source="approval", kind=item["kind"], id=item["id"], subject_id=item["subject_id"], title=item["title"],
                requested_by=_person(item.get("requested_by")), requested_at=item["requested_at"],
                amount=item.get("amount"), currency=item.get("currency"), version=item.get("version"),
                step=item.get("step"), link=item.get("link") or "/approvals",
            ))
        offset += PAGE
        if offset >= source.total:
            break
    return source


async def _task_reviews(http: httpx.AsyncClient, headers: dict[str, str]) -> _Source:
    source = _Source()
    cursor: Optional[str] = None
    while len(source.rows) < MAX_ROWS:
        params: list[tuple[str, Any]] = [("reviewer", "me"), ("status", "submitted"), ("status", "in_review"), ("limit", PAGE)]
        if cursor:
            params.append(("cursor", cursor))
        status, body = await _get(http, settings.delivery_service_url + DELIVERY_TASKS, headers, params)
        if status != "ok":
            source.status = status
            return source
        for task in body.get("data", []):
            source.rows.append(InboxRow(
                source="task_review", kind="delivery.task", id=task["id"], subject_id=task["id"],
                title=f"Review: {task['code']} {task['title']}",
                requested_by=_person(task.get("assignee") or task.get("current_performer")),
                requested_at=task.get("updated_at") or task["created_at"], version=str(task.get("version")),
                step="Review", link=f"/tasks/{task['id']}",
            ))
        page = body.get("page") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    source.total = len(source.rows)
    return source


async def _role_changes(http: httpx.AsyncClient, headers: dict[str, str]) -> _Source:
    source = _Source()
    status, body = await _get(http, settings.people_service_url + PEOPLE_ROLE_CHANGES, headers, {"awaiting_me": "true"})
    if status != "ok":
        source.status = status
        return source
    for change in body.get("data", [])[:MAX_ROWS]:
        source.rows.append(InboxRow(
            source="role_change", kind="people.role_change", id=change["id"], subject_id=change["worker_id"],
            title=f"Role change: {change.get('worker_name') or 'an employee'} ({change.get('change_type', '').replace('_', ' ')})",
            requested_by=_person(change.get("requested_by")), requested_at=change["created_at"],
            step=change.get("awaiting_step"), link="/people/role-changes",
        ))
    source.total = len(source.rows)
    return source


async def load_inbox(
    http: httpx.AsyncClient, authorization: str, organization_id: Optional[uuid.UUID], kind: Optional[str], limit: int, offset: int
) -> Inbox:
    headers = _headers(authorization, str(organization_id) if organization_id else None)
    approvals, reviews, changes = await asyncio.gather(
        _approvals(http, headers), _task_reviews(http, headers), _role_changes(http, headers)
    )
    rows = approvals.rows + reviews.rows + changes.rows
    if kind:
        rows = [row for row in rows if row.kind == kind]
        total = len(rows)
    else:
        # Control counts exactly even past the rows read; the other two are counted in full.
        total = max(approvals.total, len(approvals.rows)) + reviews.total + changes.total
    rows.sort(key=lambda row: (_utc(row.requested_at), str(row.id)))
    return Inbox(
        data=rows[offset: offset + limit], total=total, limit=limit, offset=offset,
        sources=InboxSources(approvals=approvals.status, task_reviews=reviews.status, role_changes=changes.status),
    )
