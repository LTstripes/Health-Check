"""End-to-end combined Test job, including the synthetic HTTPS wire and saved readers."""

import json
from datetime import timedelta

import pytest

from healthcheck.config import Settings
from healthcheck.external_runtime_lock import ExternalRuntimeOperationLock
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_daily_pilot as daily
from healthcheck.garmin import personal_refresh as refresh
from healthcheck.garmin import personal_steps_pilot as steps
from healthcheck.garmin import personal_vitals_pilot as vitals_cli
from healthcheck.runtime import resolve_runtime_paths
from test_garmin_observed_steps import saved_database as saved_database
from test_garmin_personal_steps import AT, ECHO, TOKEN, response
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire
from test_garmin_personal_steps_pilot import ACCOUNT, DAY, READ, _week
from test_garmin_personal_steps_pilot import bound as bound
from test_garmin_personal_steps_pilot import cli as cli
from test_garmin_personal_vitals_pilot import BB, VALUES, _clock, _oxygen_week, _replies
from test_garmin_personal_vitals_pilot import vitals as vitals


@pytest.fixture
def batch(bound, vitals, monkeypatch, capsys):
    call, state, source = bound
    assert call("enable", "--source-id", source)["status"] == "enabled"
    assert vitals[0]("--spo2", "enable")["status"] == "enabled"
    monkeypatch.setattr(refresh, "_now", lambda: AT)
    monkeypatch.setattr(api, "sleep", lambda seconds: None)

    def run(action="import", *, code=0, include_daily=False):
        args = ["--profile", str(state.parent), action]
        assert refresh.main(args + (["--daily"] if include_daily else [])) == code
        out, err = capsys.readouterr()
        assert not err
        assert all(s not in out for s in (source, str(state.parent), str(ACCOUNT), ECHO.decode(),
                                         TOKEN, "heartRateValues", "movement"))
        return json.loads(out)

    return run


def _week_responses():
    return [response(TOKEN.encode()), response({"data": _week()}),
            *map(response, _replies()), *map(response, _oxygen_week())]


def test_combined_offline_and_repeated_import(batch, wire, bound, vitals):
    calls, queue = wire
    assert batch("status")["requests"] == 0 and not calls
    for i in (1, 2):
        queue.extend(_week_responses())
        report = batch()
        assert report["status"] == "ok" and report["retries"] == 0
        assert report["requests"] == 18 and len(calls) == 18 * i and not queue
        assert sum(c.startswith(b"POST ") for c in calls) == i
        assert set(report["streams"]) == {"steps", *vitals_cli.DEFINITIONS}
        for row in report["streams"].values():
            assert row["changed_days"] == (7 if i == 1 else 0)
            assert row["status"] == "ok"
            assert row["saved_days"] == row["with_data"] == row["confirmed_days"] == 7
    assert bound[0](*READ)["versions"] == 1
    assert vitals[0](*READ)["streams"][BB]["versions"] == 1
    assert batch("status")["streams"]["spo2"]["saved_days"] == 7
    assert len(calls) == 36


def test_shared_budget_across_exchange_and_gets_and_isolation(batch, wire, bound, monkeypatch):
    calls, queue = wire
    delays = []
    monkeypatch.setattr(api, "sleep", delays.append)
    week = _week_responses()
    queue.extend([response(ECHO, 504), *week[:2], response(ECHO, 503), *week[3:]])
    report = batch(code=1)
    assert report["status"] == "partial" and report["requests"] == 19
    assert report["streams"]["hrv"]["error"] == "server_error"
    assert report["streams"][BB]["status"] == "ok"
    assert report["retries"] == 1 and delays == [1] and not queue
    queue.extend([*week[:2], response(ECHO, 502), *week[2:]])
    assert batch()["retries"] == 1 and delays == [1, 1] and not queue
    assert calls[-17] == calls[-16]
    queue.extend([response(ECHO, 500), response(TOKEN.encode())])
    assert bound[0]("import", code=1)["error"] == "server_error"
    assert len(queue) == 1  # Standalone pilots have no automatic retry.


@pytest.mark.parametrize(("status", "reason"), [
    (401, "token_refused"), (403, "token_refused"), (429, "rate_limited"),
])
def test_refusal_stops_remaining_requests(batch, wire, status, reason):
    calls, queue = wire
    queue.extend([response(TOKEN.encode()), response(ECHO, status)])
    report = batch(code=1)
    assert len(calls) == report["requests"] == 2 and report["retries"] == 0
    assert report["status"] == "failed"
    assert all(item["error"] == reason for item in report["streams"].values())
    queue.extend(_week_responses())
    assert batch()["status"] == "ok" and not queue


def test_exchange_failure_preserves_receipts(batch, wire, monkeypatch):
    wire[1].extend(_week_responses())
    batch()
    before = batch("status")
    with monkeypatch.context() as context:
        def timeout(*args):
            raise TimeoutError(ECHO)

        context.setattr(api.http.client.HTTPSConnection, "connect", timeout)
        report = batch(code=1)
    assert report["error"] == "timeout" and report["requests"] == 2 and report["retries"] == 1
    assert report["streams"] == before["streams"] == batch("status")["streams"]
    wire[1].append(response(ECHO, 401))
    assert batch(code=1)["error"] == "key_refused" and not wire[1]


def test_partial_and_late_resolution_do_not_duplicate(batch, wire, vitals, monkeypatch):
    wire[1].extend(_week_responses())
    batch()
    rows = _replies()
    rows[-1][-1][VALUES][1][1] -= 1
    _clock(monkeypatch, AT + timedelta(seconds=1))
    wire[1].extend([*_week_responses()[:2], *map(response, rows), *map(response, _oxygen_week())])
    report = batch(code=1)
    assert report["status"] == "partial" and report["streams"]["spo2"]["status"] == "ok"
    bb = report["streams"][BB]
    assert bb["rejected_days"] == [str(DAY)] and bb["confirmed_days"] == bb["saved_days"] == 6
    assert vitals[0](*READ)["streams"][BB]["state"] == "unavailable"
    _clock(monkeypatch, AT + timedelta(seconds=2))
    wire[1].extend(_week_responses())
    assert batch()["streams"][BB]["changed_days"] == 0
    assert vitals[0](*READ)["streams"][BB]["versions"] == 1


def test_preflight_and_conflicting_profile(batch, wire, vitals, bound):
    calls, queue = wire
    call, state = vitals
    profile = state.parent
    with ExternalRuntimeOperationLock(resolve_runtime_paths(Settings(data_dir=profile))):
        assert batch(code=1)["error"] == "busy"
    call("--spo2", "disable")
    assert batch(code=1)["error"] == "disabled"
    call("--spo2", "enable")
    prior = state.read_bytes()
    state.write_bytes(b"{")
    assert batch(code=1)["error"] == "invalid_state"
    state.write_bytes(prior)
    conflicting = json.loads(prior)
    conflicting["profile_pk"] += 1
    state.write_text(json.dumps(conflicting))
    assert batch(code=1)["error"] == "identity_conflict" and not calls
    state.write_bytes(prior)
    foreign = _week()
    foreign[0]["userProfilePk"] = ACCOUNT + 1
    queue.extend([response(TOKEN.encode()), response({"data": foreign})])
    assert batch(code=1)["error"] == "identity_conflict" and len(calls) == 2
    assert bound[0](*READ)["state"] == "unavailable" and state.read_bytes() == prior


def test_zero_null_and_conflicting_receipt_coverage(batch, wire, bound, monkeypatch):
    rows = _replies()
    rows[0]["hrvSummaries"][-1].update(weeklyAvg=None, lastNightAvg=None)
    wire[1].extend([response(TOKEN.encode()), response({"data": _week(0)}),
                    *map(response, rows), *map(response, _oxygen_week())])
    report = batch()["streams"]
    assert report["steps"]["with_data"] == 7 and report["hrv"]["with_data"] == 6
    initial = bound[1].read_bytes()
    # The same timestamp cannot add a date. Reject before publishing even an empty list.
    previous = steps._load(bound[1])
    with pytest.raises(api.PersonalError, match="conflicting_receipt"):
        wire[1].append(response({"data": _week(0, DAY + timedelta(days=1))}))
        steps._import(bound[1].parent, previous, DAY + timedelta(days=1), AT, token=TOKEN)
    assert previous == steps._load(bound[1])
    wire[1].extend(_week_responses())
    _clock(monkeypatch, AT + timedelta(seconds=1))
    report = batch(code=1)
    assert report["status"] == "partial"
    assert report["streams"]["steps"]["error"] == "conflicting_receipt"
    assert report["streams"]["steps"]["confirmed_days"] == 7
    assert bound[1].read_bytes() == initial


def test_missing_group_unsafe_link_and_non_test_path(batch, wire, vitals, tmp_path, capsys):
    state = vitals[1]
    other = tmp_path / "other"
    state.rename(other)
    assert batch(code=1)["error"] == "not_configured"
    state.hardlink_to(other)
    assert batch(code=1)["error"] == "unsafe_path"
    assert refresh.main(["--profile", str(tmp_path), "status"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "test_profile_required"
    assert not wire[0]


def test_verified_steps_avoid_second_proof_and_conflict_blocks_battery(batch, wire):
    calls, queue = wire
    week = _week_responses()
    queue.extend([*week[:2], response({}, 400), response({}, 400), *week[10:]])
    report = batch(code=1)
    assert report["streams"][BB]["status"] == "ok" and not queue
    assert sum(b"/v2/dailysummaries?" in request for request in calls) == 1
    hrv = _replies()[0]
    hrv["userProfilePk"] += 1
    queue.extend([*week[:2], response(hrv), *week[3:10], *week[11:]])
    assert batch(code=1)["streams"][BB]["error"] == "identity_conflict" and not queue
    assert sum(b"/bodyBattery/" in request for request in calls) == 1


def _daily_week():
    rows = _week()
    for row in rows:
        for group, keys in daily.GROUPS.items():
            row[group] = dict.fromkeys(keys, 0)
        row["calories"].update(burnedTotal=1500, ignored=ECHO.decode())
        row["stress"].update(avgLevel=20, totalDurationInMillis=86400000)
        row["bodyBattery"].update(chargedValue=120, latestValue=100)
    return rows


def _enqueue(wire, rows):
    replies = _week_responses()
    replies[1] = response({"data": rows})
    wire[1].extend(replies)


def test_daily_opt_in_uses_verified_get_and_same_receipt(batch, wire, bound, monkeypatch):
    path = bound[1].parent / daily.STATE
    assert batch("status", include_daily=True)["daily"] == {"status": "empty"}
    _enqueue(wire, _daily_week())
    assert "daily" not in batch() and not path.exists()
    rows = _daily_week()
    for i in range(2):
        monkeypatch.setattr(steps, "_now", lambda: AT + timedelta(seconds=i))
        _enqueue(wire, [*rows, rows[0]])
        result = batch(include_daily=True)
        assert result["requests"] == 18 and not wire[1]
        assert result["daily"]["status"] == "ok"
        assert result["daily"]["changed_days"] == (7 if i == 0 else 0)
        assert result["daily"]["complete_days"] == result["daily"]["confirmed_days"] == 7
        assert result["daily"]["last_success_at"] == result["streams"]["steps"]["last_success_at"]
    assert len(wire[0]) == 54 and sum(b"/v2/dailysummaries?" in req for req in wire[0]) == 3
    assert ECHO not in path.read_bytes() and b"movement" not in path.read_bytes()
    saved = json.loads(path.read_bytes())["days"][str(DAY)]
    assert len(saved) == 1 and saved[0]["value"]["intensityMinutes.vigorous"] == 0
    assert saved[0]["value"]["stress.totalDurationInMillis"] == 86400000
    assert len(saved[0]["value"]) == 20
    before = path.read_bytes()
    rows[0]["stress"]["avgLevel"] = 33
    _enqueue(wire, rows)
    assert batch(include_daily=True)["daily"]["error"] == "conflicting_receipt"
    assert path.read_bytes() == before
    monkeypatch.setattr(steps, "_now", lambda: AT + timedelta(seconds=2))
    _enqueue(wire, rows)
    assert batch(include_daily=True)["daily"]["changed_days"] == 1
    versions = json.loads(path.read_bytes())["days"][str(DAY)]
    assert [v["value"]["stress.avgLevel"] for v in versions] == [20, 33]
    assert batch("status", include_daily=True)["requests"] == 0 and len(wire[0]) == 90


def test_daily_distinguishes_conflict_missing_null_and_invalid(batch, wire, bound, monkeypatch):
    rows = _daily_week()
    _enqueue(wire, rows)
    batch(include_daily=True)
    monkeypatch.setattr(steps, "_now", lambda: AT + timedelta(seconds=1))
    rows[0]["calories"].update(burnedActive=None, burnedTotal=True, burnedResting=-1)
    rows[0]["bodyBattery"]["latestValue"] = 101
    del rows[0]["stress"]["maxLevel"]
    rows[1]["intensityMinutes"] = "bad"
    duplicate = _daily_week()[2]
    duplicate["bodyBattery"]["minValue"] = 15
    _enqueue(wire, [*rows, duplicate, rows[2]])
    report = batch(include_daily=True)
    assert report["status"] == "ok" and report["daily"]["status"] == "partial"
    assert report["daily"]["complete_days"] == 4
    gaps = report["daily"]["gaps"]
    assert gaps["calories.burnedActive"] == {"null": 1}
    assert gaps["calories.burnedTotal"] == gaps["calories.burnedResting"] == {"invalid": 1}
    assert gaps["bodyBattery.latestValue"] == gaps["intensityMinutes.goal"] == {"invalid": 1}
    assert gaps["bodyBattery.minValue"] == {"conflict": 1}
    assert gaps["stress.maxLevel"] == {"missing": 1} and "stress.avgLevel" not in gaps
    previous = json.loads((bound[1].parent / daily.STATE).read_bytes())["days"][str(DAY)]
    assert [v["value"]["stress.maxLevel"] for v in previous] == [0, "missing"]
    monkeypatch.setattr(refresh, "_now", lambda: AT + timedelta(days=1))
    offline = batch("status", include_daily=True)["daily"]
    assert offline["saved_days"] == offline["confirmed_days"] == 6
    assert offline["gaps"] == gaps


def test_daily_failures_do_not_relabel_the_five(batch, wire, bound, monkeypatch, tmp_path):
    path = bound[1].parent / daily.STATE
    _enqueue(wire, _daily_week())
    batch(include_daily=True)
    old = path.read_bytes()
    for field, error in (("profile_pk", "identity_conflict"), ("other", "invalid_state")):
        data = json.loads(old)
        data[field] = ACCOUNT + 1
        path.write_text(json.dumps(data))
        before = path.read_bytes()
        _enqueue(wire, _daily_week())
        result = batch(include_daily=True)
        assert result["status"] == "ok" and result["daily"]["error"] == error
        assert path.read_bytes() == before
    path.write_bytes(old)
    (tmp_path / "alias").hardlink_to(path)
    assert batch("status", include_daily=True)["daily"]["error"] == "unsafe_path"
    (tmp_path / "alias").unlink()
    original = steps._save

    def broken(target, model):
        if target == path:
            raise OSError(ECHO)
        original(target, model)

    monkeypatch.setattr(steps, "_save", broken)
    monkeypatch.setattr(steps, "_now", lambda: AT + timedelta(seconds=1))
    _enqueue(wire, _daily_week())
    report = batch(include_daily=True)
    assert report["daily"]["error"] == "unavailable" and report["status"] == "ok"
    assert path.read_bytes() == old
    wire[1].append(response(ECHO, 401))
    failed = batch(code=1, include_daily=True)["daily"]
    assert failed["status"] == "skipped" and failed["saved_days"] == 7
    assert failed["last_success_at"] != report["streams"]["steps"]["last_success_at"]


def test_daily_no_update_from_invalid_or_conflicting_origin(batch, wire, bound):
    path = bound[1].parent / daily.STATE
    rows = _daily_week()
    rows[-1]["userProfilePk"] += 1
    wire[1].extend([response(TOKEN.encode()), response({"data": rows})])
    assert batch(code=1, include_daily=True)["daily"]["status"] == "skipped"
    assert not path.exists() and not wire[1]
    replies = _week_responses()
    hrv = _replies()[0]
    hrv["userProfilePk"] += 1
    wire[1].extend([*replies[:2], response(hrv), *replies[3:10], *replies[11:]])
    assert batch(code=1, include_daily=True)["daily"]["status"] == "skipped"
    assert not path.exists() and not wire[1]


@pytest.mark.parametrize(("root", "field", "value"), [
    (True, "userProfilePk", ACCOUNT + 1), (True, "source", "foreign"),
    (False, "userProfilePK", ACCOUNT + 1), (False, "userProfileId", True),
])
def test_daily_checks_envelope_and_other_profile_hints(batch, wire, bound, root, field, value):
    summary = {"data": _daily_week()}
    target = summary if root else summary["data"][2]
    target[field] = value
    replies = _week_responses()
    replies[1] = response(summary)
    wire[1].extend(replies)
    result = batch(include_daily=True)
    assert result["status"] == "ok" and result["daily"]["error"] == "identity_conflict"
    assert not (bound[1].parent / daily.STATE).exists() and not wire[1]
