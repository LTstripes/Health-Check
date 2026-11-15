"""Presentation-only lookup for the Overview's existing comparison items."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from healthcheck.web.overview_view import overview_delta

_REASON_TEXT = {
    "low_coverage_current": "Мало данных в текущем периоде",
    "low_coverage_previous": "Мало данных в прошлом периоде",
}


@dataclass(frozen=True)
class OverviewComparisonView:
    item: Mapping[str, Any]
    text: str
    state: Literal["value", "unchanged", "unavailable"]
    reason_text: str
    show_chip: bool


def build_comparison_view(
    comparison: Mapping[str, Any] | None,
) -> dict[tuple[str, str], OverviewComparisonView]:
    """Keep source items intact and format each delta once, without inferring values."""
    result = {}
    for item in (comparison or {}).get("items") or ():
        difference = item["difference"]
        result[item["metric"], item["provider"]] = OverviewComparisonView(
            item=item,
            text=overview_delta(difference, item["unit"])
            if difference is not None else "нет сравнения",
            state="unavailable" if difference is None else (
                "unchanged" if difference == 0 else "value"
            ),
            reason_text=_REASON_TEXT.get(item.get("reason"), "Недостаточно данных"),
            show_chip=item["current"]["value"] is not None,
        )
    return result
