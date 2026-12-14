"""
Ongoing projects (retainers): work sold month by month with no finish line.

A project is ongoing when its type's category is `retainer` (the built-in "Retainer" type, or a
company's own "SMM retainer", "SEO retainer"...). There is no separate flag. An ongoing project
needs no due date, and it is never counted as late: a made-up end date would turn it red.
"""

from datetime import date

from sqlalchemy import ColumnElement, Select, and_, select

from models.work_unit_template import WorkUnitType

ONGOING_CATEGORY = "retainer"


def is_ongoing_type(unit_type: WorkUnitType) -> bool:
    return unit_type.category == ONGOING_CATEGORY


def ongoing_type_ids() -> Select:
    """The ids of every ongoing project type, built-in or a company's own."""
    return select(WorkUnitType.id).where(WorkUnitType.category == ONGOING_CATEGORY)


def late_project(planned_end, work_unit_type_id, today: date) -> ColumnElement[bool]:
    """A project past its due date; never an ongoing one, nor one without a due date."""
    return and_(
        planned_end.is_not(None),
        planned_end < today,
        work_unit_type_id.not_in(ongoing_type_ids()),
    )
