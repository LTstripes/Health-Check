"""Complete seven-day HRV and heart-rate windows for the Personal Test pilot."""

from datetime import date

from healthcheck.garmin import personal_api as api
from healthcheck.garmin.observed_steps import _calendar_date, _decode
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_daily import _battery_window, _field, _identity, _stamp


def _check_window(stage, days, profile_pk):
    if (
        not isinstance(days, tuple)
        or len(days) != 7
        or any(type(day) is not date for day in days)
        or any((day - days[0]).days != i for i, day in enumerate(days))
    ):
        raise PersonalError(stage, "invalid_window")
    if type(profile_pk) is not int or profile_pk <= 0:
        raise PersonalError(stage, "invalid_profile")


def _fetch(stage, path, token, profile_pk, required_key):
    body, error = _decode(api._request(stage, path, token))
    if error:
        raise PersonalError(stage, "invalid_response")
    # A conflict anywhere in the response must take precedence over missing data.
    accounts = set()
    rows = body.get("hrvSummaries") if stage == "hrv" else None
    if (
        _identity(body, accounts)
        or (isinstance(rows, list)
            and any(_identity(row, accounts) for row in rows if isinstance(row, dict)))
        or accounts - {profile_pk}
    ):
        raise PersonalError(stage, "identity_conflict")
    if body.get(required_key) is None:
        raise PersonalError(stage, "identity_unverified")
    return body


def _metric(stage, row, key):
    cell = _field(row, key)
    if cell["state"] != "value":
        raise PersonalError(stage, "invalid_metric")
    return cell["value"]


def fetch_hrv(token: str, days: tuple[date, ...], profile_pk: int) -> dict[date, dict]:
    """Read both HRV averages in milliseconds, keyed by the returned calendar dates."""
    _check_window("hrv", days, profile_pk)
    path = f"/hrv-service/hrv/daily/{days[0]}/{days[-1]}"
    rows = _fetch("hrv", path, token, profile_pk, "userProfilePk").get("hrvSummaries")
    if not isinstance(rows, list):
        raise PersonalError("hrv", "invalid_response")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise PersonalError("hrv", "invalid_response")
        day = _calendar_date(row)
        if day not in days:
            raise PersonalError("hrv", "invalid_window")
        metrics = {key: _metric("hrv", row, key) for key in ("weeklyAvg", "lastNightAvg")}
        if result.setdefault(day, metrics) != metrics:
            raise PersonalError("hrv", "conflicting_day")
    if len(result) != len(days):
        raise PersonalError("hrv", "incomplete_window")
    return result


def _columns(descriptors):
    if not isinstance(descriptors, list):
        raise PersonalError("heart_rate", "invalid_descriptors")
    columns, indices = {}, set()
    for descriptor in descriptors:
        if not isinstance(descriptor, dict):
            raise PersonalError("heart_rate", "invalid_descriptors")
        key, index = descriptor.get("key"), descriptor.get("index")
        if (
            not isinstance(key, str) or not key or key in columns
            or type(index) is not int or not 0 <= index < len(descriptors) or index in indices
        ):
            raise PersonalError("heart_rate", "invalid_descriptors")
        columns[key] = index
        indices.add(index)
    if not {"timestamp", "heartrate"} <= columns.keys():
        raise PersonalError("heart_rate", "invalid_descriptors")
    return columns["timestamp"], columns["heartrate"], len(columns)


def _readings(body, day):
    # The two reports share Garmin's fractional GMT and local wall-clock format.
    if not {"startTimestampGMT", "endTimestampGMT"} <= body.keys():
        raise PersonalError("heart_rate", "invalid_window")
    try:
        bounds = _battery_window(body, day)
    except OverflowError:
        bounds = None
    if bounds is None:
        raise PersonalError("heart_rate", "invalid_window")
    clock, pulse, width = _columns(body.get("heartRateValueDescriptors"))
    samples = body.get("heartRateValues")
    if not isinstance(samples, list):
        raise PersonalError("heart_rate", "invalid_response")
    readings = {}
    for sample in samples:
        if not isinstance(sample, list) or len(sample) != width:
            raise PersonalError("heart_rate", "invalid_sample")
        epoch, value = sample[clock], sample[pulse]
        stamp = _stamp(epoch) if type(epoch) is int else None
        if stamp is None or not bounds[0] <= stamp < bounds[1]:
            raise PersonalError("heart_rate", "invalid_time")
        if value is not None and (type(value) is not int or not 0 <= value < 2**31):
            raise PersonalError("heart_rate", "invalid_metric")
        if readings.setdefault(epoch, value) != value:
            raise PersonalError("heart_rate", "conflicting_sample")
    if not any(value is not None for value in readings.values()):
        raise PersonalError("heart_rate", "incomplete_window")
    return readings


def fetch_heart_rate(token: str, days: tuple[date, ...], profile_pk: int) -> dict[date, dict]:
    """Preserve gaps and return a stable [epoch_ms, bpm] series for each day."""
    _check_window("heart_rate", days, profile_pk)
    result, seen = {}, set()
    for day in days:
        path = f"/wellness-service/wellness/dailyHeartRate?date={day}"
        body = _fetch("heart_rate", path, token, profile_pk, "userProfilePK")
        calendar = body.get("calendarDate")
        if isinstance(calendar, dict):
            calendar = calendar.get("localDate")
        if _calendar_date({"calendarDate": calendar}) != day:
            raise PersonalError("heart_rate", "date_mismatch")
        readings = _readings(body, day)
        if not seen.isdisjoint(readings):
            raise PersonalError("heart_rate", "conflicting_sample")
        seen.update(readings)
        result[day] = {
            "restingHeartRate": _metric("heart_rate", body, "restingHeartRate"),
            "heartRateValues": [[epoch, readings[epoch]] for epoch in sorted(readings)],
        }
    return result
