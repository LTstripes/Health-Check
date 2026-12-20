"""Synthetic only. Exercise HTTP framing, credential handling and the actual saved readers."""

import base64
import http.client
import io
import json
import ssl
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_steps as probe
from healthcheck.garmin.observed_steps import SavedDailyStepsRepository
from test_garmin_auth import SyntheticTokenProtection
from test_garmin_completed_steps import BOUNDARY, DAY, acquire
from test_garmin_observed_steps import saved_database as saved_database


def _segment(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


KEY = "test-personal-key-667"
HEADER = _segment({"alg": "RS256"})
PAYLOAD = _segment({"exp": 4102444800})
TOKEN = f"{HEADER}.{PAYLOAD}.ZmFrZQ"
ECHO = (KEY + " " + TOKEN).encode()
AT = BOUNDARY + timedelta(days=1, seconds=-1)
START = DAY - timedelta(days=6)
DATES = [str(START + timedelta(days=n)) for n in range(7)]


def response(body, status=200, length=None):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    return (
        f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body) if length is None else length}\r\n"
        f"Location: https://example.invalid/{KEY}\r\nDate: Wed, 01 Jan 1997 00:00:00 GMT\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + body


@pytest.fixture
def wire(monkeypatch):
    calls, replies = [], []
    monkeypatch.delenv("GARMIN_PERSONAL_API_BASE_URL", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "https://example.invalid")
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", "unused")
    monkeypatch.setenv("HEALTHCHECK_OWNER_TIMEZONE", "Pacific/Honolulu")

    class Socket:
        def sendall(self, data):
            calls[-1].extend(data)

        def makefile(self, *args):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(reply)

        def close(self):
            pass

    def connect(conn):
        assert (conn.host, conn.port) == ("personal.connectapi.garmin.com", 443)
        assert conn._context.check_hostname and conn._context.verify_mode == ssl.CERT_REQUIRED
        assert conn.timeout == api.REQUEST_SECONDS
        calls.append(bytearray())
        conn.sock = Socket()

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    return calls, replies


@pytest.fixture
def hidden(monkeypatch):
    monkeypatch.setattr(api.sys, "stdin", type("Terminal", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(api.getpass, "getpass", lambda _: KEY)


@pytest.fixture
def setup_key(hidden, monkeypatch):
    monkeypatch.setattr(api, "WindowsUserScopedTokenProtection", SyntheticTokenProtection)


def assert_safe(profile, text):
    for marker in (KEY, TOKEN):
        assert marker not in text
        assert all(
            marker.encode() not in path.read_bytes()
            for path in profile.rglob("*")
            if path.is_file()
        )


def test_explicit_setup_keeps_other_session_and_only_writes_protected_data(
    tmp_path,
    setup_key,
    capsys,
    caplog,
    monkeypatch,
    wire,
):
    profile = tmp_path / "profile"
    args = ["--profile", str(profile)]
    assert probe.main(args) == 0 and not profile.exists()
    legacy = profile / "garmin/auth/garmin_tokens.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy")
    replace = Path.replace
    staged = []

    def inspect(path, target):
        staged.append(path.read_text())
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", inspect)
    assert probe.main([*args, "set-key"]) == 0
    assert api._read_key(profile) == KEY and len(staged) == 1
    assert probe.main([*args, "set-key"]) == 1
    assert legacy.read_text() == "legacy" and not wire[0]
    api._key_path(profile).write_text(SyntheticTokenProtection().protect('{"di_token":"legacy"}'))
    with pytest.raises(api.PersonalError, match="protected_key_unavailable"):
        api._read_key(profile)
    out, err = capsys.readouterr()
    assert_safe(profile, out + err + caplog.text + str(staged))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user DPAPI")
def test_windows_personal_key_round_trip(tmp_path, hidden):
    api.set_key(tmp_path)
    assert api._read_key(tmp_path) == KEY
    assert_safe(tmp_path, "")


def test_failed_protection_never_replaces_previous_key(tmp_path, setup_key, monkeypatch, capsys):
    api.set_key(tmp_path)
    path = api._key_path(tmp_path)
    old = path.read_bytes()

    def failed(self, data):
        raise RuntimeError(ECHO)

    monkeypatch.setattr(SyntheticTokenProtection, "protect", failed)
    monkeypatch.setattr(SyntheticTokenProtection, "unprotect", failed)
    assert probe.main(["--profile", str(tmp_path), "set-key", "--replace"]) == 1
    assert path.read_bytes() == old and list(path.parent.iterdir()) == [path]
    with pytest.raises(api.PersonalError, match="protected_key_unavailable") as exc:
        api._read_key(tmp_path)
    assert exc.value.__context__ is None
    assert_safe(tmp_path, str(capsys.readouterr()) + repr(exc.value))


def _save(session, store, counts):
    for count, delta in counts:
        saved = acquire(
            session,
            store,
            count,
            at=BOUNDARY + timedelta(seconds=delta),
            extra={"source": "GARMIN", "userProfileId": 43210},
        )
    SavedDailyStepsRepository(session, payload_store=store).project_day(saved.source.id, DAY)
    session.commit()
    return store.artifacts_root.parent


def _success(value=80, pk=43210):
    return [
        response(TOKEN.encode()),
        response([{"calendarDate": d, "totalSteps": value} for d in DATES]),
        response(
            {
                "data": [
                    {
                        "calendarDate": d,
                        "source": "Garmin",
                        "userProfilePk": pk,
                        "movement": {"steps": {"value": value, "goal": 10000}},
                    }
                    for d in DATES
                ]
            }
        ),
    ]


@pytest.mark.parametrize(
    "counts,observed,completed,value",
    [
        ([(100, 0), (80, 1)], "ambiguous", "value", 80),
        ([(100, 0), (None, 1)], "value", "null", None),
        ([(100, 0), (None, 0)], "value", "ambiguous", None),
        ([(100, 0), (100, 1)], "value", "value", 100),
        ([(0, 0)], "value", "value", 0),
    ],
)
def test_real_readers_and_http_across_moscow_midnight(
    saved_database,
    counts,
    observed,
    completed,
    value,
    wire,
    setup_key,
    monkeypatch,
    capsys,
    caplog,
):
    session, store = saved_database
    profile = _save(session, store, counts)
    api.set_key(profile)
    calls, replies = wire
    replies.extend(_success(value if value is not None else 100))
    times = iter([AT, AT + timedelta(seconds=2), AT + timedelta(seconds=3)])
    monkeypatch.setattr(probe, "_now", lambda: next(times))

    def files():
        return {
            p: p.read_bytes()
            for p in profile.rglob("*")
            if p.is_file() and not p.name.endswith("-shm")
        }

    before = files()
    assert probe.main(["--profile", str(profile), "compare"]) == 0
    out, err = capsys.readouterr()
    assert files() == before
    assert_safe(profile, out + err + caplog.text)
    assert "43210" not in out
    report = json.loads(out)
    assert report["window"] == [str(START), str(DAY)]
    assert report["evaluated_at"] == AT.isoformat()
    assert len(calls) == 3 and not replies
    assert calls[0].startswith(f"POST {api.TOKEN_PATH} HTTP/1.1".encode())
    assert f"Authorization: ApiKey {KEY}".encode() in calls[0]
    assert f"/stats/steps/daily/{START}/{DAY} ".encode() in calls[1]
    assert f"/v2/dailysummaries?startDate={START}&endDate={DAY} ".encode() in calls[2]
    for call in calls[1:]:
        assert call.startswith(b"GET ") and f"Authorization: Bearer {TOKEN}".encode() in call
        assert KEY.encode() not in call
    row = report["days"][str(DAY)]
    assert row["saved_observed"]["state"] == observed
    assert row["saved_completed"]["state"] == completed
    assert row["saved_completed"]["value"] == value
    for n, method in enumerate(("steps", "summaries"), 2):
        assert report["methods"][method]["received_at"] == (AT + timedelta(seconds=n)).isoformat()
        assert row[method]["vs_completed"] == (
            "preliminary_match" if value is not None else "unavailable"
        )


@pytest.mark.parametrize(
    "status,category",
    [
        (401, "token_refused"),
        (403, "token_refused"),
        (302, "redirect"),
        (307, "redirect"),
        (429, "rate_limited"),
        (503, "server_error"),
        (206, "incomplete"),
        (TimeoutError(ECHO), "timeout"),
        (OSError(ECHO), "network"),
    ],
)
def test_stop_after_first_get_no_error_echo(
    saved_database,
    status,
    category,
    wire,
    setup_key,
    capsys,
    caplog,
    monkeypatch,
):
    profile = _save(*saved_database, [(1, 0)])
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    calls, replies = wire
    replies.extend(
        [response(TOKEN.encode()), response(ECHO, status) if type(status) is int else status]
    )
    assert probe.main(["--profile", str(profile), "compare"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["methods"] == {
        "steps": {"status": category},
        "summaries": {"status": "not_requested"},
    }
    assert len(calls) == 2
    assert_safe(profile, out + err + caplog.text)


@pytest.mark.parametrize(
    "reply,category",
    [
        (response(ECHO, 401), "key_refused"),
        (response(ECHO, 308), "redirect"),
        (response(ECHO, 500), "server_error"),
        (response(ECHO), "invalid_token"),
        (response(KEY.encode()), "invalid_token"),
        (response(b"opaque-token"), "invalid_token"),
        (response(f"{HEADER}.{PAYLOAD}.{KEY}".encode()), "invalid_token"),
        (response(f"{HEADER}.e30.ZmFrZQ".encode()), "invalid_token"),
        (response(f"{HEADER}.{PAYLOAD}.".encode()), "invalid_token"),
        (response(f"{HEADER}.{_segment({'exp': 1})}.ZmFrZQ".encode()), "invalid_token"),
        (response(f"{HEADER}.{_segment({'exp': True})}.ZmFrZQ".encode()), "invalid_token"),
        (response(b"abc", length=19), "incomplete"),
        (response(ECHO, length=api.TOKEN_LIMIT + 1), "too_large"),
        (TimeoutError(ECHO), "timeout"),
    ],
)
def test_exchange_errors_sanitized(tmp_path, reply, category, wire, setup_key, capsys, caplog):
    api.set_key(tmp_path)
    calls, replies = wire
    replies.append(reply)
    with pytest.raises(api.PersonalError) as exc:
        api.exchange_key(tmp_path)
    assert exc.value.args == ("exchange", category) and len(calls) == 1
    assert exc.value.__context__ is None
    assert_safe(tmp_path, str(capsys.readouterr()) + caplog.text + repr(exc.value))


def test_compact_error_reflecting_key_stops_before_any_get(
    saved_database,
    wire,
    setup_key,
    monkeypatch,
    capsys,
    caplog,
):
    profile = _save(*saved_database, [(80, 0)])
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    calls, replies = wire
    replies.append(response(json.dumps({"error": KEY}, separators=(",", ":")).encode()))
    assert probe.main(["--profile", str(profile), "compare"]) == 1
    out, err = capsys.readouterr()
    assert len(calls) == 1 and calls[0].startswith(b"POST ")
    assert json.loads(out) == {"stage": "exchange", "error": "invalid_token"}
    assert_safe(profile, out + err + caplog.text)


def test_preflight_and_environment_override_never_send(tmp_path, wire, monkeypatch, setup_key):
    monkeypatch.setenv("GARMIN_PERSONAL_API_BASE_URL", "https://example.invalid")
    with pytest.raises(api.PersonalError, match="unexpected_host"):
        api.exchange_key(tmp_path)
    assert probe.main(["--profile", str(tmp_path), "compare"]) == 1
    assert not wire[0] and not list(tmp_path.iterdir())


def test_partial_range_preserves_zero_and_distinguishes_missing_days_and_leaves():
    days = tuple(datetime.fromisoformat(d).date() for d in DATES)
    items = [
        {"calendarDate": d, "totalSteps": v}
        for d, v in zip(DATES, [0, None, "0", False, 1.0], strict=False)
    ]
    items.extend(
        [
            items[0],
            {"calendarDate": DATES[5]},
            {"calendarDate": "2099-01-03", "totalSteps": 12},
            {"calendarDate": "20990102", "totalSteps": 99},
        ]
    )
    counts, _, incomplete = probe._rows("steps", json.dumps(items), days)
    assert incomplete and list(counts.values()) == [
        ("value", 0),
        ("null", None),
        ("invalid", None),
        ("invalid", None),
        ("invalid", None),
        ("missing", None),
        ("incomplete", None),
    ]


@pytest.mark.parametrize(
    "other,expected",
    [
        ({"source": "fitbit"}, "identity_conflict"),
        ({"userProfilePk": 43211}, "identity_conflict"),
        ({"movement": {"steps": {"value": 7}}}, "ambiguous"),
        ({}, "value"),
    ],
)
def test_summary_duplicates_check_identity_before_equality(other, expected):
    row = {
        "calendarDate": str(DAY),
        "movement": {"steps": {"value": 0}},
        "source": "garmin",
        "userProfilePk": 43210,
    }
    result, _, _ = probe._rows("summaries", json.dumps({"data": [row, row | other]}), (DAY,))
    assert result[DAY][0] == expected


def test_wrong_profile_is_not_a_match(saved_database, wire, setup_key, monkeypatch):
    profile = _save(*saved_database, [(80, 0)])
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    wire[1].extend(_success(pk=43211))
    report = probe.compare(profile)
    assert report["days"][str(DAY)]["summaries"]["vs_completed"] == "identity_conflict"


def test_unread_pre_midnight_origin_cannot_match(saved_database, wire, setup_key, monkeypatch):
    session, store = saved_database
    profile = _save(session, store, [(80, 0)])
    early = acquire(
        session,
        store,
        80,
        day=START,
        at=BOUNDARY - timedelta(days=6, microseconds=1),
        extra={"source": "FITBIT", "userProfileId": 123},
    )
    SavedDailyStepsRepository(session, payload_store=store).project_day(early.source.id, START)
    session.commit()
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    wire[1].extend(_success())
    row = probe.compare(profile)["days"][str(START)]
    assert row["saved_observed"]["value"] == 80
    assert row["saved_completed"]["value"] is None
    for method in ("steps", "summaries"):
        assert row[method]["vs_observed"] == "unverified_origin"


@pytest.mark.parametrize(
    "field,first,second,expected",
    [
        ("source", "fitbit", "apple", "foreign_source"),
        ("userProfilePk", -1, "bad", "invalid_profile"),
    ],
)
def test_invalid_origins_take_precedence_over_conflicting_counts(field, first, second, expected):
    rows = [
        {"calendarDate": str(DAY), field: origin, "movement": {"steps": {"value": value}}}
        for value, origin in enumerate((first, second))
    ]
    counts, _, partial = probe._rows("summaries", json.dumps({"data": rows}), (DAY,))
    assert counts[DAY] == (expected, None) and partial


def test_summary_shape_and_duplicate_json_keys():
    with pytest.raises(api.PersonalError, match="invalid_response"):
        probe._rows("steps", b'[{"totalSteps":0,"totalSteps":1}]', (DAY,))
    row = {"calendarDate": str(DAY), "movement": {"steps": 123}}
    counts, _, incomplete = probe._rows("summaries", json.dumps({"data": [row]}), (DAY,))
    assert incomplete and counts[DAY] == ("invalid", None)
    row.update(source="fitbit", movement={"steps": {"value": 0}})
    counts, _, incomplete = probe._rows("summaries", json.dumps({"data": [row]}), (DAY,))
    assert incomplete and counts[DAY] == ("foreign_source", None)


def test_key_never_accepted_in_argv_or_echoed(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        probe.main(["--profile", str(tmp_path), "set-key", "--key", KEY])
    assert exc.value.code == 2
    assert_safe(tmp_path, str(capsys.readouterr()))


def test_saved_source_ambiguity_stops_before_exchange(saved_database, setup_key, wire, monkeypatch):
    session, store = saved_database
    profile = _save(session, store, [(80, 0)])
    second = acquire(session, store, 100, account="second")
    api.set_key(profile)
    monkeypatch.setattr(probe, "_now", lambda: AT)
    calls, replies = wire
    with pytest.raises(api.PersonalError, match="source_selection_required"):
        probe.compare(profile)
    assert not calls
    replies.extend(_success())
    day = probe.compare(profile, second.source.id)["days"][str(DAY)]
    assert day["saved_completed"]["value"] == 100
    assert day["saved_observed"]["state"] == "projection_unavailable"
    assert day["steps"]["vs_completed"] == "different"


def test_same_window_independent_methods_partial_and_clock_rollback(
    saved_database,
    setup_key,
    wire,
    monkeypatch,
):
    profile = _save(*saved_database, [(80, 0)])
    api.set_key(profile)
    times = iter([AT, BOUNDARY - timedelta(microseconds=1), BOUNDARY])
    monkeypatch.setattr(probe, "_now", lambda: next(times))
    replies = _success()
    replies[1] = response([{"calendarDate": str(DAY), "totalSteps": 80}])
    wire[1].extend(replies)
    result = probe.compare(profile)
    row = result["days"][str(DAY)]
    assert row["steps"]["vs_observed"] == "preliminary_match"
    assert row["steps"]["vs_completed"] == "before_boundary"
    assert row["summaries"]["vs_completed"] == "preliminary_match"
    assert result["methods"]["steps"]["status"] == "partial"
    assert result["days"][str(START)]["steps"]["state"] == "incomplete"


def test_size_and_time_limits_without_content_length(wire, monkeypatch):
    calls, replies = wire
    replies.extend([b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * (api.DATA_LIMIT + 1), response(ECHO)])
    with pytest.raises(api.PersonalError, match="too_large"):
        api.fetch_steps("steps", START, DAY, TOKEN)
    clock = iter((0, api.REQUEST_SECONDS + 1))
    monkeypatch.setattr(api, "monotonic", lambda: next(clock))
    with pytest.raises(api.PersonalError, match="timeout"):
        api.fetch_steps("summaries", START, DAY, TOKEN)
    assert len(calls) == 2
