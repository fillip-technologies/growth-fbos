"""
When a payment reminder is due (Money plan step 7.8, P7-g). Days are counted from the due date:
negative before it, 0 on the day, positive after.
"""
from typing import Optional, Sequence

DEFAULT_REMINDER_DAYS = (-3, 0, 3, 7, 14)
# A stage missed by more than this is dropped, so switching reminders on (or a server that was
# down for weeks) doesn't email every old debtor at once.
CATCH_UP_DAYS = 7


def stage_due(days_from_due: int, schedule: Sequence[int]) -> Optional[int]:
    """The latest stage reached, if it was reached recently enough; earlier ones are never sent late."""
    stage = max((day for day in schedule if day <= days_from_due), default=None)
    if stage is None or days_from_due - stage > CATCH_UP_DAYS:
        return None
    return stage


def dunning_level(stage: int, schedule: Sequence[int]) -> int:
    """Which overdue reminder this is: the first one after the due date is level 1."""
    return sum(1 for day in schedule if 0 < day <= stage)
