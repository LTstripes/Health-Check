"""CLI through real completed readers and the synthetic Personal HTTP transport."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from healthcheck.config import Settings
from healthcheck.external_runtime_lock import (
    EXTERNAL_RUNTIME_LOCK_FILENAME,
    ExternalRuntimeOperationLock,
)
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_steps_pilot as pilot
from healthcheck.runtime import resolve_runtime_paths
from test_garmin_completed_steps import BOUNDARY, DAY, acquire
from test_garmin_observed_steps import saved_database as saved_database
from test_garmin_personal_steps import (
    AT,
    ECHO,
    START,
    TOKEN,
    assert_safe,
    response,
)
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire

ACCOUNT = 43210
READ = ("read", "--date", str(DAY))


def _week(value=100, end=DAY):
    return [
        {
            "calendarDate": str(end - timedelta(days=n)),
            "userProfilePk": ACCOUNT, "source": "Garmin",
            "userDailySummaryId": "unused", "movement": {"steps": {"value": value}},
            "ignored": ECHO.decode(),
        }
        for n in range(7)
    ]


def _reply(wire, rows):
    wire[1].extend((response(TOKEN.encode()), response({"data": rows})))


@pytest.fixture
def cli(tmp_path, saved_database, setup_key, wire, monkeypatch, capsys):
    _, store = saved_database
    profile = store.artifacts_root.parent
    monkeypatch.setattr(pilot, "UAT", tmp_path)
    monkeypatch.setattr(pilot, "_now", lambda: AT)
    monkeypatch.setenv("HEALTHCHECK_DATA_DIR", str(tmp_path / "unselected"))
    api.set_key(profile)

    def call(*args, code=0):
        assert pilot.main(["--profile", str(profile), *args]) == code
        out, err = capsys.readouterr()
        assert not err and str(ACCOUNT) not in out and str(profile) not in out
        assert ECHO.decode() not in out
        return json.loads(out)

    return call, profile


@pytest.fixture
def bound(cli, saved_database):
    call, profile = cli
    source = acquire(*saved_database, 57, extra={"userProfileId": ACCOUNT}).source.id
    assert call("enable", "--source-id", source) == {"status": "enabled"}
    return call, profile / pilot.STATE, source


def test_offline_binding_repeats_corrections_and_rollback(bound, wire, monkeypatch, caplog):
    call, state, source = bound
    calls, _ = wire
    assert call(*READ) == {
        "date": str(DAY), "channel": "personal", "state": "unavailable",
        "value": None, "received_at": None, "versions": 0, "last_success_at": None,
    }
    assert not calls
    profile = state.parent

    def snapshot():
        return {p: p.read_bytes() for p in profile.rglob("*")
                if p.is_file() and p != state and not p.name.endswith("-shm")}

    before = snapshot()
    for n, (value, versions) in enumerate([(100, 1), (100, 1), (80, 2), (100, 3), (0, 4)]):
        stamp = BOUNDARY + timedelta(seconds=n)
        monkeypatch.setattr(pilot, "_now", lambda: stamp)
        rows = _week()
        rows[0]["movement"]["steps"]["value"] = value
        _reply(wire, rows + [rows[0]])
        assert call("import") == {
            "status": "ok", "window": [str(START), str(DAY)],
            "changed_days": 7 if n == 0 else int(n > 1),
            "last_success_at": stamp.isoformat(),
        }
        assert call(*READ) == {
            "date": str(DAY), "channel": "personal", "state": "value", "value": value,
            "versions": versions, "received_at": stamp.isoformat(),
            "last_success_at": stamp.isoformat(),
        }
    history = json.loads(state.read_bytes())["days"][str(DAY)]
    assert [v["value"] for v in history] == [100, 80, 100, 0]
    assert history[0]["received_at"] != history[0]["first_received_at"]
    assert not any(field in state.read_text() for field in ("userDailySummaryId", "ignored"))
    assert_safe(profile, caplog.text)

    assert call("disable") == call("import") == {"status": "disabled"}
    assert call(*READ) == {
        "date": str(DAY), "channel": "legacy", "state": "value", "value": 57,
        "received_at": BOUNDARY.isoformat(),
    }
    assert call("read", "--date", str(START))["value"] is None
    assert call("enable", "--source-id", "other", code=1)["error"] == "identity_conflict"
    assert call("enable", "--source-id", source)["status"] == "enabled"
    assert call(*READ)["value"] == 0
    assert len(calls) == 10 and snapshot() == before


def test_midnight_then_new_week_without_new_legacy_evidence(bound, monkeypatch, wire):
    call, _, source = bound
    received = AT + timedelta(seconds=2)
    ticks = iter((AT, received))
    monkeypatch.setattr(pilot, "_now", lambda: next(ticks))
    _reply(wire, _week())
    report = call("import")
    assert report["last_success_at"] == received.isoformat()
    assert report["window"] == [str(START), str(DAY)]
    assert f"/v2/dailysummaries?startDate={START}&endDate={DAY} ".encode() in wire[0][1]
    end = DAY + timedelta(days=7)
    monkeypatch.setattr(pilot, "_now", lambda: AT + timedelta(days=7))
    _reply(wire, _week(5, end))
    assert call("import")["changed_days"] == 7
    old = call(*READ)
    assert old["received_at"] == received.isoformat() != old["last_success_at"]
    assert call("read", "--date", str(end))["value"] == 5
    assert call("read", "--date", str(end + timedelta(days=1)), code=1)["error"]
    assert call("disable")["status"] == "disabled"
    assert call("read", "--date", str(end))["value"] is None
    assert call("enable", "--source-id", source)["status"] == "enabled"
    assert call("read", "--date", str(end))["value"] == 5
    _reply(wire, _week(5, end))
    assert call("import")["changed_days"] == 0
    assert len(wire[0]) == 6


def test_invalid_week_foreign_account_network_and_publication_failure(bound, wire, monkeypatch):
    call, state, _ = bound
    _reply(wire, _week())
    call("import")
    old = state.read_bytes()
    _reply(wire, _week(42))
    assert call("import", code=1)["error"] == "conflicting_receipt"
    monkeypatch.setattr(pilot, "_now", lambda: AT + timedelta(microseconds=1))

    rows = _week(42)
    for bad in (
        rows[:-1], rows + [_week(41)[0]], rows + [dict(rows[0], calendarDate="2099-12-01")],
        [dict(row, userProfilePk=ACCOUNT + 1) for row in rows],
        [dict(row, userProfilePk=None) for row in rows],
        [dict(rows[0], source="foreign"), *rows[1:]],
        [dict(rows[0], source=None), *rows[1:]],
        [dict(rows[0], userProfilePk=False), *rows[1:]],
        [dict(rows[0], movement={"steps": {"value": None}}), *rows[1:]],
    ):
        _reply(wire, bad)
        assert call("import", code=1)["stage"] == "summaries"
        assert state.read_bytes() == old

    for failure in (TimeoutError(ECHO), response(ECHO, 429), response(ECHO, 503)):
        wire[1].extend((response(TOKEN.encode()), failure))
        assert call("import", code=1)["stage"] == "summaries"
    wire[1].append(response(ECHO, 401))
    assert call("import", code=1)["error"] == "key_refused"
    assert state.read_bytes() == old and not wire[1]

    def fail(*args):
        raise OSError(ECHO)

    monkeypatch.setattr(Path, "replace", fail)
    _reply(wire, rows)
    assert call("import", code=1)["error"] == "unavailable"
    assert state.read_bytes() == old and not list(state.parent.glob("*.tmp"))


@pytest.mark.parametrize("extra", [{}, {"userProfileId": True}, {"userProfileId": 0}])
def test_no_implicit_binding_or_unverified_profile(cli, saved_database, extra, wire):
    call, profile = cli
    source = acquire(*saved_database, extra=extra).source.id
    assert call("import", code=1)["error"] == "not_configured"
    assert call("enable", "--source-id", source, code=1)["stage"] == "saved"
    assert not (profile / pilot.STATE).exists() and not wire[0]


def test_changed_legacy_identity_busy_lock_and_corrupt_state(bound, saved_database, wire):
    call, state, source = bound
    _reply(wire, _week())
    call("import")
    wire[0].clear()
    before = state.read_bytes()
    with ExternalRuntimeOperationLock(resolve_runtime_paths(Settings(data_dir=state.parent))):
        assert call("import", code=1)["error"] == "busy"
        assert call("disable", code=1)["error"] == "busy"
    acquire(*saved_database, extra={"userProfileId": ACCOUNT + 1}, day=START)
    assert call("import", code=1)["error"] == "identity_conflict"
    assert state.read_bytes() == before
    damaged = json.loads(before)
    del damaged["days"][str(DAY)]
    for data in (b"{", before.replace(b'"enabled":true', b'"enabled":1'),
                 json.dumps(damaged).encode()):
        state.write_bytes(data)
        for args in (READ, ("enable", "--source-id", source), ("import",), ("disable",)):
            assert call(*args, code=1)["error"] == "invalid_state"
            assert state.read_bytes() == data
    assert not wire[0]


def test_reject_default_stable_and_aliases_before_lock(cli, wire, monkeypatch, tmp_path):
    _, profile = cli
    monkeypatch.setenv("HEALTHCHECK_DATA_DIR", str(profile))
    with pytest.raises(SystemExit) as exc:
        pilot.main(["import"])
    assert exc.value.code == 2
    for path in ("", ".", str(tmp_path), str(tmp_path / "missing")):
        assert pilot.main(["--profile", path, "import"]) == 1
    monkeypatch.setattr(pilot, "UAT", tmp_path / "uat")
    assert pilot.main(["--profile", str(profile), "import"]) == 1
    assert not (profile / EXTERNAL_RUNTIME_LOCK_FILENAME).exists()
    monkeypatch.setattr(pilot, "UAT", tmp_path)
    assert not wire[0]


def test_reject_linked_profile_or_lock(cli, tmp_path, monkeypatch, wire):
    _, profile = cli
    lock = profile / EXTERNAL_RUNTIME_LOCK_FILENAME
    original_resolve = Path.resolve
    # Model a junction even where creating real links needs extra Windows privileges.
    for alias in (profile, lock):
        def resolve(path, *args, **kwargs):
            if path == alias:
                return tmp_path / "outside"
            return original_resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
        assert pilot.main(["--profile", str(profile), "import"]) == 1
        assert not lock.exists() and not wire[0]
