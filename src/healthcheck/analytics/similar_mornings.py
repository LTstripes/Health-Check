"""Retrospective comparisons. Ranking has no access to afternoon outcomes."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import quantiles

LOOKBACK = 180
MAX_MATCHES = 12
MIN_RESULTS = 5
AFTERNOON_HOUR = 16
TOLERANCE = timedelta(minutes=15)


@dataclass(frozen=True)
class Morning:
    day: date
    charge: float | None
    sleep_seconds: int | None
    wake_minute: int | None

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
        clock = abs(target.wake_minute - other.wake_minute)
        if charge <= 12 and sleep <= 5400 and clock <= 120:
            # 5 points, 1 hour asleep and 90 minutes on the clock have equal weight.
            score = charge * 2160 + sleep * 3 + clock * 120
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
    quartiles: list[float] | None


def compare(matches: list[Morning], samples: dict[date, tuple[Reading, ...]]) -> Comparison:
    rows = [(m, afternoon(samples.get(m.day, ()))) for m in matches]
    values = [point.level for _, point in rows if point is not None]
    enough = len(values) >= MIN_RESULTS and 2 * len(values) > len(rows)
    return Comparison(rows, len(values), quantiles(values, method="inclusive") if enough else None)
