"""Local charge page, source isolation and desktop boundaries."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from starlette.datastructures import State

from healthcheck.config import Settings
from healthcheck.garmin.charge_observations import IncompleteChargeRead
from healthcheck.web import charge, statistics
from healthcheck.web.ui_app import create_ui_app
from test_charge_observations import DAY, NOW, seed_morning, seed_samples
from test_garmin_completed_steps import acquire
from test_stress_baseline import database as database

URL = "/statistics/charge"


@pytest.fixture
def desktop(database, monkeypatch):
    monkeypatch.setattr(statistics, "steps_evaluation_instant", lambda: NOW)
    app, _ = create_ui_app(Settings(data_dir=database[0].root))
    app.state.engine = database[1]
    with TestClient(app, base_url="http://127.0.0.1:8120") as http:
        yield http


def test_read_only_route_dated_navigation_and_missing_outcomes(database, desktop):
    for age in range(7):
        day = DAY - timedelta(days=age)
        identity = seed_morning(database, day, 60 + age)
        if age != 2:
            seed_samples(database, day, levels=(60, 12 + age, 9))
    writes = []
    event.listen(database[1], "before_cursor_execute",
                 lambda _c, _cur, sql, *_: writes.append(sql)
                 if sql.strip().split()[0].upper() in {"UPDATE", "INSERT", "DELETE"} else None)
    response = desktop.get(URL)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    view = response.context["view"]
    assert view["target"].charge == 60
    assert view["actual"].level == 12
    assert view["comparison"].quartiles == [15, 16, 17]
    assert "С замером 5 из 6" in response.text and "Нет замера" in response.text
    assert "Данные за сегодня предварительные" in response.text
    earlier = DAY - timedelta(days=1)
    assert f"?day={earlier}&amp;garmin_source_id={identity}" in response.text
    past = desktop.get(URL, params={"day": str(earlier), "garmin_source_id": identity})
    view = past.context["view"]
    assert view["target"].day == earlier and view["actual"].level == 13
    assert not view["comparison"].quartiles and "Мало измерений" in past.text
    assert all(row.day < earlier for row, _ in view["comparison"].rows)
    assert "Данные за сегодня предварительные" not in past.text
    assert not writes


def test_empty_ambiguous_and_exact_source(database, desktop):
    assert "Пока нет сохранённых источников" in desktop.get(URL).text
    first = seed_morning(database, DAY)
    prior = DAY - timedelta(days=1)
    second = acquire(*database[2:], day=prior, window_day=prior, at=NOW,
                     account="alternate", extra={"bodyBatteryAtWakeTime": 85}).source.id
    assert "Выбери один источник" in desktop.get(URL).text
    result = desktop.get(URL, params={"garmin_source_id": first})
    assert result.context["view"]["target"].charge == 66
    other = desktop.get(URL, params={"garmin_source_id": second})
    assert "Сравнение недоступно" in other.text
    assert other.context["view"]["target"].charge is None
    assert desktop.get(URL, params={"garmin_source_id": "missing"}).status_code == 404


def test_missing_morning_links_back_without_substitution(database, desktop):
    seed_morning(database, DAY - timedelta(days=1))
    response = desktop.get(URL)
    assert "Последнее утро с данными" in response.text
    assert response.context["view"]["target"].charge is None
    assert not response.context["view"]["comparison"].rows


def test_navigation_home_server_and_validation(desktop, monkeypatch):
    assert URL in desktop.get("/statistics/patterns").text
    for query in ("day=", "day=2099-04-21", "day=0001-01-01", "day=20990420",
                  f"day={DAY}&day={DAY}", "garmin_source_id=x&garmin_source_id=y"):
        response = desktop.get(f"{URL}?{query}")
        assert response.status_code == 400 and "no-store" in response.headers["cache-control"]
    monkeypatch.setattr(State, "home_server", True, raising=False)
    assert URL not in desktop.get("/statistics").text
    for suffix in ("", "?day=bad"):
        assert desktop.get(URL + suffix).status_code == 404


def test_incomplete_search_does_not_publish_prefix(database, desktop, monkeypatch):
    seed_morning(database, DAY)

    def incomplete(*args):
        raise IncompleteChargeRead("synthetic")

    monkeypatch.setattr(charge, "read_mornings", incomplete)
    page = desktop.get(URL)
    assert page.status_code == 503 and "Сравнение не рассчитано" in page.text
    assert "медиана" not in page.text and "synthetic" not in page.text
