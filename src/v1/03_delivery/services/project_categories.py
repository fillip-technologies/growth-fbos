"""
Project detail category linked tasks (PD-4 / W4):
- Triggers "Fill {category} for {project}" (`delivery.project.category`) at project creation or handover
  for every category that specifies a `team_unit_id` (and applies to the project's kind),
  unless all required fields of that category are already filled.
- Closes the linked task automatically (`category_filled`) once the category's required fields
  are filled on create, full update, or single-category save (PD-2).
- Prefetches form schemas, org unit paths, and unit heads BEFORE opening DB writes so zero
  outbound HTTP calls occur inside a database transaction.
"""

from dataclasses import dataclass, field
import logging
from typing import Any, Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DeliveryServiceError
from models.work_unit import WorkUnit
from schemas.linked_tasks import LinkedTaskCloseRequest, LinkedTaskSubject, LinkedTaskUpsertRequest

logger = logging.getLogger("delivery.project_categories")

EVENT_KEY = "delivery.project.category"


def category_link_key(work_unit_id: uuid.UUID, category_key: str) -> str:
    return f"delivery.project:{work_unit_id}:category:{category_key}"


def _is_empty(val: Any) -> bool:
    if val is None or val == "":
        return True
    if isinstance(val, (list, dict)) and len(val) == 0:
        return True
    return False


def is_category_filled(
    category_key: str,
    fields: list[dict[str, Any]],
    attributes: Optional[dict[str, Any]],
) -> bool:
    """True when the card has fields and every required field (or all fields if none marked required) is filled."""
    cat_fields = [f for f in fields if isinstance(f, dict) and f.get("category") == category_key]
    if not cat_fields:
        return False
    required = [f for f in cat_fields if f.get("required")]
    targets = required if required else cat_fields
    attrs = attributes or {}
    return all(not _is_empty(attrs.get(f["key"])) for f in targets)


def _category_applies_to_kind(cat: dict[str, Any], work_unit_type_code: Optional[str]) -> bool:
    kinds = cat.get("show_for_kinds") or []
    if not kinds or not work_unit_type_code:
        return True
    return work_unit_type_code in kinds


@dataclass
class PrefetchedCategoryContext:
    """In-memory Identity snapshot fetched outside any database write transaction."""

    form: dict[str, Any] = field(default_factory=lambda: {"categories": [], "fields": []})
    units: dict[uuid.UUID, Any] = field(default_factory=dict)
    heads: dict[uuid.UUID, list[uuid.UUID]] = field(default_factory=dict)
    people_rows: list[Any] = field(default_factory=list)


class _PrefetchedPeopleAdapter:
    """Implements the PeopleDirectory interface using pre-fetched snapshots (zero HTTP inside TX)."""

    def __init__(self, base_people: Any, ctx: PrefetchedCategoryContext) -> None:
        self._base = base_people
        self._ctx = ctx

    async def org_units(self, organization_id: uuid.UUID, unit_ids: Optional[list[uuid.UUID]] = None) -> dict[uuid.UUID, Any]:
        if unit_ids is None:
            return dict(self._ctx.units)
        return {uid: self._ctx.units[uid] for uid in unit_ids if uid in self._ctx.units}

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[uuid.UUID]:
        return list(self._ctx.heads.get(unit_id, []))

    async def people(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[Any]:
        rows = self._ctx.people_rows
        if user_id is not None:
            return [p for p in rows if p.id == user_id]
        if unit_id is not None:
            return [p for p in rows if p.home_unit_id == unit_id]
        return rows

    async def form_fields(self, organization_id: uuid.UUID, object_type: str = "work.work_unit") -> dict[str, Any]:
        return self._ctx.form


async def prefetch_category_context(
    people: Any,
    organization_id: uuid.UUID,
    extra_unit_ids: Optional[list[uuid.UUID]] = None,
) -> Optional[PrefetchedCategoryContext]:
    """Fetch Identity form categories + team heads + unit paths BEFORE starting DB writes."""
    if people is None:
        return None
    try:
        form = await people.form_fields(organization_id, "work.work_unit")
    except DeliveryServiceError as exc:
        logger.warning("Skipping form category task sync (Identity form lookup unavailable): %s", exc.message)
        return None

    categories = [c for c in (form.get("categories") or []) if isinstance(c, dict)]
    unit_ids: list[uuid.UUID] = []
    for uid in extra_unit_ids or []:
        if uid is not None and uid not in unit_ids:
            unit_ids.append(uid)
    for cat in categories:
        raw_tid = cat.get("team_unit_id")
        if raw_tid:
            try:
                tid = uuid.UUID(str(raw_tid))
                if tid not in unit_ids:
                    unit_ids.append(tid)
            except ValueError:
                continue

    if not any(c.get("team_unit_id") for c in categories) and not extra_unit_ids:
        return PrefetchedCategoryContext(form=form)

    units: dict[uuid.UUID, Any] = {}
    heads: dict[uuid.UUID, list[uuid.UUID]] = {}
    people_rows: list[Any] = []
    if unit_ids:
        try:
            units = await people.org_units(organization_id, unit_ids)
        except DeliveryServiceError:
            units = {}
    for uid in unit_ids:
        try:
            heads[uid] = await people.unit_heads(organization_id, uid)
        except DeliveryServiceError:
            heads[uid] = []
    try:
        people_rows = await people.people(organization_id)
    except DeliveryServiceError:
        people_rows = []
    return PrefetchedCategoryContext(form=form, units=units, heads=heads, people_rows=people_rows)


async def sync_project_category_tasks(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit: WorkUnit,
    work_unit_type_code: Optional[str],
    ctx: Optional[PrefetchedCategoryContext],
    *,
    actor_user_id: Optional[uuid.UUID] = None,
    only_category_key: Optional[str] = None,
    target_unit_id: Optional[uuid.UUID] = None,
    create_missing: bool = True,
) -> None:
    """Create or close team-owned category fill tasks matching `work_unit.attributes`."""
    if ctx is None:
        return
    categories = [c for c in (ctx.form.get("categories") or []) if isinstance(c, dict) and c.get("key")]
    if not categories:
        return
    from services.linked_tasks import close_linked_task, upsert_linked_task

    fields = [f for f in (ctx.form.get("fields") or []) if isinstance(f, dict) and f.get("key")]
    adapter = _PrefetchedPeopleAdapter(None, ctx)
    attrs = work_unit.attributes or {}

    for cat in categories:
        cat_key = str(cat["key"])
        if only_category_key is not None and cat_key != only_category_key:
            continue
        raw_tid = cat.get("team_unit_id")
        if not raw_tid:
            continue
        try:
            team_unit_id = uuid.UUID(str(raw_tid))
        except ValueError:
            continue
        if target_unit_id is not None and team_unit_id != target_unit_id:
            continue
        if not _category_applies_to_kind(cat, work_unit_type_code):
            continue

        link_key = category_link_key(work_unit.id, cat_key)
        cat_label = str(cat.get("label") or cat_key).strip()
        if is_category_filled(cat_key, fields, attrs):
            await close_linked_task(
                session,
                LinkedTaskCloseRequest(
                    organization_id=org_id,
                    link_key=link_key,
                    outcome="category_filled",
                    actor_user_id=actor_user_id,
                    note=f"Required fields for '{cat_label}' were filled.",
                ),
            )
        elif create_missing:
            cat_desc = cat.get("description")
            await upsert_linked_task(
                session,
                LinkedTaskUpsertRequest(
                    organization_id=org_id,
                    link_key=link_key,
                    event_key=EVENT_KEY,
                    title=f"Fill {cat_label} for {work_unit.name}",
                    description=str(cat_desc) if cat_desc else f"Fill the '{cat_label}' details for {work_unit.name}.",
                    task_type_code="task",
                    subject=LinkedTaskSubject(type="work.work_unit", id=work_unit.id),
                    owning_unit_id=team_unit_id,
                    assignee_rule={"type": "unit_head", "unit_id": str(team_unit_id)},
                    due_in_days=3,
                    created_by=actor_user_id,
                ),
                people=adapter,
            )
