"""Single saved snapshot. Local exclusions never become substitute measurements."""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import isfinite
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from healthcheck.analytics.activity_period_sessions import SPORTS
from healthcheck.analytics.sleep_source_view import read_source_sleep_range
from healthcheck.chat_evidence import _read_session
from healthcheck.garmin.completed_steps_read import (
    read_completed_steps_all_time,
    read_completed_steps_windows,
)
from healthcheck.garmin.daily_fields import SavedDailyFields
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.daily_vitals import DailyVitalsReadCapError, read_google_daily_vitals
from healthcheck.google.exercise_read import read_saved_exercise
from healthcheck.web.sleep_regularity import _complete_range


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**53 and isfinite(value)


class History:
    def __init__(self):
        self.days = defaultdict(dict)
        self.exclusions = {}
        self.exercise_complete = True
        self.read_issues = set()
        self.sleep_records = {}
        self.comparisons = []

    def exclude(self, day, key, reason):
        self.days[day].pop(key, None)
        self.exclusions[day, key] = reason

    def put(self, day, key, value):
        if (day, key) in self.exclusions:
            return
        if key in self.days[day]:
            self.exclude(day, key, "несколько записей")
        elif number(value) or (key == "bed" and -24 < value < 24):
            self.days[day][key] = value
        else:
            self.exclude(day, key, "нет значения")

    def resolve_nights(self):
        for day, row in self.days.items():
            values = {row[k] for k in ("night", "sleep_hrv") if k in row}
            if len(values) > 1 or any(
                (day, k) in self.exclusions and self.exclusions[day, k] == "несколько записей"
                for k in ("night", "sleep_hrv")
            ):
                self.exclude(day, "hrv", "расхождение HRV")
            elif values:
                self.put(day, "hrv", values.pop())


class Daily(SavedDailyFields):
    def collect(self, raw_id, day, payload):
        super().collect(raw_id, day, payload)
        if payload.get("date", str(day)) != str(day):
            return
        data = self.by_raw_id.setdefault(raw_id, {})
        for key, field in (
            ("vig", "vigorousIntensityMinutes"),
            ("rest", "restingHeartRate"),
            ("kcal", "activeKilocalories"),
        ):
            if number(payload.get(field)):
                data[key] = payload[field]


def daily_totals(session, store, history, source, clock, end):
    """Keep the week independent of both comparison and all-time read budgets."""
    start = end - timedelta(days=6)
    baseline = start - timedelta(days=90)
    args = dict(payload_store=store, source_id=source, evaluated_at=clock)
    fields = Daily()
    week, prior = read_completed_steps_windows(
        session, **args, windows=[(start, end), (baseline, start - timedelta(days=1))],
        on_original=fields.collect,
    )
    if not week.search_complete or week.reason:
        raise ValueError("weekly Garmin daily summaries could not be verified")
    _add_totals(history, source, fields, week)
    if not prior.search_complete or prior.reason:
        history.read_issues.add("дневные сводки Garmin за предыдущие 90 дней")
        for age in range(90):
            for key in ("steps", "wake", "vig", "rest", "kcal"):
                history.exclude(str(baseline + timedelta(days=age)), key, "чтение не завершено")
        return
    _add_totals(history, source, fields, prior)

    # One global all-time budget. Never splice a prefix into historical comparisons.
    fields = Daily()
    report = read_completed_steps_all_time(
        session, **args, end_date=end, on_original=fields.collect,
    )
    empty_reasons = ("no_completed_days", "source_not_evidenced")
    if not report.search_complete or (report.reason and report.reason not in empty_reasons):
        history.read_issues.add("архив дневных сводок Garmin")
        return
    _add_totals(history, source, fields, report, before=baseline)


def _add_totals(history, source, fields, report, *, before=None):
    daily = fields.select(report, source)
    for cell in report.cells:
        if before is not None and cell.calendar_date >= before:
            continue
        day = str(cell.calendar_date)
        if cell.value is not None:
            history.put(day, "steps", cell.value)
        else:
            history.exclude(day, "steps", "итог не подтверждён")
        for key, value in daily.get(cell.calendar_date, {}).items():
            if key in {"wake", "vig", "rest", "kcal"}:
                history.put(day, key, value)


def original(store, root, row):
    digest, size, path = row["content_hash"], row["byte_size"], row["relative_storage_path"]
    if (
        not digest
        or len(digest) != 64
        or path != f"payloads/{digest[:2]}/{digest}.json"
        or not size
        or not 0 < size <= 16 * 1024 * 1024
        or (root / path).resolve() != root / path
    ):
        raise ValueError("original metadata")
    raw = store.read(path, max_bytes=size)
    if len(raw) != size or sha256(raw).hexdigest() != digest:
        raise ValueError("original bytes")
    value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if isinstance(value, list) and row["kind"] == "activities":
        return {"activities": value}
    if not isinstance(value, dict):
        raise ValueError("original shape")
    return value


def sleep(history, day, obj, metrics):
    data = obj["dailySleepDTO"]
    if data["calendarDate"] != day:
        raise ValueError("wake date")
    duration = metrics.get("sleep_duration_seconds")
    if number(duration) and duration == data.get("sleepTimeSeconds"):
        history.put(day, "sleep", duration / 3600)
    if number(obj.get("avgOvernightHrv")):
        history.put(day, "sleep_hrv", obj["avgOvernightHrv"])
    if not all(number(data.get(k)) for k in ("sleepStartTimestampLocal", "sleepEndTimestampLocal")):
        return
    start, end = (
        datetime.fromtimestamp(data[key] / 1000, UTC).replace(tzinfo=None)
        for key in ("sleepStartTimestampLocal", "sleepEndTimestampLocal")
    )
    zero = datetime.fromisoformat(day)
    if end.date() == zero.date() and timedelta(0) < end - start < timedelta(days=1):
        history.put(day, "bed", (start - zero).total_seconds() / 3600)
        history.put(day, "up", (end - zero).total_seconds() / 3600)


def confirmed_sleep(session, source, end, history, *, comparisons):
    """A matching original is necessary but cannot overrule the saved quality decision."""
    blocks = defaultdict(set)
    for day in history.sleep_records:
        age = (end - date.fromisoformat(day)).days
        blocks[end - timedelta(days=30 * (age // 30))].add(day)
    recent = (end - timedelta(days=30), end) if comparisons else ()
    kept = {}
    for last in sorted(set(blocks).union(recent)):
        valid = set()
        try:
            packet = read_source_sleep_range(
                session, provider="garmin", wake_date=last, days=30, source_id=source
            )
            if _complete_range(packet, "garmin", 30, last):
                for series in packet["series"]:
                    if series["source"]["source_id"] != source:
                        continue
                    for point in series["points"]:
                        day = str(point["wake_date"])
                        if (day in blocks[last] and point["state"] == "value"
                                and point["unit"] == "seconds" and number(point["value"])
                                and point["record_id"] == history.sleep_records[day]
                                and history.days[day].get("sleep") == point["value"] / 3600):
                            valid.add(day)
                if last in recent:
                    kept[last] = packet
            else:
                history.read_issues.add("проверка ночей Garmin")
        except (ValueError, KeyError, TypeError, OverflowError, SQLAlchemyError):
            history.read_issues.add("проверка ночей Garmin")
            valid.clear()
        for day in blocks[last] - valid:
            if "sleep" in history.days[day]:
                history.exclude(day, "sleep", "длительность сна не подтверждена")
    return kept


def sports_present(sports):
    types = {s for s,_ in sports}
    return bool(types & SPORTS["tennis"]), bool(types & SPORTS["cycling"])


def garmin_rows(session, store, root, history, source, end):
    rows = session.execute(
        text("""
    select s.id,s.source_local_date d,s.surface_code kind,s.activity_type sport,
           s.external_record_id eid,s.source_local_timestamp ts,
           a.content_hash,a.relative_storage_path,a.byte_size
    from garmin_source_records s
    left join garmin_raw_payloads g on g.id=s.raw_payload_id
      and g.garmin_source_id=s.garmin_source_id
    left join raw_artifacts a on a.id=g.raw_artifact_id and a.content_hash=g.content_hash
      and a.kind='garmin_payload' and a.media_type='application/json'
    where s.garmin_source_id=:source and s.projection_status='current'
      and s.record_status in ('ok','partial') and s.source_local_date<=:end
      and s.surface_code in ('sleep','hrv_status','activities')
    order by s.source_local_date,s.id"""),
        dict(source=source, end=str(end)),
    ).mappings()
    activities = defaultdict(dict)
    for row in rows:
        day, kind = row["d"], row["kind"]
        try:
            date.fromisoformat(day)
            metrics = dict(
                session.execute(
                    text("""select metric_code, value_number
                from garmin_record_metrics where record_id=:id and state='value'"""),
                    dict(id=row["id"]),
                )
                .tuples()
                .all()
            )
            obj = original(store, root, row)
            if kind == "sleep":
                sleep(history, day, obj, metrics)
                if "sleep" in history.days[day]:
                    history.sleep_records[day] = row["id"]
            elif kind == "hrv_status":
                h = obj["hrvSummary"]
                if h["calendarDate"] != day:
                    raise ValueError("night date")
                history.put(day, "night", h.get("lastNightAvg"))
            else:
                eid = row["eid"]
                (item,) = [
                    i for i in obj.get("activities", [obj]) if str(i.get("activityId")) == eid
                ]
                start = datetime.fromisoformat(item["startTimeLocal"])
                if (
                    not row["sport"]
                    or not eid
                    or eid in activities[day]
                    or str(start.date()) != day
                    or start != datetime.fromisoformat(row["ts"])
                ):
                    raise ValueError("ambiguous session")
                activities[day][eid] = (row["sport"], metrics.get("activityTrainingLoad"))
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
            AttributeError,
            RuntimeError,
        ):
            key = {"sleep": "sleep", "activities": "sport", "hrv_status": "night"}[kind]
            history.exclude(day, key, "непроверенная запись")
    for day, values in list(history.days.items()):
        if "steps" not in values or (day, "sport") in history.exclusions:
            continue
        sports = [s for s in activities[day].values() if s[0] not in ("walking", "breathwork")]
        history.put(day, "sport", int(bool(sports)))
        if sports:
            tennis,cycling = sports_present(sports)
            history.put(day, "tennis", int(tennis))
            history.put(day, "bike", int(cycling))
            if all(number(load) for _, load in sports):
                history.put(day, "load", sum(load for _, load in sports))
    history.resolve_nights()


@dataclass(frozen=True)
class GoogleSources:
    sleep: str | None = None
    hrv: str | None = None
    exercise: str | None = None


def google_rows(session, history, end, sources):
    """Exact per-stream identities only. No fallback across accounts or windows."""
    start = min(
        (date.fromisoformat(day) for day, row in history.days.items() if row),
        default=end - timedelta(days=96),
    )
    start = min(start, end - timedelta(days=96))
    for key, source in (("gsleep", sources.sleep), ("ghrv", sources.hrv)):
        if not source:
            for i in range(97):
                history.exclude(str(end - timedelta(days=i)), key, "не выбран источник")
    stop = end
    while stop >= start:
        first = stop - timedelta(days=29)
        if sources.sleep:
            result = read_source_sleep_range(
                session, provider="google", wake_date=stop, days=30, source_id=sources.sleep
            )
            if result["state"] == "read_limit_exceeded":
                history.read_issues.add("сон Google")
                for i in range(30):
                    history.exclude(str(stop - timedelta(days=i)), "gsleep", "лимит чтения")
            for series in result["series"]:
                for point in series["points"]:
                    day = str(point["wake_date"])
                    if day < str(start) or point["state"] == "no_records":
                        continue
                    if (
                        point["state"] == "value"
                        and not point["role_uncertain"]
                        and number(point["value"])
                    ):
                        history.put(day, "gsleep", point["value"] / 3600)
                    elif point["record_id"] or point["candidate_record_ids"]:
                        history.exclude(day, "gsleep", "нет подтверждённого основного сна")
        if sources.exercise and history.exercise_complete:
            try:
                exercise = read_saved_exercise(
                    session, source_id=sources.exercise, start_date=max(first, start), end_date=stop
                )
            except ValueError as exc:
                if exc.args != ("unknown exercise source",):
                    raise
                exercise = {"search_complete": False}
            if not exercise["search_complete"]:
                history.exercise_complete = False
            for item in exercise["sessions"] if exercise["search_complete"] else []:
                if item["type"] not in (None, "WALKING") and item["start_local"]:
                    day = str(item["start_local"])[:10]
                    history.days[day]["google_sport"] = 1
        stop = first - timedelta(days=1)
    if not history.exercise_complete:
        history.read_issues.add("занятия Google")
        for row in history.days.values():
            row.pop("google_sport", None)
    stop = end
    while sources.hrv and stop >= start:
        first = max(start, stop - timedelta(days=399))
        try:
            vital = read_google_daily_vitals(
                session,
                metric_code="daily_hrv_average_ms",
                source_id=sources.hrv,
                start_date=first,
                end_date=stop,
                max_records=2000,
            ).as_dict()
        except DailyVitalsReadCapError:
            history.read_issues.add("HRV Google")
            for i in range((stop - first).days + 1):
                history.exclude(str(stop - timedelta(days=i)), "ghrv", "лимит чтения")
        else:
            for series in vital["sources"]:
                for point in series["points"]:
                    day = point["source_local_date"]
                    if point["eligible"]:
                        history.put(day, "ghrv", point["value"])
                    else:
                        history.exclude(day, "ghrv", "значение исключено")
        stop = first - timedelta(days=1)


def read(profile, source, clock, *, google=GoogleSources(), comparisons=False):
    if not source or clock.utcoffset() is None:
        raise ValueError("exact Garmin source and aware clock required")
    end = clock.astimezone(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    root = profile / "artifacts"
    store = ContentAddressedGarminPayloadStore(root)
    history = History()
    with _read_session(profile) as session:
        daily_totals(session, store, history, source, clock, end)
        garmin_rows(session, store, root, history, source, end)
        packets = confirmed_sleep(session, source, end, history, comparisons=comparisons)
        google_rows(session, history, end, google)
        if comparisons:
            from .comparisons import describe

            history.comparisons = describe(session, profile, source, clock, end, history, packets)
    return end, history
