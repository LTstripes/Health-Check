"""Synthetic Personal replies only. No Garmin account or private profile."""

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from healthcheck.config import Settings
from healthcheck.db.engine import migrate_database
from healthcheck.external_runtime_lock import ExternalRuntimeOperationLock
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_fitness_age as age
from healthcheck.profile_backup import create_backup, restore_profile, verify_backup
from healthcheck.runtime import prepare_runtime, resolve_runtime_paths
from healthcheck.web.ui_app import create_ui_app
from overview_html import parse_overview
from test_garmin_personal_steps import ECHO, KEY, TOKEN, assert_safe, response
from test_garmin_personal_steps import hidden as hidden
from test_garmin_personal_steps import setup_key as setup_key
from test_garmin_personal_steps import wire as wire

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
