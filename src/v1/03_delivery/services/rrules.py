"""
Recurrence rules (RFC 5545 RRULE, read by python-dateutil), in the rule's own time zone: "every
Monday at 09:00" means 09:00 where the rule is kept, in every season.

A series begins at its start (the RRULE's DTSTART), so INTERVAL and COUNT keep their place
however often it is read. An UNTIL may be given in UTC (`...Z`, as RFC 5545 asks) or in the
rule's own time; a date alone runs to the end of that day. Rules repeating more often than
hourly are refused: a task every minute is a mistake, and reading such a series back to its
start would be slow.
"""
from dataclasses import dataclass
from datetime import datetime, time, timezone
import re
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import MINUTELY, SECONDLY, rrule, rrulestr

# An UNTIL with no "Z": the whole value, up to the next part or the end.
_LOCAL_UNTIL = re.compile(r"UNTIL=(\d{8})(?:T(\d{6}))?(?=;|\s*$)")


def _utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _until_in_utc(text: str, zone: ZoneInfo) -> str:
    """An UNTIL in the rule's own time, given in UTC instead (dateutil asks it of a zoned series)."""

    def in_utc(found: re.Match) -> str:
        day = datetime.strptime(found.group(1), "%Y%m%d").date()
        clock = datetime.strptime(found.group(2), "%H%M%S").time() if found.group(2) else time(23, 59, 59)
        moment = datetime.combine(day, clock, tzinfo=zone).astimezone(timezone.utc)
        return f"UNTIL={moment:%Y%m%dT%H%M%S}Z"

    return _LOCAL_UNTIL.sub(in_utc, text)


@dataclass(frozen=True)
class Series:
    rule: rrule
    zone: ZoneInfo

    def _local(self, moment: datetime) -> datetime:
        return _utc(moment).astimezone(self.zone)

    @staticmethod
    def _back(found: Optional[datetime]) -> Optional[datetime]:
        return found.astimezone(timezone.utc) if found is not None else None

    def first_from(self, moment: datetime) -> Optional[datetime]:
        """The first occurrence at or after `moment`."""
        return self._back(self.rule.after(self._local(moment), inc=True))

    def last_until(self, moment: datetime) -> Optional[datetime]:
        """The latest occurrence at or before `moment`."""
        return self._back(self.rule.before(self._local(moment), inc=True))

    def next_after(self, moment: datetime) -> Optional[datetime]:
        """The first occurrence strictly after `moment`."""
        return self._back(self.rule.after(self._local(moment), inc=False))


def series(text: str, start: datetime, timezone_name: str) -> Series:
    """The series a rule describes from `start`; ValueError when the rule or its time zone isn't valid."""
    try:
        zone = ZoneInfo(timezone_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown time zone {timezone_name!r}") from exc
    dtstart = _utc(start).astimezone(zone).replace(microsecond=0)
    parsed = rrulestr(_until_in_utc(text, zone), dtstart=dtstart)
    if not isinstance(parsed, rrule):
        raise ValueError("Give one RRULE")
    # dateutil keeps the frequency only on this attribute.
    if parsed._freq in (SECONDLY, MINUTELY):
        raise ValueError("Rules may repeat at most hourly")
    return Series(rule=parsed, zone=zone)


class ShortMonthRuleError(ValueError):
    """Raised when a monthly rule targets day 29/30/31 without clamping or explicit skip confirmation."""


def _parse_rrule_parts(text: Optional[str]) -> dict[str, str]:
    if not text:
        return {}
    cleaned = text.strip()
    if cleaned.upper().startswith("RRULE:"):
        cleaned = cleaned[6:]
    parts: dict[str, str] = {}
    for token in cleaned.split(";"):
        if "=" not in token:
            continue
        k, v = token.split("=", 1)
        parts[k.strip().upper()] = v.strip()
    return parts


def validate_short_months(text: Optional[str], *, skip_short_months: bool = False) -> None:
    """Refuse bare FREQ=MONTHLY with BYMONTHDAY 29/30/31 unless clamped via BYSETPOS=-1 or skip_short_months=True."""
    if not text or skip_short_months:
        return
    parts = _parse_rrule_parts(text)
    if parts.get("FREQ", "").upper() != "MONTHLY":
        return
    raw_days = parts.get("BYMONTHDAY")
    if not raw_days:
        return
    try:
        days = [int(token) for token in raw_days.split(",") if token.strip()]
    except ValueError:
        return
    short_targets = [d for d in days if d in (29, 30, 31)]
    if not short_targets:
        return
    raw_pos = parts.get("BYSETPOS", "")
    setpos = {int(token) for token in raw_pos.split(",") if token.strip().lstrip("+-").isdigit()} if raw_pos else set()
    max_target = max(short_targets)
    if -1 in setpos and all(req in days for req in range(28, max_target + 1)):
        return
    raise ShortMonthRuleError(
        "Months with fewer days (such as February or 30-day months) would be skipped. "
        "Confirm skip_short_months=true, or choose 'last day' / 'Nth or last day'."
    )


_DAY_NAMES = {
    "MO": "Monday",
    "TU": "Tuesday",
    "WE": "Wednesday",
    "TH": "Thursday",
    "FR": "Friday",
    "SA": "Saturday",
    "SU": "Sunday",
}
_SHORT_DAY_NAMES = {
    "MO": "Mon",
    "TU": "Tue",
    "WE": "Wed",
    "TH": "Thu",
    "FR": "Fri",
    "SA": "Sat",
    "SU": "Sun",
}
_MONTH_LABELS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _ordinal(n: int) -> str:
    if n == -1:
        return "last"
    abs_n = abs(n)
    if 10 <= abs_n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(abs_n % 10, "th")
    return f"{n}{suffix}"


def _format_byday_token(token: str) -> str:
    upper = token.strip().upper()
    day_code = upper[-2:]
    prefix = upper[:-2]
    day_name = _DAY_NAMES.get(day_code, day_code)
    if not prefix:
        return _SHORT_DAY_NAMES.get(day_code, day_name)
    if prefix == "-1":
        return f"last {day_name}"
    try:
        return f"{_ordinal(int(prefix))} {day_name}"
    except ValueError:
        return token


def describe_rrule(
    text: Optional[str],
    rdates: list[datetime],
    timezone_name: str,
    *,
    ends_at: Optional[datetime] = None,
    policy: str = "move_next",
    mode: str = "schedule",
) -> str:
    """Build a clear plain-English description of a recurrence schedule."""
    try:
        zone = ZoneInfo(timezone_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc

    parts = _parse_rrule_parts(text)
    freq = parts.get("FREQ", "").upper()
    try:
        interval = max(1, int(parts.get("INTERVAL", "1")))
    except ValueError:
        interval = 1

    time_part = ""
    if "BYHOUR" in parts:
        try:
            hh = int(parts["BYHOUR"].split(",")[0])
            mm = int(parts.get("BYMINUTE", "0").split(",")[0])
            time_part = f" at {hh:02d}:{mm:02d}"
        except ValueError:
            pass

    base = ""
    if not freq:
        if len(rdates) == 1:
            utc_dt = rdates[0].replace(tzinfo=timezone.utc) if rdates[0].tzinfo is None else rdates[0].astimezone(timezone.utc)
            local_dt = utc_dt.astimezone(zone)
            base = f"On {local_dt.date().isoformat()} at {local_dt.strftime('%H:%M')}"
        elif rdates:
            base = f"On {len(rdates)} custom dates"
        else:
            base = "Custom schedule"
    elif freq == "HOURLY":
        base = "Every hour" if interval == 1 else f"Every {interval} hours"
    elif freq == "DAILY":
        base = f"Every day{time_part}" if interval == 1 else f"Every {interval} days{time_part}"
    elif freq == "WEEKLY":
        raw_days = [d.strip().upper() for d in parts.get("BYDAY", "").split(",") if d.strip()]
        if raw_days:
            if len(raw_days) == 1 and raw_days[0] in _DAY_NAMES:
                day_phrase = _DAY_NAMES[raw_days[0]]
                prefix = f"Every {day_phrase}" if interval == 1 else f"Every {interval} weeks on {day_phrase}"
            else:
                labels = [_SHORT_DAY_NAMES.get(d, d) for d in raw_days]
                prefix = f"Every week on {', '.join(labels)}" if interval == 1 else f"Every {interval} weeks on {', '.join(labels)}"
        else:
            prefix = "Every week" if interval == 1 else f"Every {interval} weeks"
        base = f"{prefix}{time_part}"
    elif freq == "MONTHLY":
        month_prefix = "Every month" if interval == 1 else ("Every quarter" if interval == 3 else f"Every {interval} months")
        raw_mdays = [int(x) for x in parts.get("BYMONTHDAY", "").split(",") if x.strip().lstrip("+-").isdigit()]
        raw_pos = [int(x) for x in parts.get("BYSETPOS", "").split(",") if x.strip().lstrip("+-").isdigit()]
        raw_byday = [d.strip().upper() for d in parts.get("BYDAY", "").split(",") if d.strip()]

        if raw_mdays == [-1]:
            base = f"Last day of {'every month' if interval == 1 else f'every {interval} months'}{time_part}"
        elif -1 in raw_pos and raw_mdays and set(raw_mdays) >= {28, 29}:
            target = max(raw_mdays)
            if target >= 31:
                base = f"Last day of {'every month' if interval == 1 else f'every {interval} months'}{time_part}"
            else:
                base = f"{month_prefix} on the {_ordinal(target)} (or last day){time_part}"
        elif raw_byday == ["MO", "TU", "WE", "TH", "FR"] and -1 in raw_pos:
            noun = "last working day" if policy == "move_previous" else "last weekday"
            base = f"{month_prefix} on the {noun}{time_part}"
        elif raw_mdays:
            day_words = " and ".join(_ordinal(d) for d in raw_mdays)
            base = f"{month_prefix} on the {day_words}{time_part}"
        elif raw_byday:
            day_words = " and ".join(_format_byday_token(tok) for tok in raw_byday)
            base = f"{month_prefix} on the {day_words}{time_part}"
        else:
            base = f"{month_prefix}{time_part}"
    elif freq == "YEARLY":
        raw_months = [int(x) for x in parts.get("BYMONTH", "").split(",") if x.strip().isdigit()]
        raw_mdays = [int(x) for x in parts.get("BYMONTHDAY", "").split(",") if x.strip().lstrip("+-").isdigit()]
        if raw_months and raw_mdays:
            if raw_months == [1, 4, 7, 10] and raw_mdays == [1]:
                base = f"Every quarter on the 1st{time_part}"
            else:
                month_word = _MONTH_LABELS[raw_months[0] - 1] if 1 <= raw_months[0] <= 12 else str(raw_months[0])
                day_word = "last day" if raw_mdays[0] == -1 else str(raw_mdays[0])
                base = f"Every year on {month_word} {day_word}{time_part}"
        else:
            base = f"Every year{time_part}" if interval == 1 else f"Every {interval} years{time_part}"
    else:
        base = text or "Custom schedule"

    extras: list[str] = []
    if freq and rdates:
        extras.append(f"+{len(rdates)} custom date{'s' if len(rdates) != 1 else ''}")
    if "COUNT" in parts:
        extras.append(f"{parts['COUNT']} times")
    elif ends_at is not None:
        end_utc = ends_at.replace(tzinfo=timezone.utc) if ends_at.tzinfo is None else ends_at.astimezone(timezone.utc)
        extras.append(f"until {end_utc.astimezone(zone).date().isoformat()}")
    if mode == "after_done":
        extras.append("next starts after done")
    if policy == "move_next":
        extras.append("holidays move to next working day")
    elif policy == "move_previous":
        extras.append("holidays move to previous working day")
    elif policy == "keep":
        extras.append("runs on holidays too")
    return f"{base} · {' · '.join(extras)}" if extras else base
