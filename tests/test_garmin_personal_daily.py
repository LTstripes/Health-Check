"""All profiles, credentials and HTTPS replies below are synthetic."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from healthcheck.db.models import GarminSleepRecord, GarminSourceRecord
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_daily as probe
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from test_body_battery_read import seed_battery
from test_garmin_observed_steps import saved_database as saved_database
from test_garmin_observed_steps import source
from test_garmin_personal_steps import (
    AT,
    DATES,
    DAY,
    ECHO,
    KEY,
    START,
    TOKEN,
    assert_safe,
    response,
)
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire
from test_sleep_production_shape import milliseconds, production_sleep


def _persist(session, store, stream, payload, identity):
    return (
        GarminPersistenceRepository(session, payload_store=store)
        .persist_result(
            normalize_garmin_payload(payload, stream=stream, source_identity=identity),
            payload=payload,
            received_at=AT,
        )
        .source.id
    )


@pytest.fixture
def profile(saved_database, setup_key, monkeypatch, wire):
    session, store = saved_database
    identity = source()
    _persist(session, store, "sleep", production_sleep(), identity)
    _persist(
        session,
        store,
        "daily_health",
        {
            "calendarDate": str(DAY),
            "restingHeartRate": 52,
            "hrvSummary": {"calendarDate": str(DAY), "weeklyAvg": 31},
        },
        identity,
    )
    seed_battery(session, store, day=DAY, values=(80, 20), received=AT, identity=identity)
    session.commit()
    profile = store.artifacts_root.parent
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    return profile


def _column(key, index):
    return {"bodyBatteryValueDescriptorKey": key, "bodyBatteryValueDescriptorIndex": index}


def _battery(day):
    stamp = milliseconds(datetime.fromisoformat(day).replace(tzinfo=UTC))
    return {
        "date": day,
        "bodyBatteryValueDescriptorDTOList": [
            _column("bodyBatteryLevel", 1),
            _column("timestamp", 0),
        ],
        "bodyBatteryValuesArray": [[stamp, 80], [stamp + 60000, 20]],
    }


def _responses():
    sleep = [
        {"calendarDate": day, "sleepTimeSeconds": 28800, "id": i, "userProfilePK": 1234}
        for i, day in enumerate(DATES, 1)
    ]
    sleep[-1].update(
        production_sleep()["dailySleepDTO"], napTimeSeconds=0, dailyNapDTOS=[{"napTimeSec": 0}]
    )
    hrv = {
        "userProfilePk": 1234,
        "hrvSummaries": [
            {
                "calendarDate": day,
                "weeklyAvg": 31,
                "lastNightAvg": 28,
                "baseline": {"balancedLow": 24, "balancedUpper": 39},
            }
            for day in DATES
        ],
    }
    hearts = [
        {"calendarDate": {"localDate": day}, "userProfilePK": 1234, "restingHeartRate": 52}
        for day in DATES
    ]
    return [sleep, hrv, [_battery(d) for d in DATES], *hearts]


def _queue(wire, data):
    wire[1].extend(response(item) for item in [TOKEN.encode(), *data])


def test_opt_in_and_real_readers_across_moscow_midnight(profile, wire, monkeypatch, capsys, caplog):
    calls, _ = wire
    args = ["--profile", str(profile)]
    assert probe.main(args) == 0 and not calls
    capsys.readouterr()
    _queue(wire, _responses())
    times = iter(AT + timedelta(seconds=i * 2) for i in range(11))
    monkeypatch.setattr(probe, "_now", lambda: next(times))

    def files():
        return {
            p: p.read_bytes()
            for p in profile.rglob("*")
            if p.is_file() and not p.name.endswith("-shm")
        }

    before = files()
    assert probe.main([*args, "compare"]) == 0
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["window"] == [str(START), str(DAY)]
    assert report["account_binding"] == "unverified"
    assert report["requests"][-1]["received_at"] == (AT + timedelta(seconds=20)).isoformat()
    last = report["days"][str(DAY)]
    for pair in last.values():
        assert pair["comparison"] == "preliminary_match", pair
    assert last["sleep"]["personal"]["bounds"] == "checked"
    assert last["sleep"]["personal"]["wake_date"] == "checked"
    assert last["sleep"]["personal"]["additional_fields"] == {
        "napTimeSeconds": "value",
        "napTimeSec": {"value": 1},
    }
    assert last["hrv"]["personal"]["additional_fields"] == {
        "lastNightAvg": "value",
        "balancedLow": "value",
        "balancedUpper": "value",
    }
    assert last["body_battery"]["maximum_times_utc_comparison"] == "preliminary_match"
    assert last["body_battery"]["sample_count_comparison"] == "preliminary_match"
    assert last["body_battery"]["personal"]["profile"] == "not_in_schema"
    assert report["days"][str(START)]["sleep"]["comparison"] == "unavailable"
    query = f"?startDate={START}&endDate={DAY}"
    assert [call.split(b"\r\n", 1)[0].decode() for call in calls] == [
        f"POST {api.TOKEN_PATH} HTTP/1.1",
        f"GET /sleep-service/sleep/dailySleepSummariesByDate{query} HTTP/1.1",
        f"GET /hrv-service/hrv/daily/{START}/{DAY} HTTP/1.1",
        f"GET /wellness-service/wellness/bodyBattery/reports/daily{query} HTTP/1.1",
        *(f"GET /wellness-service/wellness/dailyHeartRate?date={day} HTTP/1.1" for day in DATES),
    ]
    assert all(f"Bearer {TOKEN}".encode() in c and KEY.encode() not in c for c in calls[1:])
    assert files() == before
    assert_safe(profile, out + err + caplog.text)


def test_source_selection_before_exchange(profile, saved_database, wire):
    session, store = saved_database
    other = _persist(
        session,
        store,
        "daily_health",
        {"calendarDate": str(DAY), "restingHeartRate": 0},
        source("another"),
    )
    session.commit()
    with pytest.raises(api.PersonalError, match="source_selection_required"):
        probe.compare(profile)
    assert not wire[0]
    _queue(wire, _responses())
    last = probe.compare(profile, other)["days"][str(DAY)]
    assert last["rhr"]["saved"]["value"] == 0
    assert last["rhr"]["comparison"] == "different"
    assert last["body_battery"]["comparison"] == "unavailable"


@pytest.mark.parametrize("problem", ["late", "another_day", "across_methods"])
def test_conflicting_account_blocks_entire_comparison(profile, wire, problem):
    data = _responses()
    if problem == "late":
        data[-1].update(calendarDate=str(DAY), userProfilePK=9876)
    elif problem == "another_day":
        data[0][0]["userProfilePK"] = 9876
    else:
        data[1]["userProfilePk"] = 9876
    _queue(wire, data)
    report = probe.compare(profile)
    assert report["account_binding"] == "identity_conflict"
    assert all(
        pair["comparison"] == "unavailable"
        for day in report["days"].values()
        for pair in day.values()
    )


def test_heart_never_borrows_request_date_or_another_field(profile, wire):
    data = _responses()
    del data[3]["calendarDate"]
    data[4]["calendarDate"] = {"localDate": DATES[0]}
    data[5]["calendarDate"] = {"date": DATES[2]}
    data[6]["restingHeartRate"] = None
    data[7]["restingHeartRate"] = 0
    data[8]["source"] = "fitbit"
    data[9] = {"calendarDate": {"localDate": str(DAY)}, "heartRate": {"restingValue": 52}}
    _queue(wire, data)
    report = probe.compare(profile)
    cells = [day["rhr"]["personal"] for day in report["days"].values()]
    assert [c["state"] for c in cells] == [
        "missing_date",
        "date_mismatch",
        "missing_date",
        "null",
        "value",
        "foreign_source",
        "missing",
    ]
    assert cells[4]["value"] == 0 and cells[-1]["profile"] == "missing"
    assert report["days"][str(DAY)]["rhr"]["comparison"] == "unavailable"


def test_heart_string_date_must_be_exact_and_match_the_requested_day(profile, wire):
    data = _responses()
    dates = [
        DATES[1],
        DATES[1] + " ",
        DATES[2].replace("-", ""),
        DATES[3] + "T00:00:00",
        "2099-02-29",
        None,
        str(DAY),
    ]
    for row, date in zip(data[3:], dates, strict=True):
        row["calendarDate"] = date
    _queue(wire, data)
    report = probe.compare(profile)
    pairs = [day["rhr"] for day in report["days"].values()]
    assert [pair["personal"]["state"] for pair in pairs] == [
        "date_mismatch",
        *(["missing_date"] * 5),
        "value",
    ]
    assert all(pair["comparison"] == "unavailable" for pair in pairs[:-1])
    assert pairs[-1]["comparison"] == "preliminary_match"


@pytest.mark.parametrize(
    ("reply", "state"),
    [
        (response(ECHO, 401), "token_refused"),
        (response(ECHO, 302), "redirect"),
        (response(ECHO, 429), "rate_limited"),
        (response(ECHO, 500), "server_error"),
        (TimeoutError(KEY), "timeout"),
    ],
)
def test_http_failure_stops_further_gets(profile, wire, reply, state, capsys, caplog):
    wire[1].extend([response(TOKEN.encode()), response([]), reply])
    assert probe.main(["--profile", str(profile), "compare"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert len(wire[0]) == 3
    assert [r["status"] for r in report["requests"]] == ["partial", state, *(["not_requested"] * 8)]
    assert_safe(profile, out + err + caplog.text)


def test_saved_ambiguity_survives_fresh_values(profile, saved_database, wire):
    session, store = saved_database
    _persist(
        session, store, "daily_health", {"calendarDate": str(DAY), "restingHeartRate": 60}, source()
    )
    session.commit()
    _queue(wire, _responses())
    heart = probe.compare(profile)["days"][str(DAY)]["rhr"]
    assert "ambiguous_same_date_records" in heart["saved"]["exclusions"]
    assert heart["comparison"] == "unavailable"


def test_failed_exchange_requests_nothing(profile, wire, capsys, caplog):
    wire[1].append(response({"error": KEY}))
    assert probe.main(["--profile", str(profile), "compare"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["exchange"] == "invalid_token"
    assert len(wire[0]) == 1 and wire[0][0].startswith(b"POST ")
    assert all(req["status"] == "not_requested" for req in report["requests"])
    assert all(
        pair["personal"]["state"] == "not_requested"
        for day in report["days"].values()
        for pair in day.values()
    )
    assert_safe(profile, out + err + caplog.text)


def test_dates_and_duplicates_stay_distinct_from_invalid_and_zero(profile, wire):
    data = _responses()
    sleep, hrv, battery = data[:3]
    sleep.extend([sleep[0], dict(sleep[1], id=120)])
    sleep[2]["id"] = sleep[3]["id"]
    sleep[4]["source"] = "apple"
    sleep[5]["userProfilePK"] = True
    sleep[6]["sleepEndTimestampLocal"] -= 8 * 3600000
    points = hrv["hrvSummaries"]
    points.pop()
    del points[0]["weeklyAvg"]
    for row, value in zip(points[1:], [0, None, -1, 29.5, False], strict=True):
        row["weeklyAvg"] = value
    points.append({"calendarDate": "not-a-date", "weeklyAvg": 31})
    battery.reverse()
    battery[0]["bodyBatteryValuesArray"].pop(0)
    _queue(wire, data)
    report = probe.compare(profile)
    days = list(report["days"].values())
    sleep = [d["sleep"]["personal"] for d in days]
    assert sleep[0]["duplicates"] == 1
    assert [row["state"] for row in sleep] == [
        "value",
        "ambiguous",
        "ambiguous",
        "ambiguous",
        "foreign_source",
        "invalid_profile",
        "wake_date_conflict",
    ]
    assert report["requests"][1]["unassigned"] == 1
    assert [day["hrv"]["personal"]["state"] for day in days] == [
        "missing",
        "value",
        "null",
        "invalid",
        "invalid",
        "invalid",
        "uncovered",
    ]
    assert days[0]["hrv"]["personal"]["additional_fields"]["lastNightAvg"] == "value"
    battery = days[-1]["body_battery"]
    assert battery["personal"]["single_sample"]
    assert battery["comparison"] == battery["sample_count_comparison"] == "different"
    assert battery["maximum_times_utc_comparison"] == "different"


def test_saved_weekly_values_outside_integer_domain_remain_visible_without_comparison(
    profile, saved_database, wire
):
    session, store = saved_database
    for day, value in zip(DATES[:2], [-1, 27.5], strict=True):
        _persist(
            session,
            store,
            "daily_health",
            {"hrvSummary": {"calendarDate": day, "weeklyAvg": value}},
            source(),
        )
    session.commit()
    _queue(wire, _responses())
    rows = probe.compare(profile)["days"]
    for day in DATES[:2]:
        assert rows[day]["hrv"]["saved"]["incompatible_weekly_avg"]
        assert rows[day]["hrv"]["comparison"] == "unavailable"


@pytest.mark.parametrize(
    "descriptor",
    [
        [],
        [_column("bodyBatteryLevel", 1), _column("bodyBatteryLevel", 2)],
        [_column("bodyBatteryLevel", 0)],
        [_column("bodyBatteryLevel", 9)],
        [_column("bodyBatteryLevel", -1)],
        [_column("bodyBatteryLevel", True)],
        [_column("bodyBatteryLevel", 1.0)],
    ],
)
def test_no_body_battery_positional_fallback(descriptor):
    row = _battery(str(DAY))
    row["bodyBatteryValuesArray"] = [[row["bodyBatteryValuesArray"][0][0], 0, 79]]
    assert probe._battery(row, DAY, AT)["value"] == 0
    row["bodyBatteryValueDescriptorDTOList"] = [_column("timestamp", 0), *descriptor]
    assert probe._battery(row, DAY, AT)["value"] is None


def test_body_battery_uses_valid_samples_only_and_keeps_all_peak_times():
    row = _battery(str(DAY))
    t = row["bodyBatteryValuesArray"][0][0]
    row["bodyBatteryValuesArray"] = [
        [t, None],
        [t + 1, 10],
        [t + 2, 101],
        [t + 3, True],
        [t + 4, 10],
        [t + 5, -1],
    ]
    cell = probe._battery(row, DAY, AT)
    assert cell["value"] == 10 and cell["sample_count"] == 2
    assert cell["exclusions"] == {"null": 1, "invalid": 3}
    assert len(cell["maximum_times_utc"]) == 2
    row["bodyBatteryValuesArray"].append([t, 100])
    assert probe._battery(row, DAY, AT)["state"] == "ambiguous_sample_coordinates"


def test_shared_maximum_does_not_imply_equal_sampling(profile, wire):
    replies = _responses()
    replies[2][-1].update(
        startTimestampGMT="2099-01-01T21:00:00.0",
        endTimestampGMT="2099-01-02T21:00:00.0",
        startTimestampLocal="2099-01-02T00:00:00.0",
        endTimestampLocal="2099-01-03T00:00:00.0",
        bodyBatteryValuesArray=[["2099-01-02T04:00:00+03:00", 80]],
    )
    _queue(wire, replies)
    report = probe.compare(profile)
    assert report["acquisition_coverage"] == "unknown"
    pair = report["days"][str(DAY)]["body_battery"]
    assert pair["comparison"] == "preliminary_match"
    assert pair["personal"]["maximum_times_utc"] == ["2099-01-02T01:00:00+00:00"]
    assert pair["personal"]["single_sample"]
    assert pair["maximum_times_utc_comparison"] == pair["sample_count_comparison"] == "different"


def test_body_battery_fractional_gmt_limits_are_half_open_and_do_not_zone_samples():
    row = _battery(str(DAY))
    row.update(
        startTimestampGMT="2099-01-01T21:00:00.5",
        startTimestampLocal="2099-01-02T00:00:00.5",
        endTimestampGMT="2099-01-02T21:00:00.0",
        endTimestampLocal="2099-01-03T00:00:00.0",
    )
    for stamp, state in (
        ("2099-01-01T21:00:00.499999Z", "outside_window"),
        ("2099-01-01T21:00:00.5Z", "value"),
        ("2099-01-02T20:59:59.999999Z", "value"),
        ("2099-01-02T21:00:00.0Z", "outside_window"),
        ("2099-01-02T00:00:00.0", "invalid_time"),
    ):
        row["bodyBatteryValuesArray"] = [[stamp, 80]]
        assert probe._battery(row, DAY, AT)["state"] == state


def test_body_battery_previous_day_peak_does_not_match_saved_day(profile, wire):
    data = _responses()
    data[2][-1].update(
        startTimestampGMT="2099-01-02T00:00:00Z",
        endTimestampGMT="2099-01-03T00:00:00Z",
        bodyBatteryValuesArray=[["2099-01-01T00:00:00Z", 80], ["2099-01-02T00:01:00Z", 20]],
    )
    _queue(wire, data)
    report = probe.compare(profile)
    pair = report["days"][str(DAY)]["body_battery"]
    assert pair["saved"]["value"] == 80
    assert pair["comparison"] == "unavailable"
    assert pair["personal"]["value"] is None
    assert report["requests"][2]["status"] == "partial"


@pytest.mark.parametrize("duplicate_date", ["2099-01-03", None, "unparseable"])
def test_reused_sleep_id_outside_window_still_blocks_match(profile, wire, duplicate_date):
    data = _responses()
    data[0].append(dict(data[0][-1], calendarDate=duplicate_date))
    _queue(wire, data)
    report = probe.compare(profile)
    pair = report["days"][str(DAY)]["sleep"]
    assert report["requests"][0]["unassigned"] == 1
    assert pair["comparison"] == "unavailable"
    assert pair["personal"]["state"] == "ambiguous"


@pytest.mark.parametrize("undated", [False, True])
def test_saved_sleep_without_usable_wake_observation(profile, saved_database, wire, undated):
    session, _ = saved_database
    night = session.scalar(select(GarminSleepRecord))
    record = session.get(GarminSourceRecord, night.record_id)
    if undated:
        night.wake_date = None
    else:
        record.record_status = "invalid"
    record_id = record.id
    session.commit()
    _queue(wire, _responses())
    report = probe.compare(profile)
    pair = report["days"][str(DAY)]["sleep"]
    assert pair["comparison"] == "unavailable"
    assert report["saved_sleep_missing_wake_date_count"] == int(undated)
    if not undated:
        assert pair["saved"]["reason"] == "garmin_record_invalid"
        assert pair["saved"]["exclusions"] == {"garmin_record_invalid": 1}
    assert record_id not in json.dumps(report, default=str)


@pytest.mark.parametrize(
    "fields",
    [
        {"startTimestampGMT": "2099-01-02T00:00:01Z"},
        {"endTimestampGMT": "2099-01-02T00:01:00Z"},
        {"endTimestampGMT": "bad"},
        {"startTimestampGMT": "2099-01-01T21:00:00.0000001"},
        {"startTimestampGMT": "2099-01-01T21:00:00.0 "},
        {"startTimestampGMT": "2099-01-01T24:00:00.0"},
        {"startTimestampGMT": "2099-01-01T21:00:00"},
        {"startTimestampLocal": "2099-01-02T00:00:00.0"},
        {
            "startTimestampGMT": "2099-01-01T21:00:00.5",
            "startTimestampLocal": "2099-01-02T00:00:00.0",
        },
        {"startTimestampGMT": "2099-01-02T01:00:00Z", "endTimestampGMT": "2099-01-02T00:00:00Z"},
        {"startTimestampLocal": "2099-01-01T23:00:00Z"},
        {"endTimestampLocal": "2099-01-03T00:01:00+03:00"},
        {
            "startTimestampGMT": "2099-01-02T00:00:00Z",
            "startTimestampLocal": "2099-01-02T00:00:00+03:00",
        },
        {"bodyBatteryValuesArray": [["2099-01-01T09:59:59Z", 80]]},
        {"bodyBatteryValuesArray": [["2099-01-03T12:00:00Z", 80]]},
    ],
)
def test_body_battery_rejects_inconsistent_or_impossible_windows(fields):
    assert probe._battery(dict(_battery(str(DAY)), **fields), DAY, AT)["value"] is None


def test_body_battery_respects_offsets_without_assuming_a_device_zone():
    row = _battery(str(DAY))
    row.update(
        startTimestampLocal="2099-01-02T00:00:00+14:00",
        endTimestampLocal="2099-01-03T00:00:00+13:00",
        startTimestampGMT="2099-01-01T10:00:00Z",
        bodyBatteryValuesArray=[["2099-01-01T10:00:00Z", 80], ["2099-01-02T10:59:59Z", 25]],
    )
    assert probe._battery(row, DAY, AT)["value"] == 80
    row = dict(_battery(str(DAY)), bodyBatteryValuesArray=[["2099-01-03T11:59:59Z", 80]])
    assert probe._battery(row, DAY, AT)["value"] == 80


def test_repeated_coordinates_across_days_block_both_even_for_non_peaks(profile, wire):
    data = _responses()
    data[2][-2]["bodyBatteryValuesArray"].append(["2099-01-01T23:00:00-01:00", 1])
    _queue(wire, data)
    rows = probe.compare(profile)["days"]
    for day in DATES[-2:]:
        pair = rows[day]["body_battery"]
        assert pair["personal"]["state"] == "ambiguous_sample_coordinates"
        assert pair["comparison"] == "unavailable"


def test_bad_row_cannot_hide_reused_coordinate_later_in_an_adjacent_report(profile, wire):
    data = _responses()
    extra = _battery("2099-01-03")
    extra["bodyBatteryValuesArray"] = [[], ["2099-01-02T00:00:00Z", 80]]
    data[2].append(extra)
    _queue(wire, data)
    pair = probe.compare(profile)["days"][str(DAY)]["body_battery"]
    assert pair["personal"]["state"] == "ambiguous_sample_coordinates"
    assert pair["comparison"] == "unavailable"


@pytest.mark.parametrize(
    "case",
    [
        "short_version",
        "short_level",
        "clock_second",
        "no_level_descriptor",
        "no_date",
        "distant_date",
        "extreme_date",
    ],
)
def test_known_body_battery_timestamp_blocks_match_even_in_rejected_rows(profile, wire, case):
    data = _responses()
    prev = data[2][-2]
    columns = prev["bodyBatteryValueDescriptorDTOList"]
    stamp = "2099-01-02T00:00:00Z"
    prev["bodyBatteryValuesArray"] = [[stamp, 1]]
    if case == "short_version":
        columns.append(_column("bodyBatteryVersion", 2))
    elif case == "short_level":
        prev["bodyBatteryValuesArray"] = [[stamp]]
    elif case == "clock_second":
        columns[:] = [_column("timestamp", 1), _column("bodyBatteryLevel", 2)]
        prev["bodyBatteryValuesArray"] = [[0, "2099-01-02T03:00:00+03:00"]]
    elif case == "no_level_descriptor":
        columns[:] = [_column("timestamp", 0)]
    elif case == "no_date":
        del prev["date"]
    else:
        prev["date"] = "9999-12-31" if case == "extreme_date" else "2099-01-05"
    _queue(wire, data)
    pair = probe.compare(profile)["days"][str(DAY)]["body_battery"]
    assert pair["comparison"] == "unavailable"
    assert pair["personal"]["state"] == "ambiguous_sample_coordinates"


@pytest.mark.parametrize("case", ["ambiguous", "short_clock", "over_limit"])
def test_no_body_battery_coordinate_from_untrusted_or_unread_timestamp(monkeypatch, case):
    row = _battery(str(DAY))
    if case == "ambiguous":
        row["bodyBatteryValueDescriptorDTOList"].append(_column("timestamp", 2))
    elif case == "short_clock":
        row["bodyBatteryValueDescriptorDTOList"] = [
            _column("timestamp", 2),
            _column("bodyBatteryLevel", 1),
        ]
    else:
        monkeypatch.setattr(probe, "MAX_RECORDS_PER_DAY", 1)
    coordinates = {}
    assert probe._battery(row, DAY, AT, coordinates)["value"] is None
    assert not coordinates


@pytest.mark.parametrize("state", ["ambiguous", "invalid", "excluded", "null", "missing"])
def test_nonempty_fields_in_ineligible_cells_are_never_compared(state):
    good = probe._cell("value", 31, sample_count=1)
    bad = probe._cell(state, 31, sample_count=2)
    for field in ("value", "sample_count"):
        assert probe._difference(good, bad, field) == "unavailable"
        assert probe._difference(bad, good, field) == "unavailable"


def test_eligible_partial_hrv_and_rhr_keep_their_partial_flag(profile, saved_database, wire):
    session, _ = saved_database
    record = session.scalar(
        select(GarminSourceRecord).where(GarminSourceRecord.stream_code == "daily_health")
    )
    record.record_status = "partial"
    session.commit()
    _queue(wire, _responses())
    last = probe.compare(profile)["days"][str(DAY)]
    for metric in ("hrv", "rhr"):
        assert last[metric]["saved"]["partial"]
        assert last[metric]["saved"]["state"] == "value"
        assert last[metric]["comparison"] == "preliminary_match"


def test_reject_wrong_shapes_duplicate_keys_and_never_echo_unknown_fields(
    profile, wire, capsys, caplog
):
    data = _responses()
    data[0] = {"dailySleepDTO": data[0][-1]}
    data[1] = b'{"hrvSummaries":[],"hrvSummaries":[]}'
    data[2] = [{"date": str(DAY), "bodyBattery": 80}]
    data[-1]["restingHeartRate"] = KEY
    data[-1]["extra"] = TOKEN
    _queue(wire, data)
    assert probe.main(["--profile", str(profile), "compare"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert [r["status"] for r in report["requests"][:3]] == [
        "invalid_response",
        "invalid_response",
        "partial",
    ]
    last = report["days"][str(DAY)]
    assert last["body_battery"]["personal"]["state"] == "missing"
    assert last["rhr"]["personal"]["state"] == "invalid"
    assert_safe(profile, out + err + caplog.text)


def test_sleep_checks_duration_and_does_not_infer_local_clock():
    dto = production_sleep()["dailySleepDTO"]
    assert probe._sleep(dict(dto, sleepTimeSeconds=28801), DAY)["state"] == "duration_conflict"
    assert probe._sleep(dict(dto, sleepEndTimestampGMT="wrong"), DAY)["state"] == "invalid_time"
    naive = {"sleepTimeSeconds": 10, "sleepEndTimestampGMT": "2099-01-02T08:00:00.0"}
    assert probe._sleep(naive, DAY)["state"] == "invalid_time"
    assert probe._sleep(dict(dto, id=-1), DAY)["state"] == "invalid_id"
    assert probe._sleep({"sleepTimeSeconds": 0}, DAY)["wake_date"] == "unverified"
    impossible = {"sleepTimeSeconds": 10, "sleepEndTimestampGMT": "2099-01-01T00:00:00Z"}
    assert probe._sleep(impossible, DAY)["state"] == "time_conflict"
