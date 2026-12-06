"""Schedule cadence (Phase 7, D1–D3): when a schedule's occurrences fall, in UTC, from a local
wall-clock rule in an IANA time zone. Pure functions: no database, no clock reads.

Rules:
- "interval": every N minutes from the schedule's anchor (UTC arithmetic: no DST effect).
- "daily": at HH:MM local time every day. "weekly": at HH:MM local time on one weekday (0 = Monday).
- A local time that does not exist (spring forward) runs at the first valid instant after the gap.
- A local time that exists twice (fall back) runs once, at its first occurrence (fold=0).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

Cadence = Literal["interval", "daily", "weekly"]
# Protocol bound: a schedule never looks further back than this many occurrences after downtime.
MAX_CATCH_UP = 1000


@dataclass(frozen=True)
class Rule:
    cadence: Cadence
    zone: str
    interval_minutes: int | None = None
    at: time | None = None
    weekday: int | None = None
    anchor: datetime | None = None  # interval schedules count from here (UTC, aware)

    def __post_init__(self) -> None:
        ZoneInfo(self.zone)  # unknown zones fail when the rule is made, not when it runs
        if self.cadence == "interval":
            if not self.interval_minutes or self.interval_minutes < 1 or self.anchor is None or self.anchor.tzinfo is None:
                raise ValueError("An interval schedule needs a positive interval and an aware anchor")
        else:
            if self.at is None:
                raise ValueError("A daily or weekly schedule needs a local time")
            if self.cadence == "weekly" and (self.weekday is None or not 0 <= self.weekday <= 6):
                raise ValueError("A weekly schedule needs a weekday 0-6")


def local_instant(day: date, at: time, zone: ZoneInfo) -> datetime:
    """The UTC instant of `at` on `day` in `zone`: first occurrence when ambiguous, the end of the
    gap when the local time does not exist."""
    naive = datetime.combine(day, at.replace(tzinfo=None))
    first = naive.replace(tzinfo=zone, fold=0)
    # A nonexistent local time does not survive a round trip through UTC.
    if first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != naive:
        # Gap: walk forward minute by minute to the first local time that exists (gaps are < 24 h).
        probe = naive
        for _ in range(24 * 60):
            probe += timedelta(minutes=1)
            candidate = probe.replace(tzinfo=zone, fold=0)
            if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == probe:
                return candidate.astimezone(timezone.utc)
        raise ValueError("No valid local time after the gap")
    return first.astimezone(timezone.utc)


def next_after(rule: Rule, after: datetime) -> datetime:
    """The first occurrence strictly after `after` (aware), in UTC."""
    if after.tzinfo is None:
        raise ValueError("`after` must be timezone-aware")
    after = after.astimezone(timezone.utc)
    if rule.cadence == "interval":
        anchor = rule.anchor
        if anchor is None or rule.interval_minutes is None:
            raise ValueError("Interval rule is incomplete")
        step = timedelta(minutes=rule.interval_minutes)
        if after < anchor:
            return anchor
        passed = (after - anchor) // step
        return anchor + (passed + 1) * step
    zone = ZoneInfo(rule.zone)
    if rule.at is None:
        raise ValueError("Daily/weekly rule is incomplete")
    day = after.astimezone(zone).date() - timedelta(days=1)
    for _ in range(9):  # one day back, then a week and a day forward always finds the next one
        if rule.cadence == "daily" or day.weekday() == rule.weekday:
            candidate = local_instant(day, rule.at, zone)
            if candidate > after:
                return candidate
        day += timedelta(days=1)
    raise ValueError("No occurrence found")


def occurrences_between(rule: Rule, start: datetime, end: datetime, limit: int = MAX_CATCH_UP) -> list[datetime]:
    """Occurrences with start < t <= end, oldest first, at most `limit` (the newest are kept)."""
    found: list[datetime] = []
    cursor = start
    while True:
        nxt = next_after(rule, cursor)
        if nxt > end:
            break
        found.append(nxt)
        cursor = nxt
        if len(found) > limit:
            found.pop(0)
    return found


def occurrence_key(schedule_id: str, scheduled_for: datetime) -> str:
    """Stable per-occurrence key: a duplicate trigger maps to the same key (unique in the database)."""
    return schedule_id + ":" + scheduled_for.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
