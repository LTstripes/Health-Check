"""One exact Garmin source, a bounded morning history and selected intraday dates."""

import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta, timezone
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, select

from healthcheck.analytics.similar_mornings import (
    AFTERNOON_HOUR,
    DETAIL_HOURS,
    LOOKBACK,
    MAX_MATCHES,
    TOLERANCE,
    Morning,
    Reading,
    afternoon_distance,
)
from healthcheck.analytics.sleep_source_view import (
    read_source_sleep_range,
    resolve_source_sleep_point,
)
from healthcheck.db.models import (
    GarminRawPayload,
    GarminRecordMetric,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.db.repositories import restore_stored_utc
from healthcheck.garmin.body_battery_read import MAX_PERIOD_RECORDS, MAX_RECORDS_PER_DAY
from healthcheck.garmin.completed_steps_read import read_completed_steps_windows
from healthcheck.garmin.daily_fields import SavedDailyFields
from healthcheck.garmin.normalization import (
    _TIMEZONE_PATHS,
    _UTC_OFFSET_PATHS,
    _parse_source_offset,
)
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.saved_sleep_analysis import _endpoint
from healthcheck.web.read_snapshot import ensure_read_snapshot

ZONE = timezone(timedelta(hours=3))
_SAMPLE = re.compile(r"payload\.bodyBatteryValuesArray\[([0-9]{1,5})\]")
_MAX_BYTES = 1024 * 1024
_DATE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)


class IncompleteChargeRead(ValueError):
    """Never present a prefix of the requested history as a complete search."""


def _artifacts():
    raw, artifact = GarminRawPayload, RawArtifact
    return (
        select(raw.id, artifact.content_hash, artifact.relative_storage_path, artifact.byte_size)
        .select_from(artifact)
        .join(raw, raw.raw_artifact_id == artifact.id).where(
            raw.content_hash == artifact.content_hash,
            raw.payload_format == "json", raw.parse_status.in_(("ok", "partial")),
            artifact.kind == "garmin_payload", artifact.media_type == "application/json",
        )
    )


def _original(session, store, record):
    raw = GarminRawPayload
    row = session.execute(
        _artifacts().where(raw.id == record.raw_payload_id,
                           raw.garmin_source_id == record.garmin_source_id,
                           raw.stream_code == record.stream_code)
    ).one_or_none()
    return _verified_content(store, record, row)


def _verified_content(store, record, row):
    if not row or record.record_status not in ("ok", "partial"):
        return None
    _, digest, path, size = row
    if (not re.fullmatch("[0-9a-f]{64}", digest) or path != f"payloads/{digest[:2]}/{digest}.json"
            or not 0 < size <= _MAX_BYTES):
        return None
    try:
        if (store.artifacts_root / path).resolve() != store.artifacts_root.absolute() / path:
            return None
        content = store.read(path, max_bytes=size)
        if len(content) == size and sha256(content).hexdigest() == digest:
            return json.loads(content, object_pairs_hook=_unique_object,
                              parse_constant=_reject_constant)
    except (OSError, ValueError, RuntimeError):
        return None


def _provisional_wake(session, store, source, day):
    record = GarminSourceRecord
    rows = session.scalars(select(record).where(
        record.garmin_source_id == source, record.projection_status == "current",
        record.source_local_date == day, record.source_path == "payload",
        record.stream_code == "daily_health", record.surface_code == "daily_summary",
    ).limit(2)).all()
    if len(rows) != 1:
        return None
    payload = _original(session, store, rows[0])
    if not isinstance(payload, dict) or payload.get("calendarDate") != str(day):
        return None
    fields = SavedDailyFields()
    fields.collect(rows[0].raw_payload_id, day, payload)
    return fields.by_raw_id.get(rows[0].raw_payload_id, {}).get("wake")


def _sleep(source, day, at):
    point = resolve_source_sleep_point(source, provider="garmin")
    seconds = point["value"]
    if (point["state"] != "value" or point["unit"] != "seconds"
            or type(seconds) not in (int, float) or not 0 < seconds <= 86400):
        return None
    item = next(s for s in source["sessions"] if s["record_id"] == point["record_id"])
    start, _ = _endpoint(item, "garmin", "start")
    end, _ = _endpoint(item, "garmin", "end")
    if not start or not end or start["regime"] != end["regime"]:
        return None
    begin, wake = (datetime.fromisoformat(x["local"]) for x in (start, end))
    if (begin.utcoffset() == wake.utcoffset() == timedelta(hours=3)
            and wake.date() == day and begin < wake <= at and wake - begin < timedelta(days=1)):
        return seconds, wake.hour * 60 + wake.minute, wake.second * 1_000_000 + wake.microsecond


def read_mornings(session, store, source, day, at):
    ensure_read_snapshot(session)
    first = day - timedelta(days=LOOKBACK)
    fields = SavedDailyFields()
    packet, = read_completed_steps_windows(
        session, source_id=source, windows=[(first, day)], evaluated_at=at,
        payload_store=store, on_original=fields.collect,
    )
    if not packet.search_complete or packet.reason not in (
        None, "no_completed_days", "source_not_evidenced",
    ):
        raise IncompleteChargeRead("daily summaries")
    charges = {d: values.get("wake") for d, values in fields.select(packet, source).items()}
    if day == at.astimezone(ZONE).date():
        charges[day] = _provisional_wake(session, store, source, day)

    # Six prior 30-day windows. Reuse the shortest supported read for the target
    # alone, never extending the calendar range past the selected day.
    history = {}
    windows = [(day - timedelta(days=i), 30) for i in range(1, LOOKBACK, 30)]
    for through, length in [*windows, (day, 7)]:
        nights = read_source_sleep_range(session, provider="garmin", source_id=source,
                                         wake_date=through, days=length)
        if nights["state"] not in ("records", "no_records") or len(nights["days"]) != length:
            raise IncompleteChargeRead("sleep")
        for entry in nights["days"]:
            d = date.fromisoformat(entry["wake_date"])
            if through == day and d != day:
                continue
            sources = entry["sources"]
            sleep = None
            if len(sources) == 1 and sources[0]["source"]["source_id"] == source:
                sleep = _sleep(sources[0], d, at)
            history[d] = Morning(d, charges.get(d), *(sleep or (None, None)))
    if set(history) != {first + timedelta(days=i) for i in range(LOOKBACK + 1)}:
        raise IncompleteChargeRead("calendar")
    return history


def _zone_matches(name, day):
    if name is None:
        return True
    if not isinstance(name, str) or not name:
        return False
    try:
        zone = ZoneInfo(name)
        midnight = datetime.combine(day, time(), ZONE)
        return all((midnight + timedelta(hours=h)).astimezone(zone).utcoffset()
                   == timedelta(hours=3) for h in (0, 12, 24))
    except (ZoneInfoNotFoundError, ValueError, OverflowError, OSError):
        return False


def _compatible_record(record, day):
    return (record.source_utc_offset_minutes in (None, 180)
            and _zone_matches(record.source_timezone, day))


def _bounds(item, day, today, *, day_field="date"):
    if item.get(day_field) != str(day) or any(
        item.get(key, str(day)) != str(day) for key in ("date", "calendarDate")
    ):
        return None
    # An adapter may retain only the first alias. Check all explicit evidence
    # on the original as well as the stored parent and sample coordinates.
    if any(not _zone_matches(item.get(key), day) for key in _TIMEZONE_PATHS):
        return None
    if any(item.get(key) is not None and _parse_source_offset(key, item[key]) != 180
           for key in _UTC_OFFSET_PATHS):
        return None
    bounds = []
    for key in ("startTimestamp", "endTimestamp"):
        clocks = item.get(key + "Local"), item.get(key + "GMT")
        if not all(isinstance(x, str) and _DATE_TIME.fullmatch(x) for x in clocks):
            return None
        local, utc = map(datetime.fromisoformat, clocks)
        if (local.utcoffset() not in (None, timedelta(hours=3))
                or utc.utcoffset() not in (None, timedelta())
                or local.replace(tzinfo=ZONE) != utc.replace(tzinfo=UTC)):
            return None
        bounds.append(local.replace(tzinfo=ZONE))
    start, end = bounds
    following = start + timedelta(days=1)
    if (start != datetime.combine(day, time(), ZONE) or not start < end <= following
            or (day != today and end != following)):
        return None
    return start, end


def _columns(descriptors):
    if not isinstance(descriptors, list) or len(descriptors) > 64:
        return {}
    columns, indices = {}, set()
    for descriptor in descriptors:
        key = descriptor["bodyBatteryValueDescriptorKey"]
        index = descriptor["bodyBatteryValueDescriptorIndex"]
        if (type(index) is not int or index < 0 or not isinstance(key, str)
                or not key or key in columns or index in indices
                or descriptor.get("key", key) != key or descriptor.get("index", index) != index):
            return {}
        columns[key] = index
        indices.add(index)
    return columns


def _samples(item, day, at):
    """Require explicit columns and a proven clock. No scalar or positional fallback."""
    if isinstance(item, list) and len(item) == 1:
        item = item[0]
    if not isinstance(item, dict):
        return {}
    bounds = _bounds(item, day, at.astimezone(ZONE).date())
    if not bounds:
        return {}
    columns = _columns(item.get("bodyBatteryValueDescriptorDTOList"))
    if not {"timestamp", "bodyBatteryLevel"} <= columns.keys():
        return {}
    clock, level = columns["timestamp"], columns["bodyBatteryLevel"]
    values = item["bodyBatteryValuesArray"]
    if not isinstance(values, list) or len(values) > MAX_RECORDS_PER_DAY:
        return {}
    coordinates = {}
    for index, pair in enumerate(values):
        if not isinstance(pair, list) or len(pair) <= max(clock, level):
            return {}
        stamp, value = pair[clock], pair[level]
        if type(stamp) is not int:
            return {}
        local = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=stamp)
        local = local.astimezone(ZONE)
        if not bounds[0] <= local < bounds[1]:
            return {}
        if local in coordinates and coordinates[local][1] != value:
            return {}
        # The adapter retains the first identical repeated sample.
        coordinates.setdefault(local, (index, value))
    return {i: Reading(local, v) for local, (i, v) in coordinates.items()
            if type(v) in (float, int) and 0 <= v <= 100 and local <= at}


def _verified_day(session, store, day, rows, at):
    parents = [record for record, _ in rows if record.source_path == "payload"]
    if len(parents) != 1 or not _compatible_record(parents[0], day):
        return ()
    parent = parents[0]
    original = _original(session, store, parent)
    try:
        expected = _samples(original, day, at)
    except (ValueError, KeyError, TypeError, IndexError, OverflowError):
        return ()
    found = {}
    instants = set()
    for record, metric in rows:
        path = _SAMPLE.fullmatch(record.source_path or "")
        if not path:
            continue
        index = int(path[1])
        instant = restore_stored_utc(record.source_timestamp_utc)
        if (instant is None or record.temporal_precision != "instant"
                or record.raw_payload_id != parent.raw_payload_id
                or record.record_index != index or not _compatible_record(record, day)
                or record.record_status not in ("ok", "partial") or instant in instants):
            return ()
        instants.add(instant)
        if instant > at:
            continue
        if not metric or metric.state != "value":
            continue
        sample = expected.get(index)
        if (sample is None or sample.local != instant or sample.level != metric.value_number
                or metric.capability_code != "body_battery" or metric.unit != "points"
                or metric.field_path != "payload.bodyBatteryValuesArray"):
            return ()
        found[index] = sample
    # A missing typed point near 16:00 could change the nearest reading. A missing
    # evening sample does not invalidate an independently verified afternoon.
    for index in expected.keys() - found.keys():
        if afternoon_distance(expected[index]) <= TOLERANCE:
            return ()
    return tuple(sorted(found.values(), key=lambda x: x.local))


def read_samples(session, store, source, days, at):
    """Only after ranking. Neither a missing outcome nor a trip can replace a match."""
    ensure_read_snapshot(session)
    if len(days) > MAX_MATCHES + 1 or any(d > at.astimezone(ZONE).date() for d in days):
        raise ValueError("invalid charge dates")
    record, metric = GarminSourceRecord, GarminRecordMetric
    rows = session.execute(select(record, metric).outerjoin(metric, and_(
        metric.record_id == record.id, metric.metric_code == "body_battery",
    )).where(
        record.garmin_source_id == source, record.projection_status == "current",
        record.stream_code == "intraday", record.surface_code == "body_battery",
        record.source_local_date.in_(days),
    ).limit(MAX_PERIOD_RECORDS + 1))
    groups = defaultdict(list)
    for count, row in enumerate(rows, 1):
        group = groups[row[0].source_local_date]
        if count > MAX_PERIOD_RECORDS or len(group) >= MAX_RECORDS_PER_DAY:
            raise IncompleteChargeRead("intraday samples")
        group.append(row)
    return {d: _verified_day(session, store, d, group, at) for d, group in groups.items()}


def _measured_hours(payload, day, at, *, hours_to_read=DETAIL_HOURS):
    """Separate saved stress response. Only exact MEASURED levels at the named hours."""
    if not isinstance(payload, dict):
        return {}
    bounds = _bounds(payload, day, at.astimezone(ZONE).date(), day_field="calendarDate")
    if not bounds:
        return {}
    columns = _columns(payload.get("bodyBatteryValueDescriptorsDTOList"))
    if not {"timestamp", "bodyBatteryStatus", "bodyBatteryLevel"} <= columns.keys():
        return {}
    clock = columns["timestamp"]
    state = columns["bodyBatteryStatus"]
    level = columns["bodyBatteryLevel"]
    values = payload["bodyBatteryValuesArray"]
    if not isinstance(values, list) or len(values) > MAX_RECORDS_PER_DAY:
        return {}
    last = max(columns.values())
    hours, seen = {}, set()
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for row in values:
        if not isinstance(row, list) or len(row) <= last or type(row[clock]) is not int:
            return {}
        instant = epoch + timedelta(milliseconds=row[clock])
        local = instant.astimezone(ZONE)
        if not bounds[0] <= local < bounds[1] or instant in seen:
            return {}
        seen.add(instant)
        if (local.hour in hours_to_read and local.time() == time(local.hour)
                and instant <= at and row[state] == "MEASURED"
                and type(row[level]) in (int, float) and 0 <= row[level] <= 100):
            hours[local.hour] = Reading(local, row[level])
    return hours


def read_detailed_hours(session, store, source, days, at):
    if len(days) > MAX_MATCHES + 1 or any(d > at.astimezone(ZONE).date() for d in days):
        raise ValueError("invalid detail dates")
    return _read_hours(session, store, source, days, at, DETAIL_HOURS)


def read_evening_window(session, store, source, day, at):
    """Include exact 16:00 for a past-day check only. No nearest-sample substitution."""
    if day >= at.astimezone(ZONE).date() or day < date.min + timedelta(days=LOOKBACK):
        raise ValueError("invalid evening date")
    days = [day - timedelta(days=i) for i in range(LOOKBACK + 1)]
    return _read_hours(session, store, source, days, at, (*DETAIL_HOURS, AFTERNOON_HOUR))


def _read_hours(session, store, source, days, at, hours):
    ensure_read_snapshot(session)
    record = GarminSourceRecord
    parents = session.scalars(select(record).where(
        record.garmin_source_id == source, record.projection_status == "current",
        record.stream_code == "intraday", record.surface_code == "stress",
        record.source_path == "payload", record.source_local_date.in_(days),
    ).limit(2 * len(days) + 1)).all()
    if len(parents) > 2 * len(days):
        raise IncompleteChargeRead("stress originals")
    grouped = defaultdict(list)
    for parent in parents:
        grouped[parent.source_local_date].append(parent)
    # Batch only the metadata. Load and verify each original separately, never
    # discarding a duplicate parent just because its payload is unavailable.
    raw = GarminRawPayload
    evidence = {row.id: row for row in session.execute(_artifacts().where(
        raw.id.in_([p.raw_payload_id for p in parents]), raw.garmin_source_id == source,
        raw.stream_code == "intraday",
    ))}
    result = {}
    for day, group in grouped.items():
        if len(group) != 1 or not _compatible_record(group[0], day):
            continue
        payload = _verified_content(store, group[0], evidence.get(group[0].raw_payload_id))
        try:
            result[day] = _measured_hours(payload, day, at, hours_to_read=hours)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError):
            continue
    return result
