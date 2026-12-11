"""
Unified My Work screen aggregator (T5-5 / W-T1):
Merges the signed-in caller's open tasks (Delivery), pending task reviews (Delivery),
and live approvals/role-change decisions (Control & People) with the caller's own token.
Approvals and task reviews are ALWAYS read live, never copied into tasks.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, Optional
import uuid

import httpx

from config import settings
from schemas.my_work import MyWorkCounts, MyWorkItem, MyWorkResponse, MyWorkSource, MyWorkSources
from services.approvals_inbox import (
    DELIVERY_TASKS,
    MAX_ROWS,
    PAGE,
    _approvals,
    _get,
    _headers,
    _person,
    _role_changes,
    _Source,
    _task_reviews,
)

# Delivery's review task (services/review_tasks.py): the reviewer's own task for one review.
REVIEW_TASK_EVENT = "delivery.task.review"

OPEN_WORK_STATUSES = ("draft", "open", "assigned", "in_progress", "blocked", "rework")

_RECORD_ROUTES: dict[str, tuple[str, str]] = {
    "revenue.lead": ("/leads/", "Lead"),
    "revenue.opportunity": ("/opportunities/", "Opportunity"),
    "revenue.quotation": ("/quotations/", "Quotation"),
    "revenue.contract": ("/contracts/", "Contract"),
    "revenue.client": ("/customers/", "Customer"),
    "revenue.campaign": ("/marketing/campaigns/", "Campaign"),
    "revenue.ad_campaign": ("/marketing/campaigns/", "Campaign"),
    "commercial.lead": ("/leads/", "Lead"),
    "commercial.opportunity": ("/opportunities/", "Opportunity"),
    "commercial.quotation": ("/quotations/", "Quotation"),
    "commercial.contract": ("/contracts/", "Contract"),
    "work.work_unit": ("/projects/", "Project"),
    "delivery.work_unit": ("/projects/", "Project"),
    "people.requisition": ("/recruitment?opening=", "Job opening"),
    "people.interview": ("/recruitment?interview=", "Interview"),
    "people.offer": ("/recruitment?offer=", "Offer"),
    "people.worker": ("/employees/", "Employee"),
    "identity.user": ("/users/", "User"),
}


def classify_task_source(task: dict[str, Any]) -> tuple[MyWorkSource, str, Optional[str], Optional[str]]:
    subject = task.get("subject") or {}
    sub_type = str(subject.get("type") or "").strip().lower()
    sub_id = str(subject.get("id") or "")
    link_key = str(task.get("link_key") or "").strip().lower()

    if sub_type.startswith(("revenue.", "commercial.", "billing.")) or link_key.startswith("revenue."):
        source: MyWorkSource = "sales"
    elif sub_type.startswith(("people.", "identity.")) or link_key.startswith(("people.", "identity.")):
        source = "hiring"
    else:
        source = "projects"

    automatic_event = (task.get("attributes") or {}).get("automatic_event")
    if automatic_event == "people.job_description.accept":
        return source, f"/tasks/{task['id']}", "/people/my-job", "My job"
    if automatic_event == REVIEW_TASK_EVENT and sub_id:
        # A reviewer's review task: the record is the task they check.
        return source, f"/tasks/{task['id']}", f"/tasks/{sub_id}", "Task to review"

    route_info = _RECORD_ROUTES.get(sub_type)
    record_link = f"{route_info[0]}{sub_id}" if route_info and sub_id else None
    record_label = route_info[1] if route_info else None
    return source, f"/tasks/{task['id']}", record_link, record_label


def _sort_key(item: MyWorkItem) -> tuple[int, datetime, str]:
    # Items with a due date (including overdue) come first, nearest due ascending; then undated newest first.
    if item.due is not None:
        dt = item.due.replace(tzinfo=timezone.utc) if item.due.tzinfo is None else item.due.astimezone(timezone.utc)
        return (0, dt, str(item.id))
    fallback = item.requested_at or datetime.max.replace(tzinfo=timezone.utc)
    if fallback.tzinfo is None:
        fallback = fallback.replace(tzinfo=timezone.utc)
    return (1, fallback, str(item.id))


async def _open_tasks(http: httpx.AsyncClient, headers: dict[str, str]) -> tuple[_Source, list[MyWorkItem]]:
    source = _Source()
    items: list[MyWorkItem] = []
    cursor: Optional[str] = None
    while len(items) < MAX_ROWS:
        params: list[tuple[str, Any]] = [("assignee", "me"), ("limit", PAGE)]
        for st in OPEN_WORK_STATUSES:
            params.append(("status", st))
        if cursor:
            params.append(("cursor", cursor))
        status, body = await _get(http, settings.delivery_service_url + DELIVERY_TASKS, headers, params)
        if status != "ok":
            source.status = status
            return source, []
        for task in body.get("data", []):
            work_source, task_link, record_link, record_label = classify_task_source(task)
            subject = task.get("subject") or {}
            items.append(
                MyWorkItem(
                    kind="delivery.task",
                    source=work_source,
                    id=task["id"],
                    subject_type=str(subject.get("type") or "task.task"),
                    subject_id=subject.get("id") or task["id"],
                    code=task.get("code"),
                    status=task.get("status"),
                    priority=task.get("priority"),
                    title=task["title"],
                    due=task.get("due_at"),
                    requested_at=task.get("created_at"),
                    requested_by=_person(task.get("created_by")),
                    version=str(task["version"]) if task.get("version") is not None else None,
                    link=task_link,
                    record_link=record_link,
                    record_label=record_label,
                    can_decide=False,
                )
            )
        page = body.get("page") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    return source, items


async def load_my_work(
    http: httpx.AsyncClient,
    authorization: str,
    organization_id: Optional[uuid.UUID],
    source_filter: Optional[MyWorkSource],
    limit: int,
    offset: int,
) -> MyWorkResponse:
    headers = _headers(authorization, str(organization_id) if organization_id else None)
    (tasks_src, task_items), approvals_src, reviews_src, changes_src = await asyncio.gather(
        _open_tasks(http, headers),
        _approvals(http, headers),
        _task_reviews(http, headers),
        _role_changes(http, headers),
    )

    # A review the caller already has as a review task is listed once: as that task.
    reviewing = {
        str(item.subject_id) for item in task_items if item.record_label == "Task to review" and item.subject_id
    }
    review_rows = [row for row in reviews_src.rows if str(row.subject_id) not in reviewing]
    decision_items: list[MyWorkItem] = []
    for row in [*approvals_src.rows, *review_rows, *changes_src.rows]:
        decision_items.append(
            MyWorkItem(
                kind=row.kind,
                source="decisions",
                id=row.id,
                subject_type=row.kind,
                subject_id=row.subject_id,
                title=row.title,
                due=row.requested_at,
                requested_at=row.requested_at,
                requested_by=row.requested_by,
                amount=row.amount,
                currency=row.currency,
                version=row.version,
                step=row.step,
                link=row.link,
                can_decide=(row.source == "approval"),
            )
        )

    all_items = [*task_items, *decision_items]
    counts = MyWorkCounts(
        all=len(all_items),
        sales=sum(1 for i in all_items if i.source == "sales"),
        hiring=sum(1 for i in all_items if i.source == "hiring"),
        projects=sum(1 for i in all_items if i.source == "projects"),
        decisions=len(decision_items),
    )

    filtered = [i for i in all_items if source_filter is None or i.source == source_filter]
    filtered.sort(key=_sort_key)
    total = len(filtered)

    return MyWorkResponse(
        data=filtered[offset : offset + limit],
        total=total,
        limit=limit,
        offset=offset,
        counts=counts,
        sources=MyWorkSources(
            tasks=tasks_src.status,
            approvals=approvals_src.status,
            task_reviews=reviews_src.status,
            role_changes=changes_src.status,
        ),
    )
