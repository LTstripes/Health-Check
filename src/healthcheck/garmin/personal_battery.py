"""Validated min/max pairs for the Test pilot. No change to the daily maximum reader."""

import json

from healthcheck.garmin import personal_api as api
from healthcheck.garmin.body_battery_read import MAX_RECORDS_PER_DAY
from healthcheck.garmin.observed_steps import _calendar_date, _reject_constant, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_cardio import _check_window
from healthcheck.garmin.personal_daily import _battery_window, _identity, _stamp
from healthcheck.garmin.personal_steps import _now

STAGE = "body_battery"
VALUES = "bodyBatteryValuesArray"


def _window(raw, days, profile_pk, *, summaries=False):
    try:
        rows = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise PersonalError(STAGE, "invalid_response") from None
    if summaries:
        profiles = set()
        if not isinstance(rows, dict):
            raise PersonalError(STAGE, "invalid_response")
        if _identity(rows, profiles) or profiles - {profile_pk}:
            raise PersonalError(STAGE, "identity_conflict")
        rows = rows.get("data")
    if not isinstance(rows, list):
        raise PersonalError(STAGE, "invalid_response")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise PersonalError(STAGE, "invalid_response")
        profiles = set()
        if _identity(row, profiles) or profiles - {profile_pk}:
            raise PersonalError(STAGE, "identity_conflict")
        if summaries and (not row.get("source") or row.get("userProfilePk") != profile_pk):
            raise PersonalError(STAGE, "identity_unverified")
        day = _calendar_date(row if summaries else {"calendarDate": row.get("date")})
        if day not in days or day in result:
            raise PersonalError(STAGE, "invalid_window")
        result[day] = row
    if len(result) != len(days):
        raise PersonalError(STAGE, "invalid_window")
    return result


def _collapsible(low, high, columns):
    clock, level = columns["timestamp"], columns["bodyBatteryLevel"]
    levels = low[level], high[level]
    # Both times were validated. A shifted empty pair disputes the whole day.
    if levels == (None, None) and low[clock] != high[clock]:
        return False
    if any(type(value) not in (int, float) or not 0 <= value <= 100 for value in levels):
        raise PersonalError(STAGE, "invalid_sample")
    return json.dumps(low) == json.dumps(high)


def _points(row, day, received, seen=None):
    if not {"startTimestampGMT", "endTimestampGMT"} <= row.keys():
        raise PersonalError(STAGE, "invalid_window")
    bounds = _battery_window(row, day)
    if bounds is None:
        raise PersonalError(STAGE, "invalid_window")
    descriptors = row.get("bodyBatteryValueDescriptorDTOList")
    if not isinstance(descriptors, list):
        raise PersonalError(STAGE, "invalid_descriptors")
    columns = {}
    for item in descriptors:
        if not isinstance(item, dict):
            raise PersonalError(STAGE, "invalid_descriptors")
        key = item.get("bodyBatteryValueDescriptorKey")
        index = item.get("bodyBatteryValueDescriptorIndex")
        if (
            not isinstance(key, str) or not key or key in columns
            or type(index) is not int or not 0 <= index < len(descriptors)
        ):
            raise PersonalError(STAGE, "invalid_descriptors")
        columns[key] = index
    if (not {"timestamp", "bodyBatteryLevel"} <= columns.keys()
            or len(set(columns.values())) != len(columns)):
        raise PersonalError(STAGE, "invalid_descriptors")
    samples = row.get(VALUES)
    if not isinstance(samples, list) or len(samples) > MAX_RECORDS_PER_DAY or len(samples) % 2:
        raise PersonalError(STAGE, "incomplete_day")
    # A mismatched pair must not hide a malformed sample or a cross-day collision.
    clocks = set()
    for sample in samples:
        if not isinstance(sample, list) or len(sample) != len(columns):
            raise PersonalError(STAGE, "invalid_sample")
        epoch = sample[columns["timestamp"]]
        stamp = _stamp(epoch) if type(epoch) is int else None
        if stamp is None or not bounds[0] <= stamp < bounds[1] or stamp > received:
            raise PersonalError(STAGE, "invalid_time")
        clocks.add(epoch)
    if seen is not None:
        if clocks & seen:
            raise PersonalError(STAGE, "conflicting_sample")
        seen.update(clocks)
    # Within one day, only two collapsible pairs can establish a hard conflict.
    # An overlap involving a disputed pair rejects that whole day in either order.
    pairs = zip(samples[::2], samples[1::2], strict=True)
    collapsible = [low for low, high in pairs if _collapsible(low, high, columns)]
    points = {
        item[columns["timestamp"]]: item[columns["bodyBatteryLevel"]] for item in collapsible
    }
    if len(points) != len(collapsible):
        raise PersonalError(STAGE, "conflicting_sample")
    if 2 * len(collapsible) != len(samples):
        raise PersonalError(STAGE, "ambiguous_pair")
    return [[epoch, points[epoch]] for epoch in sorted(points)]


def fetch_battery(token, days, profile_pk, *, verified):
    _check_window(STAGE, days, profile_pk)
    # Battery has no own profile field. Fallback verifies identity, ignoring Steps totals.
    if not verified:
        proof = api.fetch_steps("summaries", days[0], days[-1], token)
        _window(proof, days, profile_pk, summaries=True)
    path = (
        "/wellness-service/wellness/bodyBattery/reports/daily"
        f"?startDate={days[0]}&endDate={days[-1]}&chunks=480"
    )
    raw = api._request(STAGE, path, token)
    received = _now()
    rows = _window(raw, days, profile_pk)
    accepted, rejected, seen = {}, [], set()
    for day in days:
        try:
            accepted[day] = {VALUES: _points(rows[day], day, received, seen)}
        except PersonalError as exc:
            if exc.category != "ambiguous_pair":
                raise
            rejected.append(day)
        except (OverflowError, RecursionError):
            raise PersonalError(STAGE, "invalid_response") from None
    if not accepted:
        raise PersonalError(STAGE, "ambiguous_pair")
    return accepted, rejected
