"""Synthetic saved-list coverage for the single-session page (#319)."""

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from healthcheck.db.engine import create_sqlite_engine, session_scope
from healthcheck.db.models import GarminSourceRecord, RawArtifact
from healthcheck.garmin.normalization import garmin_source_identity, normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.web.activity_breakdown import _reading
from healthcheck.web.garmin_query import GarminQueryService
from test_activity_session_detail import _card, _pre, client_for
from test_garmin_training_owner_view import _ui


def _activity(**changes):
    return {
        "activityId": 123,
        "activityType": {"typeKey": "running"},
        "startTimeLocal": "2099-03-02 10:30:00",
        "startTimeGMT": "2099-03-02 07:30:00",
        "duration": 601,
        "elapsedDuration": 701,
        "movingDuration": 510,
        "calories": 120.14,
        "bmrCalories": 10.06,
        "hrTimeInZone_1": 0,
        "hrTimeInZone_2": 0.4,
        "hrTimeInZone_3": 59.6,
        "hrTimeInZone_4": 302.015,
        "hrTimeInZone_5": 125,
        "activityName": "synthetic-private-marker",
        **changes,
    }


def _save(engine, paths, payload, *, original=None, day=3, stream="activity"):
    normalized = normalize_garmin_payload(
        {"activities": payload} if stream == "activity" else payload,
        stream=stream,
        source_identity=garmin_source_identity(source_kind="provider", device_attributed=False),
    )
    with session_scope(engine) as session:
        return GarminPersistenceRepository(
            session, payload_store=ContentAddressedGarminPayloadStore(paths.root / "artifacts")
        ).persist_result(
            normalized,
            payload=json.dumps(payload if original is None else original).encode(),
            received_at=datetime(2099, 3, day, tzinfo=UTC),
        )


@pytest.fixture
def screen(tmp_path):
    app, _, paths = _ui(tmp_path)
    engine = create_sqlite_engine(paths)
    try:
        with client_for(app) as client:
            yield client, engine, paths
    finally:
        engine.dispose()


def _open(client, saved, activity_id=123):
    record = next(r for r in saved.records if r.external_record_id == str(activity_id))
    response = client.get(
        "/garmin/session",
        params={
            "garmin_source_id": saved.source.id,
            "record_id": record.id,
        },
    )
    assert response.status_code == 200
    assert "synthetic-private-marker" not in response.text
    return response.text, json.loads(_pre(response.text, "activity-breakdown"))


def test_exact_item_repeats_pause_fractional_seconds_and_correction(screen):
    client, engine, paths = screen
    row = _activity()
    saved = _save(engine, paths, [row], original=[_activity(activityId=456), row, row])
    page, data = _open(client, saved)
    assert data["energy"] == {"state": "value", "active_kcal": 110.08, "resting_kcal": 10.06}
    assert "110,1 ккал" in page and "10,1 ккал" in page
    assert "120,1 ккал" in _card(page, "session_total_calories")
    assert [z["value"] for z in data["zones_seconds"]] == [0, 0.4, 59.6, 302.015, 125]
    for text in ("0 с", "&lt;1 с", "1 мин 00 с", "5 мин 02 с", "2 мин 05 с"):
        assert f"<dd>{text}</dd>" in page
    assert "0 мин 60 с" not in page
    evidence = json.loads(_pre(page, "activity-session-evidence"))
    assert "active_kcal" not in evidence and "zones_seconds" not in evidence
    updated = _activity(bmrCalories=120.14, hrTimeInZone_2=25)
    correction = _save(engine, paths, [updated], original={"activities": [updated]}, day=4)
    assert correction.records[0].id == saved.records[0].id
    page, data = _open(client, saved)
    assert data["energy"]["active_kcal"] == 0
    assert data["zones_seconds"][1]["value"] == 25
    assert "0 ккал" in page and "110,1 ккал" not in page
    assert _open(client, correction)[1] == data


def test_no_fallback_invalid_numbers_and_independent_zones(screen):
    client, engine, paths = screen
    missing = _activity(activityId=1, activeKilocalories=7, restingCaloriesFromActivity=5)
    for key in ("calories", "bmrCalories", "hrTimeInZone_4"):
        del missing[key]
    saved = _save(
        engine,
        paths,
        [
            missing,
            _activity(activityId=2, calories=0, bmrCalories=0),
            _activity(activityId=3, calories=0, bmrCalories=1),
            _activity(activityId=4, bmrCalories=None, hrTimeInZone_2=-2, hrTimeInZone_5=None),
            _activity(activityId=5, bmrCalories=True, hrTimeInZone_1="30", hrTimeInZone_2=False),
            _activity(activityId=6, calories=1.04, bmrCalories=1),
        ],
    )
    page, data = _open(client, saved, 1)
    assert data["energy"] == {"state": "missing"}
    assert data["zones_seconds"][3] == {"state": "missing"}
    assert "<dd>0 с</dd>" in page
    assert _open(client, saved, 2)[1]["energy"] == {
        "state": "value",
        "active_kcal": 0,
        "resting_kcal": 0,
    }
    page, data = _open(client, saved, 3)
    assert data["energy"] == {"state": "conflict"} and "превышает общий" in page
    assert data["zones_seconds"][0] == {"state": "value", "value": 0}
    _, data = _open(client, saved, 4)
    assert data["energy"] == {"state": "missing"}
    assert data["zones_seconds"][1] == {"state": "invalid"}
    assert data["zones_seconds"][4] == {"state": "missing"}
    _, data = _open(client, saved, 5)
    assert data["energy"] == {"state": "invalid"}
    assert data["zones_seconds"][:2] == [{"state": "invalid"}] * 2
    assert "&lt;0,1 ккал" in _open(client, saved, 6)[0]
    for invalid in (float("inf"), float("nan"), 10**400, -1, "0", True, {}):
        assert _reading(invalid) == {"state": "invalid"}


def test_vo2_uses_only_current_activity_even_without_energy_or_zones(screen):
    client, engine, paths = screen
    daily = _save(
        engine,
        paths,
        {"calendarDate": "2099-03-02", "maxMetrics": {"vo2MaxRunning": 51.8}},
        stream="daily_health",
    )
    row = _activity(vO2MaxValue=42.6)
    for key in ("calories", "bmrCalories", *(f"hrTimeInZone_{n}" for n in range(1, 6))):
        del row[key]
    other = _activity(activityId=456, vO2MaxValue=47)
    saved = _save(engine, paths, [other, row])
    assert daily.source.id == saved.source.id
    store = ContentAddressedGarminPayloadStore
    with patch.object(store, "read", autospec=True, side_effect=store.read) as read:
        page, data = _open(client, saved)
        read.assert_called_once()
    assert data["energy"]["state"] == "missing"
    assert data["zones_seconds"] == [{"state": "missing"}] * 5
    assert data["vo2_max_ml_kg_min"] == {"state": "value", "value": 42.6}
    card = _card(page, "session_vo2_max")
    for text in ("VO₂ max за занятие", "42,6", "мл/кг/мин", "Оценка Garmin"):
        assert text in card
    assert "vo2" not in _pre(page, "activity-session-evidence").lower()
    assert "47" in _card(_open(client, saved, 456)[0], "session_vo2_max")

    # A corrected original with a different key must not revive the previous value.
    del row["vO2MaxValue"]
    row["vo2MaxValue"] = 41
    _save(engine, paths, [other, row], day=4)
    page, data = _open(client, saved)
    assert data["vo2_max_ml_kg_min"] == {"state": "missing"}
    assert "VO₂ max за занятие" not in page


def test_vo2_ignores_unusable_values_without_losing_energy_or_zones(screen):
    client, engine, paths = screen
    invalid = [0, -1, True, False, "43", {}, [43], 10**400]
    rows = [_activity(activityId=i, vO2MaxValue=v) for i, v in enumerate(invalid, 1)]
    rows.extend([_activity(activityId=100, vO2MaxValue=None), _activity(vO2MaxValue=0.01)])
    saved = _save(engine, paths, rows)
    for row in rows[:-1]:
        page, data = _open(client, saved, row["activityId"])
        state = "missing" if row["vO2MaxValue"] is None else "invalid"
        assert data["vo2_max_ml_kg_min"] == {"state": state}
        assert "VO₂ max за занятие" not in page
        assert "110,1 ккал" in page and "<dd>1 мин 00 с</dd>" in page
    assert "&lt;0,1" in _card(_open(client, saved)[0], "session_vo2_max")


def test_mismatched_original_and_provider_withhold_breakdown(screen, monkeypatch):
    client, engine, paths = screen
    row = _activity()
    for day, original in enumerate(
        (
            [_activity(calories=100)],
            [_activity(activityId=124)],
            [_activity(source="other")],
            [_activity(startTimeLocal="2099-03-02 12:00:00")],
            [_activity(activityType={"typeKey": "walking"})],
            [row, _activity(hrTimeInZone_2=5)],
            [row, _activity(hrTimeInZone_1=False)],
            [row, _activity(vO2MaxValue=45)],
        ),
        3,
    ):
        saved = _save(engine, paths, [row], original=original, day=day)
        page, data = _open(client, saved)
        assert data == {"state": "conflict"}
        assert "120,1 ккал" in _card(page, "session_total_calories")
        assert "110,1 ккал" not in page
    good = _save(engine, paths, [row], day=15)
    source_payload = GarminQueryService._source_payload
    monkeypatch.setattr(
        GarminQueryService,
        "_source_payload",
        lambda s, row: {**source_payload(s, row), "provider_code": "other"},
    )
    assert _open(client, good)[1] == {"state": "unavailable"}


def test_ambiguous_current_id_and_disagreeing_local_date(screen):
    client, engine, paths = screen
    saved = _save(engine, paths, [_activity(), _activity(activityId=987)])
    with session_scope(engine) as session:
        records = {r.external_record_id: r.id for r in saved.records}
        session.get(GarminSourceRecord, records["987"]).external_record_id = "123"
    assert _open(client, saved)[1] == {"state": "conflict"}
    with session_scope(engine) as session:
        session.get(GarminSourceRecord, records["987"]).external_record_id = "987"
        session.get(GarminSourceRecord, records["123"]).source_local_date = datetime(
            2099, 3, 5
        ).date()
    assert _open(client, saved)[1] == {"state": "conflict"}


def test_bounded_artifact_and_digest(screen, monkeypatch):
    client, engine, paths = screen
    saved = _save(engine, paths, [_activity(vO2MaxValue=42.6)])
    with session_scope(engine) as session:
        artifact = session.get(RawArtifact, saved.raw_payload.raw_artifact_id)
    file = paths.root / "artifacts" / artifact.relative_storage_path
    with monkeypatch.context() as patch:
        patch.setattr("healthcheck.web.activity_breakdown._MAX_BYTES", artifact.byte_size - 1)
        patch.setattr(ContentAddressedGarminPayloadStore, "read", lambda *a, **kw: pytest.fail())
        assert _open(client, saved)[1] == {"state": "conflict"}
    file.write_bytes(file.read_bytes().replace(b"10.06", b"10.07"))
    page, data = _open(client, saved)
    assert data == {"state": "conflict"}
    assert "VO₂ max за занятие" not in page
    file.unlink()
    assert _open(client, saved)[1] == {"state": "conflict"}
