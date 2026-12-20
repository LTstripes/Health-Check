"""Synthetic Google sleep pages only. No provider calls or real profiles."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from healthcheck.db.engine import create_sqlite_engine, session_scope
from healthcheck.db.models import GoogleSourceRecord, RawArtifact
from healthcheck.google.contracts import (
    FAMILY_GOOGLE_WEARABLES,
    GoogleQueryContext,
    GoogleQueryMode,
    GoogleSourceIdentity,
    GoogleSourceKind,
    GoogleStream,
)
from healthcheck.google.normalization import normalize_google_payload
from healthcheck.google.persistence import GooglePersistenceRepository
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.web.sleep_awakenings import _markers
from test_garmin_query_dashboard import _ui
from test_sleep_metrics import _google_sleep_payload, _stage
from test_sleep_night_card_ui import GARMIN, GOOGLE, POINT, _render
from test_sleep_owner_ui import client_for

START, END = "2099-01-01T22:00:00Z", "2099-01-02T05:00:00Z"
DAY = "2099-01-02"
FIRST = _stage("2099-01-01T23:00:00Z", "2099-01-01T23:00:30Z", "AWAKE")
LAST = _stage("2099-01-02T04:00:00Z", "2099-01-02T04:01:00Z", "AWAKE")


def _point(name="selected"):
    stages = [
        _stage(START, "2099-01-02T00:00:00Z", "LIGHT"),
        _stage("2099-01-02T00:00:00Z", "2099-01-02T01:00:00Z", "DEEP"),
        _stage("2099-01-02T01:00:00Z", "2099-01-02T02:00:00Z", "REM"),
        _stage("2099-01-02T02:00:00Z", END, "LIGHT"),
    ]
    item = _google_sleep_payload(name=name, stages_status="SUCCEEDED", stages=stages)
    sleep = item["dataPoints"][0]["sleep"]
    sleep["metadata"] = {"mainSleep": True, "stagesStatus": "SUCCEEDED"}
    sleep["shortAwakenings"] = [LAST, stages[0], stages[2], FIRST, FIRST]
    return {"dataPointName": name, "sleep": sleep}


def _save(session, paths, points, mode=GoogleQueryMode.RECONCILE):
    body = {"dataPoints": points}
    result = normalize_google_payload(
        body, stream=GoogleStream.SLEEP,
        source_identity=GoogleSourceIdentity(
            source_kind=GoogleSourceKind.FAMILY_AGGREGATE,
            source_instance_id=FAMILY_GOOGLE_WEARABLES,
        ),
        query=GoogleQueryContext(query_mode=mode, data_source_family=FAMILY_GOOGLE_WEARABLES),
    )
    return GooglePersistenceRepository(
        session, payload_store=ContentAddressedGooglePayloadStore(paths.root / "artifacts")
    ).persist_result(result, payload=body, received_at=datetime(2099, 1, 3, tzinfo=UTC))


def test_exact_session_marker_lane_does_not_change_sleep(tmp_path):
    app, _, paths = _ui(tmp_path)
    engine = create_sqlite_engine(paths)
    try:
        with session_scope(engine) as session:
            # A second session on the same wake date. Neither index nor date identifies it.
            other = _point("different")
            other["sleep"]["interval"] = {
                "startTime": "2099-01-02T10:00:00Z", "startUtcOffset": "10800s",
                "endTime": "2099-01-02T17:00:00Z", "endUtcOffset": "10800s",
            }
            other["sleep"]["stages"] = [
                _stage("2099-01-02T10:00:00Z", "2099-01-02T17:00:00Z", "LIGHT")
            ]
            other["sleep"]["shortAwakenings"] = [
                _stage("2099-01-02T12:00:00Z", "2099-01-02T12:00:30Z", "AWAKE")
            ]
            outcome = _save(session, paths, [other, _point()])
            record = next(r for r in outcome.records if r.external_record_id == "selected")
            record.record_index = 0
            rid = record.id
            original = session.get(RawArtifact, outcome.raw_payload.raw_artifact_id)
            artifact = paths.root / "artifacts" / original.relative_storage_path
            url = f"/api/sleep/night?provider=google&wake_date={DAY}&source_id={outcome.source.id}"
        with client_for(app) as client:
            before = client.get(url).json()
            selected_url = url + "&awakenings_for=" + rid
            after = client.get(selected_url).json()
            assert client.get(url + "&awakenings_for=missing").json() == before
            cards = after["sources"][0]["sessions"]
            assert len(cards) == 2
            selected = next(item for item in cards if item["record_id"] == rid)
            assert len(selected["short_awakenings"]) == 2
            assert selected["short_awakenings"][0]["start"] == "2099-01-01T23:00:00+00:00"
            page = client.get("/sleep?view=google&wake_date=" + DAY)
            assert page.status_code == 200
            assert page.text.count("data-short-awakenings") == 2
            google, garmin = _render(tmp_path, [
                {"series": series, "point": POINT, "session": selected}
                for series in (GOOGLE, GARMIN)
            ])
            assert google["session"].count('class="night-hypno-wake"') == 2
            assert google["session"].count('class="night-hypno-line"') == 4
            assert "Короткие пробуждения · <strong>2</strong>" in google["session"]
            assert "Короткое пробуждение · 02:00:00–02:00:30" in google["session"]
            assert "night-hypno-wake" not in garmin["session"]
            selected.pop("short_awakenings")
            assert after == before
            original_bytes = artifact.read_bytes()
            artifact.write_bytes(original_bytes.replace(b"AWAKE", b"LIGHT"))
            assert client.get(selected_url).json() == before
            artifact.write_bytes(original_bytes)
            with session_scope(engine) as session:
                session.scalar(select(GoogleSourceRecord).where(
                    GoogleSourceRecord.id == rid
                )).query_mode = "list"
            assert "short_awakenings" not in client.get(selected_url).text
    finally:
        engine.dispose()


@pytest.mark.parametrize("events", [
    None, [], [dict(FIRST, type="LIGHT"), dict(LAST, type="REM")],
    [FIRST, dict(LAST, startTime=END)], [dict(FIRST, startTime="2099-01-01T21:59:59Z")],
    [dict(LAST, endTime="2099-01-02T05:00:01Z")],
])
def test_unknown_or_invalid_events_do_not_imply_zero_or_partial_count(events):
    point = _point()
    point["sleep"]["shortAwakenings"] = events
    assert not _markers([point], "selected", _metrics())


def _metrics():
    return {"sleep_start_at": {"value": START}, "sleep_end_at": {"value": END}}


def test_both_bounds_and_identity_must_match_uniquely():
    point = _point()
    assert not _markers([point], "wrong", _metrics())
    assert not _markers([point, _point("same-bounds")], "selected", _metrics())
    for field in ("startTime", "endTime"):
        revised = deepcopy(point)
        revised["sleep"]["interval"][field] = "2099-01-02T00:00:00Z"
        assert not _markers([revised], "selected", _metrics())
        assert not _markers([revised, point], "selected", _metrics())


def test_short_awake_is_counted_once_even_when_overlapping_a_saved_awake_stage():
    point = _point()
    point["sleep"]["stages"] = [FIRST]
    point["sleep"]["shortAwakenings"] = [FIRST, FIRST]
    assert len(_markers([point], "selected", _metrics())) == 1
    del point["sleep"]["shortAwakenings"]
    assert not _markers([point], "selected", _metrics())
