"""Presentation lookup preserves comparison evidence and explicit missing values."""

from copy import deepcopy
from decimal import Decimal

import pytest

from healthcheck.web.overview_comparison_view import build_comparison_view


@pytest.mark.parametrize("comparison", [
    None, {}, {"last_nights": []}, {"items": None}, {"items": []},
])
def test_empty_comparison_has_no_views(comparison):
    assert build_comparison_view(comparison) == {}


@pytest.mark.parametrize("difference,text,state", [
    (None, "нет сравнения", "unavailable"),
    (Decimal("0"), "без изменений", "unchanged"),
    (Decimal("10"), "+10", "value"),
    (Decimal("-10"), "−10", "value"),
    (Decimal("0.04"), "+<1", "value"),
])
def test_view_formats_each_state_without_changing_source_item(difference, text, state):
    item = {
        "metric": "steps", "provider": "garmin", "unit": "steps",
        "difference": difference, "reason": None, "current": {"value": 0},
        "previous": {"value": None, "coverage": {"count": None, "days": 7}},
    }
    comparison = {"items": [item]}
    before = deepcopy(comparison)

    view = build_comparison_view(comparison)["steps", "garmin"]

    assert view.item is item
    assert comparison == before
    assert view.text == text
    assert view.state == state
    assert view.show_chip is True


@pytest.mark.parametrize("reason,expected", [
    ("low_coverage_current", "Мало данных в текущем периоде"),
    ("low_coverage_previous", "Мало данных в прошлом периоде"),
    ("missing", "Недостаточно данных"),
    ("unknown_reason", "Недостаточно данных"),
    (None, "Недостаточно данных"),
])
def test_view_reason_text(reason, expected):
    item = {
        "metric": "stress", "provider": "garmin", "unit": "points",
        "difference": None, "reason": reason, "current": {"value": 10},
    }

    view = build_comparison_view({"items": [item]})["stress", "garmin"]

    assert view.reason_text == expected
    assert view.text == "нет сравнения"
    assert view.state == "unavailable"
    assert view.show_chip is True


@pytest.mark.parametrize("current,show_chip", [(None, False), (0, True), (10, True)])
def test_view_suppresses_chip_only_for_missing_current_value(current, show_chip):
    item = {
        "metric": "steps", "provider": "google", "unit": "steps",
        "difference": None, "reason": "missing", "current": {"value": current},
    }

    view = build_comparison_view({"items": [item]})["steps", "google"]

    assert view.show_chip is show_chip
    assert view.item["current"]["value"] is current


def test_lookup_separates_providers_and_keeps_last_duplicate_like_the_template():
    def item(provider, difference):
        return {
            "metric": "steps", "provider": provider, "unit": "steps",
            "difference": difference, "reason": None, "current": {"value": 10},
        }

    first = item("garmin", Decimal("1"))
    google = item("google", Decimal("2"))
    last = item("garmin", Decimal("3"))

    views = build_comparison_view({"items": [first, google, last]})

    assert len(views) == 2
    assert views["steps", "garmin"].item is last
    assert views["steps", "google"].item is google
    assert views.get(("stress", "garmin")) is None
