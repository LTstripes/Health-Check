import json
from datetime import UTC, date, datetime, timedelta

import pytest

from healthcheck.garmin import personal_api as api
from healthcheck.garmin.personal_cardio import fetch_heart_rate, fetch_hrv

DAYS = tuple(date(2098, 12, 29) + timedelta(days=i) for i in range(7))
PK = 1234


@pytest.fixture
def wire(monkeypatch):
    pending, calls = [], []

    def request(stage, path, token):
        assert token == "test-token"
        calls.append((stage, path))
        reply = pending.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, bytes) else json.dumps(reply).encode()

    monkeypatch.setattr(api, "_request", request)
    return pending, calls


def _hrv():
    return {
        "userProfilePk": PK,
        "hrvSummaries": [
            {"calendarDate": str(day), "weeklyAvg": i, "lastNightAvg": 30 + i}
            for i, day in enumerate(DAYS)
        ],
    }


def _heart(day, offset=3):
    tomorrow = day + timedelta(days=1)
    start = datetime.combine(day, datetime.min.time(), UTC) - timedelta(hours=offset)
    epoch = int(start.timestamp() * 1000)
    return {
        "userProfilePK": PK,
        "calendarDate": {"localDate": str(day)},
        "startTimestampLocal": f"{day}T00:00:00.0",
        "endTimestampLocal": f"{tomorrow}T00:00:00.0",
        "startTimestampGMT": f"{start:%Y-%m-%dT%H:%M:%S}.0",
        "endTimestampGMT": f"{start + timedelta(days=1):%Y-%m-%dT%H:%M:%S}.0",
        "restingHeartRate": 55,
        "heartRateValueDescriptors": [
            {"index": 0, "key": "timestamp"}, {"index": 1, "key": "heartrate"},
        ],
        "heartRateValues": [[epoch, 56], [epoch + 120_000, None], [epoch + 240_000, 58]],
    }


def test_exact_requests_minimal_fields_and_stable_series(wire):
    pending, calls = wire
    hrv = _hrv()
    rows = hrv["hrvSummaries"]
    rows.reverse()
    rows.append(dict(rows[0], source="Garmin", userProfilePK=PK))
    hearts = [_heart(day) for day in DAYS]
    first = hearts[0]
    first["calendarDate"] = str(DAYS[0])
    first["heartRateValueDescriptors"] = [
        {"index": 1, "key": "timestamp"}, {"index": 0, "key": "heartrate"},
    ]
    values = first["heartRateValues"]
    first["heartRateValues"] = [[v, t] for t, v in [values[2], values[1], values[0], values[2]]]
    pending.extend([hrv, *hearts])
    assert fetch_hrv("test-token", DAYS, PK) == {
        day: {"weeklyAvg": i, "lastNightAvg": 30 + i} for i, day in enumerate(DAYS)
    }
    assert fetch_heart_rate("test-token", DAYS, PK) == {
        day: {"restingHeartRate": 55, "heartRateValues": _heart(day)["heartRateValues"]}
        for day in DAYS
    }
    assert calls == [
        ("hrv", "/hrv-service/hrv/daily/2098-12-29/2099-01-04"),
        *(("heart_rate", f"/wellness-service/wellness/dailyHeartRate?date={day}") for day in DAYS),
    ]


@pytest.mark.parametrize("fetch", [fetch_hrv, fetch_heart_rate])
@pytest.mark.parametrize("days,pk", [
    (DAYS[:-1], PK), ((*DAYS[:-1], DAYS[-2]), PK), (DAYS, True), (DAYS, 0),
])
def test_invalid_window_or_binding_before_requests(wire, fetch, days, pk):
    with pytest.raises(api.PersonalError):
        fetch("test-token", days, pk)
    assert not wire[1]


@pytest.mark.parametrize("fetch", [fetch_hrv, fetch_heart_rate])
@pytest.mark.parametrize("reply", [
    b'{"secret":1,"secret":2}', b'{"secret":NaN}', b'[]', b'{"secret":',
])
def test_reject_invalid_json_or_shape_without_disclosure(wire, fetch, reply):
    wire[0].append(reply)
    with pytest.raises(api.PersonalError) as exc:
        fetch("test-token", DAYS, PK)
    assert exc.value.category == "invalid_response"
    assert "secret" not in str(exc.value) and "test-token" not in str(exc.value)


@pytest.mark.parametrize("fetch,body,key", [
    (fetch_hrv, _hrv(), "userProfilePk"), (fetch_heart_rate, _heart(DAYS[0]), "userProfilePK"),
])
@pytest.mark.parametrize("value,category", [
    (None, "identity_unverified"), (PK + 1, "identity_conflict"), (True, "identity_conflict"),
])
def test_missing_binding_differs_from_conflict(wire, fetch, body, key, value, category):
    wire[0].append(body | {key: value, "userProfileId": PK})
    with pytest.raises(api.PersonalError, match=category):
        fetch("test-token", DAYS, PK)


def test_hrv_conflict_takes_priority_over_missing_envelope_pk_or_earlier_bad_row(wire):
    body = _hrv()
    del body["userProfilePk"]
    body["hrvSummaries"][0] = None
    body["hrvSummaries"][-1]["userProfilePk"] = PK + 1
    wire[0].append(body)
    with pytest.raises(api.PersonalError, match="identity_conflict"):
        fetch_hrv("test-token", DAYS, PK)


@pytest.mark.parametrize("patch", [
    {"userProfilePk": None, "userProfilePK": PK},
    {"userProfilePk": float(PK)}, {"source": "other"}, {"userProfileId": PK + 1},
    {"hrvSummaries": _hrv()["hrvSummaries"][:-1]}, {"hrvSummaries": [None]},
])
def test_hrv_requires_bound_envelope_and_all_days(wire, patch):
    wire[0].append(_hrv() | patch)
    with pytest.raises(api.PersonalError):
        fetch_hrv("test-token", DAYS, PK)


@pytest.mark.parametrize("patch", [
    {"calendarDate": "2099-01-05"}, {"calendarDate": {"localDate": str(DAYS[0])}},
    {"weeklyAvg": True}, {"lastNightAvg": 30.0}, {"lastNightAvg": None},
    {"weeklyAvg": 2**31}, {"lastNightAvg": -1}, {"lastNightAvg": 31},
    {"source": "other"}, {"userProfilePK": PK + 1},
])
def test_invalid_or_conflicting_duplicate_cannot_hide_behind_valid_hrv(wire, patch):
    body = _hrv()
    rows = body["hrvSummaries"]
    rows.append(rows[0] | patch)
    wire[0].append(body)
    with pytest.raises(api.PersonalError):
        fetch_hrv("test-token", DAYS, PK)


@pytest.mark.parametrize("patch", [
    {"userProfilePK": None, "userProfilePk": PK},
    {"userProfilePK": float(PK)}, {"userProfileId": PK + 1}, {"source": "other"},
    {"calendarDate": str(DAYS[1])}, {"calendarDate": {"localDate": str(DAYS[1])}},
    {"calendarDate": "20981229"}, {"calendarDate": None},
    {"restingHeartRate": True}, {"restingHeartRate": -1},
    {"startTimestampGMT": None}, {"endTimestampGMT": "2098-12-28T21:04:00.0"},
    {"startTimestampLocal": "2098-12-28T23:59:59.0"},
    {"endTimestampLocal": "2098-12-30T00:00:00.1"},
    {"heartRateValues": [None]}, {"heartRateValues": None}, {"heartRateValues": [[42]]},
    {"heartRateValueDescriptors": None},
])
def test_heart_requires_exact_date_identity_bounds_and_values(wire, patch):
    wire[0].append(_heart(DAYS[0]) | patch)
    with pytest.raises(api.PersonalError):
        fetch_heart_rate("test-token", DAYS, PK)


@pytest.mark.parametrize("index,key", [
    (0, "heartrate"), (True, "heartrate"), (2, "heartrate"), (-1, "heartrate"),
    (1, "timestamp"), (1, "unknown"),
])
def test_no_positional_fallback_for_invalid_columns(wire, index, key):
    body = _heart(DAYS[0])
    body["heartRateValueDescriptors"][1] = {"index": index, "key": key}
    wire[0].append(body)
    with pytest.raises(api.PersonalError, match="invalid_descriptors"):
        fetch_heart_rate("test-token", DAYS, PK)


@pytest.mark.parametrize("value", [True, 56.0, -1, 2**31, "56", None, 57])
def test_bad_value_or_conflict_at_same_instant(wire, value):
    body = _heart(DAYS[0])
    points = body["heartRateValues"]
    points.append([points[0][0], value])
    wire[0].append(body)
    with pytest.raises(api.PersonalError):
        fetch_heart_rate("test-token", DAYS, PK)


@pytest.mark.parametrize("weekly,night", [(None, 33), (3, None), (None, None)])
def test_explicit_hrv_gaps_preserve_the_week(wire, weekly, night):
    body = _hrv()
    body["hrvSummaries"][3].update(weeklyAvg=weekly, lastNightAvg=night)
    wire[0].append(body)
    result = fetch_hrv("test-token", DAYS, PK)
    assert result[DAYS[3]] == {"weeklyAvg": weekly, "lastNightAvg": night}
    assert [result[day]["weeklyAvg"] for day in DAYS] == [0, 1, 2, weekly, 4, 5, 6]


@pytest.mark.parametrize("empty", [True, False])
def test_empty_and_all_null_series_preserve_dates_and_coordinates(wire, empty):
    hearts = [_heart(day) for day in DAYS]
    points = [] if empty else [[t, None] for t, _ in hearts[3]["heartRateValues"]]
    hearts[3].update(restingHeartRate=None, heartRateValues=points)
    wire[0].extend(hearts)
    result = fetch_heart_rate("test-token", DAYS, PK)
    assert result[DAYS[3]] == {"restingHeartRate": None, "heartRateValues": points}
    for i, day in enumerate(DAYS):
        if i != 3:
            assert result[day]["heartRateValues"] == hearts[i]["heartRateValues"]


@pytest.mark.parametrize("key", ["weeklyAvg", "lastNightAvg"])
def test_missing_hrv_field_is_not_a_null_reading(wire, key):
    body = _hrv()
    del body["hrvSummaries"][3][key]
    wire[0].append(body)
    with pytest.raises(api.PersonalError, match="invalid_metric"):
        fetch_hrv("test-token", DAYS, PK)


@pytest.mark.parametrize("key", [
    "heartRateValues", "heartRateValueDescriptors", "restingHeartRate",
    "startTimestampGMT", "endTimestampGMT", "userProfilePK", "calendarDate",
])
def test_empty_series_still_requires_a_complete_bound_response(wire, key):
    body = _heart(DAYS[0]) | {"heartRateValues": [], "restingHeartRate": None}
    del body[key]
    wire[0].append(body)
    with pytest.raises(api.PersonalError):
        fetch_heart_rate("test-token", DAYS, PK)


@pytest.mark.parametrize("shift", [-1, 86_400_000, 1.0])
def test_gaps_require_integer_coordinates_inside_the_day(wire, shift):
    body = _heart(DAYS[0])
    points = body["heartRateValues"]
    points[1][0] = points[0][0] + shift
    wire[0].append(body)
    with pytest.raises(api.PersonalError, match="invalid_time"):
        fetch_heart_rate("test-token", DAYS, PK)


def test_reused_instant_across_days_even_if_both_windows_allow_it(wire):
    first, second = _heart(DAYS[0]), _heart(DAYS[1], offset=4)
    first["heartRateValues"].append(second["heartRateValues"][0])
    wire[0].extend([first, second])
    with pytest.raises(api.PersonalError, match="conflicting_sample"):
        fetch_heart_rate("test-token", DAYS, PK)


def test_late_failure_neither_retries_nor_returns_a_partial_window(wire):
    pending, calls = wire
    pending.extend(_heart(day) for day in DAYS[:5])
    pending.append(api.PersonalError("heart_rate", "timeout"))
    with pytest.raises(api.PersonalError, match="timeout"):
        fetch_heart_rate("test-token", DAYS, PK)
    assert len(calls) == 6
