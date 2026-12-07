"""Performance figures for one person or one team over a period (services/performance.py)."""
import uuid
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel


class PerformanceFigures(BaseModel):
    """
    Counts are over the tasks finished in the period; percentages and averages are null when
    there is nothing to divide by (never a made-up 0 or 100).
    """

    completed: int = 0
    completed_with_due_date: int = 0
    on_time: int = 0  # done on or before the due date it had when it was done
    on_time_pct: Optional[float] = None
    completed_with_original_due_date: int = 0
    on_time_original: int = 0  # done on or before the first due date it was given
    on_time_original_pct: Optional[float] = None
    # Hours from start (else creation) to done; working hours with the `working_hours` setting.
    # Null when nothing was done, when there are too many tasks to time, or the calendar is unknown.
    avg_completion_hours: Optional[float] = None
    reviewed: int = 0  # finished tasks that went through review
    reworked: int = 0  # finished tasks sent back at least once (review_round > 0)
    rework_rate_pct: Optional[float] = None  # reworked / reviewed
    sent_back: int = 0  # times work was sent back in the period (failed reviews, workflow, handover)
    average_rating: Optional[float] = None  # 1-5 review ratings given in the period
    rating_count: int = 0
    # Finished tasks credited to their current assignee because who finished them wasn't recorded.
    attribution_fallbacks: int = 0


class PerformanceScope(BaseModel):
    kind: Literal["person", "team"]
    user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    date_from: date
    date_to: date


class TaskPerformance(PerformanceFigures):
    scope: PerformanceScope
    # The same figures for the period of the same length just before (compare=previous_period).
    previous: Optional[PerformanceFigures] = None


class TeamAverageFigures(BaseModel):
    """A team's figures per person who finished work: no tasks, no people, only averages."""

    people_counted: int = 0
    completed_per_person: Optional[float] = None
    on_time_pct: Optional[float] = None
    on_time_original_pct: Optional[float] = None
    avg_completion_hours: Optional[float] = None
    rework_rate_pct: Optional[float] = None
    average_rating: Optional[float] = None
    # Why the figures are null: "too_few_people" when fewer people worked than the privacy floor.
    reason: Optional[str] = None


class TeamAverage(TeamAverageFigures):
    unit_id: uuid.UUID
    date_from: date
    date_to: date
    previous: Optional[TeamAverageFigures] = None
