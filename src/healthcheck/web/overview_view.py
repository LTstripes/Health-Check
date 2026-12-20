"""Owner-only display of persisted Garmin snapshots and the accepted Google read.

No statistics, provider calls or canonical selection. Incompatible windows stay
labelled; colliding Garmin snapshots never become one guessed value.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from healthcheck.db.models import GarminRecordMetric, GarminSourceRecord
from healthcheck.garmin.capabilities import GarminStream
from healthcheck.garmin.overview_hrv import read_overview_hrv_details
from healthcheck.garmin.overview_values import (
    latest_overview_snapshots,
    overview_metric_is_usable,
    overview_metric_matches,
)
from healthcheck.google.daily_vitals import (
    GOOGLE_DAILY_VITALS,
    MAX_GOOGLE_DAILY_VITALS_CALENDAR_DAYS,
    read_google_daily_vitals,
)
from healthcheck.web.garmin_training_overview import training_overview_for_selection
from healthcheck.web.owner_presentation import owner_duration, owner_number
from healthcheck.web.sleep_view import google_vitals_view

MAX_OVERVIEW_GARMIN_VALUE_ROWS = 16384

# code, source capability, stored unit, Owner meaning
GARMIN_OVERVIEW_METRICS = (
    ("resting_heart_rate_bpm", "resting_heart_rate", "bpm", "Пульс в покое"),
    ("hrv_weekly_average_ms", "hrv_status", "ms", "HRV · среднее за неделю"),
    ("spo2_daily_average", "spo2", "%", "Кислород · среднее за день"),
    ("respiration_bpm", "respiration", "breaths/min", "Дыхание · снимок источника"),
    ("stress_daily_average", "stress", "points", "Стресс Garmin · среднее за день"),
)


def overview_number(value: int | float | Decimal) -> str:
    """At most two decimals for display; never alter the source value."""
    return owner_number(value, 2)


def overview_delta(value: Decimal, unit: str) -> str:
    """Format a signed difference without changing the underlying value."""
    magnitude = abs(Decimal(str(value)))
    if not magnitude:
        return "без изменений"
    sign = "−" if value < 0 else "+"
    if unit == "seconds":
        # The shared formatter accepts int/float, so preserve Decimal rounding first.
        if magnitude < 60:
            return sign + owner_duration(1)
        if magnitude < Decimal("3.6e12"):
            minutes = (magnitude / 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            return sign + owner_duration(int(minutes) * 60)
        return sign + owner_duration(int(magnitude))
    quantum = Decimal("0.1") if unit in ("points", "bpm") else Decimal("1")
    rounded = magnitude.quantize(quantum, rounding=ROUND_HALF_UP)
    if unit in ("points", "bpm"):
        body = (str(rounded).replace(".", ",") if rounded else "<0,1")
        body += " уд/мин" if unit == "bpm" else ""
    else:
        body = f"{int(rounded):,}".replace(",", "\u202f") if rounded else "<1"
        body += {"kcal": " ккал", "min": " мин"}.get(unit, "")
    return sign + body


def overview_whole_number(value: int | float | Decimal) -> str:
    """Round only the displayed mean; retain the precise reader value."""
    return str(int(Decimal(str(value)).to_integral_value(rounding=ROUND_HALF_UP)))


def _google_values(session, start, end):
    # Bound only this display read; /brief analytics retain the selected period.
    google_start = start
    if (end - start).days + 1 > MAX_GOOGLE_DAILY_VITALS_CALENDAR_DAYS:
        google_start = end - timedelta(days=MAX_GOOGLE_DAILY_VITALS_CALENDAR_DAYS - 1)
    google_results = [
        read_google_daily_vitals(
            session, metric_code=definition.metric_code, start_date=google_start, end_date=end,
        )
        for definition in GOOGLE_DAILY_VITALS
    ]
    google_view = google_vitals_view(google_results)
    google_view["window_limited"] = google_start != start
    return google_view, google_results


def _garmin_values(session, start, end, selected_id, *, hrv_only=False, sole_source=False,
                  technical=None, paths=None):
    garmin: dict[str, Any] = {}
    garmin_bound_exceeded = False
    if selected_id:
        source_match = GarminSourceRecord.garmin_source_id == selected_id
        if hrv_only and sole_source:
            # The source predicate matches the whole profile. SQLite's likelihood
            # hint lets the planner use the more selective metric-code index.
            source_match = func.likely(source_match)
        query = (
            select(GarminSourceRecord, GarminRecordMetric)
            .join(GarminRecordMetric, GarminRecordMetric.record_id == GarminSourceRecord.id)
            .where(
                source_match,
                GarminSourceRecord.projection_status == "current",
                GarminSourceRecord.source_local_date >= start,
                GarminSourceRecord.source_local_date <= end,
                GarminRecordMetric.metric_code.in_([item[0] for item in GARMIN_OVERVIEW_METRICS]),
            )
            .order_by(
                GarminSourceRecord.source_local_date, GarminSourceRecord.id, GarminRecordMetric.id,
            )
        )
        metrics = GARMIN_OVERVIEW_METRICS
        if hrv_only:
            if not sole_source:
                # Seek each (source, stream, date range) instead of scanning other
                # sources' history. All persisted streams participate in the limit.
                query = query.where(GarminSourceRecord.stream_code.in_(tuple(GarminStream)))
            guard = query.order_by(None).with_only_columns(GarminRecordMetric.id)
            garmin_bound_exceeded = session.scalar(
                guard.offset(MAX_OVERVIEW_GARMIN_VALUE_ROWS).limit(1)
            ) is not None
            metrics = [item for item in metrics if item[0] == "hrv_weekly_average_ms"]
            query = query.where(GarminRecordMetric.metric_code == "hrv_weekly_average_ms")
        rows = [] if garmin_bound_exceeded else session.execute(
            query.limit(MAX_OVERVIEW_GARMIN_VALUE_ROWS + 1)
        ).all()
        garmin_bound_exceeded = garmin_bound_exceeded or len(rows) > MAX_OVERVIEW_GARMIN_VALUE_ROWS
        for code, capability, unit, label in metrics:
            if garmin_bound_exceeded:
                garmin[code] = {
                    "label": label, "state": "unavailable", "value": None, "date": None,
                    "note": "Garmin: слишком много записей за период; значение не показано.",
                }
                continue
            candidates = [
                (record, metric) for record, metric in rows
                if overview_metric_matches(record, metric, code=code, capability=capability)
            ]
            cell: dict[str, Any] = {
                "label": label, "state": "unknown", "value": None, "date": None,
                "note": "Garmin: нет записи этого показателя в выбранном периоде.",
            }
            if candidates:
                # An explicit instant can order intraday snapshots. Date-only
                # collisions remain ambiguous; UUID/ingestion order is no evidence.
                latest = latest_overview_snapshots(candidates)
                cell["date"] = latest[0][0].source_local_date.isoformat()
                if len(latest) != 1:
                    cell["note"] = "Garmin: несколько снимков; единое значение не выбрано."
                else:
                    record, metric = latest[0]
                    number = metric.value_number
                    usable = overview_metric_is_usable(record, metric, code=code, unit=unit)
                    cell.update(
                        state=("partial" if record.record_status == "partial" else "present")
                        if usable else "unavailable",
                        value=number if usable else None,
                        note=None if usable else {
                            "missing": "Garmin: источник не передал этот показатель.",
                            "null": "Garmin: источник передал пустое значение.",
                            "invalid": "Garmin: значение непригодно.",
                        }.get(metric.state, "Garmin: число или единица измерения непригодны."),
                    )
                    if record.record_status == "invalid":
                        cell["note"] = "Garmin: запись показателя непригодна."
                    if usable and code == "hrv_weekly_average_ms" and paths is not None:
                        cell.update(read_overview_hrv_details(session, paths, record, metric))
                    if usable and code == "respiration_bpm":
                        cell["note"] = (
                            "Среднее во сне" if "avgSleepRespirationValue" in metric.field_path
                            else "Снимок; суточное среднее не подтверждено"
                        )
            garmin[code] = cell
            if technical is not None:
                technical.extend({
                    "metric_code": code, "record_id": r.id, "state": m.state,
                    "value": m.value_number, "unit": m.unit, "field_path": m.field_path,
                    "source_local_date": r.source_local_date.isoformat(),
                    "source_timestamp_utc": r.source_timestamp_utc.isoformat()
                    if r.source_timestamp_utc else None,
                } for r, m in candidates)
    return garmin, garmin_bound_exceeded


def read_overview_values(
    session: Session, *, start: date, end: date, selected_id: str | None, paths=None,
) -> dict[str, Any]:
    google_view, google_results = _google_values(session, start, end)
    technical = []
    garmin, garmin_bound_exceeded = _garmin_values(session, start, end, selected_id,
                                                   technical=technical, paths=paths)
    return {
        "google": google_view, "garmin": garmin,
        "garmin_bound_exceeded": garmin_bound_exceeded,
        "training": training_overview_for_selection(
            session, source_selection={"selected_source_id": selected_id}, activity_limit=5,
        ),
        "technical": {"google": [r.as_dict() for r in google_results], "garmin": technical},
    }


def read_overview_card(session, *, start, end, selected_id, known_evidence, sole_source=False,
                       paths=None):
    """Return the visible HRV cell and the original global empty-state decision."""
    garmin, _ = _garmin_values(
        session, start, end, selected_id, hrv_only=known_evidence, sole_source=sole_source,
        paths=paths,
    )
    visible = {code: cell for code, cell in garmin.items() if code == "hrv_weekly_average_ms"}
    if known_evidence or any(cell["value"] is not None for cell in garmin.values()):
        return visible, True
    google, _ = _google_values(session, start, end)
    if any(cell["latest"] is not None for source in google["sources"]
           for cell in source["metrics"].values()):
        return visible, True
    training = training_overview_for_selection(
        session, source_selection={"selected_source_id": selected_id}, activity_limit=5,
    )
    return visible, training["status"] == "available"
