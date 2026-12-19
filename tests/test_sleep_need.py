"""Synthetic persisted Garmin nights and their optional per-session recommendation."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from healthcheck.db.models import GarminSourceRecord, RawArtifact
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.garmin.sync import _collection_scope, _prepare_normalization_result
from healthcheck.web.sleep_need import MAX_SLEEP_BYTES
from healthcheck.web.ui_app import create_ui_app
from test_garmin_hrv_calendar import RECEIPT
from test_garmin_hrv_calendar import saved as saved
from test_sleep_owner_ui import client_for
from test_sleep_production_shape import DAY, SOURCE, SURFACE, production_sleep

NEXT = DAY + timedelta(days=1)


def _body(minutes=505):
    body = production_sleep()
    body["dailySleepDTO"].update(
        sleepNeed={"calendarDate": DAY.isoformat(), "actual": minutes, "baseline": 450,
                   "displayedForTheDay": False},
        nextSleepNeed={"calendarDate": NEXT.isoformat(), "actual": 555},
    )
    return body


def _persist(saved, body, *, source=SOURCE, at=RECEIPT, encoded=None, complete=True):
    _, factory, store = saved
    result = normalize_garmin_payload(body, stream="sleep", source_identity=source)
    with factory() as session:
        outcome = GarminPersistenceRepository(session, payload_store=store).persist_result(
            _prepare_normalization_result(SURFACE, body, result, day=DAY),
            payload=body if encoded is None else encoded, source_filename="sleep.json",
            received_at=at, collection_scope=_collection_scope(
                SURFACE, day=DAY, window_start=DAY, window_end=DAY, fetch_complete=complete,
                coverage_status="present",
            ),
        )
        ids = outcome.source.id, outcome.records[0].id, outcome.raw_payload.id
        session.commit()
        return ids


@pytest.fixture
def client(saved):
    app, _ = create_ui_app(saved[0])
    with client_for(app) as client:
        yield client
    app.state.engine.dispose()


def _night(client, source_id, record_id=None):
    params = {"provider": "garmin", "wake_date": DAY.isoformat(), "source_id": source_id}
    if record_id is not None:
        params["sleep_need_for"] = record_id
    response = client.get("/api/sleep/night", params=params)
    assert response.status_code == 200
    return response.json()["sources"][0]["sessions"]


def test_one_selected_night_only_and_ssr(saved, client):
    source, record, _ = _persist(saved, _body())
    other, other_record, _ = _persist(
        saved, _body(415), source=replace(SOURCE, source_instance_id="other-synthetic"),
    )
    with patch.object(ContentAddressedGarminPayloadStore, "read", wraps=saved[2].read) as read:
        timeline = client.get(f"/sleep?wake_date={DAY}&days=30")
        assert timeline.status_code == 200 and "sleep_need_minutes" not in timeline.text
        default = _night(client, source)
        assert "sleep_need_minutes" not in default[0]
        assert _night(client, source, other_record) == default
        read.assert_not_called()
        selected, = _night(client, source, record)
        read.assert_called_once()
        assert 0 < read.call_args.kwargs["max_bytes"] <= MAX_SLEEP_BYTES
    assert selected.pop("sleep_need_minutes") == 505 and selected == default[0]
    assert _night(client, other, other_record)[0]["sleep_need_minutes"] == 415
    page = client.get(f"/sleep?view=garmin&wake_date={DAY}&garmin_source_id={source}")
    assert page.status_code == 200
    assert "8 ч 00 мин" in page.text and "Рекомендация Garmin" in page.text
    assert '8 ч 25 мин</strong> · <time datetime="2099-01-02">2 января 2099' in page.text


def test_current_original_even_when_only_need_changed(saved, client):
    source, record, old_raw = _persist(saved, _body(420))
    _persist(saved, _body(490), at=RECEIPT + timedelta(hours=1))
    _persist(saved, _body(500), at=RECEIPT - timedelta(hours=1))
    assert _night(client, source, record)[0]["sleep_need_minutes"] == 490
    with saved[1]() as session:
        session.get(GarminSourceRecord, record).raw_payload_id = old_raw
        session.commit()
    assert _night(client, source, record) == _night(client, source)


def test_no_original_lookup_for_ambiguous_night(saved, client):
    source, record, _ = _persist(saved, _body())
    _persist(saved, dict(_body(465), recordId="another"), complete=False)
    with patch.object(ContentAddressedGarminPayloadStore, "read") as read:
        sessions = _night(client, source, record)
        assert len(sessions) == 2 and sessions == _night(client, source)
        read.assert_not_called()


@pytest.mark.parametrize("value", [None, 0, -1, False, True, 510.0, "510", [], {}, 2**31])
def test_strict_minutes_never_fall_back_to_baseline_or_next(saved, client, value):
    source, record, _ = _persist(saved, _body(value))
    assert _night(client, source, record) == _night(client, source)


@pytest.mark.parametrize("damage", [
    "missing", "missing_actual", "need_day", "missing_day", "summary_day", "conflict",
    "duration", "duplicate", "malformed", "shape",
])
def test_original_evidence_failure_leaves_actual_sleep(saved, client, damage):
    body = _body()
    text = json.dumps(body)
    altered = {
        "missing": text.replace('"sleepNeed"', '"unknown"'),
        "missing_actual": text.replace('"actual": 505', '"unknown": 505'),
        "need_day": text.replace('"2099-01-02", "actual"', '"2099-01-03", "actual"'),
        "missing_day": text.replace('"calendarDate": "2099-01-02", "actual"', '"actual"'),
        "summary_day": text.replace(DAY.isoformat(), NEXT.isoformat(), 1),
        "conflict": json.dumps(dict(body, date=NEXT.isoformat())),
        "duration": text.replace("28800", "28900"),
        "duplicate": text.replace('"actual": 505', '"actual": 500, "actual": 505'),
        "malformed": text[:-1],
        "shape": f"[{text}]",
    }[damage]
    source, record, _ = _persist(saved, body, encoded=altered.encode())
    sessions = _night(client, source, record)
    assert sessions == _night(client, source)
    assert sessions[0]["metrics"]["sleep_duration_asleep_seconds"]["value"] == 28800


@pytest.mark.parametrize("damage", ["limit", "path"])
def test_noncanonical_or_oversize_artifact_is_not_opened(saved, client, damage):
    body = _body()
    encoded = json.dumps(body).encode()
    if damage == "limit":
        encoded = encoded.ljust(MAX_SLEEP_BYTES + 1)
    stored = saved[2].put(encoded, payload_format="binary" if damage == "path" else "json")
    with patch.object(saved[2], "put", return_value=stored):
        source, record, _ = _persist(saved, body, encoded=encoded)
    with patch.object(ContentAddressedGarminPayloadStore, "read") as read:
        assert _night(client, source, record) == _night(client, source)
        read.assert_not_called()


@pytest.mark.parametrize("damage", ["missing", "size", "hash", "foreign", "surface", "date"])
def test_unproven_artifact_hides_only_recommendation(saved, client, damage):
    source, record, _ = _persist(saved, _body())
    with saved[1]() as session:
        row = session.get(GarminSourceRecord, record)
        artifact = session.scalar(select(RawArtifact).filter_by(kind="garmin_payload"))
        path = saved[2].artifacts_root / artifact.relative_storage_path
        if damage == "missing":
            path.unlink()
        elif damage == "size":
            path.write_bytes(path.read_bytes() + b" ")
        elif damage == "hash":
            path.write_bytes(path.read_bytes().replace(b"505", b"501"))
        elif damage == "foreign":
            _, _, row.raw_payload_id = _persist(
                saved, _body(465), source=replace(SOURCE, source_instance_id="another"),
            )
        elif damage == "surface":
            row.surface_code = None
        elif damage == "date":
            row.source_local_date = NEXT
        session.commit()
    sessions = _night(client, source, record)
    assert sessions == _night(client, source)
    assert sessions[0]["metrics"]["sleep_duration_asleep_seconds"]["value"] == 28800
