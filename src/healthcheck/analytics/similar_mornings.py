"""Retrospective comparisons. Ranking has no access to afternoon outcomes."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median, quantiles

LOOKBACK = 180
MAX_MATCHES = 12
MIN_RESULTS = 5
AFTERNOON_HOUR = 16
DETAIL_HOURS = (12, 20, 22)
TOLERANCE = timedelta(minutes=15)
_MINUTE_US = 60_000_000


@dataclass(frozen=True)
class Morning:
    day: date
    charge: float | None
    sleep_seconds: int | None
    wake_minute: int | None
    wake_subminute_us: int = 0

    @property
    def wake_us(self):
        return self.wake_minute * _MINUTE_US + self.wake_subminute_us

    @property
    def complete(self):
        return None not in (self.charge, self.sleep_seconds, self.wake_minute)

    @property
    def comparable(self):
        # Even the earliest possible afternoon observation must follow waking.
        return self.complete and (
            timedelta(minutes=self.wake_minute) + TOLERANCE < timedelta(hours=AFTERNOON_HOUR)
        )

    @property
    def wake_clock(self):
        if self.wake_minute is not None:
            return f"{self.wake_minute // 60:02d}:{self.wake_minute % 60:02d}"


@dataclass(frozen=True)
class Reading:
    local: datetime
    level: float

    @property
    def points(self) -> Decimal:
        """Use the same decimal scale for comparisons and their displayed readings."""
        return Decimal(str(self.level))

    @property
    def clock(self):
        return self.local.strftime("%H:%M:%S" if self.local.second else "%H:%M")


def similar_mornings(target: Morning, history: dict[date, Morning]) -> list[Morning]:
    if not target.comparable:
        return []
    ranked = []
    for day, other in history.items():
        age = (target.day - day).days
        if other.day != day or not 0 < age <= LOOKBACK or not other.comparable:
            continue
        charge = abs(target.charge - other.charge)
        sleep = abs(target.sleep_seconds - other.sleep_seconds)
        clock_us = abs(target.wake_us - other.wake_us)
        if charge <= 12 and sleep <= 5400 and clock_us <= 120 * _MINUTE_US:
            # 5 points, 1 hour asleep and 90 minutes on the clock have equal weight.
            score = (charge * 2160 + sleep * 3) * _MINUTE_US + clock_us * 120
            ranked.append((score, age, other))
    return [other for _, _, other in sorted(ranked)[:MAX_MATCHES]]


def afternoon_distance(sample: Reading) -> timedelta:
    at = sample.local.replace(hour=AFTERNOON_HOUR, minute=0, second=0, microsecond=0)
    return abs(sample.local - at)


def afternoon(readings: tuple[Reading, ...]) -> Reading | None:
    closest = sorted(readings, key=afternoon_distance)
    if not closest or afternoon_distance(closest[0]) > TOLERANCE:
        return None
    if len(closest) > 1 and afternoon_distance(closest[0]) == afternoon_distance(closest[1]):
        return None
    return closest[0]


@dataclass(frozen=True)
class Comparison:
    rows: list[tuple[Morning, Reading | None]]
    measured: int
    quartiles: list[Decimal] | None


def _sufficient(count, total):
    return count >= MIN_RESULTS and 2 * count > total


@dataclass(frozen=True)
class EveningCheck:
    anchor: Decimal | None
    rows: list[tuple[date, Decimal, Decimal | None]]
    measured: int
    morning: Decimal | None
    updated: Decimal | None
    actual: Decimal | None

    @property
    def morning_error(self):
        if self.morning is not None and self.actual is not None:
            return abs(self.morning - self.actual)

    @property
    def updated_error(self):
        if self.updated is not None and self.actual is not None:
            return abs(self.updated - self.actual)

    @property
    def improvement(self):
        if self.morning_error is not None and self.updated_error is not None:
            return self.morning_error - self.updated_error


def _similar_afternoons(day: date, anchor: Decimal, levels: dict[date, Decimal]) -> list[date]:
    """Rank by the exact 16:00 level and recency alone, before looking up outcomes."""
    candidates = []
    for prior, level in levels.items():
        age = (day - prior).days
        distance = abs(level - anchor)
        if 1 <= age <= LOOKBACK and distance <= 10:
            candidates.append((distance, age, prior))
    return [prior for _, _, prior in sorted(candidates)[:MAX_MATCHES]]


def evening_check(day: date, morning: Decimal | None,
                  detailed: dict[date, dict[int, Reading]]) -> EveningCheck:
    levels = {d: slots[AFTERNOON_HOUR].points for d, slots in detailed.items()
              if AFTERNOON_HOUR in slots}
    anchor = levels.get(day)
    dates = [] if anchor is None else _similar_afternoons(day, anchor, levels)

    def outcome(d):
        reading = detailed.get(d, {}).get(20)
        return reading.points if reading is not None else None

    rows = [(d, levels[d], outcome(d)) for d in dates]
    values = [value for _, _, value in rows if value is not None]
    updated = median(values) if _sufficient(len(values), len(rows)) else None
    return EveningCheck(anchor, rows, len(values), morning, updated, outcome(day))


def compare(matches: list[Morning], samples: dict[date, tuple[Reading, ...]]) -> Comparison:
    rows = [(m, afternoon(samples.get(m.day, ()))) for m in matches]
    values = [point.points for _, point in rows if point is not None]
    enough = _sufficient(len(values), len(rows))
    return Comparison(rows, len(values), quantiles(values, method="inclusive") if enough else None)


@dataclass(frozen=True)
class ChargeHour:
    hour: int
    reading: Reading | None
    change: Decimal | None
    measured: int
    typical: Decimal | None
    typical_change: Decimal | None

    @property
    def deviation(self):
        if self.reading is not None and self.typical is not None:
            return self.reading.points - self.typical


def charge_hours(target: Morning, actual: Reading | None, peers: Comparison,
                 detailed: dict[date, dict[int, Reading]]) -> list[ChargeHour]:
    """Reuse the frozen cohort. Never exchange the afternoon series and exact slots."""
    hours = []
    for hour in sorted((*DETAIL_HOURS, AFTERNOON_HOUR)):
        is_afternoon = hour == AFTERNOON_HOUR
        reading = actual if is_afternoon else detailed.get(target.day, {}).get(hour)
        after_wake = target.wake_minute is not None and target.wake_minute < (
            reading.local.hour * 60 + reading.local.minute if reading else hour * 60
        )
        change = (reading.points - Decimal(str(target.charge))
                  if after_wake and reading and target.charge is not None else None)
        values, changes = [], []
        for morning, afternoon_sample in peers.rows:
            sample = (afternoon_sample if is_afternoon
                      else detailed.get(morning.day, {}).get(hour))
            if sample and morning.wake_minute < hour * 60:
                values.append(sample.points)
                changes.append(sample.points - Decimal(str(morning.charge)))
        enough = after_wake and _sufficient(len(values), len(peers.rows))
        hours.append(ChargeHour(
            hour, reading, change, len(values),
            median(values) if enough else None, median(changes) if enough else None,
        ))
    return hours
