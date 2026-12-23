import re
from datetime import datetime, timedelta
from typing import Any

from ..shared.config import app_timezone
from .presentation import time_label

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def now_local() -> datetime:
    return datetime.now(app_timezone())


def weekday_today() -> str:
    return WEEKDAYS[now_local().weekday()]


LATE_HOUR, NIGHT_ENDS_HOUR = 23, 5


def on_day(day: Any, now: datetime) -> datetime:
    if day in WEEKDAYS and day != WEEKDAYS[now.weekday()]:
        return now + timedelta(days=(WEEKDAYS.index(day) - now.weekday()) % 7)
    return now


# The moment a place must be open, from intent time ("now", "late" or "HH:MM"), on the day asked.
def time_asked(intent: dict[str, Any] | None, now: datetime) -> datetime | None:
    time = str((intent or {}).get("time") or "")
    on = on_day((intent or {}).get("day"), now)
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", time)
    if clock:
        moment = on.replace(hour=int(clock.group(1)), minute=int(clock.group(2)), second=0, microsecond=0)
        # "After 1am" is the next date's night, unless that night is under way now.
        night_now = on == now and now.hour < NIGHT_ENDS_HOUR
        return moment + timedelta(days=1) if moment.hour < NIGHT_ENDS_HOUR and not night_now else moment
    if time == "now":
        return now
    if time == "late":
        # During the night itself, supper tonight means open right now.
        if on == now and (now.hour >= LATE_HOUR or now.hour < NIGHT_ENDS_HOUR):
            return now
        return on.replace(hour=LATE_HOUR, minute=0, second=0, microsecond=0)
    return None


def hours_on(row: dict[str, Any], moment: datetime) -> Any:
    hours, weekly = row.get("hours_today"), row.get("weekly_hours")
    if hours == "open 24 hours" or not isinstance(weekly, dict) or not weekly:
        return hours
    return weekly.get(WEEKDAYS[moment.weekday()])


# A range past midnight ("18:00-02:00") counts until it ends, also from yesterday's hours.
def open_now(hours_today: Any, now: datetime, hours_yesterday: Any = None) -> bool | None:
    if hours_today == "open 24 hours":
        return True
    minute = now.hour * 60 + now.minute
    if any(end <= start and minute < end for start, end in _ranges(hours_yesterday)):
        return True
    if not isinstance(hours_today, str):
        return None
    if hours_today.strip().lower() == "closed":
        return False
    ranges = _ranges(hours_today)
    if not ranges:
        return None
    return any(start <= minute < (end if end > start else 24 * 60) for start, end in ranges)


def hours_then(row: dict[str, Any], moment: datetime) -> tuple[str, str] | None:
    hours, before = hours_on(row, moment), _yesterday(row.get("weekly_hours"), moment)
    minute = moment.hour * 60 + moment.minute
    if any(end <= start and minute < end for start, end in _ranges(before)):
        return WEEKDAYS[(moment.weekday() - 1) % 7], before
    if any(start <= minute < (end if end > start else 24 * 60) for start, end in _ranges(hours)):
        return WEEKDAYS[moment.weekday()], hours
    return None


# (minutes away, "opens" or "closes", that clock minute): how near the moment the place's hours come.
def minutes_away(row: dict[str, Any], moment: datetime) -> tuple[int, str, int] | None:
    minute = moment.hour * 60 + moment.minute
    spans = [(start, end if end > start else end + 24 * 60) for start, end in _ranges(hours_on(row, moment))]
    spans += [(start - 24 * 60, end - 24 * 60 if end > start else end)
              for start, end in _ranges(_yesterday(row.get("weekly_hours"), moment))]
    nearest = None
    for start, end in spans:
        if start <= minute < end:
            return 0, "open", minute
        gap, side, at = (start - minute, "opens", start) if minute < start else (minute - end, "closes", end)
        if nearest is None or gap < nearest[0]:
            nearest = (gap, side, at % (24 * 60))
    return nearest


def opens_next(weekly_hours: dict[str, Any] | None, now: datetime) -> str | None:
    hours = weekly_hours or {}
    minute = now.hour * 60 + now.minute
    later = [start for start, _ in _ranges(hours.get(WEEKDAYS[now.weekday()])) if start > minute]
    if later:
        return f"{_clock(min(later))} today"
    tomorrow = [start for start, _ in _ranges(hours.get(WEEKDAYS[(now.weekday() + 1) % 7]))]
    return f"{_clock(min(tomorrow))} tomorrow" if tomorrow else None


def closes_at(hours_today: Any) -> int | None:
    if hours_today == "open 24 hours":
        return 48 * 60
    ranges = _ranges(hours_today)
    return max((end if end > start else end + 24 * 60) for start, end in ranges) if ranges else None


def _ranges(hours: Any) -> list[tuple[int, int]]:
    if not isinstance(hours, str):
        return []
    return [(int(sh) * 60 + int(sm), int(eh) * 60 + int(em))
            for sh, sm, eh, em in re.findall(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})", hours)]


def _clock(minute: int) -> str:
    return time_label(minute // 60, minute % 60)


def _yesterday(weekly_hours: dict[str, Any] | None, moment: datetime) -> Any:
    return (weekly_hours or {}).get(WEEKDAYS[(moment.weekday() - 1) % 7])
