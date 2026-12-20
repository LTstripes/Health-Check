"""Supplementary Garmin sleep fields for Overview."""

from collections import Counter, defaultdict
from datetime import date

from sqlalchemy import select

from healthcheck.db.models import GarminRecordMetric, GarminSourceRecord
from healthcheck.garmin.daily_fields import _valid
from healthcheck.garmin.sleep_original import selected_sleep_originals
from healthcheck.web.sleep_view import point_state

MAX_SLEEP_TOTAL = 32 * 1024 * 1024


def _occupied(session, source_id, start, end):
    """Any dedicated record, even a null/invalid/collision, reserves that date."""
    record, metric = GarminSourceRecord, GarminRecordMetric
    bounds = (record.garmin_source_id == source_id, record.projection_status == "current",
              record.stream_code == "intraday", record.source_local_date.between(start, end))
    surfaces = ("stress", "spo2", "respiration")
    typed = select(record.surface_code, record.source_local_date).where(
        *bounds, record.surface_code.in_(surfaces))
    legacy = select(metric.capability_code, record.source_local_date).join(
        record, record.id == metric.record_id).where(
            *bounds, record.surface_code.is_(None), metric.capability_code.in_(surfaces))
    return set(session.execute(typed.union(legacy)))


def summary_gaps(session, paths, source_id, start, end, daily, sleep):
    """At most one eligible sleep original per wake date. Never read a previous-period night."""
    points = (sleep or {}).get("points", ())
    if not points and not any(values.keys() - {"wake"} for values in daily.values()):
        return {}
    occupied = _occupied(session, source_id, start, end)
    extra = defaultdict(dict)
    for day, values in daily.items():
        if not start <= day <= end:
            continue
        for key, value in values.items():
            if key == "wake":
                continue  # Separate morning observation, independent of intraday maxima.
            if ("spo2" if key == "oxygen" else "stress", day) not in occupied:
                extra[key][day.isoformat()] = value

    counts = Counter(p["analytic_date"] for p in points)
    selected = {}
    for point in points:
        iso = point["analytic_date"]
        if (not iso or counts[iso] != 1 or not point.get("record_id")
                or point_state(point) not in ("present", "partial") or point["value"] <= 0):
            continue
        day = date.fromisoformat(iso)
        if start <= day <= end and ("respiration", day) not in occupied:
            selected[point["record_id"]] = (day, point["value"])
    for day, original in selected_sleep_originals(
        session, paths.root, selected, source_id=source_id, max_bytes=MAX_SLEEP_TOTAL,
    ):
        value = original["dailySleepDTO"].get("averageRespirationValue")
        if _valid("breathing", value):
            extra["breathing"][day.isoformat()] = value
    return extra
