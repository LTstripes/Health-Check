"""Single saved snapshot. Local exclusions never become substitute measurements."""

import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import isfinite
from zoneinfo import ZoneInfo

from sqlalchemy import text

from healthcheck.chat_evidence import _read_session
from healthcheck.garmin.completed_steps_read import read_completed_steps_all_time
from healthcheck.garmin.daily_fields import SavedDailyFields
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**53 and isfinite(value)


class History:
    def __init__(self):
        self.days = defaultdict(dict)
        self.exclusions = {}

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
    fields = Daily()
    report = read_completed_steps_all_time(
        session,
        payload_store=store,
        source_id=source,
        evaluated_at=clock,
        end_date=end,
        on_original=fields.collect,
    )
    if not report.search_complete or report.reason:
        history.exclude(str(end), "steps", "итог не подтверждён")
        return
    daily = fields.select(report, source)
    for cell in report.cells:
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
            history.put(day, "tennis", int(any(s == "tennis_v2" for s, _ in sports)))
            history.put(day, "bike", int(any("cycling" in s for s, _ in sports)))
            if all(number(load) for _, load in sports):
                history.put(day, "load", sum(load for _, load in sports))
    history.resolve_nights()


def google_rows(session, history, end):
    rows = session.execute(
        text("""
    select s.id,s.stream_code kind,s.source_local_date d,gs.wake_date,s.record_status,
        m.metric_code,m.value_number,m.value_text
    from google_source_records s left join google_sleep_records gs on gs.record_id=s.id
    left join google_record_metrics m on m.record_id=s.id and m.state='value'
    where s.projection_status='current' and s.query_mode='list'
      and s.stream_code in ('daily_hrv','sleep','exercise')
      and coalesce(gs.wake_date,s.source_local_date)<=:end
    order by s.id"""),
        dict(end=str(end)),
    ).mappings()
    from itertools import groupby

    for _, group in groupby(rows, key=lambda row: row["id"]):
        entries = list(group)
        r = entries[0]
        if r["record_status"] not in ("ok", "partial"):
            continue
        day = r["d"]
        values = {
            m["metric_code"]: m["value_number"]
            if m["value_number"] is not None
            else m["value_text"]
            for m in entries
        }
        if r["kind"] == "sleep":
            day = r["wake_date"]
            if day and values.get("sleep_metadata_main_sleep") == "true":
                minutes = values.get("sleep_summary_minutes_asleep")
                history.put(day, "gsleep", minutes / 60 if number(minutes) else None)
        elif r["kind"] == "daily_hrv":
            history.put(day, "ghrv", values.get("daily_hrv_average_ms"))
        elif values.get("exercise_type") not in (None, "WALKING"):
            history.days[day]["google_sport"] = 1


def read(profile, source, clock):
    if not source or clock.utcoffset() is None:
        raise ValueError("exact Garmin source and aware clock required")
    end = clock.astimezone(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    root = profile / "artifacts"
    store = ContentAddressedGarminPayloadStore(root)
    history = History()
    with _read_session(profile) as session:
        daily_totals(session, store, history, source, clock, end)
        garmin_rows(session, store, root, history, source, end)
        google_rows(session, history, end)
    return end, history
