"""
What a task's type asks of it: its fields (checked here), its outcomes and its SLA clocks.

Attributes not named by the type's fields pass through unchecked: the organization's custom
fields for tasks (identity's field definitions, installed by vertical packs) live there too,
and delivery can't read their schemas. Keys the service writes itself are refused from callers.

SLA clocks run from the task's creation, as the type's targets for the task's priority say:
around the clock, or, given the team's working calendar (the organization's `working_hours`
setting, services/calendars.py), in working time only. A block that pauses the SLA (`pause_sla`)
stops the resolution clock until the task is unblocked; the pause is counted the same way.
"""

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Union

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TaskAttributesInvalidError
from models.task import Task
from models.task_type_profile import TaskTypeProfile
from schemas.task_types import (
    CUSTOM_ENTRIES_KEY,
    CUSTOM_FIELDS_KEY,
    RESERVED_ATTRIBUTE_KEYS,
    EntrySubField,
    TaskField,
    TaskOutcome,
    TaskTypeBehaviour,
)
from services.work_calendar import WorkCalendar

AT_RISK_PCT = 75.0
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[0-9 ()./-]{5,30}$")
_LONG_TEXT_MAX = 10_000
_TEXT_MAX = 500
_MAX_CUSTOM_FIELDS = 50
_MAX_CUSTOM_NAME = 120
_MAX_ENTRIES = 200
_CUSTOM_FIELD_TYPES = frozenset(
    {"text", "long_text", "number", "integer", "boolean", "date", "datetime", "url", "email", "phone"}
)


@dataclass(frozen=True)
class _ScalarSpec:
    type: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Profile:
    """A task type's behaviour, read once per page of tasks."""

    discipline: str = "general"
    estimation_unit: str = "minutes"
    fields: list[TaskField] = field(default_factory=list)
    outcomes: list[TaskOutcome] = field(default_factory=list)
    response_sla_minutes: dict[str, int] = field(default_factory=dict)
    resolution_sla_minutes: dict[str, int] = field(default_factory=dict)
    review_rounds_included: Optional[int] = None
    archived: bool = False

    def outcome(self, code: str) -> Optional[TaskOutcome]:
        return next((o for o in self.outcomes if o.code == code), None)


DEFAULT_PROFILE = Profile()


def profile_from_row(row: Optional[TaskTypeProfile]) -> Profile:
    if row is None:
        return DEFAULT_PROFILE
    behaviour = TaskTypeBehaviour(
        discipline=row.discipline,
        estimation_unit=row.estimation_unit,
        fields=row.fields or [],
        outcomes=row.outcomes or [],
        response_sla_minutes=row.response_sla_minutes,
        resolution_sla_minutes=row.resolution_sla_minutes,
        review_rounds_included=row.review_rounds_included,
    )
    return Profile(
        discipline=behaviour.discipline,
        estimation_unit=behaviour.estimation_unit,
        fields=behaviour.fields,
        outcomes=behaviour.outcomes,
        response_sla_minutes=dict(behaviour.response_sla_minutes or {}),
        resolution_sla_minutes=dict(behaviour.resolution_sla_minutes or {}),
        review_rounds_included=behaviour.review_rounds_included,
        archived=row.archived,
    )


async def load_profiles(session: AsyncSession, task_type_ids: set[uuid.UUID]) -> dict[uuid.UUID, Profile]:
    """Profiles by task type id; a type without one behaves as a plain task."""
    if not task_type_ids:
        return {}
    rows = (
        await session.execute(select(TaskTypeProfile).where(TaskTypeProfile.task_type_id.in_(task_type_ids)))
    ).scalars()
    found = {row.task_type_id: profile_from_row(row) for row in rows}
    return {type_id: found.get(type_id, DEFAULT_PROFILE) for type_id in task_type_ids}


async def load_profile(session: AsyncSession, task_type_id: uuid.UUID) -> Profile:
    return (await load_profiles(session, {task_type_id}))[task_type_id]


# --- Attributes ----------------------------------------------------------


def _condition_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _matches_condition(value: Any, wanted: list[str]) -> bool:
    """Whether one watched value is among a rule's values; numbers compare by value (1 == "1.0")."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for option in wanted:
            try:
                if float(option) == float(value):
                    return True
            except ValueError:
                continue
        return False
    return _condition_text(value) in wanted


def _is_field_shown(
    definition: Union[TaskField, EntrySubField], values: dict[str, Any], context: Optional[dict[str, Any]] = None
) -> bool:
    rule = definition.show_when
    if rule is None:
        return True
    if rule.input in values and values[rule.input] is not None:
        current = values[rule.input]
    elif context is not None:
        current = context.get(rule.input)
    else:
        current = None
    if _is_empty(current):
        return False
    if isinstance(current, list):
        return any(_matches_condition(item, rule.values) for item in current)
    return _matches_condition(current, rule.values)


def _sub_field_shown(
    sf: EntrySubField,
    row: dict[str, Any],
    sub_keys: set[str],
    task_attrs: dict[str, Any],
    context: Optional[dict[str, Any]],
) -> bool:
    if sf.show_when is None:
        return True
    # Conditions referencing a column of the same entry evaluate solely against that row.
    if sf.show_when.input in sub_keys:
        return _is_field_shown(sf, row, None)
    outer = {**(context or {}), **task_attrs}
    return _is_field_shown(sf, outer, None)


def _clean_custom_fields(raw_items: Any, path_prefix: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if not isinstance(raw_items, list):
        return [], [_issue(path_prefix, "must be a list of custom fields")]
    if len(raw_items) > _MAX_CUSTOM_FIELDS:
        return [], [_issue(path_prefix, f"at most {_MAX_CUSTOM_FIELDS} custom fields allowed")]
    cleaned: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    seen_names: set[str] = set()
    allowed_keys = {"name", "type", "value"}
    for idx, raw in enumerate(raw_items):
        item_path = f"{path_prefix}.{idx}"
        if not isinstance(raw, dict):
            issues.append(_issue(item_path, "must be an object with name and value"))
            continue
        extra = set(raw) - allowed_keys
        if extra:
            issues.append(_issue(item_path, f"unexpected field(s): {', '.join(sorted(extra))}"))
            continue
        raw_name = raw.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            issues.append(_issue(f"{item_path}.name", "enter a custom field name"))
            continue
        name = raw_name.strip()
        if len(name) > _MAX_CUSTOM_NAME:
            issues.append(_issue(f"{item_path}.name", f"must be at most {_MAX_CUSTOM_NAME} characters"))
            continue
        lowered = name.lower()
        if lowered in seen_names:
            issues.append(_issue(f"{item_path}.name", f"'{name}' is used more than once"))
            continue
        seen_names.add(lowered)

        ftype = raw.get("type") or "text"
        if not isinstance(ftype, str) or ftype not in _CUSTOM_FIELD_TYPES:
            issues.append(_issue(f"{item_path}.type", "unsupported custom field type"))
            continue

        value = raw.get("value")
        if not _is_empty(value):
            problem = _value_problem(_ScalarSpec(type=ftype), value)
            if problem:
                issues.append(_issue(f"{item_path}.value", problem))
                continue
            stored_val = value
        else:
            stored_val = None
        cleaned.append({"name": name, "type": ftype, "value": stored_val})
    return cleaned, issues


def _clean_custom_entries(raw_entries: Any) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if not isinstance(raw_entries, list):
        return [], [_issue(CUSTOM_ENTRIES_KEY, "must be a list of entries")]
    if len(raw_entries) > _MAX_ENTRIES:
        return [], [_issue(CUSTOM_ENTRIES_KEY, f"at most {_MAX_ENTRIES} entries allowed")]
    cleaned: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    allowed_keys = {"entry_type", "title", CUSTOM_FIELDS_KEY}
    for idx, raw in enumerate(raw_entries):
        item_path = f"{CUSTOM_ENTRIES_KEY}.{idx}"
        if not isinstance(raw, dict):
            issues.append(_issue(item_path, "each entry must be an object"))
            continue
        extra = set(raw) - allowed_keys
        if extra:
            issues.append(_issue(item_path, f"unexpected field(s): {', '.join(sorted(extra))}"))
            continue

        entry_type = ""
        if raw.get("entry_type") is not None:
            if not isinstance(raw["entry_type"], str):
                issues.append(_issue(f"{item_path}.entry_type", "must be text"))
                continue
            entry_type = raw["entry_type"].strip()
            if len(entry_type) > _MAX_CUSTOM_NAME:
                issues.append(_issue(f"{item_path}.entry_type", f"must be at most {_MAX_CUSTOM_NAME} characters"))
                continue

        title = ""
        if raw.get("title") is not None:
            if not isinstance(raw["title"], str):
                issues.append(_issue(f"{item_path}.title", "must be text"))
                continue
            title = raw["title"].strip()
            if len(title) > 255:
                issues.append(_issue(f"{item_path}.title", "must be at most 255 characters"))
                continue

        raw_cf = raw.get(CUSTOM_FIELDS_KEY)
        if raw_cf is not None:
            cleaned_cf, cf_issues = _clean_custom_fields(raw_cf, f"{item_path}.{CUSTOM_FIELDS_KEY}")
            if cf_issues:
                issues.extend(cf_issues)
                continue
        else:
            cleaned_cf = []

        if not entry_type and not title and not cleaned_cf:
            issues.append(_issue(item_path, "enter an entry type, title or custom fields"))
            continue

        row_out: dict[str, Any] = {CUSTOM_FIELDS_KEY: cleaned_cf}
        if entry_type:
            row_out["entry_type"] = entry_type
        if title:
            row_out["title"] = title
        cleaned.append(row_out)
    return cleaned, issues


def _clean_entries(
    field: TaskField,
    raw_rows: Any,
    *,
    task_attrs: dict[str, Any],
    context: Optional[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if not isinstance(raw_rows, list):
        return [], [_issue(field.key, "must be a list of items")]
    if len(raw_rows) > _MAX_ENTRIES:
        return [], [_issue(field.key, f"at most {_MAX_ENTRIES} items allowed")]
    sub_by_key = {sf.key: sf for sf in field.fields}
    sub_keys = set(sub_by_key)
    cleaned_rows: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    for idx, raw_row in enumerate(raw_rows):
        row_path = f"{field.key}.{idx}"
        if not isinstance(raw_row, dict):
            issues.append(_issue(row_path, "each item must be an object"))
            continue
        cleaned_row: dict[str, Any] = {}
        row_issues: list[dict[str, str]] = []
        # Columns already reported as wrong, so they aren't also reported as missing.
        invalid_keys: set[str] = set()

        if CUSTOM_FIELDS_KEY in raw_row:
            raw_cf = raw_row[CUSTOM_FIELDS_KEY]
            if not _is_empty(raw_cf):
                if not field.allow_custom_fields:
                    row_issues.append(_issue(f"{row_path}.{CUSTOM_FIELDS_KEY}", "this field does not allow custom fields"))
                else:
                    cleaned_cf, cf_issues = _clean_custom_fields(raw_cf, f"{row_path}.{CUSTOM_FIELDS_KEY}")
                    row_issues.extend(cf_issues)
                    if cleaned_cf:
                        cleaned_row[CUSTOM_FIELDS_KEY] = cleaned_cf

        for key, value in raw_row.items():
            if key == CUSTOM_FIELDS_KEY:
                continue
            if key in RESERVED_ATTRIBUTE_KEYS or key == CUSTOM_ENTRIES_KEY:
                row_issues.append(_issue(f"{row_path}.{key}", "is not allowed inside an item"))
                continue
            if _is_empty(value):
                continue
            sf = sub_by_key.get(key)
            if sf is not None:
                problem = _value_problem(sf, value)
                if problem:
                    row_issues.append(_issue(f"{row_path}.{key}", problem))
                    invalid_keys.add(key)
                    continue
            cleaned_row[key] = value

        for sf in field.fields:
            if sf.key in cleaned_row or sf.key in invalid_keys:
                continue
            if sf.required and _sub_field_shown(sf, raw_row, sub_keys, task_attrs, context):
                row_issues.append(_issue(f"{row_path}.{sf.key}", f"{sf.label} is required"))

        if not cleaned_row and not row_issues:
            row_issues.append(_issue(row_path, "enter at least one field in this item"))

        if row_issues:
            issues.extend(row_issues)
        else:
            cleaned_rows.append(cleaned_row)
    return cleaned_rows, issues


def clean_attributes(
    fields: list[TaskField],
    attributes: Optional[dict],
    *,
    enforce_required: bool,
    context: Optional[dict[str, Any]] = None,
    state: Optional[dict[str, Any]] = None,
) -> dict:
    """
    The caller's attributes checked against the type's fields: values of the right kind, no
    reserved keys and, when `enforce_required`, every visible required field present. An empty
    value (None, "", []) means "not set" and is dropped. Raises TaskAttributesInvalidError listing
    every problem at once.
    """
    full_state = dict(state if state is not None else (attributes or {}))
    by_key = {f.key: f for f in fields}
    cleaned: dict[str, Any] = {}
    issues: list[dict[str, str]] = []
    for key, value in (attributes or {}).items():
        if key in RESERVED_ATTRIBUTE_KEYS:
            issues.append(_issue(key, "is set by the service itself"))
            continue
        if _is_empty(value):
            continue
        if key == CUSTOM_FIELDS_KEY:
            cleaned_cf, cf_issues = _clean_custom_fields(value, CUSTOM_FIELDS_KEY)
            if cf_issues:
                issues.extend(cf_issues)
            else:
                cleaned[key] = cleaned_cf
            continue
        if key == CUSTOM_ENTRIES_KEY:
            cleaned_ce, ce_issues = _clean_custom_entries(value)
            if ce_issues:
                issues.extend(ce_issues)
            else:
                cleaned[key] = cleaned_ce
            continue
        definition = by_key.get(key)
        if definition is not None and definition.type == "entries":
            cleaned_rows, entry_issues = _clean_entries(
                definition, value, task_attrs=full_state, context=context
            )
            if entry_issues:
                issues.extend(entry_issues)
            else:
                cleaned[key] = cleaned_rows
            continue
        problem = _value_problem(definition, value) if definition else None
        if problem:
            issues.append(_issue(key, problem))
            continue
        cleaned[key] = value
    if enforce_required:
        issues.extend(
            _issue(f.key, f"{f.label} is required")
            for f in fields
            if f.required and _is_field_shown(f, full_state, context) and f.key not in cleaned
        )
    if issues:
        raise TaskAttributesInvalidError(issues)
    return cleaned


def merge_attributes(
    stored: dict,
    changes: dict,
    fields: list[TaskField],
    *,
    context: Optional[dict[str, Any]] = None,
) -> dict:
    """
    `changes` applied over the stored attributes: an empty value removes the key. Refuses to
    remove a visible field the type requires. Returns the new attributes.
    """
    removed = {key for key, value in changes.items() if _is_empty(value)}
    non_empty_changes = {k: v for k, v in changes.items() if k not in removed}
    preview = {k: v for k, v in stored.items() if k not in removed}
    preview.update(non_empty_changes)
    cleaned = clean_attributes(fields, non_empty_changes, enforce_required=False, context=context, state=preview)
    blocked_removals = [
        f for f in fields if f.required and f.key in removed and _is_field_shown(f, preview, context)
    ]
    reserved_removals = removed & RESERVED_ATTRIBUTE_KEYS
    issues = [_issue(f.key, f"{f.label} is required") for f in blocked_removals]
    issues += [_issue(key, "is set by the service itself") for key in sorted(reserved_removals)]
    if issues:
        raise TaskAttributesInvalidError(issues)
    merged = {k: v for k, v in stored.items() if k not in removed}
    merged.update(cleaned)
    return merged


def missing_on_submit(
    fields: list[TaskField],
    attributes: dict,
    *,
    context: Optional[dict[str, Any]] = None,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for f in fields:
        if not _is_field_shown(f, attributes, context):
            continue
        val = attributes.get(f.key)
        if f.required_on_submit and _is_empty(val):
            issues.append(_issue(f.key, f"{f.label} is needed before submitting"))
            continue
        if f.type == "entries" and isinstance(val, list):
            sub_keys = {sf.key for sf in f.fields}
            for idx, row in enumerate(val):
                if not isinstance(row, dict):
                    continue
                for sf in f.fields:
                    if (
                        sf.required_on_submit
                        and _sub_field_shown(sf, row, sub_keys, attributes, context)
                        and _is_empty(row.get(sf.key))
                    ):
                        issues.append(
                            _issue(f"{f.key}.{idx}.{sf.key}", f"{sf.label} is needed before submitting (item {idx + 1})")
                        )
    return issues


def carried_attributes(fields: list[TaskField], attributes: dict) -> dict:
    """What a follow-up inherits: the context fields (who to call, where), not what the last touch recorded."""
    return {
        f.key: attributes[f.key]
        for f in fields
        if not f.required_on_submit and f.key in attributes and f.type not in ("long_text", "entries")
    }


def _issue(key: str, problem: str) -> dict[str, str]:
    return {"field": f"attributes.{key}", "issue": problem}


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _value_problem(definition: Union[TaskField, EntrySubField, _ScalarSpec], value: Any) -> Optional[str]:
    """Why `value` doesn't fit the field, or None."""
    kind = definition.type
    if kind in ("text", "long_text"):
        limit = _LONG_TEXT_MAX if kind == "long_text" else _TEXT_MAX
        if not isinstance(value, str):
            return "must be text"
        return f"must be at most {limit} characters" if len(value) > limit else None
    if kind == "number":
        return None if _is_number(value) else "must be a number"
    if kind == "integer":
        return None if _is_number(value) and float(value).is_integer() else "must be a whole number"
    if kind == "boolean":
        return None if isinstance(value, bool) else "must be yes or no"
    if kind == "date":
        return None if _parses(value, date.fromisoformat) else "must be a date (YYYY-MM-DD)"
    if kind == "datetime":
        return None if _parses(value, datetime.fromisoformat) else "must be a date and time"
    if kind == "choice":
        return None if value in definition.options else f"must be one of: {', '.join(definition.options)}"
    if kind == "multi_choice":
        valid = isinstance(value, list) and all(item in definition.options for item in value)
        return None if valid else f"must be a list taken from: {', '.join(definition.options)}"
    if kind == "url":
        valid = isinstance(value, str) and value.startswith(("https://", "http://")) and len(value) <= 2000
        return None if valid else "must be a web link starting with http:// or https://"
    if kind == "email":
        return None if isinstance(value, str) and _EMAIL_RE.match(value) else "must be an email address"
    if kind == "phone":
        return None if isinstance(value, str) and _PHONE_RE.match(value) else "must be a phone number"
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parses(value: Any, parse) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parse(value)
    except ValueError:
        return False
    return True


# --- SLA -------------------------------------------------------------------


def as_utc(moment: datetime) -> datetime:
    """Stored timestamps come back without a zone on some drivers; they are UTC."""
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def clock_minutes(start: datetime, end: datetime, calendar: Optional[WorkCalendar] = None) -> float:
    """Minutes from `start` to `end`: working minutes on `calendar`, else every minute."""
    if calendar is not None:
        return calendar.minutes_between(as_utc(start), as_utc(end))
    return (as_utc(end) - as_utc(start)).total_seconds() / 60


def clock_add(start: datetime, minutes: float, calendar: Optional[WorkCalendar] = None) -> datetime:
    """When `minutes` from `start` run out: working minutes on `calendar`, else every minute."""
    if calendar is not None:
        return calendar.add_minutes(as_utc(start), minutes)
    return as_utc(start) + timedelta(minutes=minutes)


def resolution_due_at(
    created_at: datetime, profile: Profile, priority: str, paused_minutes: int = 0, calendar: Optional[WorkCalendar] = None
) -> Optional[datetime]:
    target = profile.resolution_sla_minutes.get(priority)
    if not target:
        return None
    return clock_add(created_at, target + paused_minutes, calendar)


def paused_minutes(task: Task, until: datetime, calendar: Optional[WorkCalendar] = None) -> int:
    """Minutes the resolution clock has been paused, including a pause still running."""
    attributes = task.attributes or {}
    total = int(attributes.get("sla_paused_minutes") or 0)
    since = attributes.get("sla_paused_since")
    if since:
        total += max(0, int(clock_minutes(datetime.fromisoformat(since), until, calendar)))
    return total


def resolution_sla(task: Task, profile: Profile, now: datetime, calendar: Optional[WorkCalendar] = None) -> Optional[dict]:
    target = profile.resolution_sla_minutes.get(task.priority)
    if not target or task.status == "cancelled":
        return None
    finished_at = as_utc(task.completed_at) if task.status == "done" and task.completed_at else None
    paused = paused_minutes(task, finished_at or now, calendar)
    due_at = clock_add(task.created_at, target + paused, calendar)
    elapsed = clock_minutes(task.created_at, finished_at or now, calendar) - paused
    consumed = round(max(0.0, elapsed) / target * 100, 1)
    if finished_at:
        state = "met" if finished_at <= due_at else "breached_closed"
    elif (task.attributes or {}).get("sla_paused_since"):
        state = "paused"
    else:
        state = _running_state(consumed)
    return {
        "kind": "resolution", "state": state, "due_at": due_at, "consumed_pct": consumed, "target_minutes": target,
        "paused_minutes": paused, "working_hours": calendar is not None,
    }


def responded_at_of(task: Task) -> Optional[datetime]:
    """When the task was first picked up (started); a task done without being started, when it was done."""
    responded = (task.attributes or {}).get("responded_at")
    if responded:
        return as_utc(datetime.fromisoformat(responded))
    if task.status == "done" and task.completed_at:
        return as_utc(task.completed_at)
    return None


def response_sla(task: Task, profile: Profile, now: datetime, calendar: Optional[WorkCalendar] = None) -> Optional[dict]:
    """Time to first response: the task is started (picked up) within the target."""
    target = profile.response_sla_minutes.get(task.priority)
    if not target or task.status == "cancelled":
        return None
    created_at = as_utc(task.created_at)
    due_at = clock_add(created_at, target, calendar)
    responded_at = responded_at_of(task)
    elapsed = clock_minutes(created_at, responded_at or now, calendar)
    consumed = round(max(0.0, elapsed) / target * 100, 1)
    if responded_at:
        state = "met" if responded_at <= due_at else "breached_closed"
    else:
        state = _running_state(consumed)
    return {
        "kind": "response", "state": state, "due_at": due_at, "consumed_pct": consumed, "target_minutes": target,
        "paused_minutes": 0, "working_hours": calendar is not None,
    }


def stage_sla(
    task: Task, target: Optional[int], entered_at: datetime, paused_base: Optional[int], now: datetime,
    calendar: Optional[WorkCalendar] = None,
) -> Optional[dict]:
    """A workflow stage's own clock (B13): from entering the stage, less the pauses since then."""
    if not target or task.status in ("done", "cancelled"):
        return None
    started = as_utc(entered_at)
    paused = max(0, paused_minutes(task, now, calendar) - int(paused_base or 0))
    due_at = clock_add(started, target + paused, calendar)
    elapsed = clock_minutes(started, now, calendar) - paused
    consumed = round(max(0.0, elapsed) / target * 100, 1)
    state = "paused" if (task.attributes or {}).get("sla_paused_since") else _running_state(consumed)
    return {
        "kind": "stage", "state": state, "due_at": due_at, "consumed_pct": consumed, "target_minutes": target,
        "paused_minutes": paused, "working_hours": calendar is not None, "started_at": started,
    }


def _running_state(consumed_pct: float) -> str:
    if consumed_pct >= 100:
        return "breached"
    return "at_risk" if consumed_pct >= AT_RISK_PCT else "running"
