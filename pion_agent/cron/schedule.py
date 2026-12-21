import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import lru_cache
from typing import Literal

from pion_agent.errors import UserFacingError

_DURATION = re.compile(r"(every\s+)?([0-9]+)([mhd])")
_MONTHS = dict(zip(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
    range(1, 13),
))
_WEEKDAYS = dict(zip(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"), range(7)))


class ScheduleError(UserFacingError):
    """无法解析定时任务的时间写法。"""


@dataclass(frozen=True)
class Schedule:
    kind: Literal["once", "interval", "cron"]
    text: str
    run_at: datetime | None
    seconds: int | None
    expr: str | None


def _number(text: str, low: int, high: int, names: dict[str, int]) -> int:
    if text in names:
        return names[text]
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError
    value = int(text)
    if not low <= value <= high:
        raise ValueError
    return value


def _field(text: str, low: int, high: int, names: dict[str, int]) -> tuple[int, ...]:
    values = set()
    for item in text.split(","):
        span, slash, step_text = item.partition("/")
        if slash and not re.fullmatch(r"[0-9]+", step_text):
            raise ValueError
        step = int(step_text) if slash else 1
        if step < 1:
            raise ValueError
        if span == "*":
            start, end = low, high
        elif "-" in span:
            first, last = span.split("-", 1)
            start = _number(first, low, high, names)
            end = _number(last, low, high, names)
        elif not slash:
            start = end = _number(span, low, high, names)
        else:
            raise ValueError
        if start > end:
            raise ValueError
        values.update(range(start, end + 1, step))
    return tuple(sorted(values))


@dataclass(frozen=True)
class _Cron:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: tuple[int, ...]
    months: tuple[int, ...]
    weekdays: frozenset[int]
    any_day: bool
    any_weekday: bool

    def matches_day(self, day: datetime) -> bool:
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        if self.any_day or self.any_weekday:
            return dom and dow
        return dom or dow


@lru_cache(maxsize=256)
def _cron(expr: str) -> _Cron:
    minute, hour, day, month, weekday = expr.upper().split()
    return _Cron(
        _field(minute, 0, 59, {}),
        _field(hour, 0, 23, {}),
        _field(day, 1, 31, {}),
        _field(month, 1, 12, _MONTHS),
        frozenset(value % 7 for value in _field(weekday, 0, 7, _WEEKDAYS)),
        day == "*",
        weekday == "*",
    )


def _wall_time(wall: datetime, tz: tzinfo) -> datetime | None:
    # fold=0 是重复时刻中先出现的一次。绕 UTC 一圈可检测跳过的时刻。
    candidate = wall.replace(tzinfo=tz, fold=0)
    if candidate.astimezone(UTC).astimezone(tz).replace(tzinfo=None) == wall:
        return candidate
    return None


def parse_schedule(text: str, *, now: datetime, tz: tzinfo) -> Schedule:
    text = text.strip()
    try:
        duration = _DURATION.fullmatch(text)
        if duration:
            every, amount, unit = duration.groups()
            seconds = int(amount) * {"m": 60, "h": 3600, "d": 86400}[unit]
            if seconds < 60:
                raise ValueError
            first = (now.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(tz)
            if every:
                return Schedule("interval", text, None, seconds, None)
            return Schedule("once", text, first, None, None)
        if len(text.split()) == 5:
            schedule = Schedule("cron", text, None, None, text)
            if next_run(schedule, after=now, tz=tz) is not None:
                return schedule
            raise ValueError
        run_at = datetime.fromisoformat(text)
        if run_at.tzinfo is None:
            run_at = _wall_time(run_at, tz)
        if run_at is None or run_at.astimezone(UTC) < now.astimezone(UTC):
            raise ValueError
        return Schedule("once", text, run_at, None, None)
    except (ValueError, OverflowError):
        raise ScheduleError("时间写法无效或没有可运行的时间，例如 30m、every 2h 或 0 9 * * *") from None


def next_run(schedule: Schedule, *, after: datetime, tz: tzinfo) -> datetime | None:
    instant = after.astimezone(UTC)
    if schedule.kind == "once":
        run_at = schedule.run_at
        return run_at if run_at is not None and run_at.astimezone(UTC) > instant else None
    if schedule.kind == "interval":
        assert schedule.seconds is not None
        return (instant + timedelta(seconds=schedule.seconds)).astimezone(tz)

    assert schedule.expr is not None
    cron = _cron(schedule.expr)
    wall = instant.astimezone(tz).replace(tzinfo=None)
    end_year = min(wall.year + 8, datetime.max.year)
    end = wall.replace(year=end_year, day=min(wall.day, monthrange(end_year, wall.month)[1]))
    for year in range(wall.year, end.year + 1):
        for month in cron.months:
            if (year, month) < (wall.year, wall.month):
                continue
            if (year, month) > (end.year, end.month):
                return None
            for day in range(1, monthrange(year, month)[1] + 1):
                date = datetime(year, month, day)
                if date.date() < wall.date() or not cron.matches_day(date):
                    continue
                for hour in cron.hours:
                    at_hour = date.replace(hour=hour)
                    if at_hour < wall.replace(minute=0, second=0, microsecond=0):
                        continue
                    for minute in cron.minutes:
                        candidate = at_hour.replace(minute=minute)
                        if candidate <= wall:
                            continue
                        if candidate > end:
                            return None
                        localized = _wall_time(candidate, tz)
                        if localized is not None and localized.astimezone(UTC) > instant:
                            return localized
    return None
