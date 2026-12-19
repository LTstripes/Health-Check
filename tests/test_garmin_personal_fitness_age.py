"""Synthetic Personal replies only. No Garmin account or private profile."""

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from healthcheck import cli
from healthcheck.config import Settings
from healthcheck.db.engine import migrate_database
from healthcheck.external_runtime_lock import (
    ExternalRuntimeOperationBusyError,
    ExternalRuntimeOperationLock,
)
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_fitness_age as age
from healthcheck.garmin import sync as garmin_sync
from healthcheck.google.steps_refresh import activate_steps_refresh
from healthcheck.profile_backup import create_backup, restore_profile, verify_backup
from healthcheck.runtime import prepare_runtime, resolve_runtime_paths
from healthcheck.web.ui_app import create_ui_app
from overview_html import parse_overview
from test_garmin_personal_steps import ECHO, KEY, TOKEN, assert_safe, response
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire
from test_google_steps_refresh import acquire_with, set_clock
from test_google_steps_refresh import synthetic as synthetic

DAY = date(2026, 5, 30)
STAMP = "2026-05-27T23:57:15.0"
ROW = {
    "fitnessAge": 32.06,
    "achievableFitnessAge": 22.5,
    "lastUpdated": STAMP,
    "components": {"BMI": {"stale": False}, "RHR": {"stale": False, "staleInputs": []}},
}
NEW = dict(ROW, lastUpdated="2026-05-27T23:57:15.01", fitnessAge=34, invalidReason=None)


@pytest.fixture
def profile(tmp_path, monkeypatch, setup_key, wire):
    monkeypatch.setattr(age, "_today", lambda: DAY)
    root = tmp_path / "personal"
    api.set_key(root)
    return root


def _refresh(profile, wire, data):
    reply = data if isinstance(data, Exception) else response(data)
    wire[1].extend([response(TOKEN.encode()), reply])
    status = age.main(["--profile", str(profile), "refresh"])
    assert not wire[1]
    return status


@pytest.fixture
def owner_profile(monkeypatch, synthetic, wire, setup_key):
    # A different local day must not suppress today's scheduled Moscow request.
    monkeypatch.setattr(garmin_sync, "owner_today", lambda _: DAY - timedelta(days=1))
    set_clock(monkeypatch, DAY)
    monkeypatch.setattr(age, "_today", lambda: DAY)
    return resolve_runtime_paths(synthetic)


def _owner_report(paths, capsys, *args):
    assert cli.main([
        "owner-refresh", "--data-dir", str(paths.root), "--stream", "sleep", *args,
    ]) == 0
    out = capsys.readouterr()
    assert_safe(paths.root, out.out + out.err)
    report = json.loads(out.out)
    assert report["refresh"]["status"] == "succeeded"
    return report


@pytest.mark.parametrize("version", [1, 2, 3])
def test_owner_refresh_publishes_once_under_profile_lock(
    monkeypatch, owner_profile, synthetic, wire, capsys, version,
):
    paths = owner_profile
    api.set_key(paths.root)
    args = []
    calls, _ = acquire_with(monkeypatch)
    if version >= 2:
        args.append("--include-google-steps")
    if version == 3:
        args.append("--google-steps-catchup")
        activate_steps_refresh(synthetic, as_of=DAY - timedelta(days=2))
    replace = Path.replace

    def check_lock(src, dst):
        if dst == paths.root / age.CACHE:
            with pytest.raises(ExternalRuntimeOperationBusyError):
                with ExternalRuntimeOperationLock(paths, allow_reentrant=False):
                    pytest.fail("published outside owner lock")
        return replace(src, dst)

    monkeypatch.setattr(Path, "replace", check_lock)
    wire[1].extend([response(TOKEN.encode()), response(ROW)])
    report = _owner_report(paths, capsys, *args)
    assert report["contract_version"] == f"healthcheck-owner-refresh-v{version}"
    assert report["garmin_fitness_age"] == {"status": "updated"}
    assert len(calls) == {1: 0, 2: 1, 3: 3}[version]
    assert report["refresh"]["as_of"] == str(DAY - timedelta(days=1))
    exchange, request = wire[0]
    assert exchange.startswith(f"POST {api.TOKEN_PATH} ".encode())
    assert request.startswith(
        b"GET /fitnessage-service/fitnessage/v2/2026-05-30?fullHistoryScan=false HTTP/1.1"
    )
    assert age.read_fitness_age(paths.root) == age.FitnessAge(32.06, STAMP)
    assert STAMP not in json.dumps(report) and "32.06" not in json.dumps(report)


def test_owner_refresh_skips_missing_key_and_noncurrent_dates(owner_profile, wire, capsys):
    paths = owner_profile
    assert "garmin_fitness_age" not in _owner_report(paths, capsys)
    api.set_key(paths.root)
    for day in ("2026-05-29", "2026-05-31"):
        assert "garmin_fitness_age" not in _owner_report(paths, capsys, "--date", day)
    assert not wire[0] and not (paths.root / age.CACHE).exists()


def test_owner_refresh_preserves_previous_estimate_and_exit_code(
    monkeypatch, owner_profile, wire, capsys,
):
    paths = owner_profile
    api.set_key(paths.root)
    assert _refresh(paths.root, wire, ROW) == 0
    capsys.readouterr()
    path = paths.root / age.CACHE
    saved = path.read_bytes()

    def check(status, *replies):
        wire[0].clear()
        wire[1].extend(replies)
        report = _owner_report(paths, capsys, "--date", str(DAY))
        assert report["garmin_fitness_age"] == {"status": status}
        assert len(wire[0]) == len(replies) and not wire[1]
        assert path.read_bytes() == saved

    def fail(*_):
        raise OSError(ECHO)

    token = response(TOKEN.encode())
    check("unchanged", token, response(ROW))
    check("failed", response(ECHO, status=401))
    check("failed", token, TimeoutError(ECHO))
    with monkeypatch.context() as ctx:
        ctx.setattr(age, "_binding", fail)
        check("failed")
    with monkeypatch.context() as ctx:
        ctx.setattr(Path, "replace", fail)
        check("failed", token, response(NEW))
    assert age.read_fitness_age(paths.root) == age.FitnessAge(32.06, STAMP)


def test_explicit_single_request_and_minimal_snapshot(profile, wire, capsys, caplog):
    assert age.main(["--profile", str(profile)]) == 0 and not wire[0]
    assert _refresh(profile, wire, ROW) == 0
    exchange, request = wire[0]
    assert exchange.startswith(f"POST {api.TOKEN_PATH} ".encode())
    assert f"Authorization: ApiKey {KEY}".encode() in exchange
    assert request.startswith(
        b"GET /fitnessage-service/fitnessage/v2/2026-05-30?fullHistoryScan=false HTTP/1.1"
    )
    assert f"Authorization: Bearer {TOKEN}".encode() in request
    path = profile / age.CACHE
    row = json.loads(path.read_bytes())
    assert row == {
        "source": "garmin-personal-fitness-age-v1", "as_of": str(DAY),
        "key_envelope_sha256": age._binding(profile), "lastUpdated": STAMP, "fitnessAge": 32.06,
    }
    assert not (profile / "healthcheck.db").exists()
    assert _refresh(profile, wire, TimeoutError(ECHO)) == 1
    assert age.read_fitness_age(profile) == age.FitnessAge(32.06, STAMP)
    assert_safe(profile, str(capsys.readouterr()) + caplog.text)


@pytest.mark.parametrize("reply", [
    [], None, "text", False, [None], {}, {"achievableFitnessAge": 22.5},
    dict(ROW, invalidReason="USER_EMPTY_AGE"), dict(ROW, invalidReason=False),
    *(dict(ROW, fitnessAge=n) for n in [True, "31", 0, -1, None, 2**31, float("inf")]),
    *(dict(ROW, lastUpdated=t) for t in [
        None, "2026-05-01T00:00:00", "2026-05-31T00:00:00", "2026-04-31T00:00:00",
        "2026-05-27", STAMP + "Z", STAMP + "+03:00", "2026-05-27T25:01:03",
    ]),
    *(dict(ROW, components=components) for components in [
        [], None, {}, {"X": {}}, {"X": None}, {"X": {"stale": 0}},
        {"A": {"stale": False}, "B": {"stale": True}},
        {"X": {"stale": False, "staleInputs": ["old"]}},
    ]),
    [ROW, dict(NEW, invalidReason="unknown")], [ROW, dict(NEW, components={})],
    [ROW, dict(ROW, fitnessAge=35)], [ROW, NEW, dict(NEW, fitnessAge=35)],
])
def test_no_ambiguous_or_missing_estimate_and_no_fallback(reply):
    with pytest.raises(api.PersonalError):
        age._latest(json.dumps(reply).encode(), DAY)


def test_array_matches_wall_time_and_years_and_preserves_first_source_stamp():
    rows = [ROW, dict(ROW, lastUpdated=STAMP[:-2]), dict(ROW, lastUpdated=STAMP + "00")]
    assert age._latest(json.dumps(rows).encode(), DAY) == age.FitnessAge(32.06, STAMP)
    rows[-1]["fitnessAge"] = 32.07
    with pytest.raises(api.PersonalError, match="conflict"):
        age._latest(json.dumps(rows).encode(), DAY)


def test_equivalent_wall_time_does_not_replace_saved_stamp(profile, wire, monkeypatch, capsys):
    assert _refresh(profile, wire, ROW) == 0
    monkeypatch.setattr(Path, "replace", lambda *_: pytest.fail("unexpected cache replacement"))
    for stamp in (STAMP[:-2], STAMP + "00"):
        assert _refresh(profile, wire, dict(ROW, lastUpdated=stamp)) == 0
        assert "unchanged" in capsys.readouterr().out
    assert _refresh(profile, wire, dict(ROW, lastUpdated=STAMP + "00", fitnessAge=32.07)) == 1
    assert "conflict" in capsys.readouterr().out
    assert age.read_fitness_age(profile) == age.FitnessAge(32.06, STAMP)


def test_out_of_order_repeat_and_conflicts_preserve_exact_snapshot(profile, wire, monkeypatch):
    assert _refresh(profile, wire, ROW) == 0
    assert _refresh(profile, wire, [NEW, ROW, NEW]) == 0
    assert age.read_fitness_age(profile) == age.FitnessAge(34, NEW["lastUpdated"])
    path = profile / age.CACHE
    expected = path.read_bytes()
    monkeypatch.setattr(Path, "replace", lambda *_: pytest.fail("unexpected cache replacement"))
    assert _refresh(profile, wire, [NEW]) == 0
    duplicate = json.dumps(NEW).replace('"stale": false', '"stale": true, "stale": false')
    for invalid in [ROW, dict(NEW, fitnessAge=34.01), [NEW, {}], duplicate.encode(), b"["]:
        assert _refresh(profile, wire, invalid) == 1
        assert path.read_bytes() == expected


@pytest.mark.parametrize("stage", ["exchange", "fitness_age"])
def test_key_change_in_flight_never_labels_old_estimate_as_new(
    profile, wire, monkeypatch, stage,
):
    assert _refresh(profile, wire, NEW) == 0
    old = (profile / age.CACHE).read_bytes()
    request = api._request

    def rotate(method, *args):
        reply = request(method, *args)
        if method == stage:
            monkeypatch.setattr(api.getpass, "getpass", lambda _: KEY + "-rotated")
            api.set_key(profile, replace=True)
        return reply

    with monkeypatch.context() as context:
        context.setattr(api, "_request", rotate)
        wire[1].append(response(TOKEN.encode()))
        if stage == "fitness_age":
            wire[1].append(response(ROW))
        assert age.main(["--profile", str(profile), "refresh"]) == 1
        assert not wire[1]
    assert (profile / age.CACHE).read_bytes() == old
    assert age.read_fitness_age(profile) is None
    assert _refresh(profile, wire, ROW) == 0
    assert age.read_fitness_age(profile) == age.FitnessAge(32.06, STAMP)


def test_busy_or_failed_publication_leaves_previous_intact(profile, wire, monkeypatch):
    assert _refresh(profile, wire, ROW) == 0
    with ExternalRuntimeOperationLock(resolve_runtime_paths(Settings(data_dir=profile))):
        assert _refresh(profile, wire, NEW) == 1

    def fail(*_):
        raise OSError(ECHO)

    monkeypatch.setattr(Path, "replace", fail)
    assert _refresh(profile, wire, NEW) == 1
    assert not list(profile.rglob("*.tmp"))
    assert age.read_fitness_age(profile) == age.FitnessAge(32.06, STAMP)


def test_invalid_cache_hidden_and_never_overwritten(profile, wire, capsys):
    assert _refresh(profile, wire, ROW) == 0
    path = profile / age.CACHE
    valid = path.read_bytes()
    for damaged in [
        b"{", b" " * 1025, valid.replace(b"32.06", b"null"), valid.replace(b"personal", b"old"),
        valid.replace(b'"as_of":', b'"as_of": "2026-01-01", "as_of":'),
    ]:
        path.write_bytes(damaged)
        assert age.read_fitness_age(profile) is None
        assert _refresh(profile, wire, NEW) == 1
        assert path.read_bytes() == damaged
        assert "invalid_snapshot" in capsys.readouterr().out


def test_backup_verify_restore_preserves_binding(profile, wire, tmp_path):
    migrate_database(prepare_runtime(Settings(data_dir=profile)))
    assert _refresh(profile, wire, ROW) == 0
    archive, restored = tmp_path / "backup.zip", tmp_path / "restored"
    create_backup(profile, archive)
    verify_backup(archive)
    restore_profile(archive, restored)
    assert age.read_fitness_age(restored) == age.FitnessAge(32.06, STAMP)
    api._key_path(restored).unlink()
    assert age.read_fitness_age(restored) is None


def test_brief_separates_last_known_from_empty_period_and_never_connects(
    profile, wire, monkeypatch,
):
    settings = Settings(data_dir=profile)
    migrate_database(prepare_runtime(settings))
    app, _ = create_ui_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8120") as client:
        assert "data-fitness-age" not in client.get("/brief").text
        for row, expected in [(ROW, "32,1 года"), (NEW, "34,0 года")]:
            assert _refresh(profile, wire, row) == 0
            with monkeypatch.context() as context:
                context.setattr(api, "_request", lambda *_: pytest.fail("network"))
                context.setattr(api, "_read_key", lambda *_: pytest.fail("decryption"))
                context.setattr(age, "_today", lambda: date(2027, 1, 1))
                for url in ["/brief", "/brief?start_date=2025-01-01&end_date=2025-01-07"]:
                    page = client.get(url)
                    assert page.status_code == 200 and not page.context["brief_has_usable_evidence"]
                    assert "За выбранный период нет доступных данных" in page.text
                    assert age._binding(profile) not in page.text
                    block = parse_overview(page.text).one(**{"data-fitness-age": None})
                    assert "Garmin Personal" in block.text and "не биологический" in block.text
                    assert block.one("strong").text == expected
                    assert block.one("time", datetime="2026-05-27").text == "27 мая 2026"
                    assert "fitness_age" not in page.context["overview"]
        (profile / age.CACHE).write_text("{")
        assert "data-fitness-age" not in client.get("/brief").text
