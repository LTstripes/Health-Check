from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from healthcheck.analytics.similar_mornings import (
    Morning,
    Reading,
    afternoon,
    compare,
    similar_mornings,
)

DAY = date(2099, 9, 16)
TARGET = Morning(DAY, 60, 27000, 420)
AT = datetime(2099, 9, 16, 16, tzinfo=timezone(timedelta(hours=3)))


def earlier(age, **values):
    return replace(TARGET, day=DAY - timedelta(days=age), **values)


def test_earlier_dates_only_complete_and_inclusive_limits():
    valid = earlier(180, charge=48, sleep_seconds=32400, wake_minute=300)
    pool = [valid, TARGET, earlier(-1), earlier(181), earlier(1, charge=73),
            earlier(2, wake_minute=541), earlier(3, sleep_seconds=21599),
            earlier(4, charge=None), earlier(5, sleep_seconds=None), earlier(6, wake_minute=None)]
    history = {m.day: m for m in pool}
    assert similar_mornings(TARGET, history) == [valid]
    assert not similar_mornings(replace(TARGET, charge=None), history)


def test_morning_must_precede_the_whole_measurement_window():
    late = earlier(1, wake_minute=945)
    early = replace(TARGET, wake_minute=944)
    assert not similar_mornings(early, {late.day: late})
    assert not similar_mornings(replace(early, wake_minute=945), {late.day: late})


def test_clock_distance_preserves_subminute_precision_before_display():
    target = replace(TARGET, wake_subminute_us=500_000)
    boundary = earlier(2, wake_minute=540, wake_subminute_us=500_000)
    outside = earlier(1, wake_minute=540, wake_subminute_us=500_001)
    near = earlier(5, wake_subminute_us=900_000)
    further = earlier(3, wake_subminute_us=59_000_000)
    history = {m.day: m for m in (boundary, outside, near, further)}
    assert near.wake_clock == further.wake_clock == target.wake_clock
    assert similar_mornings(target, history) == [near, further, boundary]


def test_distance_tie_broken_by_recent_date_not_insertion_order():
    pool = [earlier(4, charge=65), earlier(3, sleep_seconds=23400),
            earlier(2, wake_minute=330), earlier(1, charge=66)]
    assert similar_mornings(TARGET, {m.day: m for m in pool}) == [*reversed(pool[:3]), pool[3]]


def test_nearest_actual_sample_or_unknown():
    inside = Reading(AT - timedelta(minutes=15), 0)
    outside = Reading(AT + timedelta(minutes=15, milliseconds=1), 72)
    assert afternoon((outside, inside)) is inside
    assert afternoon((outside,)) is None
    assert afternoon((inside, Reading(AT + timedelta(minutes=15), 37))) is None
    assert afternoon(()) is None


@pytest.mark.parametrize(("size", "measured", "publish"), [
    (4, 4, False), (5, 5, True), (12, 6, False), (12, 7, True), (15, 0, False),
])
def test_missing_does_not_rerank_or_turn_into_zero(size, measured, publish):
    pool = [earlier(i) for i in range(1, size + 1)]
    matches = similar_mornings(TARGET, {m.day: m for m in reversed(pool)})
    samples = {m.day: (Reading(AT.replace(day=m.day.day), i),) for i, m in enumerate(pool)
               if i < measured or i >= 12}
    result = compare(matches, samples)
    assert result.measured == measured
    assert [m for m, _ in result.rows] == pool[:12]
    assert (result.quartiles is not None) == publish
    if publish:
        assert result.quartiles == [(measured - 1) * q for q in (0.25, 0.5, 0.75)]
