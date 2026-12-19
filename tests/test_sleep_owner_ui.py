"""Stage-5 presentation regressions with disposable synthetic persisted evidence."""

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from healthcheck.db.engine import create_sqlite_engine, session_scope
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.web.garmin_query import GarminQueryService
from healthcheck.web.sleep_view import metric_value, night_metric, point_state
from test_garmin_query_dashboard import _persist, _ui


def seed_sleep(paths):
    engine = create_sqlite_engine(paths)
    try:
        with session_scope(engine) as session:
            payload = json.loads((Path(__file__).parent / "fixtures/garmin/sleep.json").read_text())
            outcome = _persist(
                session, ContentAddressedGarminPayloadStore(paths.root / "artifacts"), payload
            )
            return outcome.records[0].garmin_source_id
    finally:
        engine.dispose()


def client_for(app):
    return TestClient(app, base_url="http://127.0.0.1:8120")


@pytest.mark.parametrize(
    ("point", "state"),
    [
        (None, "unavailable"),
        ({"status": "missing", "value": None}, "unavailable"),
        ({"status": "null", "value": None}, "unavailable"),
        ({"status": "zero", "value": 0}, "present"),
        ({"status": "partial", "value": 120}, "partial"),
        ({"status": "usable", "value": 28800}, "present"),
        ({"status": "usable", "value": None}, "unknown"),
        ({"status": "usable", "value": float("nan")}, "unknown"),
        ({"status": "usable", "value": False}, "unknown"),
        ({"status": "future", "value": 12}, "unknown"),
        ({"status": "excluded", "value": 12}, "unavailable"),
    ],
)
def test_sleep_point_states_keep_unknown_missing_partial_and_zero(point, state):
    assert point_state(point) == state


def test_selected_night_never_borrows_or_pools():
    point = {"status": "usable", "value": 28800, "analytic_date": "2099-01-02"}
    assert night_metric({"points": [point]}, date(2099, 1, 3))["value"] is None
    assert night_metric({"points": [point]}, date(2099, 1, 2))["value"] == 28800
    ambiguous = night_metric({"points": [point, point]}, date(2099, 1, 2))
    assert ambiguous == {"state": "unknown", "value": None, "ambiguous": True}


def test_sleep_duration_formatting_rounds_display_and_preserves_zero():
    assert metric_value("sleep_duration_seconds", 28800) == "8 ч 00 мин"
    assert metric_value("sleep_duration_seconds", 3661) == "1 ч 01 мин"
    assert metric_value("sleep_duration_seconds", 0) == "0 мин"
    assert metric_value("sleep_duration_seconds", 1.25) == "<1 мин"


def test_sleep_page_reads_existing_results_without_mutation(tmp_path):
    app, settings, paths = _ui(tmp_path)
    source = seed_sleep(paths)
    engine = create_sqlite_engine(paths)
    direct = {}
    try:
        with session_scope(engine) as session:
            for code in ("sleep_duration_seconds", "sleep_score"):
                direct[code] = GarminQueryService(session, settings).scalar_series(
                    garmin_source_id=source,
                    metric_code=code,
                    start_date=date(2098, 12, 4),
                    end_date=date(2099, 1, 2),
                )
    finally:
        engine.dispose()
    statements = []
    app.state.engine = create_sqlite_engine(paths)
    with client_for(app) as client:
        event.listen(
            app.state.engine,
            "before_cursor_execute",
            lambda _c, _cur, sql, *_a: statements.append(sql),
        )
        page = client.get("/sleep?view=garmin&wake_date=2099-01-02")
        assert page.status_code == 200
        primary, technical = page.text.split(
            '<details class="card owner-details sleep-technical"', 1
        )
        assert "<th>Состояние</th>" not in primary
        assert "status-chip owner-state present" not in primary
        assert '<select name="garmin_source_id"' not in primary
        assert "2 января 2099" in primary
        assert "8 ч 00 мин" in primary
        assert "82 из 100" in primary
        assert "История сна" in primary and "Точность устройств" not in primary
        assert "Точность устройств" in technical
        assert page.text.count("<summary>Технические детали</summary>") == 1
        assert primary.count("data-source-night-card") == 1
        assert 'href="/imports"' in primary
        assert "r03-01" not in primary and "result_hash" not in primary
        assert all(body["result_hash"] in technical for body in direct.values())
        assert 'lang="en"' not in page.text
        assert 'class="card owner-details" open' not in page.text
        for code, body in direct.items():
            result = client.get(
                "/api/garmin/series",
                params={
                    "garmin_source_id": source,
                    "metric_code": code,
                    "start_date": "2098-12-04",
                    "end_date": "2099-01-02",
                },
            ).json()
            assert result == body
        missing = client.get("/sleep?view=garmin&wake_date=2099-01-03")
        hero = missing.text.split("<summary>История сна</summary>", 1)[0]
        assert "Нет пригодного значения" in hero
        assert "28800" not in hero and "82 из 100" not in hero
    assert "BEGIN" in statements
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )


def test_sleep_ambiguous_source_fails_closed_and_escapes_labels(tmp_path, monkeypatch):
    app, _settings, _paths = _ui(tmp_path)
    selection = {
        "status": "require_selection",
        "sources": [
            {"id": "a", "device_attributed": True, "device_model": "<script>alert(1)</script>"},
            {"id": "b", "device_attributed": False},
        ],
    }
    monkeypatch.setattr(GarminQueryService, "resolve_source", lambda *args: selection)
    monkeypatch.setattr(
        GarminQueryService,
        "scalar_series",
        lambda *args, **kwargs: pytest.fail("ambiguous source must not read series"),
    )
    with client_for(app) as client:
        page = client.get("/sleep?view=garmin")
        assert page.status_code == 200
        assert "Найдено несколько источников" in page.text
        assert 'data-owner-state="unknown"' in page.text
        assert "<script>alert" not in page.text
        assert "&lt;script&gt;" in page.text
        assert client.get("/sleep?wake_date=0001-01-01").status_code == 400
        invalid = client.get("/sleep?wake_date=invalid")
        assert invalid.status_code == 400
        assert "Укажите дату пробуждения" in invalid.text


def test_sleep_empty_and_unavailable_stay_honest(tmp_path):
    app, _settings, _paths = _ui(tmp_path)
    with client_for(app) as client:
        page = client.get("/sleep?view=garmin")
        primary = page.text.split('<details class="card owner-details', 1)[0]
        assert "Нет доступного источника Garmin" in primary
        assert 'data-owner-state="unavailable"' in primary
        assert "0 мин" not in primary and "0 из 100" not in primary
        assert client.get("/sleep?view=garmin&garmin_source_id=unknown").status_code == 200
    app.state.engine.dispose()
    app.state.runtime_paths.database.unlink()
    with client_for(app) as client:
        page = client.get("/sleep")
        assert page.status_code == 200
        assert "Локальное хранилище данных не готово" in page.text


def test_nightly_history_aligns_fields_without_pooling_or_duplicate_dates():
    from healthcheck.web.sleep_view import nightly_rows

    def point(day, value, status="usable"):
        return {"analytic_date": day, "value": value, "status": status}

    rows = nightly_rows({
        "sleep_duration_seconds": {"points": [
            point("2099-01-02", 28800), point("2099-01-01", 0),
            point("2098-12-31", 60), point("2098-12-31", 120),
        ]},
        "sleep_score": {"points": [point("2099-01-02", 82, "partial")]},
    })
    assert [row["wake_date"] for row in rows] == ["2099-01-02", "2099-01-01", "2098-12-31"]
    assert rows[0]["metrics"]["sleep_score"]["state"] == "partial"
    assert rows[1]["metrics"]["sleep_duration_seconds"]["value"] == 0
    assert rows[1]["metrics"]["sleep_score"]["value"] is None
    assert rows[2]["metrics"]["sleep_duration_seconds"]["ambiguous"]
