"""
What a workflow stage needs before a task moves on from it (B6): its own checklist items and its
required documents (Stage.checklist, Stage.evidence).

- Entering the stage makes its checklist items on the task, tagged with the stage and this run
  (ChecklistItem.stage_code, .stage_run_id). Coming back to the stage (a send-back) makes them
  again for the new run, open; the earlier run's items stay as they were, as its history.
- Moving on is refused while a mandatory item of this run is open, or while a mandatory
  document isn't attached to the task since the run began (checked with the documents service;
  when it can't answer, the move is refused, never let through).
- Going back to an earlier stage, or to a cancelled end, is never held up by them.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DocumentsUnavailableError
from models.task import ChecklistItem, Task
from models.workflow_instance import StageRun
from models.workflow_stage import Stage
from services import documents_client
from services.task_profiles import as_utc

# How the documents service knows a task's files: it sends each record type to the service its
# first part names (delivery), and the console attaches a task's files as "delivery.task".
DOCUMENTS_TASK_SUBJECT = "delivery.task"


async def add_stage_items(session: AsyncSession, task: Task, stage: Stage, run: StageRun) -> None:
    """The stage's checklist on the task, open, for this run."""
    items = stage.checklist or []
    if not items:
        return
    last = await session.scalar(select(func.max(ChecklistItem.seq)).where(ChecklistItem.task_id == task.id)) or 0
    for offset, item in enumerate(items, start=1):
        session.add(ChecklistItem(
            task_id=task.id, seq=last + offset, text=item["text"], mandatory=item.get("mandatory", True),
            stage_code=stage.code, stage_run_id=run.id,
        ))
    await session.flush()


def moves_on(from_stage: Stage, to_stage: Stage) -> bool:
    """Whether the step takes the task forward (not back to an earlier stage, nor to a cancelled end)."""
    if to_stage.status_category == "cancelled":
        return False
    return to_stage.stage_type == "end" or to_stage.seq > from_stage.seq


async def leaving_issues(session: AsyncSession, task: Task, from_stage: Stage, from_run: StageRun, to_stage: Stage) -> list[str]:
    """What keeps the task from moving on from `from_stage` to `to_stage`; empty when nothing does."""
    if not moves_on(from_stage, to_stage):
        return []
    issues = []
    open_items = await session.scalar(
        select(func.count()).select_from(ChecklistItem).where(
            ChecklistItem.stage_run_id == from_run.id,
            ChecklistItem.mandatory == True,  # noqa: E712
            ChecklistItem.done_at.is_(None),
        )
    )
    if open_items:
        issues.append(f"{open_items} required item(s) of '{from_stage.name}' still open")
    missing = await _missing_documents(task, from_stage, as_utc(from_run.entered_at) if from_run.entered_at else None)
    if missing:
        issues.append(missing)
    return issues


async def _missing_documents(task: Task, stage: Stage, since: Optional[datetime]) -> Optional[str]:
    required = [e for e in (stage.evidence or []) if e.get("mandatory", True)]
    if not required:
        return None
    source = documents_client.current()
    if source is None:
        return "The required documents can't be checked right now"
    try:
        attached = await source.subject_documents(task.organization_id, DOCUMENTS_TASK_SUBJECT, task.id, since)
    except DocumentsUnavailableError:
        return "The required documents can't be checked right now"
    categories = {doc.category_code for doc in attached}
    labels = [e["label"] for e in required if e["document_category_code"] not in categories]
    if not labels:
        return None
    return f"Attach to the task while in '{stage.name}': " + ", ".join(labels)
