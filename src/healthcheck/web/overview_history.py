"""Extra Garmin fields on Overview only, including a separate morning reading."""

from collections import Counter, defaultdict
from datetime import date
from math import isfinite

from sqlalchemy import select

from healthcheck.db.models import GarminRecordMetric, GarminSourceRecord
from healthcheck.garmin.sleep_original import selected_sleep_originals
from healthcheck.web.sleep_view import point_state

MAX_SLEEP_TOTAL = 32 * 1024 * 1024
_DAILY = {"stress": "averageStressLevel", "peak": "maxStressLevel", "oxygen": "averageSpo2",
          "wake": "bodyBatteryAtWakeTime"}


def _valid(key, value):
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
        return False
    if key == "breathing":
        return 0 < value < 2**31
    return (0 < value if key == "oxygen" else 0 <= value) and value <= 100


class SavedDailyFields:
    """Extract only four fields as the two Steps windows verify the same bytes."""

    def __init__(self):
        self.by_raw_id = {}

    def collect(self, raw_id, day, payload):
        if payload.get("date", day.isoformat()) != day.isoformat():
            return
        values = {key: payload[field] for key, field in _DAILY.items()
                  if _valid(key, payload.get(field))}
        if values:
            self.by_raw_id[raw_id] = values

    def select(self, packet, source_id):
        # A missing step count says nothing about the other fields. The verified
        # post-boundary acquisition, including the most recent correction, does.
        if packet.source_id != source_id or not packet.search_complete or packet.reason:
            return {}
        dates = {}
        for cell in packet.cells:
            latest = [item for item in cell.evidence if item.received_at == cell.latest_received_at]
            originals = {item.raw_payload_id for item in latest}
            if (cell.source_id == source_id and len(originals) == 1
                    and all(item.acquisition_proven for item in latest)):
                values = self.by_raw_id.get(originals.pop())
                if values:
                    dates[cell.calendar_date] = values
        return dates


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
