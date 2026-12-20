"""Application service for the #119 deterministic period brief.

Routes/CLI stay thin. This module gathers inputs through existing weight,
Garmin, sleep and coverage services, then hands frozen section inputs
to the pure period-brief packet assembler.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from healthcheck.analytics.coverage import calculate_coverage
from healthcheck.analytics.garmin_activity_comparison import (
    ACTIVITY_COMPARISON_METRIC_CODES,
    MAX_SELECTED_ACTIVITIES,
    MIN_SELECTED_ACTIVITIES,
    GarminActivityComparisonQuery,
    analyze_garmin_activity_comparison,
)
from healthcheck.analytics.garmin_baselines import (
    GarminSeriesQuery,
    analyze_garmin_metric_series,
)
from healthcheck.analytics.period_brief import (
    PERIOD_BRIEF_ACTIVITY_SELECTION_POLICY,
    PERIOD_BRIEF_BASELINE_MAX_CALENDAR_DAYS,
    baseline_summary_from_result,
    baseline_window_evidence,
    build_period_brief_packet,
    normalize_period,
    render_period_brief_text,
    thin_period_brief_for_display,
)
from healthcheck.collection_policy import resolve_profile_collection_policy
from healthcheck.config import Settings
from healthcheck.db.models import (
    CoverageInterval,
    GarminProjectionStatus,
    GarminSource,
    GarminSourceRecord,
    Provider,
    SyncRun,
    SyncStreamState,
)
from healthcheck.db.repositories import repositories_for, restore_stored_utc
from healthcheck.garmin.analytic_contract import (
    SURFACE_ANALYTIC_METRIC_CODES,
    get_analytic_metric_definition,
)
from healthcheck.owner_time import owner_zone
from healthcheck.source_freshness_consumer import read_consumer_freshness_projection
from healthcheck.web.garmin_query import DEFAULT_SCALAR_METRIC, GarminQueryService
from healthcheck.web.query import WeightQueryService
from healthcheck.web.read_snapshot import ensure_read_snapshot

PERIOD_BRIEF_SLEEP_BASELINE_METRICS = ("sleep_duration_seconds", "sleep_score")
PERIOD_BRIEF_ACTIVITY_BASELINE_METRICS = (DEFAULT_SCALAR_METRIC, "spo2_daily_average")


def _latest_usable_point(result: Any) -> dict[str, Any] | None:
    """Project the latest accepted usable R03-01 point; no recomputation."""

    usable = [
        point
        for point in getattr(result, "points", ())
        if point.status in {"usable", "zero", "partial"} and point.value is not None
    ]
    if not usable:
        return None
    latest = max(
        usable,
        key=lambda point: (
            point.analytic_date or "",
            point.measured_at_utc or "",
            point.record_id or "",
        ),
    )
    return {
        "value": latest.value,
        "analytic_date": latest.analytic_date,
        "status": latest.status,
    }


@dataclass(frozen=True)
class BriefChartInputs:
    """Transient full inputs, valid only in the producing session transaction.

    Never serialized into a packet, retained on the service, or shared between
    requests. The packet hash binds this handoff to the exact assembled packet.
    """

    session: Session
    transaction: Any
    packet_hash: str
    start_date: date
    end_date: date
    selected_id: str | None
    weight_summary: dict[str, Any]
    sleep_series: dict[str, Any]

    def validate(self, session, packet, selected_id):
        if (session is not self.session
                or session.new or session.dirty or session.deleted
                or session.get_transaction() is not self.transaction
                or not self.transaction.is_active
                or not session.connection().connection.driver_connection.in_transaction
                or packet["result_hash"] != self.packet_hash
                or packet["period"]["start_date"] != self.start_date.isoformat()
                or packet["period"]["end_date"] != self.end_date.isoformat()
                or selected_id != self.selected_id):
            raise ValueError("Brief chart inputs require the producing packet and read snapshot")


class PeriodBriefService:
    """Session-backed assembler that only consumes existing analytics services."""

    def __init__(self, session: Session, settings: Settings | None = None):
        self.session = session
        self.settings = settings or Settings()
        self.weight = WeightQueryService(session, self.settings)
        self.garmin = GarminQueryService(session, self.settings)

    def _sleep_sources(self, start: date, end: date, garmin_id: str | None) -> list[dict]:
        # The Statistics reader uses this service for activities. Reuse its
        # bounded per-source sleep reader without building a second summary.
        from healthcheck.analytics.period_summary import read_sleep_source_selection

        sources = {}
        for provider, code in (("garmin", "garmin_connect"), ("google", "google_health")):
            if (end - start).days >= 366:
                sources[code] = {"state": "window_limit_exceeded"}
                continue
            cell = read_sleep_source_selection(
                self.session, provider=provider, start=start, end=end,
                source_id=garmin_id if provider == "garmin" else None,
            )
            sources[code] = {
                "state": cell["state"],
                "source_id": cell["source_selection"]["selected_source_id"],
                "source_selection": cell["source_selection"],
                "eligible_nights": cell["aggregation"]["eligible_count"],
                "last_eligible_date": cell["effective_dates"]["max_observed"],
                "mean_duration_seconds": cell["aggregation"]["value"],
                "coverage": cell["coverage"],
                "availability_counts": cell["availability_counts"],
                "exclusions": cell["exclusions"],
            }
        dates = {code: item.get("last_eligible_date") for code, item in sources.items()}
        quality = self._source_data_quality(dates, start, end)
        for item in quality:
            item["sleep"] = sources.get(item["provider_code"])
        return quality

    def _source_data_quality(
        self,
        actual_by_provider: Mapping[str, str | None],
        start_date: date | None,
        end_date: date | None,
    ) -> list[dict[str, Any]]:
        providers = list(
            self.session.scalars(select(Provider).order_by(Provider.code, Provider.id))
        )
        # Preserve datetime decoding and Python clock/tie-break semantics, but
        # fetch only the columns consumed here rather than all historical entities.
        states = list(self.session.execute(select(
            SyncStreamState.provider_id, SyncStreamState.last_success_at,
            SyncStreamState.last_attempt_at,
        )))
        sync_runs = list(self.session.execute(select(
            SyncRun.provider_id, SyncRun.status, SyncRun.completed_at,
            SyncRun.started_at, SyncRun.id,
        )))
        interval_statement = select(CoverageInterval)
        if start_date is not None and end_date is not None:
            # Compare the stored civil-date prefix, like Python .date(): retain
            # inclusive endpoints, alternate ISO separators/fractions and offsets.
            # SQLite date() would convert offset-bearing values to a different UTC day.
            start_day = func.substr(CoverageInterval.interval_start, 1, 10)
            end_day = func.substr(CoverageInterval.interval_end, 1, 10)
            normalized_start = func.date(func.julianday(CoverageInterval.interval_start))
            normalized_end = func.date(func.julianday(CoverageInterval.interval_end))
            interval_statement = interval_statement.where(or_(
                and_(end_day >= start_date.isoformat(), start_day <= end_date.isoformat()),
                # Do not hide undecodable/normalized dates outside the window.
                # Keep unusual encodings/offset-day shifts for the unchanged
                # Python .date() filter, and malformed rows for fail-closed decode.
                normalized_start.is_(None), normalized_end.is_(None),
                normalized_start != start_day, normalized_end != end_day,
            ))
        intervals = list(self.session.scalars(interval_statement))
        result = []
        for provider in providers:
            provider_states = [item for item in states if item.provider_id == provider.id]
            provider_runs = [item for item in sync_runs if item.provider_id == provider.id]
            provider_intervals = [
                item
                for item in intervals
                if item.provider_id == provider.id
                and (
                    start_date is None
                    or end_date is None
                    or item.interval_end.date() >= start_date
                    and item.interval_start.date() <= end_date
                )
            ]
            interval_counts = Counter(item.status for item in provider_intervals)
            latest_success = max(
                [
                    item.last_success_at
                    for item in provider_states
                    if item.last_success_at is not None
                ]
                + [
                    item.completed_at
                    for item in provider_runs
                    if item.status == "succeeded" and item.completed_at is not None
                ],
                default=None,
            )
            latest_attempt = max(
                [
                    item.last_attempt_at
                    for item in provider_states
                    if item.last_attempt_at is not None
                ]
                + [item.completed_at for item in provider_runs if item.completed_at is not None],
                default=None,
            )
            latest_status = next(
                (
                    item.status
                    for item in sorted(
                        provider_runs,
                        key=lambda row: (row.completed_at or row.started_at, row.id),
                        reverse=True,
                    )
                ),
                None,
            )
            state = "unknown"
            if latest_status == "failed":
                state = "failed"
            elif latest_status == "partial" or interval_counts.get("unavailable"):
                state = "unavailable"
            elif interval_counts.get("present") or (
                provider_runs and latest_status == "succeeded"
            ):
                state = "usable"
            elif interval_counts.get("confirmed_empty"):
                state = "confirmed_empty"
            result.append(
                {
                    "provider_code": provider.code,
                    "provider_display_name": provider.display_name,
                    "state": state,
                    "last_successful_sync": _iso(latest_success),
                    "last_attempt": _iso(latest_attempt),
                    "last_sync_status": latest_status,
                    "last_actual_measurement_or_evidence_date": (
                        actual_by_provider.get(provider.code)
                    ),
                    "coverage_state_counts": dict(sorted(interval_counts.items())),
                    "coverage_facts": [
                        {
                            "stream_code": item.stream_code,
                            "metric_code": item.metric_code,
                            "status": item.status,
                            "observed_count": item.observed_count,
                            "expected_count": item.expected_count,
                            "diagnostic_reason": item.diagnostic_reason,
                        }
                        for item in sorted(
                            provider_intervals,
                            key=lambda row: (row.interval_start, row.metric_code, row.id),
                        )
                    ],
                    "window": {"start_date": _iso(start_date), "end_date": _iso(end_date)},
                }
            )
        return result

    def build(
        self,
        *,
        start_date: date,
        end_date: date,
        garmin_source_id: str | None = None,
    ) -> dict[str, Any]:
        return self._build(
            start_date=start_date, end_date=end_date, garmin_source_id=garmin_source_id
        )

    def _build(
        self, *, start_date: date, end_date: date,
        garmin_source_id: str | None = None, chart_inputs: dict | None = None,
    ) -> dict[str, Any]:
        period = normalize_period(start_date, end_date)
        ensure_read_snapshot(self.session)
        evaluated_at_utc = datetime.now(UTC)
        evaluation_local_date = evaluated_at_utc.astimezone(owner_zone(self.settings)).date()
        weight_summary = self.weight.summary(start_date=start_date, end_date=end_date)
        import_queue = self.weight.import_queue_summary()

        activities: list[dict[str, Any]] = []
        comparison: dict[str, Any] | None = None
        selection_policy: str | None = None
        sleep_series: dict[str, Any] = {}
        sleep_baselines: list[dict[str, Any]] = []
        activity_baselines: list[dict[str, Any]] = []
        activity_acquisition_coverage: dict[str, Any] | None = None
        sleep_acquisition_state: str | None = None
        source_selection = self.garmin.resolve_source(garmin_source_id)
        selected_id = source_selection.get("selected_source_id")
        if selected_id:
            activities = self._list_activities_in_period(
                selected_id, period.start_date, period.end_date
            )
            activity_acquisition_coverage = self._surface_coverage_evidence(
                selected_id,
                period.start_date,
                period.end_date,
                surface_code="activities",
            )
            comparison, selection_policy = self._maybe_compare_activities(selected_id, activities)
            sleep_baselines = self._safe_baselines(
                selected_id, period.start_date, period.end_date,
                PERIOD_BRIEF_SLEEP_BASELINE_METRICS,
                full_results=sleep_series if chart_inputs is not None else None,
            )
            activity_baselines = self._safe_baselines(
                selected_id,
                period.start_date,
                period.end_date,
                PERIOD_BRIEF_ACTIVITY_BASELINE_METRICS,
            )
            activity_coverage_state = activity_acquisition_coverage["state"]
            if activities and activity_coverage_state == "present":
                activity_inventory_status = "inventoried"
            elif not activities and activity_coverage_state == "confirmed_empty":
                activity_inventory_status = "inventoried"
            elif activity_coverage_state == "unavailable":
                activity_inventory_status = "unavailable"
            else:
                activity_inventory_status = "unknown"
        elif (
            source_selection.get("status") == "no_data"
            or source_selection.get("reason") == "no_garmin_sources"
        ):
            # Source absent: do not conflate with an inventoried empty window.
            activity_inventory_status = "unavailable"
            sleep_acquisition_state = "unavailable"
        else:
            # e.g. multiple sources require selection — inventory was not attempted.
            activity_inventory_status = "unknown"
            sleep_acquisition_state = "unknown"

        collection_policy = resolve_profile_collection_policy(self.settings)
        freshness_projection = read_consumer_freshness_projection(
            self.session,
            evaluated_at_utc=evaluated_at_utc,
            evaluation_local_date=evaluation_local_date,
            weight_cadence_days=self.settings.weight_cadence_days,
            collection_policy=collection_policy,
        )
        packet = build_period_brief_packet(
            period=period,
            weight_summary=weight_summary,
            sleep_sources=self._sleep_sources(start_date, end_date, selected_id),
            activities=activities,
            activity_comparison=comparison,
            activity_selection_policy=selection_policy,
            activity_inventory_status=activity_inventory_status,
            activity_acquisition_coverage=activity_acquisition_coverage,
            sleep_baselines=sleep_baselines,
            activity_baselines=activity_baselines,
            import_queue=import_queue,
            freshness_projection=freshness_projection,
            sleep_acquisition_state=sleep_acquisition_state,
        )
        if chart_inputs is not None:
            chart_inputs["inputs"] = BriefChartInputs(
                session=self.session, transaction=self.session.get_transaction(),
                packet_hash=packet["result_hash"], start_date=start_date, end_date=end_date,
                selected_id=selected_id, weight_summary=weight_summary, sleep_series=sleep_series,
            )
        return packet

    def build_with_render(
        self,
        *,
        start_date: date,
        end_date: date,
        garmin_source_id: str | None = None,
        thin_display: bool = False,
    ) -> dict[str, Any]:
        packet = self.build(
            start_date=start_date, end_date=end_date, garmin_source_id=garmin_source_id
        )
        return self._render(packet, thin_display=thin_display)

    def build_with_chart_inputs(
        self, *, start_date: date, end_date: date,
        garmin_source_id: str | None = None, thin_display: bool = False,
    ) -> tuple[dict[str, Any], BriefChartInputs]:
        """Build /brief and hand its already-read full series to its charts."""
        handoff: dict[str, Any] = {}
        packet = self._build(
            start_date=start_date, end_date=end_date, garmin_source_id=garmin_source_id,
            chart_inputs=handoff,
        )
        return self._render(packet, thin_display=thin_display), handoff["inputs"]

    @staticmethod
    def _render(packet, *, thin_display):
        display = thin_period_brief_for_display(packet) if thin_display else packet
        return {
            "packet": packet,
            "display": display if thin_display else None,
            "rendered_text": render_period_brief_text(display if thin_display else packet),
        }

    def _list_activities_in_period(
        self, garmin_source_id: str, start_date: date, end_date: date
    ) -> list[dict[str, Any]]:
        # Full date-bounded inventory — no analytical row cap. Display thinning may
        # still truncate rendered session rows; packet counts must stay complete.
        rows = list(
            self.session.scalars(
                select(GarminSourceRecord)
                .where(
                    GarminSourceRecord.garmin_source_id == garmin_source_id,
                    GarminSourceRecord.stream_code == "activity",
                    GarminSourceRecord.projection_status == GarminProjectionStatus.CURRENT.value,
                    GarminSourceRecord.source_local_date >= start_date,
                    GarminSourceRecord.source_local_date <= end_date,
                )
                .order_by(
                    GarminSourceRecord.source_local_date.asc(),
                    GarminSourceRecord.id.asc(),
                )
            )
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            timestamp = restore_stored_utc(row.source_timestamp_utc)
            out.append(
                {
                    "record_id": row.id,
                    "external_record_id": row.external_record_id,
                    "activity_type": row.activity_type,
                    "source_local_date": (
                        row.source_local_date.isoformat()
                        if row.source_local_date is not None
                        else None
                    ),
                    "measured_at_utc": timestamp.isoformat() if timestamp is not None else None,
                }
            )
        return out

    def _maybe_compare_activities(
        self, garmin_source_id: str, activities: Sequence[Mapping[str, Any]]
    ) -> tuple[dict[str, Any] | None, str | None]:
        by_type: dict[str, list[Mapping[str, Any]]] = {}
        for item in activities:
            activity_type = str(item.get("activity_type") or "")
            if not activity_type or not item.get("record_id"):
                continue
            by_type.setdefault(activity_type, []).append(item)
        ranked = sorted(by_type.items(), key=lambda pair: (-len(pair[1]), pair[0]))
        if not ranked or len(ranked[0][1]) < MIN_SELECTED_ACTIVITIES:
            return None, None
        selected = ranked[0][1][:MAX_SELECTED_ACTIVITIES]
        record_ids = tuple(str(item["record_id"]) for item in selected)
        query = GarminActivityComparisonQuery(
            garmin_source_id=garmin_source_id,
            activity_record_ids=record_ids,
            reference_activity_id=record_ids[0],
            metric_codes=ACTIVITY_COMPARISON_METRIC_CODES,
        )
        try:
            result = analyze_garmin_activity_comparison(self.session, query)
        except Exception:  # noqa: BLE001 - optional comparison stays fail-soft
            return None, None
        return result.as_dict(), PERIOD_BRIEF_ACTIVITY_SELECTION_POLICY

    def _safe_baselines(
        self,
        garmin_source_id: str,
        start_date: date,
        end_date: date,
        metric_codes: Sequence[str],
        *, full_results: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        requested_window = normalize_period(start_date, end_date)
        effective_start = start_date
        effective_end = end_date
        if requested_window.calendar_days > PERIOD_BRIEF_BASELINE_MAX_CALENDAR_DAYS:
            effective_start = effective_end - timedelta(
                days=PERIOD_BRIEF_BASELINE_MAX_CALENDAR_DAYS - 1
            )
        effective_window = normalize_period(effective_start, effective_end)
        for metric_code in metric_codes:
            query = GarminSeriesQuery(
                metric_code=metric_code,
                start_date=effective_start,
                end_date=effective_end,
                garmin_source_id=garmin_source_id,
            )
            definition = get_analytic_metric_definition(metric_code)
            acquisition_coverage = self._surface_coverage_evidence(
                garmin_source_id,
                effective_start,
                effective_end,
                surface_code=self._surface_code_for_metric(metric_code),
            )
            try:
                result = analyze_garmin_metric_series(self.session, query)
            except Exception:  # noqa: BLE001 - optional section inputs
                windows = baseline_window_evidence(
                    requested_window=requested_window,
                    effective_window=effective_window,
                )
                summaries.append(
                    {
                        "metric_code": metric_code,
                        "unit": definition.unit,
                        "availability": "unavailable",
                        "acquisition_state": acquisition_coverage["state"],
                        "availability_counts": None,
                        "latest_value": None,
                        "latest_usable_point": None,
                        "personal_baseline_deviation": None,
                        "trend_slope_per_day": None,
                        "result_hash": None,
                        "reason": "baseline_unavailable",
                        "algorithm": None,
                        "rule_version": None,
                        "acquisition_coverage": acquisition_coverage,
                        **windows,
                    }
                )
                continue
            if full_results is not None:
                full_results[metric_code] = result.as_dict()
            summary = baseline_summary_from_result(
                result.as_dict(),
                requested_window=requested_window,
                acquisition_state=acquisition_coverage["state"],
            )
            summary["latest_usable_point"] = _latest_usable_point(result)
            summary["acquisition_coverage"] = acquisition_coverage
            summaries.append(summary)
        return summaries

    @staticmethod
    def _surface_code_for_metric(metric_code: str) -> str:
        matches = [
            surface_code
            for surface_code, metric_codes in SURFACE_ANALYTIC_METRIC_CODES.items()
            if metric_code in metric_codes
        ]
        if len(matches) != 1:
            raise ValueError(f"metric {metric_code!r} has no unique acquisition surface")
        return matches[0]

    def _surface_coverage_evidence(
        self,
        garmin_source_id: str,
        start_date: date,
        end_date: date,
        *,
        surface_code: str,
    ) -> dict[str, Any]:
        """Project existing acquisition coverage onto each requested calendar day."""

        source = self.session.get(GarminSource, garmin_source_id)
        if source is None:
            raise ValueError("selected Garmin source disappeared during Period Brief assembly")
        interval_start = datetime.combine(start_date, time.min, tzinfo=UTC)
        interval_end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC)
        rows = repositories_for(self.session).coverage.list(
            provider_id=source.provider_id,
            metric_code=surface_code,
            interval_start=interval_start,
            interval_end=interval_end,
        )
        rows = [
            row
            for row in rows
            if row.acquisition_source_id in {None, source.acquisition_source_id}
        ]
        summary = calculate_coverage(
            start_date,
            end_date,
            observations=(),
            coverage_intervals=rows,
            cadence_days=1,
            as_of_date=end_date,
        )
        statuses = tuple(item.status for item in summary.bins)
        complete = bool(statuses) and all(
            status in {"present", "confirmed_empty"} for status in statuses
        )
        if complete and all(status == "confirmed_empty" for status in statuses):
            state = "confirmed_empty"
        elif complete:
            state = "present"
        elif any(status in {"unavailable", "failed"} for status in statuses):
            state = "unavailable"
        else:
            state = "unknown"
        return {
            "state": state,
            "complete": complete,
            "surface_code": surface_code,
            "requested_start_date": start_date.isoformat(),
            "requested_end_date": end_date.isoformat(),
            "status_counts": dict(summary.status_counts),
            "coverage_rule_versions": sorted(
                {row.calculation_rule_version for row in rows}
            ),
        }


__all__ = ["PeriodBriefService"]



def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
