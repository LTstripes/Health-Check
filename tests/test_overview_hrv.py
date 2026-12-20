"""Synthetic Garmin HRV originals. No provider, replay or private runtime."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from healthcheck.db.models import (
    GarminRawPayload,
    GarminRecordMetric,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.garmin.overview_hrv import MAX_HRV_BYTES
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import resolve_runtime_paths
from healthcheck.web import overview_view
from healthcheck.web.ui_app import create_ui_app
from overview_html import parse_overview
from test_garmin_hrv_calendar import DAY, RECEIPT, identity, payload, persist
from test_garmin_hrv_calendar import saved as saved
from test_overview_values_bound import _duplicate

HRV = "hrv_weekly_average_ms"
NEXT = DAY + timedelta(days=1)
RANGE = {"balancedLow": 26, "balancedUpper": 41}


def _body(day=DAY, night=49, baseline=RANGE):
    body = payload(day)
    body["hrvSummary"].update(lastNightAvg=night, baseline=baseline)
    return body


def _card(saved, source_id, *, known=True, sole=False):
    with saved[1]() as session:
        visible, _ = overview_view.read_overview_card(
            session, start=DAY, end=NEXT, selected_id=source_id, known_evidence=known,
            sole_source=sole, paths=resolve_runtime_paths(saved[0]),
        )
        return visible[HRV]


@pytest.mark.parametrize("known,sole", [(False, True), (True, True), (True, False)])
def test_one_current_original_even_when_only_night_was_corrected(saved, known, sole):
    source, _, _ = persist(saved, body=_body(night=19))
    persist(saved, body=_body(night=0), at=RECEIPT + timedelta(hours=1))
    if not sole:
        persist(saved, NEXT, source=identity("other"), body=_body(NEXT, night=77))
    store = saved[2]
    with patch.object(ContentAddressedGarminPayloadStore, "read", wraps=store.read) as read:
        cell = _card(saved, source, known=known, sole=sole)
    read.assert_called_once()
    assert 0 < read.call_args.kwargs["max_bytes"] <= MAX_HRV_BYTES
    assert cell["value"] == 31 and cell["date"] == DAY.isoformat()
    assert cell["last_night_ms"] == 0 and cell["weekly_range_ms"] == (26, 41)


@pytest.mark.parametrize("bad", [None, True, "3", -1, 0.0, 2**31, {}, []])
def test_strict_night_does_not_hide_weekly_range(saved, bad):
    source, _, _ = persist(saved, body=_body(night=bad))
    cell = _card(saved, source)
    assert "last_night_ms" not in cell and cell["weekly_range_ms"] == (26, 41)


@pytest.mark.parametrize("baseline", [
    None, [], {"balancedLow": 0}, {"balancedUpper": 2}, dict(RANGE, balancedLow=42),
    dict(RANGE, balancedLow=False), dict(RANGE, balancedUpper=41.0),
])
def test_unproven_range_does_not_hide_night(saved, baseline):
    source, _, _ = persist(saved, body=_body(baseline=baseline))
    cell = _card(saved, source)
    assert cell["last_night_ms"] == 49 and "weekly_range_ms" not in cell


def _weekly_only(cell):
    assert cell["value"] == 31
    assert "last_night_ms" not in cell and "weekly_range_ms" not in cell


@pytest.mark.parametrize("damage", [
    "duplicate", "shape", "missing_date", "calendar", "conflict", "weekly", "float", "invalid",
])
def test_original_must_agree_with_projection(saved, damage):
    body = _body()
    original = json.dumps(body)
    altered = {
        "duplicate": original.replace('"lastNightAvg":', '"lastNightAvg": 1, "lastNightAvg":'),
        "shape": f"[{original}]",
        "missing_date": original.replace('"calendarDate"', '"requestDate"'),
        "calendar": original.replace(DAY.isoformat(), NEXT.isoformat()),
        "conflict": json.dumps(dict(body, date=NEXT.isoformat())),
        "weekly": original.replace('"weeklyAvg": 31', '"weeklyAvg": 32'),
        "float": original.replace('"weeklyAvg": 31', '"weeklyAvg": 31.0'),
        "invalid": original[:-1],
    }[damage]
    source, _, _ = persist(saved, body=body, encoded=altered.encode())
    _weekly_only(_card(saved, source))


@pytest.mark.parametrize("damage", [
    "missing", "hash", "size", "source", "stream", "surface",
])
def test_unproven_or_unavailable_artifact_preserves_weekly_card(saved, damage):
    source, raw_id, _ = persist(saved, body=_body())
    with saved[1]() as session:
        raw = session.get(GarminRawPayload, raw_id)
        record = session.scalar(select(GarminSourceRecord).filter_by(raw_payload_id=raw_id))
        artifact = session.get(RawArtifact, raw.raw_artifact_id)
        path = saved[2].artifacts_root / artifact.relative_storage_path
        if damage == "missing":
            path.unlink()
        elif damage == "hash":
            path.write_bytes(path.read_bytes().replace(b"49", b"48"))
        elif damage == "size":
            path.write_bytes(path.read_bytes() + b" ")
        elif damage == "source":
            _, other_id, _ = persist(saved, source=identity("other"), body=_body(night=9))
            record.raw_payload_id = other_id
        elif damage == "stream":
            record.stream_code = "sleep"
        elif damage == "surface":
            record.surface_code = None
        session.commit()
    _weekly_only(_card(saved, source))


@pytest.mark.parametrize("damage", ["path", "limit"])
def test_refuse_uncanonical_path_or_oversize_before_open(saved, damage):
    content = json.dumps(_body()).encode()
    if damage == "limit":
        content = content.ljust(MAX_HRV_BYTES + 1)
    stored = saved[2].put(content, payload_format="binary" if damage == "path" else "json")
    with patch.object(saved[2], "put", return_value=stored):
        source, _, _ = persist(saved, body=_body(), encoded=content)
    with patch.object(ContentAddressedGarminPayloadStore, "read") as read:
        _weekly_only(_card(saved, source))
        read.assert_not_called()


@pytest.mark.parametrize("known", [True, False])
def test_no_details_or_original_read_on_collision_or_overflow(saved, monkeypatch, known):
    source, _, _ = persist(saved, body=_body())
    with saved[1]() as session:
        record = session.scalar(select(GarminSourceRecord))
        metric = session.scalar(select(GarminRecordMetric).filter_by(metric_code=HRV))
        _duplicate((session, {HRV: (record, metric)}), HRV, day=DAY, value=31)
        session.commit()
    with patch.object(overview_view, "read_overview_hrv_details") as read:
        assert "несколько снимков" in _card(saved, source, known=known)["note"]
        monkeypatch.setattr(overview_view, "MAX_OVERVIEW_GARMIN_VALUE_ROWS", 1)
        assert "слишком много" in _card(saved, source, known=known)["note"]
        read.assert_not_called()


def test_brief_separates_weekly_range_and_dated_night_without_fallback(saved):
    source, _, _ = persist(saved, body=_body(night=0))
    app, _ = create_ui_app(saved[0])
    params = {"start_date": DAY.isoformat(), "end_date": NEXT.isoformat(),
              "garmin_source_id": source}

    def card():
        response = client.get("/brief", params=params)
        assert response.status_code == 200
        return parse_overview(response.text).one(**{"data-overview-hrv": None})

    try:
        with TestClient(app, base_url="http://127.0.0.1:8120") as client:
            hrv = card()
            assert "31 мс" in hrv.text
            interval = hrv.one(**{"data-hrv-weekly-range": None})
            assert "для недельного среднего · 26–41 мс" in interval.text
            night = hrv.one(**{"data-hrv-night": None})
            assert "HRV за ночь" in night.text and night.one("strong").text == "0 мс"
            assert night.one("time", datetime=DAY.isoformat()).text == "2 января 2099"
            assert interval.text not in night.text
            persist(saved, NEXT, value=42, at=RECEIPT + timedelta(days=1))
            updated = card()
            assert "42 мс" in updated.text and "3 января 2099" in updated.text
            assert not updated.find(**{"data-hrv-night": None})
            assert not updated.find(**{"data-hrv-weekly-range": None})
    finally:
        app.state.engine.dispose()
