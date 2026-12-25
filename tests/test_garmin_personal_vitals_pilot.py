"""Synthetic Test CLI through the shared Steps binding, lock, key and HTTPS transport."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from healthcheck.config import Settings
from healthcheck.external_runtime_lock import ExternalRuntimeOperationLock
from healthcheck.garmin import personal_battery as battery
from healthcheck.garmin import personal_cardio as cardio
from healthcheck.garmin import personal_steps_pilot as steps
from healthcheck.garmin import personal_vitals_pilot as pilot
from healthcheck.runtime import resolve_runtime_paths
from test_garmin_completed_steps import BOUNDARY, DAY, acquire
from test_garmin_observed_steps import saved_database as saved_database
from test_garmin_personal_daily import _battery, _column
from test_garmin_personal_steps import AT, ECHO, START, TOKEN, assert_safe, response
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire
from test_garmin_personal_steps_pilot import ACCOUNT, READ, _week
from test_garmin_personal_steps_pilot import bound as bound
from test_garmin_personal_steps_pilot import cli as cli

BB = "body_battery"
HR = "heart_rate"
VALUES = "bodyBatteryValuesArray"


def _replies(end=DAY):
    hrv = {"userProfilePk": ACCOUNT, "hrvSummaries": [], "ignored": ECHO.decode()}
    hearts, batteries = [], []
    for day in steps._week(end):
        hrv["hrvSummaries"].append({"calendarDate": str(day), "weeklyAvg": 44, "lastNightAvg": 39})
        row = _battery(str(day))
        bounds = {
            "startTimestampGMT": f"{day - timedelta(days=1)}T21:00:00.0",
            "endTimestampGMT": f"{day}T21:00:00.0",
            "startTimestampLocal": f"{day}T00:00:00.0",
            "endTimestampLocal": f"{day + timedelta(days=1)}T00:00:00.0",
        }
        row.update(bounds)
        clock = row[VALUES][0][0]
        hearts.append({
            **bounds, "calendarDate": {"localDate": str(day)}, "restingHeartRate": 58,
            "userProfilePK": ACCOUNT,
            "heartRateValueDescriptors": [{"index": 1, "key": "heartrate"},
                                          {"index": 0, "key": "timestamp"}],
            "heartRateValues": [[clock, 59], [clock + 120000, None]],
        })
        row[VALUES] = [point.copy() for point in row[VALUES] for _ in range(2)]
        row["ignored"] = ECHO.decode()
        batteries.append(row)
    return [hrv, *hearts, batteries]


def _queue(wire, data):
    wire[1].append(response(TOKEN.encode()))
    wire[1].extend(item if isinstance(item, Exception) else response(item) for item in data)


def _oxygen_week(end=DAY):
    rows = []
    columns = ("spo2Level", "monitoringEnvironmentLevel", "timestamp")
    for i in range(7):
        day = end - timedelta(days=6 - i)
        start = BOUNDARY - timedelta(days=(DAY - day).days + 1)
        rows.append({
            "calendarDate": str(day), "userProfilePK": ACCOUNT,
            "startTimestampGMT": f"{day - timedelta(days=1)}T21:00:00.0",
            "endTimestampGMT": f"{day}T21:00:00.0",
            "startTimestampLocal": f"{day}T00:00:00.0",
            "endTimestampLocal": f"{day + timedelta(days=1)}T00:00:00.0",
            "averageSpO2": 96.5, "lastSevenDaysAvgSpO2": 95,
            "spO2HourlyAveragesDescriptorList": [
                {"spo2ValueDescKey": name, "spo2ValueDescIndex": index}
                for index, name in enumerate(columns)
            ],
            "spO2HourlyAverages": [
                [96 + hour if hour < 2 else None, 3, int(start.timestamp()) * 1000 + hour * 3600000]
                for hour in reversed(range(24))
            ],
        })
    return rows


def _clock(monkeypatch, at):
    for module in (pilot, cardio, battery):
        monkeypatch.setattr(module, "_now", lambda: at, raising=False)


@pytest.fixture
def vitals(bound, monkeypatch, capsys):
    call_steps, state, source = bound
    profile = state.parent
    _clock(monkeypatch, AT)
    assert call_steps("disable")["status"] == "disabled"

    def call(*args, code=0):
        assert pilot.main(["--profile", str(profile), *args]) == code
        out, err = capsys.readouterr()
        assert not err and source not in out and str(profile) not in out
        assert str(ACCOUNT) not in out and ECHO.decode() not in out
        return json.loads(out)

    assert call("import", code=1)["error"] == "not_configured"
    assert call("enable") == {"status": "enabled"}
    return call, profile / pilot.STATE


def test_oxygen_is_independent_preserves_gaps_and_versions(vitals, wire, monkeypatch):
    call, state = vitals
    before = state.read_bytes()
    assert call("--spo2", "import", code=1)["error"] == "not_configured"
    assert call("--spo2", "enable")["status"] == "enabled"
    for i, (average, weekly, changes) in enumerate((
        (96.5, 95, 7), (96.5, 95, 0), (None, 95, 1), (None, None, 1), (96.5, 95, 1),
    )):
        rows = _oxygen_week()
        row = rows[-1]
        row.update(averageSpO2=average, lastSevenDaysAvgSpO2=weekly)
        if average is None:
            for point in row["spO2HourlyAverages"]:
                point[0] = None
        _clock(monkeypatch, BOUNDARY + timedelta(seconds=i))
        _queue(wire, rows)
        report = call("--spo2", "import")
        assert report["status"] == "ok" and report["streams"]["spo2"]["changed_days"] == changes
        assert not wire[1] and len(wire[0]) == 8 * (i + 1)
        assert wire[0][-1].startswith(
            f"GET /wellness-service/wellness/daily/spo2acclimation/{DAY} ".encode()
        )
        current = call("--spo2", *READ)["streams"]["spo2"]
        assert current["versions"] == max(1, i)
        assert current["state"] == ("no_data" if weekly is None else "value")
        assert current["value"] == {
            "averageSpO2": average, "lastSevenDaysAvgSpO2": weekly,
            "spO2HourlyAverages": [[t, v] for v, _, t in reversed(row["spO2HourlyAverages"])],
        }
    assert call("--spo2", "disable") == call("--spo2", "import") == {"status": "disabled"}
    assert call("--spo2", *READ)["channel"] == "legacy"
    assert len(wire[0]) == 40 and state.read_bytes() == before
    call("--spo2", "enable")
    saved = state.with_name(pilot.SPO2_STATE)
    history = saved.read_bytes()
    call("disable")
    assert call("--spo2", *READ)["streams"]["spo2"] == current
    assert saved.read_bytes() == history
    _clock(monkeypatch, AT + timedelta(days=1))
    _queue(wire, _oxygen_week(DAY + timedelta(days=1)))
    assert call("--spo2", "import")["streams"]["spo2"]["changed_days"] == 1


def test_oxygen_keeps_prior_week_on_bad_or_interrupted_response(vitals, wire, monkeypatch):
    call, state = vitals
    path = state.with_name(pilot.SPO2_STATE)
    call("--spo2", "enable")
    _queue(wire, _oxygen_week())
    call("--spo2", "import")
    before = path.read_bytes()
    _clock(monkeypatch, AT + timedelta(microseconds=1))
    day = _oxygen_week()[-1]
    hours = day["spO2HourlyAverages"]
    descriptors = day["spO2HourlyAveragesDescriptorList"]
    for invalid in (
        {k: v for k, v in day.items() if k != "averageSpO2"},
        {**day, "lastSevenDaysAvgSpO2": True},
        {**day, "userProfilePK": ACCOUNT + 1},
        {**day, "calendarDate": str(START)},
        {**day, "endTimestampGMT": None},
        {**day, "spO2HourlyAveragesDescriptorList": [descriptors[0], *descriptors[:2]]},
        {**day, "spO2HourlyAverages": hours[1:]},
        {**day, "spO2HourlyAverages": [[101, 3, hours[0][2]], *hours[1:]]},
        {**day, "spO2HourlyAverages": [[96, 3, 0], *hours[1:]]},
        {**day, "spO2HourlyAverages": [hours[1], *hours[1:]]},
        OSError("interrupted"),
    ):
        rows = _oxygen_week()
        rows[0]["averageSpO2"] = 91
        rows[-1] = invalid
        _queue(wire, rows)
        assert call("--spo2", "import", code=1)["status"] == "failed"
        assert not wire[1] and path.read_bytes() == before


def test_daily_detail_repeats_corrections_and_switches(vitals, wire, monkeypatch, caplog):
    call, state = vitals

    def snapshot():
        return {p: p.read_bytes() for p in state.parent.rglob("*")
                if p.is_file() and p != state and not p.name.endswith("-shm")}

    before = snapshot()
    assert all(row["value"] is None for row in call(*READ)["streams"].values())
    for n, value in enumerate((80, 80, 0, 80)):
        now = BOUNDARY + timedelta(seconds=n)
        _clock(monkeypatch, now)
        replies = _replies()
        # Reversed descriptor indices, opposite row order and equal min/max pairs.
        row = replies[-1][-1]
        row["bodyBatteryValueDescriptorDTOList"] = [
            _column("timestamp", 1), _column("bodyBatteryLevel", 0)
        ]
        stamp = row[VALUES][0][0]
        stress_detail = [[stamp, value], [stamp + 60000, 20]]
        row[VALUES] = [p[::-1] for p in reversed(stress_detail) for _ in range(2)]
        replies[0]["hrvSummaries"][-1]["lastNightAvg"] = value
        replies[-2]["heartRateValues"][0][1] = value
        _queue(wire, replies)
        report = call("import")
        assert report["status"] == "ok" and report["window"] == [str(START), str(DAY)]
        assert len(wire[0]) == 10 * (n + 1) and not wire[1]
        assert f"?startDate={START}&endDate={DAY}&chunks=480 ".encode() in wire[0][-1]
        assert all(f"Bearer {TOKEN}".encode() in c for c in wire[0][-9:])
        streams = call(*READ)["streams"]
        assert streams[BB]["value"] == {VALUES: stress_detail}
        assert streams[HR]["value"] == {
            "heartRateValues": [[stamp, value], [stamp + 120000, None]], "restingHeartRate": 58,
        }
        assert streams["hrv"]["value"] == {"weeklyAvg": 44, "lastNightAvg": value}
        for name, stream in streams.items():
            assert report["streams"][name]["changed_days"] == (7 if n == 0 else int(n > 1))
            assert stream["origin"] == pilot.STREAMS[name][0]
            assert stream["first_received_at"] == (BOUNDARY if n == 1 else now).isoformat()
            assert stream["received_at"] == stream["last_success_at"] == now.isoformat()
            assert stream["versions"] == max(1, n)
    assert call("disable") == call("import") == {"status": "disabled"}
    assert call(*READ) == {"date": str(DAY), "channel": "legacy", "state": "use_saved_application"}
    assert call("enable")["status"] == "enabled"
    assert call(*READ)["streams"] == streams and len(wire[0]) == 40
    assert not any(k in state.read_text() for k in ("userProfile", "ignored", "TimestampGMT"))
    assert_safe(state.parent, caplog.text)
    assert before == snapshot()


def test_known_empty_day_is_a_version_not_a_zero_or_missing_date(vitals, wire, monkeypatch):
    call, state = vitals
    _queue(wire, _replies())
    call("import")
    _clock(monkeypatch, AT + timedelta(microseconds=1))
    replies = _replies()
    replies[0]["hrvSummaries"][-1].update(weeklyAvg=None, lastNightAvg=None)
    replies[-2].update(restingHeartRate=None, heartRateValues=[])
    replies[-3].update(restingHeartRate=None)
    replies[-3]["heartRateValues"][0][1] = None
    replies[-1][-1][VALUES] = []
    _queue(wire, replies)
    call("import")
    streams = call(*READ)["streams"]
    assert streams["hrv"]["value"] == {"weeklyAvg": None, "lastNightAvg": None}
    assert streams[HR]["value"] == {"restingHeartRate": None, "heartRateValues": []}
    assert streams[BB]["value"] == {VALUES: []}
    history = json.loads(state.read_bytes())["streams"]
    for name, row in streams.items():
        assert row["state"] == "no_data" and row["versions"] == 2
        assert history[name]["days"][str(DAY)][0]["value"] != row["value"]
    previous = call("read", "--date", str(DAY - timedelta(days=1)))["streams"][HR]
    assert previous["state"] == "no_data"
    assert previous["value"]["heartRateValues"] == replies[-3]["heartRateValues"]


def test_battery_rejects_bad_pairs_columns_times_and_identity(vitals, wire):
    call, _ = vitals
    *cardio_data, rows = _replies()
    row = rows[-1]
    stamp = row[VALUES][0][0]
    pair = row[VALUES][:2]
    descriptors = "bodyBatteryValueDescriptorDTOList"
    for patch in (
        {VALUES: None}, {VALUES: pair[:1]}, {VALUES: pair + pair},
        {VALUES: [pair[0], [stamp, 79]]}, {VALUES: [[stamp, 1], [stamp, True]]},
        {VALUES: [[stamp, 101]] * 2}, {VALUES: [[stamp, None]] * 2},
        {VALUES: [[stamp]] * 2}, {VALUES: [[stamp, 10, 11]] * 2},
        {VALUES: [[stamp + 21 * 3600000, 45]] * 2},
        {descriptors: [_column("timestamp", 0), _column("bodyBatteryLevel", 0)]},
        {descriptors: [_column("timestamp", 0), _column("timestamp", 1)]},
        {descriptors: [_column("timestamp", False), _column("bodyBatteryLevel", 1)]},
        {descriptors: [], VALUES: []}, {"startTimestampGMT": None, VALUES: []},
        {"endTimestampLocal": f"{DAY}T00:00:00.0"}, {"userProfilePK": ACCOUNT + 1},
        {"source": "foreign"}, {"date": rows[0]["date"]},
    ):
        with pytest.raises(battery.PersonalError):
            raw = json.dumps([*rows[:-1], {**row, **patch}])
            window = battery._window(raw, steps._week(DAY), ACCOUNT)
            battery._points(window[DAY], DAY, AT)
    # Two separately valid GMT windows must not claim the same sample.
    earlier = rows[-2]
    earlier.pop("endTimestampLocal")
    earlier["endTimestampGMT"] = f"{DAY}T01:00:00.0"
    shifted = [pair[0], [stamp + 1, 80]]
    empty = [[stamp, None], [stamp + 1, None]]
    for left, right in (
        (pair, pair), (pair, shifted), (shifted, pair), (shifted, shifted),
        (empty, pair), (pair, empty),
    ):
        earlier[VALUES], row[VALUES] = left, right
        _queue(wire, [*cardio_data, rows])
        assert call("import", code=1)["streams"][BB]["error"] == "conflicting_sample"
    assert call(*READ)["streams"][BB]["state"] == "unavailable"


@pytest.mark.parametrize("level", [80, None])
def test_battery_pair_overlap_precedence_within_one_day(level):
    row = _replies()[-1][-1]
    stamp = row[VALUES][0][0]
    shifted = [[stamp, level], [stamp + 1, level]]
    unequal = [[stamp, 20], [stamp, 19]]
    steady = [[stamp, 20]] * 2
    for neighbor, error in (
        (steady, "ambiguous_pair"),
        ([[stamp + 1, 20]] * 2, "ambiguous_pair"),
        (unequal, "ambiguous_pair"),
        (steady * 2, "conflicting_sample"),
        (steady + [[stamp, 19]] * 2, "conflicting_sample"),
        (steady + [[stamp, 19], [0, 19]], "invalid_time"),
    ):
        for samples in (shifted + neighbor, neighbor + shifted):
            with pytest.raises(battery.PersonalError) as caught:
                battery._points({**row, VALUES: samples}, DAY, AT)
            assert caught.value.category == error


def test_battery_empty_pair_requires_distinct_valid_times_and_two_nulls():
    row = _replies()[-1][-1]
    stamp = row[VALUES][0][0]
    disputed = [[stamp, None], [stamp + 60_000, None]]
    for extra, error in (
        ([], "ambiguous_pair"),
        ([[stamp, None], [stamp, None]], "invalid_sample"),
        ([[stamp, None], [stamp + 1, 0]], "invalid_sample"),
        ([[stamp, 0], [stamp + 1, None]], "invalid_sample"),
        ([[stamp, True], [stamp + 1, 5]], "invalid_sample"),
        ([[stamp, 5], [stamp + 1, 101]], "invalid_sample"),
        ([[stamp], [stamp + 1, None]], "invalid_sample"),
        ([[stamp, None], [0, None]], "invalid_time"),
    ):
        with pytest.raises(battery.PersonalError) as caught:
            battery._points({**row, VALUES: disputed + extra}, DAY, AT)
        assert caught.value.category == error


def test_battery_shifted_empty_pairs_reject_one_whole_day_on_repeat(vitals, wire, monkeypatch):
    call, state = vitals
    replies = _replies()
    row = replies[-1][-1]
    stamp = row[VALUES][0][0]
    row[VALUES] = [
        [stamp, None], [stamp + 1, None],
        [stamp + 1, 42], [stamp + 1, 42],
        [stamp + 60_000, None], [stamp + 60_001, None],
    ]
    for n, changed in enumerate((6, 0)):
        _clock(monkeypatch, AT + timedelta(microseconds=n))
        _queue(wire, replies)
        report = call("import", code=1)
        stream = report["streams"][BB]
        assert report["status"] == stream["status"] == "partial"
        assert stream["error"] == "ambiguous_pair" and stream["rejected_days"] == [str(DAY)]
        assert stream["changed_days"] == changed
        current = call(*READ)["streams"][BB]
        assert current["state"] == "unavailable" and current["value"] is None
        assert str(DAY) not in json.loads(state.read_bytes())["streams"][BB]["days"]


def test_battery_rejects_only_ambiguous_days_then_fills_gaps(vitals, wire, monkeypatch):
    call, state = vitals
    replies = _replies()
    rows = replies[-1]
    stamp = rows[2][VALUES][0][0]
    rows[2][VALUES] = [[stamp, 80], [stamp + 1, 80], [stamp, 20], [stamp, 19]]
    rows[-1][VALUES][1][1] -= 1
    rejected = [rows[2]["date"], str(DAY)]
    for n in range(2):
        now = AT + timedelta(microseconds=n)
        _clock(monkeypatch, now)
        _queue(wire, replies)
        report = call("import", code=1)
        assert report["status"] == "partial"
        assert report["streams"][BB] == {
            "status": "partial", "stage": BB, "error": "ambiguous_pair",
            "changed_days": 5 if n == 0 else 0, "rejected_days": rejected,
            "last_success_at": now.isoformat(),
        }
    for row in rows:
        streams = call("read", "--date", row["date"])["streams"]
        assert streams["hrv"]["state"] == streams[HR]["state"] == "value"
        current = streams[BB]
        if row["date"] in rejected:
            assert current["state"] == "unavailable" and current["value"] is None
            assert current["error"] == "ambiguous_pair" and current["versions"] == 0
        else:
            assert current["value"] == {VALUES: row[VALUES][::2]} and current["versions"] == 1
    before = state.read_bytes()
    _queue(wire, _replies())
    assert call("import", code=1)["streams"][BB]["error"] == "conflicting_receipt"
    assert state.read_bytes() == before
    _clock(monkeypatch, AT + timedelta(microseconds=2))
    _queue(wire, _replies())
    assert call("import")["streams"][BB]["changed_days"] == 2
    assert call(*READ)["streams"][BB]["versions"] == 1
    assert b"rejected_days" not in state.read_bytes()


def test_battery_gap_masks_old_value_across_disable_and_rolling_window(vitals, wire, monkeypatch):
    call, state = vitals
    _queue(wire, _replies())
    call("import")
    assert b"rejected_days" not in state.read_bytes()  # Original state format.
    previous = json.loads(state.read_bytes())["streams"][BB]["days"]
    _clock(monkeypatch, AT + timedelta(microseconds=1))
    replies = _replies()
    for row in (replies[-1][0], replies[-1][-2], replies[-1][-1]):
        row[VALUES][0][1] -= 1
    _queue(wire, replies)
    assert call("import", code=1)["streams"][BB]["changed_days"] == 0
    assert call("disable") == call("import") == {"status": "disabled"}
    assert call(*READ)["channel"] == "legacy"
    call("enable")
    gap = call(*READ)["streams"][BB]
    assert gap["state"] == "unavailable" and gap["value"] is None
    assert gap["versions"] == 1 and gap["received_at"] == AT.isoformat()
    _clock(monkeypatch, AT + timedelta(days=1))
    replies = _replies(DAY + timedelta(days=1))
    replies[-1][-2][VALUES][0][1] = replies[-1][-2][VALUES][1][1] = 49
    _queue(wire, replies)
    assert call("import")["streams"][BB]["changed_days"] == 2
    assert call("read", "--date", str(START))["streams"][BB]["error"] == "ambiguous_pair"
    assert call(*READ)["streams"][BB]["versions"] == 2
    # The preceding day returned to its original value after a gap.
    same = call("read", "--date", str(DAY - timedelta(days=1)))["streams"][BB]
    assert same["state"] == "value" and same["versions"] == 1 and "error" not in same
    assert same["first_received_at"] == AT.isoformat()
    assert same["received_at"] == (AT + timedelta(days=1)).isoformat()
    days = json.loads(state.read_bytes())["streams"][BB]["days"]
    assert days[str(START)] == previous[str(START)] and days[str(DAY)][:-1] == previous[str(DAY)]


def test_battery_only_partial_still_saves_but_invalid_windows_never_do(vitals, wire, monkeypatch):
    call, state = vitals

    def fallback(rows):
        _queue(wire, [{}, {}, {"data": _week()}, rows])
        return call("import", code=1)

    rows = _replies()[-1]
    rows[0][VALUES][1][1] -= 1
    report = fallback(rows)
    assert report["status"] == report["streams"][BB]["status"] == "partial"
    assert report["streams"][BB]["changed_days"] == 6
    assert call(*READ)["streams"][BB]["value"] == {VALUES: rows[-1][VALUES][::2]}
    before = state.read_bytes()
    _clock(monkeypatch, AT + timedelta(microseconds=1))
    for row in rows[1:]:
        row[VALUES][1][1] -= 1
    for error in ("ambiguous_pair", "invalid_sample", "identity_conflict"):
        if error == "invalid_sample":
            rows[1][VALUES][1][1] += 1  # Even a valid date cannot advance this window.
            rows[-1][VALUES][-1][1] = True
        if error == "identity_conflict":
            rows[-1][VALUES][-1][1] = 20
            rows[-1]["userProfilePK"] = ACCOUNT + 1
        report = fallback(rows)
        assert report["status"] == "failed" and report["streams"][BB]["error"] == error
        assert state.read_bytes() == before
    broken = json.loads(before)
    del broken["streams"][BB]["rejected_days"]
    state.write_text(json.dumps(broken))
    assert call(*READ, code=1)["error"] == "invalid_state"


def test_independent_failures_keep_the_entire_previous_window(vitals, wire, monkeypatch):
    call, state = vitals
    _queue(wire, _replies())
    call("import")
    for n, name in enumerate(("hrv", HR, BB), 1):
        previous = json.loads(state.read_bytes())["streams"][name]
        # Use later receipts in the same Moscow day.
        _clock(monkeypatch, AT + timedelta(microseconds=n))
        replies = _replies()
        replies[0]["hrvSummaries"][0]["weeklyAvg"] = 13
        replies[1]["restingHeartRate"] = 48
        replies[-1][0][VALUES][0][1] = replies[-1][0][VALUES][1][1] = 51
        if name == "hrv":
            replies[0]["hrvSummaries"].pop()
        elif name == HR:
            replies[-2] = TimeoutError(ECHO)
        else:
            replies[-1].pop()
        _queue(wire, replies)
        report = call("import", code=1)
        assert report["status"] == "partial" and not wire[1]
        for key, result in report["streams"].items():
            assert result["status"] == ("error" if key == name else "ok")
        assert json.loads(state.read_bytes())["streams"][name] == previous
        assert report["streams"][name]["last_success_at"] == (
            call(*READ)["streams"][name]["last_success_at"]
        )


def test_account_proof_same_token_fallback_and_conflicts(vitals, wire):
    call, state = vitals
    hrv, *hearts, rows = _replies()
    missing = TimeoutError(ECHO)
    for proof in (_week()[:-1], [dict(row, userProfilePk=1) for row in _week()],
                  [dict(row, source="foreign") for row in _week()]):
        before = state.read_bytes()
        _queue(wire, [missing, missing, {"data": proof}])
        assert call("import", code=1)["status"] == "failed"
        assert not wire[1] and state.read_bytes() == before
    _queue(wire, [missing, missing, {"data": _week()}, rows])
    streams = call("import", code=1)["streams"]
    assert streams[BB]["status"] == "ok" and b"/v2/dailysummaries?" in wire[0][-2]
    assert all(f"Bearer {TOKEN}".encode() in c for c in wire[0][-4:])
    for data in (
        [dict(hrv, userProfilePk=1), *hearts],
        [hrv, *hearts[:-1], dict(hearts[-1], userProfilePK=1)],
    ):
        _queue(wire, data)
        streams = call("import", code=1)["streams"]
        assert streams[BB]["error"] == "identity_conflict" and not wire[1]
        assert sum(result["status"] == "ok" for result in streams.values()) == 1
    _queue(wire, [missing, *hearts, rows])
    assert call("import", code=1)["streams"][BB]["status"] == "ok" and not wire[1]


def test_midnight_then_moving_window_with_fixed_originals(vitals, wire, monkeypatch):
    call, _ = vitals
    received = AT + timedelta(seconds=2)
    ticks = iter((AT, received, received, received))
    monkeypatch.setattr(pilot, "_now", lambda: next(ticks))
    _queue(wire, _replies())
    assert call("import")["window"] == [str(START), str(DAY)]
    for shift in (1, 8):
        end = DAY + timedelta(days=shift)
        _clock(monkeypatch, AT + timedelta(days=shift))
        _queue(wire, _replies(end))
        streams = call("import")["streams"]
        assert all(r["changed_days"] == (1 if shift == 1 else 7) for r in streams.values())
        old = call("read", "--date", str(START))["streams"]
        assert all(r["received_at"] == received.isoformat() != r["last_success_at"]
                   for r in old.values())
        assert call("read", "--date", str(end + timedelta(days=1)), code=1)["error"]
        assert call("disable") == call("import") == {"status": "disabled"}
        assert call("enable")["status"] == "enabled"


def test_receipt_conflicts_key_failure_and_failed_replace(vitals, wire, monkeypatch):
    call, state = vitals
    _queue(wire, _replies())
    call("import")
    before = state.read_bytes()
    rows = _replies()
    rows[0]["hrvSummaries"][-1]["weeklyAvg"] = 11
    _queue(wire, rows)
    assert call("import", code=1)["streams"]["hrv"]["error"] == "conflicting_receipt"
    _clock(monkeypatch, AT - timedelta(seconds=1))
    _queue(wire, rows)
    assert call("import", code=1)["status"] == "failed"
    wire[1].append(response(ECHO, 401))
    assert call("import", code=1)["error"] == "key_refused"
    _clock(monkeypatch, AT + timedelta(microseconds=1))

    def fail(*args):
        raise OSError(ECHO)

    monkeypatch.setattr(Path, "replace", fail)
    _queue(wire, rows)
    assert call("import", code=1)["error"] == "unavailable"
    assert state.read_bytes() == before and not list(state.parent.glob("*.tmp"))


def test_source_recheck_invalid_state_lock_and_unsafe_path(
    vitals, saved_database, wire, monkeypatch, tmp_path,
):
    call, state = vitals
    original = state.read_bytes()
    with ExternalRuntimeOperationLock(resolve_runtime_paths(Settings(data_dir=state.parent))):
        assert call("import", code=1)["error"] == "busy"
        assert call("disable", code=1)["error"] == "busy"
    with monkeypatch.context() as patch:
        resolve = Path.resolve
        patch.setattr(Path, "resolve", lambda p: tmp_path / "outside" if p == state else resolve(p))
        assert call("import", code=1)["error"] == "unsafe_path"
    with monkeypatch.context() as patch:
        patch.setattr(steps, "UAT", tmp_path / "uat")
        assert call("import", code=1)["error"] == "test_profile_required"
    for damaged in (b"{", original.replace(b'"enabled":true', b'"enabled":1')):
        state.write_bytes(damaged)
        assert call("import", code=1)["error"] == "invalid_state"
    state.write_bytes(original)
    acquire(*saved_database, extra={"userProfileId": ACCOUNT + 1}, day=START)
    assert call("import", code=1)["error"] == "identity_conflict"
    assert state.read_bytes() == original and not wire[0]
    assert call("disable") == call("import") == {"status": "disabled"}
    assert call(*READ)["state"] == "use_saved_application"
    assert call("enable", code=1)["error"] == "identity_conflict"
    assert not wire[0]


def test_no_implicit_binding_or_silent_rebind(vitals, wire):
    call, state = vitals
    binding = state.parent / steps.STATE
    saved = json.loads(binding.read_bytes())
    original = state.read_bytes()
    for change in ({"profile_pk": 1}, {"source_id": "other"}, {"anchor_end": str(START)}):
        binding.write_text(json.dumps({**saved, **change}))
        assert call("import", code=1)["error"] == "identity_conflict"
        assert call("enable", code=1)["error"] == "identity_conflict"
    assert state.read_bytes() == original
    binding.unlink()
    assert call("import", code=1)["error"] == "steps_binding_required"
    assert call("disable") == call("import") == {"status": "disabled"}
    assert call(*READ)["state"] == "use_saved_application"
    state.unlink()
    assert call("enable", code=1)["error"] == "steps_binding_required"
    assert not state.exists() and not wire[0]
