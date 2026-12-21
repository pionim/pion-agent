import random
from datetime import UTC, datetime, timedelta
from time import process_time
from zoneinfo import ZoneInfo

import pytest

from pion_agent.cron.schedule import ScheduleError, next_run, parse_schedule
from pion_agent.errors import UserFacingError

SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 1, 8, tzinfo=SHANGHAI)


def test_parse_delay_interval_iso_cron():
    delay = parse_schedule("30m", now=NOW, tz=SHANGHAI)
    assert (delay.kind, delay.text, delay.run_at) == ("once", "30m", NOW + timedelta(minutes=30))
    interval = parse_schedule("every 2h", now=NOW, tz=SHANGHAI)
    assert (interval.kind, interval.seconds) == ("interval", 7200)
    local = parse_schedule("2027-01-01T09:00", now=NOW, tz=SHANGHAI)
    assert local.kind == "once"
    assert local.run_at == NOW.replace(hour=9)
    assert local.run_at.tzinfo is SHANGHAI
    offset = parse_schedule("2027-01-01T09:00:00+09:00", now=NOW, tz=SHANGHAI)
    assert (offset.kind, offset.run_at) == ("once", NOW)
    expr = "*/15 9-18 * JAN,DEC MON-FRI"
    cron = parse_schedule(expr, now=NOW, tz=SHANGHAI)
    assert (cron.kind, cron.expr) == ("cron", expr)


@pytest.mark.parametrize("bad", [
    "", "30s", "every 10s", "0m", "every", "61 * * * *", "* * * *", "* * * * * *",
    "0 9 31 2 *", "MON * * * *", "2026-12-31T09:00", "every monday 9am",
    "*/0 * * * *", "0 0 * * FRI-MON", "999999999999d",
])
def test_parse_rejects(bad):
    with pytest.raises(ScheduleError) as error:
        parse_schedule(bad, now=NOW, tz=SHANGHAI)
    assert isinstance(error.value, UserFacingError)
    assert "例如" in str(error.value)
    assert "30m" in str(error.value)
    assert parse_schedule("30m", now=NOW, tz=SHANGHAI).kind == "once"


def _next(expr, after, tz=SHANGHAI):
    schedule = parse_schedule(expr, now=after, tz=tz)
    return next_run(schedule, after=after, tz=tz)


def test_next_run_cron_basic():
    assert _next("0 9 * * *", NOW.replace(minute=59)) == NOW.replace(hour=9)
    assert _next("0 9 * * *", NOW.replace(hour=9)) == NOW.replace(day=2, hour=9)
    assert _next("*/15 * * * *", NOW) == NOW.replace(minute=15)
    assert _next("0 0 1 * *", NOW) == NOW.replace(month=2, hour=0)
    assert _next("0 9 * * MON-FRI", NOW.replace(hour=9)) == NOW.replace(day=4, hour=9)
    assert _next("0 0 29 2 *", NOW) == datetime(2028, 2, 29, tzinfo=SHANGHAI)
    assert _next("10-50/20 8 * JAN,MAR *", NOW.replace(minute=11)) == NOW.replace(minute=30)


def test_cron_day_of_month_or_day_of_week():
    expr = "0 0 13 * FRI"
    assert _next(expr, NOW) == NOW.replace(day=8, hour=0)
    assert _next(expr, NOW.replace(day=8)) == NOW.replace(day=13, hour=0)
    assert _next(expr, NOW.replace(day=13)) == NOW.replace(day=15, hour=0)
    assert _next("0 0 31 FEB FRI", NOW) == NOW.replace(month=2, day=5, hour=0)


def test_cron_sunday_as_0_and_7():
    assert _next("0 0 * * 0", NOW) == _next("0 0 * * 7", NOW) == NOW.replace(day=3, hour=0)


def test_dst_gap_is_skipped():
    after = datetime(2027, 3, 14, 1, tzinfo=NEW_YORK)
    result = _next("30 2 * * *", after, NEW_YORK)
    assert result == datetime(2027, 3, 15, 2, 30, tzinfo=NEW_YORK)
    assert result.astimezone(UTC).astimezone(NEW_YORK) == result
    with pytest.raises(ScheduleError):
        parse_schedule("2027-03-14T02:30", now=after, tz=NEW_YORK)


def test_dst_overlap_runs_once():
    after = datetime(2027, 11, 7, 0, tzinfo=NEW_YORK)
    first = _next("30 1 * * *", after, NEW_YORK)
    assert first == datetime(2027, 11, 7, 1, 30, tzinfo=NEW_YORK)
    assert first.fold == 0
    tomorrow = datetime(2027, 11, 8, 1, 30, tzinfo=NEW_YORK)
    assert _next("30 1 * * *", first, NEW_YORK) == tomorrow
    assert _next("30 1 * * *", first.replace(minute=0, fold=1), NEW_YORK) == tomorrow


def test_next_run_interval_and_once():
    interval = parse_schedule("every 30m", now=NOW, tz=SHANGHAI)
    once = parse_schedule("30m", now=NOW, tz=SHANGHAI)
    after = NOW.replace(minute=20)
    assert next_run(interval, after=after, tz=SHANGHAI) == NOW.replace(minute=50)
    assert next_run(once, after=after, tz=SHANGHAI) == NOW.replace(minute=30)
    assert next_run(once, after=NOW.replace(minute=30), tz=SHANGHAI) is None
    assert next_run(once, after=NOW.replace(minute=31), tz=SHANGHAI) is None
    before_gap = datetime(2027, 3, 14, 1, 45, tzinfo=NEW_YORK)
    assert next_run(interval, after=before_gap, tz=NEW_YORK) == before_gap.replace(hour=3, minute=15)


def test_next_run_terminates():
    rng = random.Random(612)
    for _ in range(200):
        minute = rng.choice([str(rng.randrange(60)), "*/7", "0,30"])
        hour = rng.choice([str(rng.randrange(24)), "*", "5-20/3"])
        day = rng.choice([str(rng.randint(1, 28)), "*"])
        month = rng.choice([str(rng.randint(1, 12)), "*", "JAN,APR"])
        weekday = rng.choice(["MON-FRI", "*", str(rng.randrange(8))])
        schedule = parse_schedule(f"{minute} {hour} {day} {month} {weekday}", now=NOW, tz=SHANGHAI)
        # 量本进程的 CPU 时间而不是墙钟：机器忙的时候墙钟会被别的进程拖长。
        start = process_time()
        result = next_run(schedule, after=NOW, tz=SHANGHAI)
        assert process_time() - start < 0.25
        assert result > NOW
