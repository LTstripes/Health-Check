"""Read-only activity comparison against synthetic persisted Garmin sessions and HTTP."""

import hashlib
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from healthcheck.db.models import GarminRecordMetric, RawArtifact
from healthcheck.garmin import personal_activities as probe
from healthcheck.garmin import personal_api as api
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from test_garmin_observed_steps import saved_database as saved_database
from test_garmin_observed_steps import source
from test_garmin_personal_steps import KEY, TOKEN, response
from test_garmin_personal_steps import wire as wire

NOW = datetime(2099, 1, 7, 21, 0, tzinfo=UTC)
ID = 987654321099
OWNER = 89765431999


def activity(number=ID, **changes):
    return {
        "activityId": number,
        "ownerId": OWNER,
        "activityType": {"typeKey": "running"},
        "startTimeLocal": "2099-01-01 00:00:00",
        "startTimeGMT": "2098-12-31 20:00:00",
        "duration": 600.001,
        "elapsedDuration": 640,
        "movingDuration": 520,
        "distance": 1100.25,
        "averageSpeed": 2.41,
        "avgPower": 127,
        "averageHR": 125.5,
        "maxHR": 161,
        "aerobicTrainingEffect": 2.8,
        "anaerobicTrainingEffect": 0,
        "activityTrainingLoad": 43.7,
        "calories": 140.75,
        "bmrCalories": 21,
        "hrTimeInZone_1": 0,
        "hrTimeInZone_2": 546.001,
        **changes,
    }


def save(database, *rows, account="synthetic-account", raw=None):
    session, store = database
    result = normalize_garmin_payload(
        {"activities": list(rows)}, stream="activity", source_identity=source(account)
    )
    outcome = GarminPersistenceRepository(session, payload_store=store).persist_result(
        result,
        payload=json.dumps(rows).encode() if raw is None else raw,
        source_filename="activities.json",
        received_at=NOW,
    )
    session.commit()
    return outcome


@pytest.fixture
def run(saved_database, wire, monkeypatch, capsys, caplog):
    profile = saved_database[1].artifacts_root.parent
    calls, replies = wire
    monkeypatch.setattr(probe, "_now", lambda: NOW)
    monkeypatch.setattr(api, "_read_key", lambda _: KEY)

    def invoke(*pages, code=0, source_id=None):
        args = ["--profile", str(profile), "compare"]
        if source_id is not None:
            args.extend(["--source-id", source_id])
        calls.clear()
        if pages:
            replies.append(response(TOKEN.encode()))
            replies.extend(p if isinstance(p, bytes) else response(p) for p in pages)
        actual = probe.main(args)
        out, err = capsys.readouterr()
        for marker in (
            KEY, TOKEN, str(ID), str(OWNER), "private-garmin-text", "546.001",
            "2098-12-31", "51.0123", "73.015", "123456780", "85321690",
        ):
            assert marker not in out + err + caplog.text
        report = json.loads(out)
        assert actual == code, report
        assert not replies and len(calls) == len(pages) + bool(pages)
        return report

    return invoke


def test_explicit_read_only_two_pages_local_bounds_and_no_raw_output(
    saved_database, wire, run, monkeypatch, tmp_path, capsys
):
    missing = tmp_path / "no-profile"
    assert probe.main(["--profile", str(missing)]) == 0
    assert not missing.exists() and not wire[0]
    with pytest.raises(SystemExit):
        probe.main(["compare", "--key", KEY])
    assert KEY not in str(capsys.readouterr())
    last = activity(ID + 1, startTimeLocal="2099-01-07 23:59:59", activityType={"typeKey": "yoga"})
    first = activity(activityName="private-garmin-text")
    old = activity(ID + 2, startTimeLocal="2098-12-31 23:59:59", ownerId=42)
    today = activity(ID + 3, startTimeLocal="2099-01-08 00:00:00", ownerId=42)
    save(saved_database, last, today, first, old)
    root = saved_database[1].artifacts_root.parent

    def snapshot():
        return {
            p: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*")
            if p.is_file() and not p.name.endswith("-shm")
        }

    before = snapshot()
    monkeypatch.setattr(probe, "PAGE_SIZE", 2)
    clock = iter([NOW])
    monkeypatch.setattr(probe, "_now", lambda: next(clock))
    report = run([first, last], [])
    assert report["window"] == ["2099-01-01", "2099-01-07"]
    assert report["status"] == "preliminary_match" and report["account_binding"] == "unverified"
    assert report["saved_only"] == report["personal_only"] == 0
    assert len(report["comparisons"]) == 2
    for row in report["comparisons"]:
        assert row["anaerobicTrainingEffect"]["saved"] == "zero"
        assert row["calories"]["comparison"] == "preliminary_match"
        assert row["hrTimeInZone_1"] == {
            "saved": "zero", "personal": "zero", "comparison": "preliminary_match",
        }
        assert row["hrTimeInZone_5"] == {
            "saved": "missing", "personal": "missing", "comparison": "unavailable",
        }
    calls, _ = wire
    assert calls[0].startswith(f"POST {api.TOKEN_PATH} ".encode())
    for page, offset in zip(calls[1:], (0, 2), strict=True):
        assert page.startswith(
            b"GET /activitylist-service/activities/search/activities?"
            b"startDate=2099-01-01&endDate=2099-01-07" + f"&start={offset}&limit=2 ".encode()
        )
    assert before == snapshot()


def test_saved_repeated_original_one_current_projection(saved_database, run):
    saved = save(saved_database, activity(), activity())
    assert len(saved.records) == 1
    report = run([activity()])
    assert report["status"] == "preliminary_match" and len(report["comparisons"]) == 1
    assert report["saved_repeats"] == 1 and report["repeats"] == 0


@pytest.mark.parametrize(
    ("changed", "error"),
    [
        ({"ownerId": OWNER + 1}, "identity_conflict"),
        ({"source": "Fitbit"}, "foreign_source"),
        ({"activityId": str(ID)}, "invalid_original"),
        ({"hrTimeInZone_1": False}, "invalid_original"),
        ({"duration": 600.002}, "invalid_original"),
    ],
)
def test_saved_original_distinct_versions_stop_before_exchange(saved_database, run, changed, error):
    raw = json.dumps([activity(), activity(**changed)]).encode()
    save(saved_database, activity(), raw=raw)
    assert run(code=1)["error"] == error


def test_one_source_current_only_repeat_and_edit_on_next_read(saved_database, run):
    chosen = save(saved_database, activity(), activity(ID + 2, ownerId=9999))
    session, _ = saved_database
    retired = next(row for row in chosen.records if row.external_record_id != str(ID))
    retired.projection_status = "retired"
    retired.retired_at = NOW
    retired.retire_reason = "superseded"
    session.commit()
    save(saved_database, activity(ownerId=9999), account="other-account")
    assert run(code=1)["error"] == "source_selection_required"
    assert run(code=1, source_id="unknown")["error"] == "source_missing"
    report = run([activity(), activity()], source_id=chosen.source.id)
    assert report["repeats"] == 1 and len(report["comparisons"]) == 1
    edited = activity(
        startTimeLocal="2099-01-02 00:00:00",
        activityType={"typeKey": "walking"},
        duration=600.00100001,
        calories=140.750000001,
        distance=1100.3,
        averageSpeed=2.42,
        avgPower=126,
        averageHR=126,
        maxHR=165,
        aerobicTrainingEffect=3,
        anaerobicTrainingEffect=1,
        activityTrainingLoad=44,
    )
    second = run([edited], source_id=chosen.source.id)
    assert second["status"] == "different" and len(second["comparisons"]) == 1
    row = second["comparisons"][0]
    for key in (*probe.METRICS, "activityType.typeKey", "startTimeLocal"):
        assert row[key]["comparison"] == "different"
    assert run([activity()], source_id=chosen.source.id) == {**report, "repeats": 0}


def test_missing_null_invalid_zero_quality_and_zone_availability(saved_database, run):
    save(saved_database, activity())
    row = activity(
        averageHR=175,
        maxHR=140,
        distance=False,
        averageSpeed=-1,
        avgPower=True,
        anaerobicTrainingEffect=None,
        aerobicTrainingEffect=6,
        activityTrainingLoad=-1,
        hrTimeInZone_1=44.7,
        hrTimeInZone_2=None,
        hrTimeInZone_3=-1,
        hrTimeInZone_4="0",
        bmrCalories=140.75,
        durationSeconds=600.001,
        elapsedDuration=600.001,
        movingDuration=600.001,
        ownerId=None,
    )
    del row["duration"], row["calories"]
    report = run([row])
    assert report["status"] == "different"
    assert report["field_counts"]["coverage_difference"] == len(probe.METRICS) + 1
    result = report["comparisons"][0]
    for name in ("averageHR", "maxHR", "distance", "aerobicTrainingEffect", "activityTrainingLoad"):
        assert result[name]["personal"] == "invalid"
    assert result["anaerobicTrainingEffect"]["personal"] == "null"
    assert result["anaerobicTrainingEffect"]["saved"] == "zero"
    for name in ("duration", "calories"):
        assert result[name]["personal"] == "missing"
        assert result[name]["comparison"] == "coverage_difference"
    assert [result[k]["personal"] for k in probe.ZONES] == [
        "value",
        "null",
        "invalid",
        "invalid",
        "missing",
    ]
    assert result["hrTimeInZone_1"]["comparison"] == "different"
    assert result["hrTimeInZone_2"]["comparison"] == "coverage_difference"
    assert result["hrTimeInZone_3"]["comparison"] == "unavailable"
    row = run([activity(duration=0)])["comparisons"][0]
    assert row["duration"]["personal"] == row["distance"]["personal"] == "invalid"


def test_session_fields_change_independently_and_restore_without_writes(saved_database, run):
    original = activity(
        activityType={"typeKey": "cycling"}, averageBikingCadenceInRevPerMinute=73.015,
        vO2MaxValue=51.0123, trainingEffectLabel="private-garmin-text",
        deviceId=123456780, timeZoneId=85321690,
        hrTimeInZone_3=50, hrTimeInZone_4=1, hrTimeInZone_5=0,
    )
    save(saved_database, original)
    expected = run([original])
    assert expected["status"] == "preliminary_match"
    for key, changed in {
        "bmrCalories": 22, "vO2MaxValue": 51.011, "trainingEffectLabel": "OTHER",
        "deviceId": 123456781, "timeZoneId": 85321691, "startTimeGMT": "2098-12-31 20:00:01",
        "averageSpeed": 0, "avgPower": 0, "averageBikingCadenceInRevPerMinute": 0,
        **dict.fromkeys(probe.ZONES, 11.01),
    }.items():
        edited = run([{**original, key: changed}])
        assert edited["status"] == "different", key
        assert edited["field_counts"]["different"] == 1
        assert edited["comparisons"][0][key]["comparison"] == "different"
        absent = run([{k: v for k, v in original.items() if k != key}])
        assert absent["status"] == "coverage_difference", key
        assert absent["comparisons"][0][key]["personal"] == "missing"
    assert run([{**original, "startTimeGMT": "2098-12-31T20:00:00Z"}]) == expected
    assert run([original]) == expected


def test_no_daily_vo2_or_running_cadence_fallback_and_no_invalid_matches(saved_database, run):
    original = activity(averageRunningCadenceInStepsPerMinute=82, bmrCalories=0, avgPower=-1)
    save(saved_database, original)
    report = run([{**original, "deviceId": True, "timeZoneId": "1", "vO2MaxValue": 0,
                   "startTimeGMT": "2098-12-31", "trainingEffectLabel": " ", "bmrCalories": None,
                   "averageBikingCadenceInRevPerMinute": 82}])
    assert report["status"] == "coverage_difference"
    fields = report["comparisons"][0]
    for key in ("deviceId", "timeZoneId", "vO2MaxValue", "trainingEffectLabel"):
        assert fields[key] == {"saved": "missing", "personal": "invalid",
                               "comparison": "unavailable"}
    assert fields["bmrCalories"] == {"saved": "zero", "personal": "null",
                                     "comparison": "coverage_difference"}
    assert fields["startTimeGMT"]["personal"] == "invalid"
    assert fields["avgPower"] == {"saved": "invalid", "personal": "invalid",
                                  "comparison": "unavailable"}
    assert fields["averageBikingCadenceInRevPerMinute"] == {
        "saved": "missing", "personal": "value", "comparison": "coverage_difference",
    }


def test_only_complete_search_can_report_unpaired(saved_database, run):
    save(saved_database, activity())
    assert run([])["saved_only"] == 1
    other = run([activity(ID + 1)])
    assert other["status"] == "different"
    assert other["saved_only"] == other["personal_only"] == 1
    ambiguous = run([activity(), activity(calories=124)], code=1)
    assert ambiguous["status"] == "ambiguous" and not ambiguous["comparisons"]
    assert ambiguous["ambiguous"] == 1


@pytest.mark.parametrize(
    ("page", "error"),
    [
        ([activity(ownerId=1)], "identity_conflict"),
        ([activity(), activity(ownerId=2)], "identity_conflict"),
        ([activity(), activity(source="Fitbit")], "foreign_source"),
        ([activity(ownerId=False)], "identity_conflict"),
        ([activity(True)], "invalid_activity_id"),
        ([activity(str(ID))], "invalid_activity_id"),
        ([activity(0)], "invalid_activity_id"),
        ([activity(2**63)], "invalid_activity_id"),
        ([activity(startTimeLocal="2098-12-31 23:59:59")], "outside_window"),
        ([activity(startTimeLocal="2099-01-08 00:00:00")], "outside_window"),
        ([activity(startTimeLocal="2099-01-02T00:00:00Z")], "invalid_local_start"),
        ([activity(startTimeLocal="2099-01-02 24:00:00")], "invalid_local_start"),
        ({"activities": []}, "invalid_response"),
        (response(b'[{"activityId":1,"activityId":1}]'), "invalid_response"),
        (response(b"[NaN]"), "invalid_response"),
        (response(b"{"), "invalid_response"),
    ],
)
def test_reject_foreign_or_invalid_page(saved_database, run, page, error):
    save(saved_database, activity())
    report = run(page, code=1)
    assert report["error"] == error
    if error in {"foreign_source", "identity_conflict"}:
        assert report["status"] == "identity_conflict" and report["account_binding"] == "conflict"
    assert "saved_only" not in report and "comparisons" not in report


@pytest.mark.parametrize(
    ("second", "error"),
    [
        ([activity()], "page_overlap"),
        ([activity(distance=99)], "page_overlap"),
        ([activity(ownerId=42)], "identity_conflict"),
        ([activity(ID + 2), activity(ID + 3)], "page_limit"),
        ([activity(1), activity(2), activity(3)], "oversized_page"),
        (response(KEY.encode(), 401), "token_refused"),
        (response(TOKEN.encode(), 429), "rate_limited"),
        (response(b"private-garmin-text", 502), "server_error"),
    ],
)
def test_incomplete_pages_suppress_absence_and_stop(
    saved_database, run, monkeypatch, second, error
):
    save(saved_database, activity())
    monkeypatch.setattr(probe, "PAGE_SIZE", 2)
    monkeypatch.setattr(probe, "MAX_PAGES", 2)
    report = run([activity(), activity(ID + 1)], second, code=1)
    assert report["status"] == (
        "identity_conflict" if error == "identity_conflict" else "incomplete"
    )
    assert report["error"] == error and report["list_requests"] == 2
    assert "saved_only" not in report and "personal_only" not in report


@pytest.mark.parametrize(
    "failure",
    ["absent", "corrupt", "bound", "invalid", "duplicate", "clock", "calories", "wrong_source"],
)
def test_saved_evidence_failure_never_exchanges_key(saved_database, run, monkeypatch, failure):
    session, store = saved_database
    saved = save(saved_database, activity(), activity(ID + 1))
    if failure in {"absent", "corrupt"}:
        artifact = session.get(RawArtifact, saved.raw_payload.raw_artifact_id)
        path = store.artifacts_root / artifact.relative_storage_path
        if failure == "absent":
            path.unlink()
        else:
            path.write_bytes(path.read_bytes().replace(b"140.75", b"141.75"))
    elif failure == "bound":
        monkeypatch.setattr(probe, "MAX_SAVED", 1)
    elif failure == "invalid":
        saved.records[0].record_status = "invalid"
    elif failure == "duplicate":
        saved.records[1].external_record_id = saved.records[0].external_record_id
    elif failure == "clock":
        saved.records[0].source_local_date = NOW.date()
    elif failure == "calories":
        session.scalar(
            select(GarminRecordMetric).where(
                GarminRecordMetric.metric_code == "session_total_calories"
            )
        ).value_number = 0
    else:
        other = save(saved_database, activity(), account="second-account")
        saved.records[0].raw_payload_id = other.raw_payload.id
    session.commit()
    assert run(code=1, source_id=saved.source.id)["stage"] == "saved"


def test_undated_current_row_neither_establishes_absence_nor_hides_other_pairs(
    saved_database,
    run,
):
    saved = save(saved_database, activity(), activity(ID + 1))
    session, _ = saved_database
    undated = next(row for row in saved.records if row.external_record_id == str(ID + 1))
    undated.source_local_date = None
    session.commit()
    report = run([activity(), activity(ID + 2)])
    assert report["undated_saved"] == 1 and report["personal_only"] is None
    assert len(report["comparisons"]) == 1
    assert run([activity(ID + 1)], code=1)["status"] == "ambiguous"
    undated.external_record_id = str(ID)
    session.commit()
    assert run(code=1)["error"] == "duplicate_activity_id"


def test_saved_aliases_require_reviewed_paths_and_units(saved_database, run):
    session, _ = saved_database
    row = activity(trainingLoad=43.7, trainingEffect=2.8, calories=None)
    del row["activityTrainingLoad"], row["aerobicTrainingEffect"]
    save(saved_database, row)
    session.scalar(
        select(GarminRecordMetric).where(GarminRecordMetric.metric_code == "duration_seconds")
    ).field_path = "payload.activities.elapsedDuration"
    session.scalar(
        select(GarminRecordMetric).where(GarminRecordMetric.metric_code == "distance_meters")
    ).unit = "kilometers"
    session.commit()
    fields = run([activity(calories=0)])["comparisons"][0]
    assert fields["duration"]["saved"] == fields["distance"]["saved"] == "invalid"
    assert fields["activityTrainingLoad"]["comparison"] == "preliminary_match"
    assert fields["aerobicTrainingEffect"]["comparison"] == "preliminary_match"
    for key in ("native.activityTrainingLoad", "native.aerobicTrainingEffect"):
        assert fields[key] == {"saved": "missing", "personal": "value",
                               "comparison": "coverage_difference"}
    assert fields["calories"] == {
        "saved": "null",
        "personal": "zero",
        "comparison": "coverage_difference",
    }


@pytest.mark.parametrize("state", ["missing", "null", "invalid"])
def test_unavailable_total_on_both_sides_is_not_a_match(saved_database, run, state):
    row = activity(calories=None if state == "null" else False)
    if state == "missing":
        del row["calories"]
    save(saved_database, {**row, "activityType": "running"})
    report = run([row])
    # In addition to the usual absent optional fields, the total is unavailable.
    assert report["field_counts"]["unavailable"] == 9
    assert report["comparisons"][0]["calories"] == {
        "saved": state,
        "personal": state,
        "comparison": "unavailable",
    }


def test_both_lists_empty_is_not_a_match(saved_database, run):
    save(saved_database, activity(startTimeLocal="2098-12-31 23:59:59"))
    assert run([])["status"] == "empty"


def test_no_source_then_unplaced_original_and_size_reject_before_exchange(
    saved_database,
    run,
    monkeypatch,
):
    assert run(code=1)["error"] == "source_missing"
    save(saved_database, activity(), raw=json.dumps([activity(ID + 1)]).encode())
    assert run(code=1)["error"] == "invalid_original"
    monkeypatch.setattr(probe, "MAX_SAVED_BYTES", 10)
    assert run(code=1)["error"] == "read_limit"


def test_unverified_owner_and_local_conflicting_owners(saved_database, run):
    save(saved_database, activity(ownerId=None))
    report = run([activity(ownerId=None)])
    assert report["account_binding"] == "unverified"
    assert report["status"] == "preliminary_match"
    save(saved_database, activity(ID + 1), activity(ID + 2, ownerId=3456))
    assert run(code=1)["error"] == "identity_conflict"
