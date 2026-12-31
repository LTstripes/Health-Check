"""Synthetic Windows task callbacks. No provider, network probe or task registration."""

import json
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from scripts import garmin_test_runner as runner

START = datetime(2025, 1, 4, tzinfo=UTC)
END = START + timedelta(days=7)
AT = START + timedelta(hours=1)


def _failed():
    return {
        "started": AT.isoformat(), "finished": (AT + timedelta(seconds=5)).isoformat(),
        "mode": "scheduled", "status": "failed", "stage": "exchange", "error": "network",
        "streams": {name: {"last_success_at": START.isoformat()} for name in runner.STREAMS},
    }


@pytest.fixture
def job(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setattr(runner, "_exclusive", lambda path: nullcontext(True))
    monkeypatch.setattr(runner, "_online", lambda: True)
    calls = []

    def invoke(action):
        calls.append(action)
        if action == "status":
            return {"status": "saved", "streams": _failed()["streams"]}
        return _failed()

    def run(at=AT + timedelta(minutes=5), mode="recovery", callback=invoke):
        return runner.run(log, mode, START, END, lambda: at, callback)

    log.write_text(json.dumps(_failed()) + "\n")
    return run, calls, log


def test_offline_cooldown_one_recovery_per_failure(job, monkeypatch):
    run, calls, log = job
    assert run(AT + timedelta(seconds=64)) == 0
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_online", lambda: False)
        assert run() == 0
    assert calls == []
    assert run() == 1
    assert run(AT + timedelta(minutes=10)) == 0
    assert calls == ["status", "import"]
    assert json.loads(log.read_text().splitlines()[-1])["mode"] == "recovery"
    assert run(AT + timedelta(days=1), "scheduled") == 1
    assert run(AT + timedelta(days=1, minutes=5)) == 1
    assert calls == ["status", "import", "import", "status", "import"]


def test_only_latest_network_failure_can_retry(job):
    run, calls, log = job
    for error in ("key_refused", "token_refused", "rate_limited", "ambiguous_pair",
                  "identity_conflict", "invalid_window", "server_error", "process_timeout"):
        row = _failed()
        row["streams"]["hrv"].update(status="error", error=error)
        log.write_text(json.dumps(row))
        assert run() == 0
    for updates in ({"status": "ok"}, {"mode": "recovery"}, {"mode": "check"},
                    {"started": (START - timedelta(seconds=1)).isoformat()},
                    {"daily": {"status": "partial"}}, {"streams": {}}, {"finished": "unknown"}):
        log.write_text(json.dumps(_failed()) + "\n" + json.dumps(_failed() | updates))
        assert run() == 0
    row = _failed()
    row["streams"]["body_battery"]["rejected_days"] = ["2025-01-01"]
    log.write_text(json.dumps(row))
    assert run() == 0
    log.write_text(json.dumps(_failed()) + "\n{")
    assert run() == 0 and not calls


def test_partial_timeout_and_manual_success(job):
    run, calls, log = job
    row = _failed()
    del row["error"]
    row.update(status="partial")
    row["streams"]["spo2"].update(status="error", error="timeout")
    log.write_text(json.dumps(row))

    def newer(action):
        assert action == "status"
        streams = _failed()["streams"]
        streams["spo2"]["last_success_at"] = AT.isoformat()
        return {"status": "saved", "streams": streams}

    assert run(callback=newer) == 0 and not calls
    assert run() == 1 and calls == ["status", "import"]
    assert [json.loads(line)["mode"] for line in log.read_bytes().splitlines()] == [
        "scheduled", "recovery",
    ]


def test_interrupted_tail_cannot_swallow_next_scheduled_result(job):
    run, calls, log = job
    log.write_bytes(b"{")
    assert run() == 0 and not calls
    assert run(mode="scheduled") == 1
    assert json.loads(log.read_bytes().splitlines()[-1])["mode"] == "scheduled"


@pytest.mark.parametrize(("gap", "recover"), [
    ("missing", True), ("null", True), ("conflict", False), ("invalid", False),
])
def test_daily_gap_does_not_mask_unrelated_timeout(job, gap, recover):
    run, calls, log = job
    row = _failed()
    del row["error"]
    row["status"] = "partial"
    row["streams"]["spo2"].update(status="error", error="timeout")
    row["daily"] = {"status": "partial", "gaps": {"stress.maxLevel": {gap: 1}}}
    log.write_text(json.dumps(row))
    run()
    assert ("import" in calls) == recover


def test_consumed_even_after_child_or_log_failure(job):
    run, calls, log = job

    def interrupted(action):
        if action == "status":
            return {"status": "saved", "streams": _failed()["streams"]}
        raise OSError

    with pytest.raises(OSError):
        run(callback=interrupted)
    assert run() == 0 and not calls and len(log.read_text().splitlines()) == 1


def test_mutex_and_expiry_rechecked_after_status(job, monkeypatch):
    run, calls, log = job
    for mode in ("scheduled", "check", "repeat", "recovery"):
        assert run(END, mode) == run(START - timedelta(seconds=1), mode) == 0
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_exclusive", lambda path: nullcontext(False))
        assert run() == run(mode="scheduled") == 0
    assert not calls
    clock = iter([END - timedelta(seconds=1), END - timedelta(seconds=1), END])

    def offline(action):
        assert action == "status"
        return {"status": "saved", "streams": _failed()["streams"]}

    assert runner.run(log, "recovery", START, END, lambda: next(clock), offline) == 0
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher file lock")
def test_actual_lock_excludes_overlapping_trigger(tmp_path):
    path = tmp_path / "test.lock"
    with runner._exclusive(path) as first, runner._exclusive(path) as second:
        assert first and not second
    with runner._exclusive(path) as third:
        assert third
