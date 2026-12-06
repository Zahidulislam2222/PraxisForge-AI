"""Phase 7 D3: cadence in IANA zones across DST transitions, missed runs and occurrence keys."""

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest
from helpers import check

from praxis.cadence import Rule, next_after, occurrence_key, occurrences_between

UTC = timezone.utc


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)


def test_daily_follows_local_wall_clock_across_spring_forward_new_york():
    rule = Rule("daily", "America/New_York", at=time(9, 0))
    # 2026-03-08 is the US spring-forward day: 09:00 EST before, 09:00 EDT after.
    before = next_after(rule, utc(2026, 3, 7, 15, 0))
    after = next_after(rule, before)
    check(before == utc(2026, 3, 8, 13, 0), f"09:00 EDT on the change day is 13:00 UTC, got {before}")
    check(after == utc(2026, 3, 9, 13, 0), f"next day still 09:00 local, got {after}")
    check(next_after(rule, utc(2026, 3, 6, 15, 0)) == utc(2026, 3, 7, 14, 0), "09:00 EST is 14:00 UTC")


def test_a_nonexistent_local_time_runs_at_the_end_of_the_gap():
    rule = Rule("daily", "Europe/London", at=time(1, 30))
    # 2026-03-29: clocks go 01:00 -> 02:00 in London, so 01:30 does not exist.
    got = next_after(rule, utc(2026, 3, 28, 12, 0))
    check(got == utc(2026, 3, 29, 1, 0), f"runs at 02:00 BST (01:00 UTC), got {got}")


def test_an_ambiguous_local_time_runs_once_at_its_first_occurrence():
    rule = Rule("daily", "Europe/London", at=time(1, 30))
    # 2026-10-25: clocks go 02:00 -> 01:00, so 01:30 happens twice (BST then GMT).
    first = next_after(rule, utc(2026, 10, 24, 12, 0))
    check(first == utc(2026, 10, 25, 0, 30), f"the first 01:30 (BST) is 00:30 UTC, got {first}")
    second = next_after(rule, first)
    check(second == utc(2026, 10, 26, 1, 30), f"never a second run the same night, got {second}")


@pytest.mark.parametrize(
    ("zone", "after", "expected"),
    [
        # 2026-03-08 New York: 02:00 -> 03:00, so 02:30 does not exist; runs at 03:00 EDT (07:00 UTC).
        ("America/New_York", utc(2026, 3, 7, 12, 0), utc(2026, 3, 8, 7, 0)),
        # 2026-10-04 Sydney (southern spring): 02:00 -> 03:00; runs at 03:00 AEDT (16:00 UTC the day before).
        ("Australia/Sydney", utc(2026, 10, 3, 12, 0), utc(2026, 10, 3, 16, 0)),
    ],
)
def test_a_nonexistent_local_time_in_other_zones(zone, after, expected):
    got = next_after(Rule("daily", zone, at=time(2, 30)), after)
    check(got == expected, f"{zone}: end of the gap, got {got}")


@pytest.mark.parametrize(
    ("zone", "after", "first_expected", "second_expected"),
    [
        # 2026-11-01 New York: 02:00 -> 01:00; the first 01:30 is EDT (05:30 UTC), next day EST (06:30 UTC).
        ("America/New_York", utc(2026, 10, 31, 12, 0), utc(2026, 11, 1, 5, 30), utc(2026, 11, 2, 6, 30)),
        # 2026-04-05 Sydney (southern autumn): 03:00 -> 02:00 at 02:30 local: first is AEDT (15:30 UTC Apr 4).
        ("Australia/Sydney", utc(2026, 4, 4, 12, 0), utc(2026, 4, 4, 15, 30), utc(2026, 4, 5, 16, 30)),
    ],
)
def test_an_ambiguous_local_time_runs_once_in_other_zones(zone, after, first_expected, second_expected):
    at = time(1, 30) if zone == "America/New_York" else time(2, 30)
    rule = Rule("daily", zone, at=at)
    first = next_after(rule, after)
    check(first == first_expected, f"{zone}: the first occurrence, got {first}")
    second = next_after(rule, first)
    check(second == second_expected, f"{zone}: never twice the same night, got {second}")


def test_weekly_and_interval_rules():
    weekly = Rule("weekly", "Asia/Dhaka", at=time(10, 0), weekday=0)
    got = next_after(weekly, utc(2026, 12, 6, 0, 0))  # a Sunday
    check(got == utc(2026, 12, 7, 4, 0), f"Monday 10:00 Dhaka (UTC+6), got {got}")
    interval = Rule("interval", "UTC", interval_minutes=15, anchor=utc(2026, 12, 6, 0, 0))
    check(next_after(interval, utc(2026, 12, 6, 0, 0)) == utc(2026, 12, 6, 0, 15), "strictly after")
    check(next_after(interval, utc(2026, 12, 6, 0, 16)) == utc(2026, 12, 6, 0, 30), "aligned to the anchor")


def test_missed_runs_after_downtime_are_listed_and_bounded():
    rule = Rule("interval", "UTC", interval_minutes=60, anchor=utc(2026, 12, 1, 0, 0))
    missed = occurrences_between(rule, utc(2026, 12, 6, 0, 0), utc(2026, 12, 6, 5, 30))
    check(missed == [utc(2026, 12, 6, h, 0) for h in range(1, 6)], f"five missed runs, got {missed}")
    capped = occurrences_between(rule, utc(2026, 12, 1, 0, 0), utc(2026, 12, 6, 0, 0), limit=3)
    check(capped == [utc(2026, 12, 5, 22, 0), utc(2026, 12, 5, 23, 0), utc(2026, 12, 6, 0, 0)], "keeps only the newest")


def test_occurrence_keys_are_stable_for_the_same_instant():
    a = occurrence_key("s1", utc(2026, 12, 6, 9, 0))
    b = occurrence_key("s1", datetime(2026, 12, 6, 15, 0, tzinfo=ZoneInfo("Asia/Dhaka")))
    check(a == b == "s1:20261206T090000Z", "same instant, same key, whatever zone it was computed in")


def test_bad_rules_fail_when_made():
    with pytest.raises(Exception):
        Rule("daily", "Mars/Olympus", at=time(9, 0))
    with pytest.raises(ValueError):
        Rule("weekly", "UTC", at=time(9, 0), weekday=7)
    with pytest.raises(ValueError):
        Rule("interval", "UTC", interval_minutes=0, anchor=utc(2026, 1, 1))
