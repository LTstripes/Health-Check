"""Synthetic Garmin summary-only nights, including legacy and partial chronology."""

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from test_garmin_hrv_calendar import saved as saved
from test_sleep_need import _night, _persist
from test_sleep_need import client as client
from test_sleep_night_card_ui import GARMIN, GOOGLE, POINT, _render
from test_sleep_production_shape import DAY, SOURCE, production_sleep


def _body(**overrides):
    body = production_sleep()
    body["sleepLevels"] = None
    body["dailySleepDTO"].update(
        sleepTimeSeconds=26944, lightSleepSeconds=17400, deepSleepSeconds=3600,
        remSleepSeconds=6000, awakeSleepSeconds=1856,
    )
    body["dailySleepDTO"].update(overrides)
    return body


def test_summary_only_no_need_one_read_unchanged_metrics_both_cards(saved, client, tmp_path):
    source, record, _ = _persist(saved, _body())
    default, = _night(client, source)
    assert "garmin_stage_summary" not in default
    with patch.object(ContentAddressedGarminPayloadStore, "read", wraps=saved[2].read) as read:
        selected, = _night(client, source, record)
        read.assert_called_once()
    assert "sleep_need_minutes" not in selected
    summary = selected["garmin_stage_summary"]
    assert [row["seconds"] for row in summary["rows"]] == [17400, 3600, 6000, 1856]
    assert "на 56 с больше" in summary["note"]
    page = client.get(f"/sleep?view=garmin&wake_date={DAY}&garmin_source_id={source}")
    assert page.status_code == 200
    garmin, google = _render(tmp_path, [
        {"series": series, "point": POINT, "session": selected} for series in (GARMIN, GOOGLE)
    ])
    for html in (garmin["session"], page.text):
        section = html.split("data-garmin-stage-summary>")[1].split("</section>")[0]
        assert "4 ч 50 мин" in section and "30 мин 56 с" in section
        assert "Итоги Garmin. Порядок стадий не сохранён." in section
        assert "на 56 с больше" in section and "%" not in section
        assert "night-stage-bar" not in section
    assert "night-hypno-plot" not in garmin["session"]
    assert "data-garmin-stage-summary" not in google["session"]
    assert "За эту дату нет пригодного значения." not in page.text
    selected.pop("garmin_stage_summary")
    assert selected == default


def test_partial_fields_zero_unknown_bad_values_and_unmeasured_time(saved, client):
    body = _body(
        awakeSleepSeconds=0, remSleepSeconds=None, deepSleepSeconds=True,
        unmeasurableSleepSeconds=1856, sleepNeed={"calendarDate": DAY.isoformat(), "actual": 460},
    )
    body.pop("sleepLevels")
    del body["dailySleepDTO"]["lightSleepSeconds"]
    source, record, _ = _persist(saved, body)
    selected, = _night(client, source, record)
    assert selected["sleep_need_minutes"] == 460
    summary = selected["garmin_stage_summary"]
    assert [row["text"] for row in summary["rows"]] == [
        "нет данных", "не подтверждено", "нет данных", "0 мин",
    ]
    assert "Время без измерений — 30 мин 56 с." in summary["note"]
    assert "Сумма" not in summary["note"]


@pytest.mark.parametrize("value", [-1, 1.5, "70", 28801, 2**31])
def test_invalid_phase_omits_only_that_value(saved, client, value):
    source, record, _ = _persist(saved, _body(deepSleepSeconds=value))
    selected, = _night(client, source, record)
    rows = selected["garmin_stage_summary"]["rows"]
    assert rows[1]["state"] == "invalid" and rows[1]["seconds"] is None
    assert rows[0]["seconds"] == 17400


def test_large_difference_preserves_original_and_source_selection(saved, client):
    source, record, _ = _persist(saved, _body(deepSleepSeconds=0, awakeSleepSeconds=0))
    other, other_id, _ = _persist(
        saved, _body(), source=replace(SOURCE, source_instance_id="other-synthetic"),
    )
    assert other != source
    assert "garmin_stage_summary" not in _night(client, source, other_id)[0]
    selected, = _night(client, source, record)
    summary = selected["garmin_stage_summary"]
    assert "на 59 мин 4 с меньше" in summary["note"]
    assert summary["rows"][1]["seconds"] == 0
    assert selected["metrics"]["sleep_duration_asleep_seconds"]["value"] == 26944
    _persist(saved, dict(_body(), recordId="second"), complete=False)
    assert all("garmin_stage_summary" not in item for item in _night(client, source, record))


def test_legacy_summary_uses_gmt_only_for_consistency_no_fake_end(saved, client):
    from sqlalchemy import delete

    from healthcheck.db.models import GarminRecordMetric

    body = _body(awakeSleepSeconds=28801)
    body["dailySleepDTO"]["sleepEndTimestampLocal"] += 3600000  # Offset changes overnight.
    source, record, _ = _persist(saved, body)
    with saved[1]() as session:
        session.execute(delete(GarminRecordMetric).where(
            GarminRecordMetric.record_id == record,
            GarminRecordMetric.metric_code == "sleep_summary_session_bounds",
        ))
        session.commit()
    selected, = _night(client, source, record)
    assert selected["garmin_stage_summary"]["rows"][3]["state"] == "invalid"
    assert not selected["metrics"]["sleep_end_at"]["eligible"]


@pytest.mark.parametrize("keep", [4, 2])
def test_detailed_and_partial_stages_always_keep_their_own_view(saved, client, keep):
    body = _body()
    body["sleepLevels"] = production_sleep()["sleepLevels"][:keep]
    source, record, _ = _persist(saved, body)
    assert _night(client, source, record) == _night(client, source)


@pytest.mark.parametrize("field", ["calendarDate", "sleepTimeSeconds"])
def test_conflicting_original_never_enriches_current_night(saved, client, field):
    body, wrong = _body(), _body()
    wrong["dailySleepDTO"][field] = "2099-01-03" if field == "calendarDate" else 26943
    source, record, _ = _persist(saved, body, encoded=json.dumps(wrong).encode())
    assert _night(client, source, record) == _night(client, source)
