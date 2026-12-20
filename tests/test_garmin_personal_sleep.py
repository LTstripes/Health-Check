"""Synthetic Garmin sleep originals and Personal replies through the real local CLI."""

import hashlib
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_sleep as probe
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.sync import _collection_scope, _prepare_normalization_result
from test_garmin_hrv_calendar import saved as saved
from test_garmin_personal_steps import AT, DATES, DAY, KEY, START, TOKEN, response
from test_garmin_personal_steps import wire as wire
from test_sleep_need import _body
from test_sleep_production_shape import END, SOURCE, SURFACE

ACCOUNT = 912345670091
NIGHT = 812345670012


def summary(day=DAY):
    row = _body()["dailySleepDTO"]
    delta = day - DAY
    row.update(
        calendarDate=str(day), userProfilePK=ACCOUNT, id=NIGHT + delta.days,
        deepSleepSeconds=3000, lightSleepSeconds=14999, remSleepSeconds=10800,
        awakeSleepSeconds=0, unmeasurableSleepSeconds=0, napTimeSeconds=721,
        averageRespirationValue=14.321, lowestRespirationValue=9, highestRespirationValue=18,
        breathingDisruptionSeverity="synthetic-label", sleepScores={"overall": {"value": 93}},
        sleepVersion=12, private="do-not-print",
    )
    for key in list(row):
        if "Timestamp" in key:
            row[key] += delta.days * 86_400_000
    row["sleepNeed"].update(calendarDate=str(day), userProfilePk=ACCOUNT)
    row["nextSleepNeed"]["calendarDate"] = str(day + timedelta(days=1))
    return row


def persist(saved, day=DAY, *, source=SOURCE, at=AT, **changes):
    _, factory, store = saved
    body = {"dailySleepDTO": dict(summary(day), **changes)}
    normalized = normalize_garmin_payload(body, stream="sleep", source_identity=source)
    with factory() as session:
        outcome = GarminPersistenceRepository(session, payload_store=store).persist_result(
            _prepare_normalization_result(SURFACE, body, normalized, day=day),
            payload=body, source_filename="sleep.json", received_at=at,
            collection_scope=_collection_scope(
                SURFACE, day=day, window_start=day, window_end=day,
                fetch_complete=True, coverage_status="present",
            ),
        )
        source_id = outcome.source.id
        session.commit()
        return source_id


@pytest.fixture
def run(saved, wire, monkeypatch, capsys, caplog):
    root = saved[0].data_dir
    calls, replies = wire
    monkeypatch.setattr(probe, "_now", lambda: AT)
    monkeypatch.setattr(api, "_read_key", lambda _: KEY)

    def invoke(body=None, *, code=1, source_id=None):
        args = ["--profile", str(root), "compare"]
        if source_id is not None:
            args.extend(["--source-id", source_id])
        calls.clear()
        if body is not None:
            replies.extend([response(TOKEN.encode()), body if isinstance(body, bytes)
                            else response(body)])
        rc = probe.main(args)
        out, err = capsys.readouterr()
        for secret in (
            KEY, TOKEN, str(ACCOUNT), str(NIGHT), "synthetic-label", "do-not-print",
            "14.321", "14999", "28800", "721", "505", "555",
        ):
            assert secret not in out + err + caplog.text
        detail = json.loads(out)
        assert rc == code, detail
        assert len(calls) == (2 if body is not None else 0) and not replies
        return detail

    return invoke


def test_only_seven_completed_dates_one_range_no_write(saved, wire, run, monkeypatch, capsys):
    root = saved[0].data_dir
    assert probe.main(["--profile", str(root)]) == 0 and not wire[0]
    with pytest.raises(SystemExit):
        probe.main(["compare", "--key", KEY])
    assert KEY not in str(capsys.readouterr())
    week = []
    for n in range(7):
        day = START + timedelta(days=n)
        persist(saved, day)
        week.append(summary(day))
    week[-1]["sleepEndTimestampGMT"] = END.isoformat()

    def snapshot():
        return {
            path: hashlib.sha256(path.read_bytes()).digest()
            for path in root.rglob("*") if path.is_file() and not path.name.endswith("-shm")
        }

    before = snapshot()
    clock = iter([AT, AT + timedelta(seconds=15)])
    monkeypatch.setattr(probe, "_now", lambda: next(clock))
    result = run([*week[::-1], week[0]], code=0)
    assert snapshot() == before
    assert result["status"] == "compared" and result["account_binding"] == "unverified"
    assert list(result["days"]) == DATES and result["repeats"] == 1
    for night in result["days"].values():
        assert night["identity"]["comparison"] == "preliminary_match"
        assert night["fields"]["awakeSleepSeconds"]["personal"] == "zero"
        assert len(night["fields"]) == 18
        assert all(f["comparison"] == "preliminary_match" for f in night["fields"].values())
    assert wire[0][0].startswith(f"POST {api.TOKEN_PATH} ".encode())
    assert wire[0][1].startswith(
        f"GET {probe.PATH}?startDate={START}&endDate={DAY} HTTP/1.1".encode()
    )


def test_corrections_optional_fields_and_wake_dates_stay_independent(saved, run):
    persist(saved, at=AT - timedelta(hours=2), napTimeSeconds=0)
    persist(saved)
    persist(saved, at=AT - timedelta(hours=1), napTimeSeconds=43)
    row = summary()
    row["sleepNeed"]["actual"] = row["nextSleepNeed"]["actual"]
    row["nextSleepNeed"]["calendarDate"] = str(DAY)
    row["sleepScores"]["overall"] = {"qualifierKey": "GOOD"}
    row["lowestRespirationValue"] = None
    row["averageRespirationValue"] = False
    row["lightSleepSeconds"] = 0
    row["remSleepSeconds"] = -1
    del row["breathingDisruptionSeverity"]
    result = run([row])
    assert result["status"] == "incomplete"
    assert result["days"][str(START)] == {"saved": "no_records", "personal": "uncovered"}
    fields = result["days"][str(DAY)]["fields"]
    assert fields["napTimeSeconds"]["comparison"] == "preliminary_match"
    assert fields["sleepNeed.actual"]["comparison"] == "different"
    assert fields["nextSleepNeed.actual"]["personal"] == "invalid"
    assert fields["sleepScores.overall.value"]["personal"] == "missing"
    assert fields["lowestRespirationValue"]["personal"] == "null"
    assert fields["averageRespirationValue"]["personal"] == "invalid"
    assert fields["lightSleepSeconds"]["personal"] == "zero"
    assert fields["lightSleepSeconds"]["comparison"] == "different"
    assert fields["remSleepSeconds"]["personal"] == "invalid"
    assert fields["breathingDisruptionSeverity"]["comparison"] == "coverage_difference"
    assert fields["sleepTimeSeconds"]["comparison"] == "preliminary_match"


@pytest.mark.parametrize("change,state", [
    ({"sleepEndTimestampLocal": 0}, "time_conflict"),
    ({"sleepTimeSeconds": 28801}, "duration_conflict"),
    ({"sleepTimeSeconds": True}, "invalid"),
    ({"sleepTimeSeconds": None}, "null"),
    ({"id": False}, "invalid_id"),
    ({"sleepStartTimestampGMT": "broken"}, "invalid_time"),
])
def test_invalid_primary_never_compares_fields(saved, run, change, state):
    persist(saved)
    night = run([dict(summary(), **change)])["days"][str(DAY)]
    assert night["personal"] == state and "fields" not in night


def test_date_alone_never_pairs_nights(saved, run):
    persist(saved)
    row = summary()
    del row["id"]
    result = run([row])["days"][str(DAY)]
    assert result["identity"]["personal"] == "missing" and "fields" not in result
    row["id"] = NIGHT + 1
    conflict = run([row])
    assert conflict["status"] == "night_conflict"
    assert "fields" not in conflict["days"][str(DAY)]


def test_identity_guards_cover_entire_response_and_saved_source(saved, run):
    source_id = persist(saved)
    assert run([summary(), dict(summary(), napTimeSeconds=0)])["error"] == "ambiguous"
    assert run([dict(summary(START), id=NIGHT)])["error"] == "reused_night_id"
    assert run([summary(), summary(DAY + timedelta(days=1))])["error"] == "unexpected_date"
    for changes, error in (
        ({"userProfilePK": ACCOUNT + 1}, "identity_conflict"),
        ({"sleepNeed": {"userProfilePk": ACCOUNT + 1}}, "identity_conflict"),
        ({"userProfilePK": False}, "invalid_profile"),
        ({"source": "other"}, "foreign_source"),
    ):
        assert run([dict(summary(), **changes)]) == {"stage": "sleep", "error": error}
    persist(saved, source=replace(SOURCE, source_instance_id="second-synthetic-source"))
    assert run()["error"] == "source_selection_required"
    assert run(source_id="unknown")["error"] == "source_missing"
    assert run([summary()], source_id=source_id)["days"][str(DAY)]["fields"]


def test_bad_original_fails_before_exchange(saved, run):
    persist(saved)
    path, = saved[2].artifacts_root.rglob("*.json")
    content = path.read_bytes()
    path.write_bytes(content.replace(b"do-not-print", b"fake-payload"))
    assert run() == {"stage": "saved", "error": "invalid_original"}


def test_malformed_and_transport_failures_never_echo_raw_data(saved, run):
    persist(saved)
    for raw in (b'[{"id":1,"id":1}]', b"{", b'{"items":[]}'):
        assert run(response(raw))["error"] == "invalid_response"
    assert run(response(KEY.encode(), status=429))["error"] == "rate_limited"
