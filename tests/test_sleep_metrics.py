"""Synthetic persisted regressions for independent sleep metrics and provenance."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from healthcheck.analytics.sleep_source_view import read_source_sleep_night
from healthcheck.db.models import (
    GarminRecordMetric,
    GoogleRecordMetric,
    GoogleSleepFieldState,
)
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.contracts import (
    GoogleQueryContext,
    GoogleQueryMode,
    GoogleSourceIdentity,
    GoogleSourceKind,
    GoogleStream,
)
from healthcheck.google.normalization import normalize_google_payload
from healthcheck.google.persistence import GooglePersistenceRepository
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from sleep_fixtures import sleep_database

GARMIN_SLEEP_FIXTURE = Path(__file__).parent / "fixtures" / "garmin" / "sleep.json"
GARMIN_DAILY_FIXTURE = Path(__file__).parent / "fixtures" / "garmin" / "daily_health.json"
FITBIT_SOURCE = "users/me/dataSources/raw:com.google.sleep:com.fitbit.Fitbit:synthetic"


def test_internal_gap_cannot_prove_complete_totals(projection_database):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload(
        stages_status="SUCCEEDED", stages=[
        _stage("2099-01-01T22:00:00Z", "2099-01-01T23:00:00Z", "LIGHT"),
        _stage("2099-01-02T00:00:00Z", "2099-01-02T05:00:00Z", "DEEP"),
    ]))
    session.commit()
    result = _read_metrics(session)
    assert not result["sleep_stage_rem_seconds"]["google"]["eligible"]
    assert not result["sleep_time_in_bed_seconds"]["garmin"]["eligible"]
    assert result["sleep_duration_asleep_seconds"]["google"]["eligible"]


@pytest.mark.parametrize("minutes", [-1, 600])
def test_confirmed_duration_cannot_be_negative_or_exceed_session(projection_database, minutes):
    session, paths = projection_database
    _persist_garmin(session, paths)
    payload = _google_sleep_payload()
    payload["dataPoints"][0]["sleep"]["summary"]["minutesAsleep"] = str(minutes)
    _persist_google(session, paths, payload=payload)
    session.commit()
    result = _read_metrics(session)
    assert not result["sleep_duration_asleep_seconds"]["google"]["eligible"]


@pytest.mark.parametrize("problem,reason", [
    ("complete", None), ("internal", "stage_interval_gap"),
    ("start", "stage_session_boundary_gap"), ("end", "stage_session_boundary_gap"),
    ("unknown", "stage_type_unmapped"),
])
def test_recognized_coverage_controls_missing_rem(projection_database, problem, reason):
    session, paths = projection_database
    _persist_garmin(session, paths)
    stages = [
        _stage("2099-01-01T22:00:00Z", "2099-01-02T00:00:00Z", "LIGHT"),
        _stage("2099-01-02T00:00:00Z", "2099-01-02T05:00:00Z", "DEEP"),
    ]
    if problem == "internal":
        stages[1]["startTime"] = "2099-01-02T01:00:00Z"
    elif problem == "start":
        stages[0]["startTime"] = "2099-01-01T23:00:00Z"
    elif problem == "end":
        stages[-1]["endTime"] = "2099-01-02T04:00:00Z"
    _persist_google(session, paths, payload=_google_sleep_payload(
        stages_status="SUCCEEDED", stages=stages,
    ))
    if problem == "unknown":
        from healthcheck.db.models import GoogleSleepInterval
        row = session.scalar(select(GoogleSleepInterval).where(
            GoogleSleepInterval.interval_kind == "sleep_stage", GoogleSleepInterval.ordinal == 1,
        ))
        row.stage_type = "UNMAPPED_SAVED_STAGE"
    session.commit()
    result = _read_metrics(session)
    rem = result["sleep_stage_rem_seconds"]["google"]
    assert rem["eligible"] is (reason is None)
    assert rem["reason"] == reason
    assert rem["value"] == (0 if reason is None else None)
    assert result["sleep_duration_asleep_seconds"]["google"]["eligible"]
    assert result["sleep_time_in_bed_seconds"]["google"]["eligible"]


@pytest.mark.parametrize("stage_quality,stage_reason", [("complete", None),
    ("gap", "stage_interval_gap"), ("unknown", "stage_type_unmapped")])
def test_google_duration_freezes_only_summary_and_session_dependencies(
    projection_database, stage_quality, stage_reason,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    stages = [
        _stage("2099-01-01T22:00:00Z", "2099-01-02T00:00:00Z", "LIGHT"),
        _stage("2099-01-02T00:00:00Z", "2099-01-02T05:00:00Z", "DEEP"),
    ]
    if stage_quality == "gap":
        stages[1]["startTime"] = "2099-01-02T01:00:00Z"
    elif stage_quality == "unknown":
        stages[1]["type"] = "SLEEP_STAGE_TYPE_UNSPECIFIED"
    _persist_google(session, paths, payload=_google_sleep_payload(
        stages_status="SUCCEEDED", stages=stages,
    ))
    session.commit()
    result = _read_metrics(session)
    duration = result["sleep_duration_asleep_seconds"]["google"]
    assert (duration["state"], duration["value"], duration["reason"], duration["eligible"]) == (
        "value", 24600, None, True,
    )
    dependencies = duration["evidence"]["quality_inputs"]["metrics"]
    assert {m["metric_code"]: (m["state"], m["value_number"], m["unit"], m["reason"])
            for m in dependencies} == {
        "sleep_summary_minutes_asleep": ("value", 410, "min", None),
        "sleep_summary_minutes_in_sleep_period": ("value", 420, "min", None),
    }
    intervals = duration["evidence"]["interval_snapshots"]
    assert len(intervals) == 1 and intervals[0]["interval_kind"] == "sleep_session"
    assert (intervals[0]["start_at_utc"], intervals[0]["end_at_utc"]) == (
        "2099-01-01T22:00:00Z", "2099-01-02T05:00:00Z",
    )
    assert not any(".stages[" in path for path in duration["evidence"]["field_paths"])
    rem = result["sleep_stage_rem_seconds"]["google"]
    assert rem["reason"] == stage_reason
    assert rem["eligible"] is (stage_reason is None)
    assert rem["value"] == (0 if stage_reason is None else None)
    assert result["sleep_time_in_bed_seconds"]["google"]["eligible"]


@pytest.mark.parametrize("minutes,tib,end,reason", [
    (90, 120, "2099-01-02T00:00:00Z", None),
    (120, 120, "2099-01-02T00:00:00Z", None),
    (120, 120, "2099-01-01T23:59:59.999999Z", "duration_exceeds_confirmed_session"),
    (121, 120, "2099-01-02T00:00:00Z", "duration_exceeds_confirmed_session"),
    (90, 89, "2099-01-02T00:00:00Z", "duration_exceeds_time_in_bed"),
    (0, 0, "2099-01-02T00:00:00Z", None),
])
def test_duration_exact_precision_and_compatible_bounds(
    projection_database, minutes, tib, end, reason,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    payload = _google_sleep_payload()
    sleep = payload["dataPoints"][0]["sleep"]
    sleep["interval"].update(startTime="2099-01-02T01:00:00+03:00", endTime=end)
    sleep["summary"].update(minutesAsleep=str(minutes), minutesInSleepPeriod=str(tib))
    _persist_google(session, paths, payload=payload)
    session.commit()
    duration = _read_metrics(session)["sleep_duration_asleep_seconds"]["google"]
    assert duration["eligible"] is (reason is None)
    assert duration["reason"] == reason
    assert duration["value"] == minutes * 60
    assert duration["state"] == ("value" if reason is None else "invalid")
    assert duration["evidence"]["interval_snapshots"]


@pytest.mark.parametrize("minutes,reason", [(-1, "duration_negative"),
    (600, "duration_exceeds_confirmed_session")])
def test_time_in_bed_summary_is_checked_independently(projection_database, minutes, reason):
    session, paths = projection_database
    _persist_garmin(session, paths)
    payload = _google_sleep_payload()
    payload["dataPoints"][0]["sleep"]["interval"].update(
        startTime="2099-01-02T01:00:00+03:00", endTime="2099-01-02T00:00:00Z",
    )
    payload["dataPoints"][0]["sleep"]["summary"].update(
        minutesAsleep="90", minutesInSleepPeriod=str(minutes),
    )
    _persist_google(session, paths, payload=payload)
    session.commit()
    result = _read_metrics(session)
    tib = result["sleep_time_in_bed_seconds"]["google"]
    assert not tib["eligible"] and tib["reason"] == reason and tib["state"] == "invalid"
    assert result["sleep_duration_asleep_seconds"]["google"]["value"] == 5400
    assert result["sleep_duration_asleep_seconds"]["google"]["eligible"]


@pytest.mark.parametrize("problem,reason", [("complete", "stage_session_boundary_unconfirmed"),
    ("internal", "stage_interval_gap"), ("start", "stage_session_boundary_unconfirmed"),
    ("unknown", "stage_type_unmapped")])
def test_legacy_garmin_requires_recognized_contiguous_coverage(
    projection_database, problem, reason,
):
    session, paths = projection_database
    payload = json.loads(GARMIN_SLEEP_FIXTURE.read_text(encoding="utf-8"))
    raw = payload["payload"]
    raw["startTimeGMT"] = "2099-01-01T22:00:00Z"
    raw["dailySleepDTO"]["sleepTimeSeconds"] = 7200
    raw["levels"] = [
        {"startTimeGMT": "2099-01-01T22:00:00Z",
         "endTimeGMT": "2099-01-01T23:00:00Z", "activityLevel": "light"},
        {"startTimeGMT": "2099-01-01T23:00:00Z",
         "endTimeGMT": "2099-01-02T01:00:00Z", "activityLevel": "deep"},
    ]
    if problem == "internal":
        raw["levels"][1]["startTimeGMT"] = "2099-01-02T00:00:00Z"
    elif problem == "start":
        raw["levels"][0]["startTimeGMT"] = "2099-01-01T22:30:00Z"
    elif problem == "unknown":
        raw["levels"][1]["activityLevel"] = "unknown"
    GarminPersistenceRepository(session, payload_store=ContentAddressedGarminPayloadStore(
        paths.root / "garmin-artifacts",
    )).persist_result(normalize_garmin_payload(payload), payload=json.dumps(payload).encode())
    _persist_google(session, paths, payload=_google_sleep_payload())
    session.commit()
    result = _read_metrics(session)
    for code in ("sleep_stage_rem_seconds", "sleep_time_in_bed_seconds", "sleep_end_at"):
        cell = result[code]["garmin"]
        assert cell["eligible"] is (reason is None)
        assert cell["reason"] == reason
    assert result["sleep_duration_asleep_seconds"]["garmin"]["eligible"]


def test_google_unconfirmed_session_edges_do_not_prove_missing_rem(projection_database):
    from healthcheck.db.models import GoogleSleepInterval

    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload(
        stages_status="SUCCEEDED", stages=[
        _stage("2099-01-01T22:00:00Z", "2099-01-02T05:00:00Z", "LIGHT"),
    ]))
    session.delete(session.scalar(select(GoogleSleepInterval).where(
        GoogleSleepInterval.interval_kind == "sleep_session",
    )))
    session.commit()
    result = _read_metrics(session)
    rem = result["sleep_stage_rem_seconds"]["google"]
    assert not rem["eligible"] and rem["value"] is None
    assert rem["reason"] == "stage_session_boundary_unconfirmed"
    assert not result["sleep_time_in_bed_seconds"]["google"]["eligible"]
    assert result["sleep_time_in_bed_seconds"]["google"]["reason"] == (
        "stage_session_boundary_unconfirmed"
    )
    assert result["sleep_duration_asleep_seconds"]["google"]["eligible"]


def test_invalid_tib_without_session_does_not_claim_boundary_proof(projection_database):
    from healthcheck.db.models import GoogleSleepInterval

    session, paths = projection_database
    _persist_garmin(session, paths)
    payload = _google_sleep_payload()
    payload["dataPoints"][0]["sleep"]["summary"]["minutesInSleepPeriod"] = "-1"
    _persist_google(session, paths, payload=payload)
    session.delete(session.scalar(select(GoogleSleepInterval).where(
        GoogleSleepInterval.interval_kind == "sleep_session",
    )))
    session.commit()
    cell = _read_metrics(session)["sleep_time_in_bed_seconds"]["google"]
    assert cell["reason"] == "duration_negative" and not cell["eligible"]
    assert cell["comparison_basis"] == "summary_without_boundary"


@pytest.fixture
def projection_database(tmp_path, request, tmp_path_factory):
    yield from sleep_database(tmp_path, request, tmp_path_factory)


def _persist_garmin(session, paths, fixture: Path = GARMIN_SLEEP_FIXTURE):
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    result = normalize_garmin_payload(payload)
    return GarminPersistenceRepository(
        session,
        payload_store=ContentAddressedGarminPayloadStore(paths.root / "garmin-artifacts"),
    ).persist_result(result, payload=fixture.read_bytes())


def _google_identity() -> GoogleSourceIdentity:
    return GoogleSourceIdentity(
        source_kind=GoogleSourceKind.DATA_SOURCE,
        source_instance_id=FITBIT_SOURCE,
        platform="fitbit",
        recording_method="automatic",
    )


def _google_sleep_payload(
    *,
    name: str = "fitbit-night-1",
    sleep_type: str = "STAGES",
    stages: list[dict[str, object]] | None = None,
    stages_status: str | None = None,
    summary_stages: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "main": True,
        "nap": False,
        "manuallyEdited": False,
        "externalId": name,
    }
    if stages_status is not None:
        metadata["stagesStatus"] = stages_status
    component: dict[str, object] = {
        "interval": {
            "startTime": "2099-01-01T22:00:00Z",
            "startUtcOffset": "10800s",
            "endTime": "2099-01-02T05:00:00Z",
            "endUtcOffset": "10800s",
            "civilStartTime": {"date": "2099-01-02", "time": "01:00:00", "zone": "Europe/Moscow"},
            "civilEndTime": {"date": "2099-01-02", "time": "08:00:00", "zone": "Europe/Moscow"},
        },
        "type": sleep_type,
        "stages": stages if stages is not None else [],
        "outOfBedSegments": [],
        "metadata": metadata,
        "summary": {
            "minutesInSleepPeriod": "420",
            "minutesAfterWakeUp": "0",
            "minutesToFallAsleep": "10",
            "minutesAsleep": "410",
            "minutesAwake": "10",
            "stagesSummary": summary_stages if summary_stages is not None else [],
        },
        "updateTime": "2099-01-02T08:04:00Z",
    }
    return {
        "dataPoints": [
            {
                "name": name,
                "sleep": component,
                "dataSource": {
                    "recordingMethod": "AUTOMATIC",
                    "platform": "fitbit",
                    "device": {
                        "formFactor": "WATCH",
                        "manufacturer": "Fitbit",
                        "displayName": "Fitbit Synthetic Watch",
                    },
                },
            }
        ]
    }


def _persist_google(
    session,
    paths,
    *,
    payload: dict[str, object],
    stream: GoogleStream = GoogleStream.SLEEP,
    name: str = "fitbit-night-1",
):
    if stream is not GoogleStream.SLEEP:
        component_name = {
            GoogleStream.DAILY_RESTING_HR: "dailyRestingHeartRate",
            GoogleStream.DAILY_SPO2: "dailyOxygenSaturation",
        }[stream]
        payload = {
            "dataPoints": [
                {
                    "name": name,
                    component_name: payload,
                    "dataSource": {
                        "recordingMethod": "AUTOMATIC",
                        "platform": "fitbit",
                        "device": {
                            "formFactor": "WATCH",
                            "manufacturer": "Fitbit",
                            "displayName": "Fitbit Synthetic Watch",
                        },
                    },
                }
            ]
        }
    result = normalize_google_payload(
        payload,
        stream=stream,
        query=GoogleQueryContext(query_mode=GoogleQueryMode.LIST),
        source_identity=_google_identity(),
    )
    return GooglePersistenceRepository(
        session,
        payload_store=ContentAddressedGooglePayloadStore(paths.root / "google-artifacts"),
    ).persist_result(
        result,
        payload=payload,
        received_at=datetime(2099, 1, 2, tzinfo=UTC),
    )


def _read_metrics(session):
    result = {}
    for provider in ("garmin", "google"):
        packet = read_source_sleep_night(session, provider=provider, wake_date=date(2099, 1, 2))
        for source in packet["sources"]:
            for code, cell in source["summary"]["metrics"].items():
                result.setdefault(code, {})[provider] = cell
    return result


def _stage(
    start: str,
    end: str,
    stage_type: str,
) -> dict[str, object]:
    return {
        "startTime": start,
        "startUtcOffset": "10800s",
        "endTime": end,
        "endUtcOffset": "10800s",
        "type": stage_type,
    }


def test_sources_use_common_units_and_keep_metric_eligibility_independent(
    projection_database,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload())
    session.commit()

    result = _read_metrics(session)
    duration = result["sleep_duration_asleep_seconds"]
    stages = result["sleep_stage_light_seconds"]
    waso = result["sleep_awake_waso_seconds"]
    start = result["sleep_start_at"]
    end = result["sleep_end_at"]

    assert all(cell["eligible"] for cell in duration.values())
    assert duration["garmin"]["value"] == 28800
    assert duration["google"]["value"] == 24600
    assert stages["google"]["reason"] == "typed_stage_collection_required"
    assert waso["google"]["reason"] == "typed_stage_collection_required"
    assert start["garmin"]["reason"] == "timing_precision_unavailable"
    assert end["garmin"]["reason"] == "stage_interval_gap"
    assert end["google"]["eligible"]
    assert result == _read_metrics(session)


def test_partial_garmin_stages_do_not_erase_duration_or_create_dependent_metrics(
    projection_database,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload())
    session.commit()

    stage_row = session.scalar(
        select(GarminRecordMetric).where(GarminRecordMetric.metric_code == "sleep_stages")
    )
    assert stage_row is not None
    stage_row.reason = "partial_collection"
    session.commit()

    result = _read_metrics(session)
    assert all(cell["eligible"] for cell in result["sleep_duration_asleep_seconds"].values())
    assert result["sleep_stage_deep_seconds"]["garmin"]["reason"] == "stage_collection_partial"
    assert result["sleep_time_in_bed_seconds"]["garmin"]["reason"] == "stage_collection_partial"
    assert result["sleep_end_at"]["garmin"]["reason"] == "stage_collection_partial"


def test_explicit_zero_stays_value_and_missing_stays_missing(projection_database):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload())
    session.commit()

    garmin_duration = session.scalar(
        select(GarminRecordMetric).where(
            GarminRecordMetric.metric_code == "sleep_duration_seconds"
        )
    )
    google_duration = session.scalar(
        select(GoogleRecordMetric).where(
            GoogleRecordMetric.metric_code == "sleep_summary_minutes_asleep"
        )
    )
    assert garmin_duration is not None
    assert google_duration is not None
    garmin_duration.value_number = 0
    google_duration.value_number = 0
    session.commit()

    zero_result = _read_metrics(session)
    zero = zero_result["sleep_duration_asleep_seconds"]
    assert all(cell["eligible"] for cell in zero.values())
    assert zero["garmin"]["state"] == "value"
    assert zero["google"]["state"] == "value"
    assert zero["garmin"]["is_zero"] is True
    assert zero["google"]["is_zero"] is True

    google_duration.state = "missing"
    google_duration.value_number = None
    google_duration.value_text = None
    session.commit()

    missing_result = _read_metrics(session)
    missing = missing_result["sleep_duration_asleep_seconds"]
    assert missing["garmin"]["state"] == "value"
    assert missing["google"]["state"] == "missing"
    assert missing["google"]["value"] is None
    assert missing["google"]["is_zero"] is False


def test_overlapping_typed_intervals_fail_only_stage_dependent_metrics(projection_database):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(
        session,
        paths,
        payload=_google_sleep_payload(
            stages_status="SUCCEEDED",
            stages=[
                _stage("2099-01-01T22:00:00Z", "2099-01-01T23:00:00Z", "LIGHT"),
                _stage("2099-01-01T22:30:00Z", "2099-01-01T23:30:00Z", "DEEP"),
            ],
        ),
    )
    session.commit()

    result = _read_metrics(session)
    assert all(cell["eligible"] for cell in result["sleep_duration_asleep_seconds"].values())
    assert result["sleep_time_in_bed_seconds"]["google"]["eligible"]
    light = result["sleep_stage_light_seconds"]
    assert light["google"]["reason"] == "stage_interval_overlap"


def test_summary_stage_evidence_fails_closed_and_classic_never_uses_stage_metrics(
    projection_database,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(
        session,
        paths,
        payload=_google_sleep_payload(
            summary_stages=[
                {"type": "LIGHT", "minutes": "60", "count": "1"},
                {"type": "DEEP", "minutes": "30", "count": "1"},
                {"type": "AWAKE", "minutes": "5", "count": "1"},
            ],
        ),
    )
    session.commit()

    summary_result = _read_metrics(session)
    light = summary_result["sleep_stage_light_seconds"]
    assert light["google"]["value"] == 3600
    assert light["google"]["eligible"] is False
    assert light["google"]["reason"] == "typed_stage_collection_required"
    assert light["google"]["comparison_basis"] == "summary_only"
    assert light["google"]["evidence"]["metric_row_ids"]

    waso = summary_result["sleep_awake_waso_seconds"]
    assert waso["google"]["value"] == 300
    assert waso["google"]["eligible"] is False
    assert waso["google"]["reason"] == "typed_stage_collection_required"

    sleep_type = session.scalar(
        select(GoogleRecordMetric).where(GoogleRecordMetric.metric_code == "sleep_type")
    )
    assert sleep_type is not None
    sleep_type.value_text = "CLASSIC"
    session.commit()

    classic_result = _read_metrics(session)
    duration = classic_result["sleep_duration_asleep_seconds"]
    stage = classic_result["sleep_stage_light_seconds"]
    assert all(cell["eligible"] for cell in duration.values())
    assert duration["google"]["variant"] == "CLASSIC"
    assert stage["google"]["reason"] == "classic_sleep_excludes_stage_metric"


def test_non_succeeded_google_stage_status_fails_closed_without_breaking_independent_metrics(
    projection_database,
):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(
        session,
        paths,
        payload=_google_sleep_payload(
            stages_status="PROCESSING",
            stages=[
                _stage("2099-01-01T22:00:00Z", "2099-01-01T23:00:00Z", "LIGHT"),
            ],
            summary_stages=[{"type": "LIGHT", "minutes": "60", "count": "1"}],
        ),
    )
    session.commit()

    result = _read_metrics(session)
    light = result["sleep_stage_light_seconds"]
    assert light["google"]["value"] == 3600
    assert light["google"]["eligible"] is False
    assert light["google"]["reason"] == "stages_status_not_succeeded"
    assert light["google"]["comparison_basis"] == "summary_only"
    assert all(cell["eligible"] for cell in result["sleep_duration_asleep_seconds"].values())
    assert result["sleep_time_in_bed_seconds"]["google"]["eligible"]


def test_google_partial_stage_state_is_not_treated_as_empty_or_zero(projection_database):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(session, paths, payload=_google_sleep_payload())
    session.commit()

    field_state = session.scalar(select(GoogleSleepFieldState))
    assert field_state is not None
    field_state.sleep_stages_state = "invalid"
    session.commit()

    result = _read_metrics(session)
    light = result["sleep_stage_light_seconds"]
    waso = result["sleep_awake_waso_seconds"]
    assert light["google"]["state"] == "invalid"
    assert light["google"]["reason"] == "stage_collection_invalid"
    assert waso["google"]["state"] == "invalid"
    assert waso["google"]["value"] is None


def test_sources_preserve_provenance_without_raw_payloads(projection_database):
    session, paths = projection_database
    _persist_garmin(session, paths)
    _persist_google(
        session,
        paths,
        payload=_google_sleep_payload(
            stages_status="SUCCEEDED",
            stages=[_stage("2099-01-01T22:00:00Z", "2099-01-01T23:00:00Z", "LIGHT")],
        ),
    )
    session.commit()

    result = _read_metrics(session)
    light = result["sleep_stage_light_seconds"]
    text = json.dumps(light, sort_keys=True)
    assert '"dataPoints":' not in text
    assert "raw_payload_body" not in text
    assert light["google"]["evidence"]["interval_ids"]
    assert light["google"]["evidence"]["interval_snapshots"]
    assert light["google"]["evidence"]["interval_snapshots"][0]["start_at_utc"]
    assert light["google"]["evidence"]["content_hash"]
    assert light["google"]["evidence"]["observation_key"]
    for evidence in (light["garmin"]["evidence"], light["google"]["evidence"]):
        provenance = evidence["normalization_provenance"]
        assert provenance["status"] == "complete"
        assert provenance["normalization_contract_version"]
        assert provenance["normalization_fingerprint"]
        assert provenance["raw_payload"]["content_hash"]
        assert provenance["observation"]["observation_key"]
    assert light["google"]["evidence"]["normalization_provenance"]["normalization_attempts"]
