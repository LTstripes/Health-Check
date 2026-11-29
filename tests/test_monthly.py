from datetime import date

import pytest

from healthcheck.context import ContextService, parse_date_only
from healthcheck.db.engine import session_scope
from healthcheck.web import monthly
from test_analysis_export_ui import client as _client
from test_analysis_export_ui import profile as _profile
from test_analysis_export_ui import sleep_profile as _sleep_profile

client, profile, sleep_profile = _client, _profile, _sleep_profile


@pytest.mark.parametrize(
    ("month", "today", "ends", "partial"),
    [
        ("2024-03", date(2024, 4, 1), (date(2024, 3, 31), date(2024, 2, 29)), False),
        ("2024-03", date(2024, 3, 31), (date(2024, 3, 31), date(2024, 2, 29)), True),
        ("2026-01", date(2026, 1, 3), (date(2026, 1, 3), date(2025, 12, 3)), True),
        ("2026-01", date(2026, 1, 1), (date(2026, 1, 1), date(2025, 12, 1)), True),
    ],
)
def test_calendar_bounds(month, today, ends, partial):
    windows, ongoing = monthly.month_windows(month, today)
    assert tuple(end for _, end in windows) == ends
    assert all(first.day == 1 for first, _ in windows)
    assert ongoing == partial


def test_monthly_review_from_saved_data(client, profile, monkeypatch):
    monkeypatch.setattr(monthly, "owner_today", lambda settings: date(2099, 2, 10))
    read_weight = monthly.WeightQueryService.series
    weight_calls = []

    def capture(service, **bounds):
        weight_calls.append(bounds)
        return read_weight(service, **bounds)

    monkeypatch.setattr(monthly.WeightQueryService, "series", capture)
    with session_scope(profile[1]) as session:
        ContextService(session).add(
            text="Синтетическая заметка",
            capture_source="cli",
            temporal=parse_date_only("2099-01-02"),
        )
    response = client.get(
        "/monthly",
        params={
            "month": "2099-01",
            "garmin_source_id": profile[2].activity_garmin_source_id,
            "garmin_sleep_source_id": profile[2].sleep_garmin_source_id,
            "google_sleep_source_id": profile[2].sleep_google_source_id,
        },
    )
    assert response.status_code == 200
    current, previous = response.context["periods"]
    assert weight_calls == [{"end_date": date(2099, 1, 31)}]
    assert current["active_days"] == 1
    assert previous["active_days"] == 0
    assert current["day_count"] == previous["day_count"] == 31
    assert current["sleep"]["google"]["aggregation"]["eligible_count"] > 0
    assert current["sleep"]["garmin"]["aggregation"]["eligible_count"] > 0
    assert "Синтетическая заметка" in response.text
    assert all(
        p["sleep"]["google"]["source_selection"]["selected_source_id"]
        == profile[2].sleep_google_source_id
        for p in (current, previous)
    )
    assert client.get("/monthly?month=2099-03").status_code == 422
    assert client.get("/monthly?month=2026-W03").status_code == 422
    ongoing = client.get("/monthly")
    assert "Сегодняшний день ещё продолжается" in ongoing.text
    assert [p["day_count"] for p in ongoing.context["periods"]] == [10, 10]
    assert 'href="/monthly?month=' in client.get("/brief").text
